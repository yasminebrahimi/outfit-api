"""Today's outfit: one suggestion per day from her own wardrobe.

Plain rules, no ML: top + bottom or a dress, shoes, a jacket when it's cold or rainy
(the app sends today's temperature from Open-Meteo; without it, the cold months decide),
preferring items she hasn't worn for a while. The same suggestion all day
(seeded by user + date); Premium can shuffle for another one.
"""
from __future__ import annotations

import datetime as dt
import random

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from uuid import UUID

from app.config import get_settings
from app.db import get_db
from app.routers.items import to_out
from app.routers.outfits import outfit_out, own_items, set_items
from app.security import current_user
from app.services.storage import Storage, get_storage

router = APIRouter(prefix="/today", tags=["today"])

MIN_ITEMS = 5
COLD_MONTHS = {10, 11, 12, 1, 2, 3, 4}  # Finland: a jacket most of the year
JACKET_BELOW = 15.0       # °C
JACKET_BELOW_RAIN = 20.0  # rain: a jacket up to this


def needs_jacket(today: dt.date, temp: float | None, rain: bool) -> bool:
    if temp is None:
        return today.month in COLD_MONTHS
    return temp < (JACKET_BELOW_RAIN if rain else JACKET_BELOW)


def pick(rows: list, rng: random.Random):
    """Prefer what she hasn't worn for longest (never worn first), with a little variety."""
    if not rows:
        return None
    ordered = sorted(rows, key=lambda r: (r["last_worn_on"] or dt.date.min, r["times_worn"]))
    return rng.choice(ordered[:3])


def suggest(items: list, today: dt.date, seed: str, temp: float | None = None, rain: bool = False) -> list:
    rng = random.Random(seed)
    by = {}
    for it in items:
        by.setdefault(it["category"], []).append(it)
    chosen = []
    can_separates = by.get("top") and by.get("bottom")
    if by.get("dress") and (not can_separates or rng.random() < 0.3):
        chosen.append(pick(by["dress"], rng))
    elif can_separates:
        chosen += [pick(by["top"], rng), pick(by["bottom"], rng)]
    else:
        return []  # nothing to build an outfit from
    if by.get("shoes"):
        chosen.append(pick(by["shoes"], rng))
    if needs_jacket(today, temp, rain) and by.get("outerwear"):
        chosen.append(pick(by["outerwear"], rng))
    if by.get("bag") and rng.random() < 0.5:
        chosen.append(pick(by["bag"], rng))
    return chosen


@router.get("")
async def todays_outfit(
    shuffle: int = Query(0, ge=0, le=1000, description="0 = today's suggestion; 1, 2, … = another one (Premium)"),
    temp: float | None = Query(None, ge=-60, le=60, description="Today's temperature in °C, from the app"),
    rain: bool = Query(False, description="Rain or snow expected today"),
    user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage),
):
    if shuffle and not user["is_premium"]:
        raise HTTPException(402, "plan_limit_shuffle")
    items = await db.fetch(
        "select * from items where user_id = $1 and category is not null", user["id"])
    today = dt.date.today()
    chosen = suggest(items, today, f"{user['id']}:{today}:{shuffle}", temp, rain) if len(items) >= MIN_ITEMS else []
    if not chosen:
        return {"ready": False, "date": today, "items_count": len(items), "min_items": MIN_ITEMS,
                "hint": "add_top_and_bottom_or_dress" if len(items) >= MIN_ITEMS else "add_more_items",
                "items": []}
    out = []
    for r in chosen:
        d = await to_out(r, storage)
        out.append({"id": d["id"], "category": d["category"], "image_url": d["image_url"], "name": d["name"]})
    return {"ready": True, "date": today, "items": out}


class WearIn(BaseModel):
    item_ids: list[UUID] = Field(min_length=1, max_length=12)


@router.post("/wear", status_code=201)
async def wear_today(body: WearIn, user=Depends(current_user), db=Depends(get_db),
                     storage: Storage = Depends(get_storage)):
    """'I'm wearing this': save the suggestion as an outfit and mark it worn today."""
    if not user["is_premium"]:
        n = await db.fetchval("select count(*) from outfits where user_id = $1", user["id"])
        if n >= get_settings().free_outfits:
            raise HTTPException(402, "plan_limit_outfits")
    items = await own_items(db, user["id"], body.item_ids)
    today = dt.date.today()
    async with db.transaction():
        outfit = await db.fetchrow(
            "insert into outfits (user_id, name) values ($1, $2) returning *",
            user["id"], f"Today's outfit {today:%d.%m.}",
        )
        await set_items(db, outfit["id"], items)
        await db.execute(
            "insert into calendar_entries (user_id, outfit_id, date, status) values ($1, $2, $3, 'worn')",
            user["id"], outfit["id"], today,
        )
    return await outfit_out(db, outfit, storage)
