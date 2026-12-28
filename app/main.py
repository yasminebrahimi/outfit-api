from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from app.config import get_settings
from app.db import close_pool, open_pool
from app.routers import auth, calendar, items, outfits, stats, today, wishlist
from app.services.storage import LocalStorage, verify_signature


@asynccontextmanager
async def lifespan(app: FastAPI):
    await open_pool()
    yield
    await close_pool()


app = FastAPI(title="outfit-api", version="0.1.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(items.router)
app.include_router(outfits.router)
app.include_router(calendar.router)
app.include_router(today.router)
app.include_router(wishlist.router)
app.include_router(stats.router)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/files/{key:path}", include_in_schema=False)
async def local_file(key: str, exp: int, sig: str):
    """Serves images in local development only, and only with a valid, unexpired signature."""
    if get_settings().storage_backend != "local" or not verify_signature(key, exp, sig):
        raise HTTPException(404)
    try:
        path = LocalStorage().path(key)
    except ValueError:
        raise HTTPException(404)
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/webp" if key.endswith(".webp") else None)
