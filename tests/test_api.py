"""End-to-end API tests against a real PostgreSQL (with pgvector).

Needs the database running (docker compose up -d db). Skipped if it isn't.
Storage, the ML endpoint and Google Lens are replaced by fakes.
"""
import asyncio
import uuid

import asyncpg
import httpx
import pytest

from app.config import get_settings
from app.main import app
from app.routers import items as items_router
from app.services.storage import get_storage


def db_available() -> bool:
    async def check():
        conn = await asyncpg.connect(get_settings().database_url, timeout=2)
        await conn.close()
    try:
        asyncio.run(check())
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not db_available(), reason="PostgreSQL not running")


class FakeStorage:
    files: dict[str, bytes] = {}

    async def put(self, key, data, content_type="image/webp"): self.files[key] = data
    async def get(self, key): return self.files[key]
    async def copy(self, src, dst):
        if src not in self.files:
            raise KeyError(src)
        self.files[dst] = self.files[src]
    async def delete(self, key): self.files.pop(key, None)
    async def signed_url(self, key, expires_in=3600): return f"https://storage.test/{key}?sig=x"


@pytest.fixture
def client(monkeypatch):
    async def fake_remove_bg(photo, client):
        return b"WEBP-cutout"

    async def fake_lens(url, client):
        return [{"title": "Define Jacket", "link": "https://shop.lululemon.com/p/define", "source": "lululemon",
                 "image": "https://images.lululemon.com/define.jpg",
                 "price": {"extracted_value": 118, "currency": "€"}}]

    monkeypatch.setattr(items_router, "remove_background", fake_remove_bg)
    monkeypatch.setattr(items_router, "lens_search", fake_lens)
    app.dependency_overrides[get_storage] = FakeStorage

    async def run(fn):
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                return await fn(c)

    yield run
    app.dependency_overrides.clear()


def test_full_add_item_flow(client):
    email = f"test-{uuid.uuid4().hex[:8]}@example.com"

    async def flow(c):
        r = await c.post("/auth/signup", json={"email": email, "password": "supersecret"})
        assert r.status_code == 201, r.text
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}

        assert (await c.post("/auth/signup", json={"email": email, "password": "supersecret"})).status_code == 409
        assert (await c.post("/auth/login", json={"email": email, "password": "wrongpass"})).status_code == 401
        assert (await c.get("/items")).status_code == 401

        # photo -> matches
        r = await c.post("/items/match", headers=h, files={"photo": ("jacket.jpg", b"fake-jpeg", "image/jpeg")})
        assert r.status_code == 200, r.text
        m = r.json()
        assert m["matches"][0]["title"] == "Define Jacket"

        # she confirms the shop match
        best = m["matches"][0]
        r = await c.post("/items/confirm", headers=h, json={
            "draft_id": m["draft_id"], "use_match": True, "category": "outerwear",
            "product_url": best["product_url"], "shop_image_url": best["image_url"],
            "name": best["title"], "brand": "lululemon", "price": best["price"], "currency": "€"})
        assert r.status_code == 201, r.text
        item = r.json()
        assert item["image_source"] == "shop"
        assert item["image_url"] == "https://images.lululemon.com/define.jpg"

        # second photo: she keeps her own
        m2 = (await c.post("/items/match", headers=h, files={"photo": ("t.jpg", b"x", "image/jpeg")})).json()
        r = await c.post("/items/confirm", headers=h, json={"draft_id": m2["draft_id"], "category": "top"})
        assert r.json()["image_source"] == "own" and "storage.test/items/" in r.json()["image_url"]

        lst = (await c.get("/items", headers=h)).json()
        assert len(lst) == 2
        assert len((await c.get("/items?category=top", headers=h)).json()) == 1

        detail = (await c.get(f"/items/{item['id']}", headers=h)).json()
        assert detail["name"] == "Define Jacket" and detail["cost_per_wear"] is None

        assert (await c.delete(f"/items/{item['id']}", headers=h)).status_code == 204
        assert (await c.get(f"/items/{item['id']}", headers=h)).status_code == 404

        # another user cannot see her items
        other = (await c.post("/auth/signup", json={"email": "o" + email, "password": "supersecret"})).json()
        oh = {"Authorization": f"Bearer {other['access_token']}"}
        assert (await c.get("/items", headers=oh)).json() == []

        assert (await c.delete("/auth/me", headers=h)).status_code == 204

    asyncio.run(client(flow))


def test_enhance_photo_flow(client, monkeypatch):
    calls = []

    async def fake_ghost(photo, client, filename="photo.jpg"):
        calls.append((photo, filename))
        return b"PNG-studio"

    monkeypatch.setattr(items_router, "ghost_mannequin", fake_ghost)
    monkeypatch.setattr(get_settings(), "enhancements_per_month_premium", 2)
    email = f"enh-{uuid.uuid4().hex[:8]}@example.com"

    async def flow(c):
        tok = (await c.post("/auth/signup", json={"email": email, "password": "supersecret"})).json()["access_token"]
        h = {"Authorization": f"Bearer {tok}"}
        m = (await c.post("/items/match", headers=h, files={"photo": ("top.jpg", b"ORIGINAL", "image/jpeg")})).json()
        item = (await c.post("/items/confirm", headers=h, json={"draft_id": m["draft_id"], "category": "top"})).json()
        iid = item["id"]
        assert item["can_use"] == ["own"]

        # free users can't enhance
        assert (await c.post(f"/items/{iid}/enhance", headers=h)).status_code == 402

        conn = await asyncpg.connect(get_settings().database_url)
        await conn.execute("update users set is_premium = true where email = $1", email)
        await conn.close()

        r = await c.post(f"/items/{iid}/enhance", headers=h)
        assert r.status_code == 200, r.text
        assert calls[-1] == (b"ORIGINAL", "photo.jpg")      # used her original photo, not the cutout
        assert "_enhanced" in r.json()["preview_url"]

        # Before/After: pick enhanced, then switch back
        r = await c.post(f"/items/{iid}/image", headers=h, json={"source": "enhanced"})
        assert r.json()["image_source"] == "enhanced" and "_enhanced" in r.json()["image_url"]
        assert set(r.json()["can_use"]) == {"own", "enhanced"}
        r = await c.post(f"/items/{iid}/image", headers=h, json={"source": "own"})
        assert r.json()["image_source"] == "own"
        assert (await c.post(f"/items/{iid}/image", headers=h, json={"source": "shop"})).status_code == 422

        # monthly limit (set to 2 in this test)
        assert (await c.post(f"/items/{iid}/enhance", headers=h)).status_code == 200
        assert (await c.post(f"/items/{iid}/enhance", headers=h)).status_code == 429

        assert (await c.delete(f"/items/{iid}", headers=h)).status_code == 204

    asyncio.run(client(flow))
