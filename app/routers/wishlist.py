"""Wishlist: things she wants to buy, saved from a shop page.

The photo she tapped on the shop page gets the studio look (only the chosen garment,
front view) when she has studio credits, otherwise it's cut out. We store it ourselves,
so the wishlist still works if the shop changes its page. When she buys it, the same
picture moves to her wardrobe, so the studio look isn't paid twice.
"""
from __future__ import annotations

import json
import uuid
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from app.config import get_settings
from app.db import get_db
from app.routers.items import (CATEGORIES, MAX_UPLOAD, auto_studio, check_item_limit, refund_enhancement, to_out,
                               use_enhancement)
from app.services.enhance import ghost_mannequin
from app.security import current_user
from app.services.ml import cut_and_tag
from app.services.storage import Storage, get_storage

router = APIRouter(prefix="/wishlist", tags=["wishlist"])


def cutout_key(user_id, wish_id) -> str:
    return f"wishlist/{user_id}/{wish_id}.webp"


def original_key(user_id, wish_id) -> str:
    return f"wishlist/{user_id}/{wish_id}.orig"


def studio_key(user_id, wish_id) -> str:
    return f"wishlist/{user_id}/{wish_id}_studio"


async def make_studio(photo: bytes, category: str | None, user, db, client) -> bytes | None:
    """Studio look if she has a credit left; None otherwise (never blocks saving the wish)."""
    try:
        await use_enhancement(user, db)
    except HTTPException:
        return None
    try:
        return await ghost_mannequin(photo, client, filename="product.jpg", category=category)
    except Exception:
        await refund_enhancement(user, db)
        return None


async def wish_out(row, storage: Storage) -> dict:
    has_studio = row["studio"]
    image_key = studio_key(row["user_id"], row["id"]) if has_studio else cutout_key(row["user_id"], row["id"])
    return {
        "id": row["id"],
        "name": row["title"],
        "shop": row["shop"],
        "price": float(row["price"]) if row["price"] is not None else None,
        "currency": row["currency"],
        "category": row["category"],
        "product_url": row["product_url"],
        "image_url": await storage.signed_url(image_key),
        "studio": has_studio,
        "created_at": row["created_at"],
    }


async def get_own(db, wish_id, user_id):
    row = await db.fetchrow("select * from wishlist_items where id = $1 and user_id = $2", wish_id, user_id)
    if not row:
        raise HTTPException(404, "wish_not_found")
    return row


@router.get("")
async def list_wishlist(user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage)):
    rows = await db.fetch("select * from wishlist_items where user_id = $1 order by created_at desc", user["id"])
    return [await wish_out(r, storage) for r in rows]


@router.post("", status_code=201)
async def add_wish(
    photo: UploadFile = File(...),
    product_url: str = Form(..., max_length=2000),
    category: str | None = Form(None),
    name: str | None = Form(None, max_length=200),
    shop: str | None = Form(None, max_length=100),
    price: float | None = Form(None, ge=0),
    currency: str | None = Form(None, max_length=8),
    image_url: str | None = Form(None, max_length=2000),
    user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage),
):
    """She tapped a product photo on a shop page; the phone sends it with the details.
    The server never opens product_url or image_url, it only stores them."""
    if not product_url.startswith(("http://", "https://")):
        raise HTTPException(422, "invalid_link")
    if category is not None and category not in CATEGORIES:
        raise HTTPException(422, "unknown_category")
    if not user["is_premium"]:
        n = await db.fetchval("select count(*) from wishlist_items where user_id = $1", user["id"])
        if n >= get_settings().free_wishlist:
            raise HTTPException(402, "plan_limit_wishlist")
    data = await photo.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "image_too_large")
    async with httpx.AsyncClient() as client:
        cutout, tags = await cut_and_tag(data, client)
        category = category or (tags or {}).get("category")  # her choice wins; else the guess
        studio = await make_studio(data, category, user, db, client)

    wish_id = uuid.uuid4()
    await storage.put(cutout_key(user["id"], wish_id), cutout)
    await storage.put(original_key(user["id"], wish_id), data, content_type=photo.content_type or "image/jpeg")
    if studio:
        await storage.put(studio_key(user["id"], wish_id), studio, content_type="image/png")
    row = await db.fetchrow(
        """insert into wishlist_items (id, user_id, product_url, image_url, shop, title, price, currency, category,
                                       studio, embedding)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) returning *""",
        wish_id, user["id"], product_url,
        image_url if image_url and image_url.startswith(("http://", "https://")) else None,
        shop, name, price, currency, category, studio is not None, (tags or {}).get("embedding"),
    )
    return await wish_out(row, storage)


@router.delete("/{wish_id}", status_code=204)
async def delete_wish(wish_id: UUID, user=Depends(current_user), db=Depends(get_db),
                      storage: Storage = Depends(get_storage)):
    await get_own(db, wish_id, user["id"])
    await db.execute("delete from wishlist_items where id = $1", wish_id)
    for key in (cutout_key(user["id"], wish_id), original_key(user["id"], wish_id), studio_key(user["id"], wish_id)):
        await storage.delete(key)


