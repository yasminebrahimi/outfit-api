"""Wardrobe items: add by photo (with shop matching), list, view, delete."""
from __future__ import annotations

import json
import uuid
from datetime import date
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from app.config import get_settings
from app.db import get_db
from app.security import current_user
from app.services.enhance import ghost_mannequin
from app.services.ml import cut_and_tag, tag_image
from app.services.product_search import lens_search, to_matches
from app.services.storage import Storage, get_storage

router = APIRouter(prefix="/items", tags=["items"])

MAX_UPLOAD = 10 * 1024 * 1024
CATEGORIES = {"outerwear", "top", "bottom", "dress", "shoes", "bag", "accessory"}


# ---------- helpers ----------
async def check_item_limit(user, db) -> None:
    if user["is_premium"]:
        return
    n = await db.fetchval("select count(*) from items where user_id = $1", user["id"])
    if n >= get_settings().free_items:
        raise HTTPException(402, "plan_limit_items")


async def use_search(user, db) -> bool:
    """Count one product search this month. False if the free limit is reached."""
    month = date.today().replace(day=1)
    used = await db.fetchval(
        """insert into usage (user_id, month, searches) values ($1, $2, 1)
           on conflict (user_id, month) do update set searches = usage.searches + 1
           returning searches""",
        user["id"], month,
    )
    return user["is_premium"] or used <= get_settings().free_searches_per_month


async def to_out(row, storage: Storage) -> dict:
    d = dict(row)
    d.pop("embedding", None)
    if isinstance(d.get("colours"), str):
        d["colours"] = json.loads(d["colours"])
    src = d["image_source"]
    if src == "shop" and d.get("shop_image_url"):
        d["image_url"] = d["shop_image_url"]
    elif src == "enhanced" and d.get("enhanced_key"):
        d["image_url"] = await storage.signed_url(d["enhanced_key"])
    else:
        d["image_url"] = await storage.signed_url(d["image_key"]) if d.get("image_key") else None
    d["can_use"] = [s for s, ok in (("own", d.get("image_key")), ("shop", d.get("shop_image_url")),
                                    ("enhanced", d.get("enhanced_key"))) if ok]
    return d


def tags_key(user_id, draft_id) -> str:
    return f"drafts/{user_id}/{draft_id}.tags.json"


async def save_tags(storage: Storage, user_id, draft_id, tags: dict | None) -> None:
    if tags:
        await storage.put(tags_key(user_id, draft_id), json.dumps(tags).encode(), content_type="application/json")


async def load_tags(storage: Storage, user_id, draft_id) -> dict:
    try:
        return json.loads(await storage.get(tags_key(user_id, draft_id)))
    except Exception:
        return {}  # older draft, or the endpoint sent no tags


def suggestion(tags: dict | None) -> dict:
    """What the app pre-selects: FashionCLIP's category guess and the colours."""
    tags = tags or {}
    return {"suggested_category": tags.get("category"), "confidence": tags.get("confidence"),
            "colours": tags.get("colours", [])}


# ---------- 1. photo -> cutout -> shop matches ----------
@router.post("/match")
async def match_item(
    photo: UploadFile = File(...),
    user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage),
):
    await check_item_limit(user, db)
    data = await photo.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "image_too_large")

    async with httpx.AsyncClient() as client:
        cutout, tags = await cut_and_tag(data, client)

        draft_id = str(uuid.uuid4())
        draft_key = f"drafts/{user['id']}/{draft_id}.webp"
        await storage.put(draft_key, cutout)
        await save_tags(storage, user["id"], draft_id, tags)
        # keep the original photo: "Enhance photo" works best from it
        await storage.put(f"drafts/{user['id']}/{draft_id}.orig", data, content_type=photo.content_type or "image/jpeg")

        matches = []
        if await use_search(user, db):
            # Lens needs a URL: a 5-minute signed link to the draft cutout
            tmp_url = await storage.signed_url(draft_key, expires_in=300)
            try:
                matches = to_matches(await lens_search(tmp_url, client))
            except (httpx.HTTPError, HTTPException):
                matches = []  # search is a bonus; never block adding the item

    return {
        "draft_id": draft_id,
        "own_photo_url": await storage.signed_url(draft_key),
        "matches": [m.__dict__ for m in matches],
        **suggestion(tags),
    }


