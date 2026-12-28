"""Email + password sign up / log in. Apple and Google sign-in come later."""
from __future__ import annotations

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field

from app.config import get_settings
from app.db import get_db
from app.services.storage import Storage, get_storage
from app.security import create_token, current_user, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


class SignUp(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str | None = None


class LogIn(BaseModel):
    email: EmailStr
    password: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


@router.post("/signup", response_model=TokenOut, status_code=201)
async def signup(body: SignUp, db=Depends(get_db)):
    try:
        user_id = await db.fetchval(
            "insert into users (email, password_hash, display_name) values ($1, $2, $3) returning id",
            body.email, hash_password(body.password), body.display_name,
        )
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, "email_taken")
    return TokenOut(access_token=create_token(user_id))


@router.post("/login", response_model=TokenOut)
async def login(body: LogIn, db=Depends(get_db)):
    row = await db.fetchrow("select id, password_hash from users where email = $1", body.email)
    if not row or not row["password_hash"] or not verify_password(body.password, row["password_hash"]):
        raise HTTPException(401, "wrong_email_or_password")
    return TokenOut(access_token=create_token(row["id"]))


@router.get("/me")
async def me(user=Depends(current_user)):
    d = dict(user)
    # how many free studio images are left (the app shows "7 of 10 studio photos left")
    d["free_studio_left"] = None if d["is_premium"] else max(get_settings().free_studio_items - d["studio_used"], 0)
    return d


@router.delete("/me", status_code=204)
async def delete_account(user=Depends(current_user), db=Depends(get_db),
                         storage: Storage = Depends(get_storage)):
    """Delete her account and all her data (GDPR): database rows cascade, then every photo."""
    await db.execute("delete from users where id = $1", user["id"])
    for folder in ("items", "originals", "drafts", "wishlist"):
        await storage.delete_folder(f"{folder}/{user['id']}/")