@router.post("/{wish_id}/bought", status_code=201)
async def bought(wish_id: UUID, user=Depends(current_user), db=Depends(get_db),
                 storage: Storage = Depends(get_storage)):
    """She bought it: move it to her wardrobe (with the studio look if she has credits)."""
    wish = await get_own(db, wish_id, user["id"])
    if not wish["category"]:
        raise HTTPException(422, "category_missing")
    await check_item_limit(user, db)

    item_id = uuid.uuid4()
    item_key = f"items/{user['id']}/{item_id}.webp"
    await storage.copy(cutout_key(user["id"], wish_id), item_key)
    try:
        await storage.copy(original_key(user["id"], wish_id), f"originals/{user['id']}/{item_id}")
    except Exception:
        pass  # studio look then works from the cutout
    async with db.transaction():
        row = await db.fetchrow(
            """insert into items (id, user_id, image_key, image_source, product_url, name, brand, category,
                                  price, currency, embedding)
               values ($1,$2,$3,'own',$4,$5,$6,$7,$8,$9,$10) returning *""",
            item_id, user["id"], item_key, wish["product_url"], wish["title"], wish["shop"],
            wish["category"], wish["price"], wish["currency"], wish["embedding"],
        )
        await db.execute("delete from wishlist_items where id = $1", wish_id)
    if wish["studio"]:
        # already has the studio look from the wishlist: reuse it, no new credit
        enhanced = f"items/{user['id']}/{item_id}_enhanced"
        await storage.copy(studio_key(user["id"], wish_id), enhanced)
        row = await db.fetchrow("update items set enhanced_key = $1, image_source = 'enhanced' where id = $2 returning *",
                                enhanced, item_id)
    else:
        row = await auto_studio(row, user, db, storage) or row
    for key in (cutout_key(user["id"], wish_id), original_key(user["id"], wish_id), studio_key(user["id"], wish_id)):
        await storage.delete(key)
    return await to_out(row, storage)


# ---------- "goes with N items" (Premium) ----------
# Which of her categories can be worn together with a wish of each category.
PARTNERS = {
    "top": ["bottom", "outerwear", "shoes", "bag"],
    "bottom": ["top", "outerwear", "shoes", "bag"],
    "dress": ["outerwear", "shoes", "bag"],
    "outerwear": ["top", "bottom", "dress", "shoes"],
    "shoes": ["top", "bottom", "dress", "outerwear"],
    "bag": ["top", "bottom", "dress", "outerwear"],
    "accessory": ["top", "bottom", "dress", "outerwear"],
}
NEUTRALS = {"black", "white", "grey", "beige", "navy"}  # go with almost anything


def is_neutral(colours) -> bool:
    if isinstance(colours, str):
        colours = json.loads(colours)
    return bool(colours) and colours[0].get("name") in NEUTRALS


def outfits_unlocked(category: str, matched: dict[str, int]) -> int:
    """New top+bottom (or dress) combinations the wish makes possible with the matched items."""
    t, b, d = matched.get("top", 0), matched.get("bottom", 0), matched.get("dress", 0)
    n = {
        "top": b,
        "bottom": t,
        "dress": 1,
        "outerwear": t * b + d,
        "shoes": t * b + d,
        "bag": t * b + d,
        "accessory": t * b + d,
    }.get(category, 0)
    return min(n, 99)


@router.get("/{wish_id}/goes-with")
async def goes_with(wish_id: UUID, user=Depends(current_user), db=Depends(get_db),
                    storage: Storage = Depends(get_storage)):
    """Which of her own items go with this wish. A style match (FashionCLIP), so a hint, not a rule.
    Free users get the numbers only; Premium also gets the items."""
    wish = await get_own(db, wish_id, user["id"])
    if wish["embedding"] is None or not wish["category"]:
        return {"available": False, "count": 0, "outfits_unlocked": 0, "items": [], "locked": False}
    rows = await db.fetch(
        """select *, 1 - (embedding <=> $2) as similarity from items
           where user_id = $1 and embedding is not null and category::text = any($3::text[])
           order by embedding <=> $2""",
        user["id"], wish["embedding"], PARTNERS.get(wish["category"], []),
    )
    min_sim = get_settings().goes_with_min_similarity
    matched_rows = [r for r in rows if r["similarity"] >= min_sim or is_neutral(r["colours"])]
    per_category: dict[str, int] = {}
    for r in matched_rows:
        per_category[r["category"]] = per_category.get(r["category"], 0) + 1

    premium = user["is_premium"]
    items = []
    if premium:
        for r in matched_rows[:12]:
            d = await to_out(r, storage)
            items.append({"id": d["id"], "category": d["category"], "image_url": d["image_url"],
                          "similarity": round(float(r["similarity"]), 3)})
    return {
        "available": True,
        "count": len(matched_rows),
        "outfits_unlocked": outfits_unlocked(wish["category"], per_category),
        "items": items,
        "locked": not premium,
    }