# ---------- 1b. product picked on a shop page (in the app's browser) ----------
@router.post("/from-product")
async def item_from_product(
    photo: UploadFile = File(...),
    product_url: str = Form(..., max_length=2000),
    name: str | None = Form(None, max_length=200),
    brand: str | None = Form(None, max_length=100),
    price: float | None = Form(None, ge=0),
    currency: str | None = Form(None, max_length=8),
    user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage),
):
    """She tapped the product photo on the shop's page in the app; the phone sends that photo + details.
    The server never opens the link, it only stores it."""
    if not product_url.startswith(("http://", "https://")):
        raise HTTPException(422, "invalid_link")
    await check_item_limit(user, db)
    data = await photo.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "image_too_large")
    async with httpx.AsyncClient() as client:
        cutout, tags = await cut_and_tag(data, client)

    draft_id = str(uuid.uuid4())
    draft_key = f"drafts/{user['id']}/{draft_id}.webp"
    await storage.put(draft_key, cutout)
    await save_tags(storage, user["id"], draft_id, tags)
    await storage.put(f"drafts/{user['id']}/{draft_id}.orig", data, content_type=photo.content_type or "image/jpeg")
    return {
        "draft_id": draft_id,
        "own_photo_url": await storage.signed_url(draft_key),
        "matches": [],
        "product": {"product_url": product_url, "image_url": None, "name": name, "brand": brand,
                    "price": price, "currency": currency},
        **suggestion(tags),
    }


# ---------- 2. confirm: shop match or own photo ----------
class Confirm(BaseModel):
    draft_id: UUID
    category: str | None = None
    use_match: bool = False
    product_url: str | None = None
    shop_image_url: str | None = None
    name: str | None = None
    brand: str | None = None
    price: float | None = None
    currency: str | None = None


@router.post("/confirm", status_code=201)
async def confirm_item(
    body: Confirm, user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage),
):
    await check_item_limit(user, db)
    if body.category and body.category not in CATEGORIES:
        raise HTTPException(422, "unknown_category")
    if body.use_match and not (body.product_url and body.shop_image_url):
        raise HTTPException(422, "match_details_missing")

    tags = await load_tags(storage, user["id"], body.draft_id)
    category = body.category or tags.get("category")  # her choice wins; else the guess
    item_id = uuid.uuid4()
    draft_key = f"drafts/{user['id']}/{body.draft_id}.webp"
    item_key = f"items/{user['id']}/{item_id}.webp"
    try:
        await storage.copy(draft_key, item_key)  # always keep her own cutout too
    except Exception:
        raise HTTPException(404, "draft_not_found")
    await storage.delete(draft_key)
    try:
        await storage.copy(f"drafts/{user['id']}/{body.draft_id}.orig", f"originals/{user['id']}/{item_id}")
        await storage.delete(f"drafts/{user['id']}/{body.draft_id}.orig")
    except Exception:
        pass  # older drafts may have no original; enhancing then uses the cutout

    await storage.delete(tags_key(user["id"], body.draft_id))
    row = await db.fetchrow(
        """insert into items (id, user_id, image_key, image_source, shop_image_url, product_url,
                              name, brand, category, price, currency, colours, embedding)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13) returning *""",
        item_id, user["id"], item_key, "shop" if body.use_match else "own",
        body.shop_image_url if body.use_match else None,
        body.product_url,
        body.name, body.brand, category, body.price, body.currency,
        json.dumps(tags.get("colours", [])), tags.get("embedding"),
    )
    # Studio look straight away: free users for their first FREE_STUDIO_ITEMS items, Premium always.
    # Shop matches already have a studio photo, so they don't need it.
    if not body.use_match:
        row = await auto_studio(row, user, db, storage) or row
    return await to_out(row, storage)


