"""Stats for the Me screen: what's in her wardrobe and what she actually wears."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends

from app.config import get_settings
from app.db import get_db
from app.routers.items import to_out
from app.security import current_user
from app.services.storage import Storage, get_storage

router = APIRouter(prefix="/stats", tags=["stats"])


async def small(rows, storage: Storage) -> list[dict]:
    out = []
    for r in rows:
        d = await to_out(r, storage)
        out.append({"id": d["id"], "name": d["name"], "category": d["category"],
                    "image_url": d["image_url"], "times_worn": d["times_worn"]})
    return out


@router.get("")
async def my_stats(user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage)):
    uid = user["id"]
    s = get_settings()
    month_start = dt.date.today().replace(day=1)

    by_category = {r["category"]: r["n"] for r in await db.fetch(
        "select category::text as category, count(*) as n from items where user_id = $1 and category is not null "
        "group by category order by n desc", uid)}
    items_total = await db.fetchval("select count(*) from items where user_id = $1", uid)
    most_worn = await db.fetch(
        "select * from items where user_id = $1 and times_worn > 0 order by times_worn desc, last_worn_on desc limit 3",
        uid)
    never_worn_count = await db.fetchval("select count(*) from items where user_id = $1 and times_worn = 0", uid)
    never_worn = await db.fetch(
        "select * from items where user_id = $1 and times_worn = 0 order by created_at limit 6", uid)
    outfits_total = await db.fetchval("select count(*) from outfits where user_id = $1", uid)
    worn_this_month = await db.fetchval(
        "select count(distinct date) from calendar_entries where user_id = $1 and status = 'worn' and date >= $2",
        uid, month_start)
    wishlist_total = await db.fetchval("select count(*) from wishlist_items where user_id = $1", uid)

    premium = user["is_premium"]
    return {
        "items_total": items_total,
        "by_category": by_category,
        "most_worn": await small(most_worn, storage),
        "never_worn_count": never_worn_count,
        "never_worn": await small(never_worn, storage),
        "outfits_total": outfits_total,
        "days_logged_this_month": worn_this_month,
        "wishlist_total": wishlist_total,
        # plan usage, for "12 of 50 items" style bars (None = unlimited)
        "limits": None if premium else {
            "items": s.free_items, "outfits": s.free_outfits, "wishlist": s.free_wishlist,
            "studio_left": max(s.free_studio_items - user["studio_used"], 0), "studio_total": s.free_studio_items,
        },
    }
