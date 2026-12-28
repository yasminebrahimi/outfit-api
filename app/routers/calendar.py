"""Calendar: plan saved outfits on dates and mark them as worn.

Marking an entry "worn" adds 1 to "times worn" on each of the outfit's items
(a database trigger does that, see db/init.sql). Un-marking or deleting a worn
entry takes it back here.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.db import get_db
from app.routers.outfits import outfit_out
from app.security import current_user
from app.services.storage import Storage, get_storage

router = APIRouter(prefix="/calendar", tags=["calendar"])

Status = Literal["planned", "worn"]


class EntryIn(BaseModel):
    date: dt.date
    outfit_id: UUID
    status: Status = "planned"


class EntryPatch(BaseModel):
    status: Status


def check_wear_date(d: dt.date, status: str) -> None:
    if status == "worn" and d > dt.date.today():
        raise HTTPException(422, "cannot_wear_in_future")


async def unwear(db, entry) -> None:
    """Undo one wear of this entry's outfit: times worn - 1, last worn = latest other worn day."""
    await db.execute(
        """update items i set
             times_worn = greatest(i.times_worn - 1, 0),
             last_worn_on = (select max(ce.date) from calendar_entries ce
                               join outfit_items x on x.outfit_id = ce.outfit_id
                              where x.item_id = i.id and ce.status = 'worn' and ce.id <> $2)
           from outfit_items oi where oi.outfit_id = $1 and oi.item_id = i.id""",
        entry["outfit_id"], entry["id"],
    )


async def entry_out(db, entry, storage: Storage) -> dict:
    outfit = await db.fetchrow("select * from outfits where id = $1", entry["outfit_id"])
    return {
        "id": entry["id"],
        "date": entry["date"],
        "status": entry["status"],
        "outfit": await outfit_out(db, outfit, storage),
    }


async def get_own(db, entry_id, user_id):
    row = await db.fetchrow("select * from calendar_entries where id = $1 and user_id = $2", entry_id, user_id)
    if not row:
        raise HTTPException(404, "entry_not_found")
    return row


@router.get("")
async def list_month(
    month: str = Query(pattern=r"^\d{4}-\d{2}$", description="e.g. 2026-12"),
    user=Depends(current_user), db=Depends(get_db), storage: Storage = Depends(get_storage),
):
    y, m = map(int, month.split("-"))
    if not 1 <= m <= 12:
        raise HTTPException(422, "invalid_month")
    start = dt.date(y, m, 1)
    end = dt.date(y + (m == 12), m % 12 + 1, 1)
    rows = await db.fetch(
        """select * from calendar_entries where user_id = $1 and date >= $2 and date < $3
           order by date, status""",
        user["id"], start, end,
    )
    return [await entry_out(db, r, storage) for r in rows]


@router.post("", status_code=201)
async def add_entry(body: EntryIn, user=Depends(current_user), db=Depends(get_db),
                    storage: Storage = Depends(get_storage)):
    owns = await db.fetchval("select 1 from outfits where id = $1 and user_id = $2", body.outfit_id, user["id"])
    if not owns:
        raise HTTPException(422, "unknown_outfit")
    check_wear_date(body.date, body.status)
    exists = await db.fetchval(
        "select 1 from calendar_entries where user_id = $1 and outfit_id = $2 and date = $3",
        user["id"], body.outfit_id, body.date,
    )
    if exists:
        raise HTTPException(409, "already_planned")
    row = await db.fetchrow(
        """insert into calendar_entries (user_id, outfit_id, date, status)
           values ($1, $2, $3, $4) returning *""",
        user["id"], body.outfit_id, body.date, body.status,
    )
    return await entry_out(db, row, storage)


@router.patch("/{entry_id}")
async def set_status(entry_id: UUID, body: EntryPatch, user=Depends(current_user), db=Depends(get_db),
                     storage: Storage = Depends(get_storage)):
    entry = await get_own(db, entry_id, user["id"])
    check_wear_date(entry["date"], body.status)
    async with db.transaction():
        if entry["status"] == "worn" and body.status == "planned":
            await unwear(db, entry)
        row = await db.fetchrow("update calendar_entries set status = $2 where id = $1 returning *",
                                entry_id, body.status)
    return await entry_out(db, row, storage)


@router.delete("/{entry_id}", status_code=204)
async def delete_entry(entry_id: UUID, user=Depends(current_user), db=Depends(get_db)):
    entry = await get_own(db, entry_id, user["id"])
    async with db.transaction():
        if entry["status"] == "worn":
            await unwear(db, entry)
        await db.execute("delete from calendar_entries where id = $1", entry_id)