# ---------- 3. list / view / delete ----------
@router.get("")
async def list_items(
    category: str | None = None,
    user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage),
):
    rows = await db.fetch(
        """select * from items where user_id = $1 and ($2::item_category is null or category = $2)
           order by created_at desc""",
        user["id"], category,
    )
    return [await to_out(r, storage) for r in rows]


@router.post("/retag")
async def retag_my_items(user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage)):
    """One-off: give items and wishes added before FashionCLIP their colours and style fingerprint.
    Never changes a category she chose; only fills in a missing one."""
    from app.routers.wishlist import cutout_key  # here to avoid a circular import

    done = {"items": 0, "wishes": 0, "failed": 0}
    items = await db.fetch("select * from items where user_id = $1 and embedding is null", user["id"])
    wishes = await db.fetch("select * from wishlist_items where user_id = $1 and embedding is null", user["id"])
    async with httpx.AsyncClient() as client:
        for row in items:
            try:
                tags = await tag_image(await storage.get(row["image_key"]), client)
            except Exception:
                tags = None
            if not tags or "embedding" not in tags:
                done["failed"] += 1
                continue
            await db.execute(
                """update items set embedding = $2, colours = $3::jsonb,
                                    category = coalesce(category, $4::item_category) where id = $1""",
                row["id"], tags["embedding"], json.dumps(tags.get("colours", [])), tags.get("category"),
            )
            done["items"] += 1
        for row in wishes:
            try:
                tags = await tag_image(await storage.get(cutout_key(user["id"], row["id"])), client)
            except Exception:
                tags = None
            if not tags or "embedding" not in tags:
                done["failed"] += 1
                continue
            await db.execute(
                "update wishlist_items set embedding = $2, category = coalesce(category, $3::item_category) where id = $1",
                row["id"], tags["embedding"], tags.get("category"),
            )
            done["wishes"] += 1
    return done


@router.get("/{item_id}")
async def get_item(item_id: UUID, user=Depends(current_user), db=Depends(get_db),
                   storage: Storage = Depends(get_storage)):
    row = await db.fetchrow("select * from items where id = $1 and user_id = $2", item_id, user["id"])
    if not row:
        raise HTTPException(404, "item_not_found")
    out = await to_out(row, storage)
    out["cost_per_wear"] = round(float(row["price"]) / row["times_worn"], 2) if row["price"] and row["times_worn"] else None
    return out


class ItemUpdate(BaseModel):
    category: str


@router.patch("/{item_id}")
async def update_item(item_id: UUID, body: ItemUpdate, user=Depends(current_user), db=Depends(get_db),
                      storage: Storage = Depends(get_storage)):
    """Change an item's category."""
    if body.category not in CATEGORIES:
        raise HTTPException(422, "unknown_category")
    row = await db.fetchrow("update items set category = $3 where id = $1 and user_id = $2 returning *",
                            item_id, user["id"], body.category)
    if not row:
        raise HTTPException(404, "item_not_found")
    return await to_out(row, storage)


@router.delete("/{item_id}", status_code=204)
async def delete_item(item_id: UUID, user=Depends(current_user), db=Depends(get_db),
                      storage: Storage = Depends(get_storage)):
    row = await db.fetchrow("delete from items where id = $1 and user_id = $2 returning image_key, enhanced_key",
                            item_id, user["id"])
    if row is None:
        raise HTTPException(404, "item_not_found")
    for key in (row["image_key"], row["enhanced_key"], f"originals/{user['id']}/{item_id}"):
        if key:
            await storage.delete(key)


