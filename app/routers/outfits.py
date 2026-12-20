"""Outfits: a set of the user's own items, built in Pick mode (slots) or Canvas mode (free layout)."""
from __future__ import annotations

import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.config import get_settings
from app.db import get_db
from app.routers.items import to_out
from app.security import current_user
from app.services.storage import Storage, get_storage

router = APIRouter(prefix="/outfits", tags=["outfits"])

MAX_ITEMS = 12


class CanvasPiece(BaseModel):
    """Where one item sits on the canvas. x, y are 0..1 of the canvas size (centre of the item)."""
    item_id: UUID
    x: float = Field(ge=-0.5, le=1.5)
    y: float = Field(ge=-0.5, le=1.5)
    scale: float = Field(default=1.0, gt=0, le=10)
    rotation: float = 0.0  # radians
    z: int = 0  # higher = in front


class OutfitIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    item_ids: list[UUID] = Field(min_length=1, max_length=MAX_ITEMS)
    canvas: list[CanvasPiece] | None = None  # None = Pick mode


class OutfitPatch(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    item_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=MAX_ITEMS)
    canvas: list[CanvasPiece] | None = None


# ---------- helpers ----------
async def own_items(db, user_id, item_ids: list[UUID]) -> list:
    """Her items, in the order given. 422 if any is missing, not hers, or listed twice."""
    if len(set(item_ids)) != len(item_ids):
        raise HTTPException(422, "duplicate_items")
    rows = await db.fetch("select id, category from items where user_id = $1 and id = any($2::uuid[])",
                          user_id, item_ids)
    if len(rows) != len(item_ids):
        raise HTTPException(422, "unknown_items")
    by_id = {r["id"]: r for r in rows}
    return [by_id[i] for i in item_ids]


def check_canvas(canvas: list[CanvasPiece] | None, item_ids: list[UUID]) -> str | None:
    if canvas is None:
        return None
    if {p.item_id for p in canvas} != set(item_ids) or len(canvas) != len(item_ids):
        raise HTTPException(422, "canvas_items_mismatch")
    return json.dumps([p.model_dump(mode="json") for p in canvas])


async def set_items(db, outfit_id, items) -> None:
    await db.execute("delete from outfit_items where outfit_id = $1", outfit_id)
    await db.executemany(
        "insert into outfit_items (outfit_id, item_id, slot) values ($1, $2, $3)",
        [(outfit_id, r["id"], r["category"] or "accessory") for r in items],
    )


async def outfit_out(db, outfit, storage: Storage) -> dict:
    rows = await db.fetch(
        """select i.*, oi.slot from outfit_items oi join items i on i.id = oi.item_id
           where oi.outfit_id = $1 order by oi.slot, i.created_at""",
        outfit["id"],
    )
    items = []
    for r in rows:
        d = await to_out(r, storage)
        items.append({"id": d["id"], "slot": d["slot"], "category": d["category"], "image_url": d["image_url"]})
    layout = outfit["canvas_layout"]
    return {
        "id": outfit["id"],
        "name": outfit["name"],
        "created_at": outfit["created_at"],
        "mode": "canvas" if layout else "pick",
        "canvas": json.loads(layout) if isinstance(layout, str) else layout,
        "items": items,
    }


async def get_own(db, outfit_id, user_id):
    row = await db.fetchrow("select * from outfits where id = $1 and user_id = $2", outfit_id, user_id)
    if not row:
        raise HTTPException(404, "outfit_not_found")
    return row


# ---------- endpoints ----------
@router.post("", status_code=201)
async def create_outfit(body: OutfitIn, user=Depends(current_user), db=Depends(get_db),
                        storage: Storage = Depends(get_storage)):
    if not user["is_premium"]:
        n = await db.fetchval("select count(*) from outfits where user_id = $1", user["id"])
        if n >= get_settings().free_outfits:
            raise HTTPException(402, "plan_limit_outfits")
    items = await own_items(db, user["id"], body.item_ids)
    layout = check_canvas(body.canvas, body.item_ids)
    async with db.transaction():
        outfit = await db.fetchrow(
            "insert into outfits (user_id, name, canvas_layout) values ($1, $2, $3::jsonb) returning *",
            user["id"], (body.name or "").strip() or "Outfit", layout,
        )
        await set_items(db, outfit["id"], items)
    return await outfit_out(db, outfit, storage)


@router.get("")
async def list_outfits(user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage)):
    rows = await db.fetch("select * from outfits where user_id = $1 order by created_at desc", user["id"])
    return [await outfit_out(db, r, storage) for r in rows]


@router.get("/{outfit_id}")
async def get_outfit(outfit_id: UUID, user=Depends(current_user), db=Depends(get_db),
                     storage: Storage = Depends(get_storage)):
    return await outfit_out(db, await get_own(db, outfit_id, user["id"]), storage)


@router.patch("/{outfit_id}")
async def update_outfit(outfit_id: UUID, body: OutfitPatch, user=Depends(current_user), db=Depends(get_db),
                        storage: Storage = Depends(get_storage)):
    """Change the name, the items, or the canvas layout. Fields not sent stay as they are."""
    outfit = await get_own(db, outfit_id, user["id"])
    sent = body.model_fields_set
    async with db.transaction():
        if body.item_ids is not None:
            items = await own_items(db, user["id"], body.item_ids)
            await set_items(db, outfit_id, items)
            item_ids = body.item_ids
        else:
            item_ids = [r["item_id"] for r in await db.fetch(
                "select item_id from outfit_items where outfit_id = $1", outfit_id)]
        if "canvas" in sent:
            layout = check_canvas(body.canvas, item_ids)
        elif body.item_ids is not None and outfit["canvas_layout"]:
            layout = None  # items changed: the old layout no longer fits, back to Pick
        else:
            layout = outfit["canvas_layout"]
            layout = json.dumps(layout) if layout is not None and not isinstance(layout, str) else layout
        name = outfit["name"]
        if "name" in sent and (body.name or "").strip():
            name = body.name.strip()
        outfit = await db.fetchrow(
            "update outfits set name = $2, canvas_layout = $3::jsonb where id = $1 returning *",
            outfit_id, name, layout,
        )
    return await outfit_out(db, outfit, storage)


@router.delete("/{outfit_id}", status_code=204)
async def delete_outfit(outfit_id: UUID, user=Depends(current_user), db=Depends(get_db)):
    done = await db.fetchval("delete from outfits where id = $1 and user_id = $2 returning id", outfit_id, user["id"])
    if not done:
        raise HTTPException(404, "outfit_not_found")
