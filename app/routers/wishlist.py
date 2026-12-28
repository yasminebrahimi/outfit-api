"""Wishlist: things she wants to buy, saved from a shop page.

The photo she tapped on the shop page is cut out (background removed) and stored by us,
so the wishlist still works if the shop changes its page. No studio look here; that
happens when she buys it and moves it to her wardrobe.
"""
from __future__ import annotations

import uuid
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from app.config import get_settings
from app.db import get_db
from app.routers.items import CATEGORIES, MAX_UPLOAD, auto_studio, check_item_limit, to_out
from app.security import current_user
from app.services.ml import remove_background
from app.services.storage import Storage, get_storage

router = APIRouter(prefix="/wishlist", tags=["wishlist"])


def cutout_key(user_id, wish_id) -> str:
    return f"wishlist/{user_id}/{wish_id}.webp"


def original_key(user_id, wish_id) -> str:
    return f"wishlist/{user_id}/{wish_id}.orig"


async def wish_out(row, storage: Storage) -> dict:
    return {
        "id": row["id"],
        "name": row["title"],
        "shop": row["shop"],
        "price": float(row["price"]) if row["price"] is not None else None,
        "currency": row["currency"],
        "category": row["category"],
        "product_url": row["product_url"],
        "image_url": await storage.signed_url(cutout_key(row["user_id"], row["id"])),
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
        cutout = await remove_background(data, client)

    wish_id = uuid.uuid4()
    await storage.put(cutout_key(user["id"], wish_id), cutout)
    await storage.put(original_key(user["id"], wish_id), data, content_type=photo.content_type or "image/jpeg")
    row = await db.fetchrow(
        """insert into wishlist_items (id, user_id, product_url, image_url, shop, title, price, currency, category)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9) returning *""",
        wish_id, user["id"], product_url,
        image_url if image_url and image_url.startswith(("http://", "https://")) else None,
        shop, name, price, currency, category,
    )
    return await wish_out(row, storage)


@router.delete("/{wish_id}", status_code=204)
async def delete_wish(wish_id: UUID, user=Depends(current_user), db=Depends(get_db),
                      storage: Storage = Depends(get_storage)):
    await get_own(db, wish_id, user["id"])
    await db.execute("delete from wishlist_items where id = $1", wish_id)
    for key in (cutout_key(user["id"], wish_id), original_key(user["id"], wish_id)):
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
                                  price, currency)
               values ($1,$2,$3,'own',$4,$5,$6,$7,$8,$9) returning *""",
            item_id, user["id"], item_key, wish["product_url"], wish["title"], wish["shop"],
            wish["category"], wish["price"], wish["currency"],
        )
        await db.execute("delete from wishlist_items where id = $1", wish_id)
    for key in (cutout_key(user["id"], wish_id), original_key(user["id"], wish_id)):
        await storage.delete(key)
    row = await auto_studio(row, user, db, storage) or row
    return await to_out(row, storage)