# ---------- 4. Premium: enhance photo (ghost mannequin) ----------
async def use_enhancement(user, db) -> None:
    """Reserve one studio image. Free: lifetime FREE_STUDIO_ITEMS. Premium: monthly safety cap."""
    if not user["is_premium"]:
        used = await db.fetchval(
            """update users set studio_used = studio_used + 1
               where id = $1 and studio_used < $2 returning studio_used""",
            user["id"], get_settings().free_studio_items,
        )
        if used is None:
            raise HTTPException(402, "free_studio_used_up")
        return
    month = date.today().replace(day=1)
    used = await db.fetchval(
        """insert into usage (user_id, month, enhancements) values ($1, $2, 1)
           on conflict (user_id, month) do update set enhancements = usage.enhancements + 1
           returning enhancements""",
        user["id"], month,
    )
    if used > get_settings().enhancements_per_month_premium:
        await db.execute("update usage set enhancements = enhancements - 1 where user_id = $1 and month = $2",
                         user["id"], month)
        raise HTTPException(429, "monthly_enhance_limit")


async def refund_enhancement(user, db) -> None:
    if user["is_premium"]:
        await db.execute("""update usage set enhancements = greatest(enhancements - 1, 0)
                            where user_id = $1 and month = $2""", user["id"], date.today().replace(day=1))
    else:
        await db.execute("update users set studio_used = greatest(studio_used - 1, 0) where id = $1", user["id"])


async def auto_studio(row, user, db, storage: Storage):
    """Make and select the studio version during confirm. Never blocks adding the item."""
    try:
        await use_enhancement(user, db)
    except HTTPException:
        return None  # limit reached: keep her clean cutout
    try:
        try:
            source, name = await storage.get(f"originals/{user['id']}/{row['id']}"), "photo.jpg"
        except Exception:
            source, name = await storage.get(row["image_key"]), "cutout.png"
        async with httpx.AsyncClient() as client:
            result = await ghost_mannequin(source, client, filename=name, category=row["category"])
    except Exception:
        await refund_enhancement(user, db)
        return None
    key = f"items/{user['id']}/{row['id']}_enhanced"
    await storage.put(key, result, content_type="image/png")
    return await db.fetchrow(
        "update items set enhanced_key = $1, image_source = 'enhanced' where id = $2 returning *", key, row["id"])


@router.post("/{item_id}/enhance")
async def enhance_item(item_id: UUID, user=Depends(current_user), db=Depends(get_db),
                       storage: Storage = Depends(get_storage)):
    """Make a studio version. Returns a preview; she decides with /image which one to show."""
    row = await db.fetchrow("select * from items where id = $1 and user_id = $2", item_id, user["id"])
    if not row:
        raise HTTPException(404, "item_not_found")
    await use_enhancement(user, db)

    try:
        source = await storage.get(f"originals/{user['id']}/{item_id}")
        name = "photo.jpg"
    except Exception:
        source, name = await storage.get(row["image_key"]), "cutout.png"

    try:
        async with httpx.AsyncClient() as client:
            result = await ghost_mannequin(source, client, filename=name, category=row["category"])
    except HTTPException:
        await refund_enhancement(user, db)  # failed calls don't count
        raise

    key = f"items/{user['id']}/{item_id}_enhanced"
    await storage.put(key, result, content_type="image/png")
    await db.execute("update items set enhanced_key = $1 where id = $2", key, item_id)
    return {"preview_url": await storage.signed_url(key), "current_source": row["image_source"]}


class ImageChoice(BaseModel):
    source: str  # own | shop | enhanced


@router.post("/{item_id}/image")
async def choose_image(item_id: UUID, body: ImageChoice, user=Depends(current_user), db=Depends(get_db),
                       storage: Storage = Depends(get_storage)):
    """Before/After: she picks which picture the wardrobe shows. Always reversible."""
    row = await db.fetchrow("select * from items where id = $1 and user_id = $2", item_id, user["id"])
    if not row:
        raise HTTPException(404, "item_not_found")
    available = {"own": row["image_key"], "shop": row["shop_image_url"], "enhanced": row["enhanced_key"]}
    if not available.get(body.source):
        raise HTTPException(422, "image_not_available")
    row = await db.fetchrow("update items set image_source = $1 where id = $2 returning *", body.source, item_id)
    return await to_out(row, storage)
