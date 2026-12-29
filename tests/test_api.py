"""End-to-end API tests against a real PostgreSQL (with pgvector).

Needs the database running (docker compose up -d db). Skipped if it isn't.
Storage, the ML endpoint and Google Lens are replaced by fakes.
"""
import asyncio
import uuid

import asyncpg
import httpx
import pytest
from fastapi import HTTPException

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
    async def delete_folder(self, prefix): [self.files.pop(k) for k in list(self.files) if k.startswith(prefix)]
    async def signed_url(self, key, expires_in=3600): return f"https://storage.test/{key}?sig=x"


@pytest.fixture
def client(monkeypatch):
    async def fake_cut_and_tag(photo, client):
        # FashionCLIP's guess is always "outerwear" in tests; she can still pick another category
        return b"WEBP-cutout", {"category": "outerwear", "confidence": 0.9,
                                "colours": [{"name": "black", "hex": "#191919", "share": 1.0}],
                                "embedding": [0.0] * 511 + [1.0]}

    async def fake_lens(url, client):
        return [{"title": "Define Jacket", "link": "https://shop.lululemon.com/p/define", "source": "lululemon",
                 "image": "https://images.lululemon.com/define.jpg",
                 "price": {"extracted_value": 118, "currency": "€"}}]

    monkeypatch.setattr(items_router, "cut_and_tag", fake_cut_and_tag)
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
        assert m["suggested_category"] == "outerwear" and m["colours"][0]["name"] == "black"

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

        # third photo: no category sent -> FashionCLIP's guess is used, colours are saved
        m3 = (await c.post("/items/match", headers=h, files={"photo": ("j.jpg", b"x", "image/jpeg")})).json()
        r = await c.post("/items/confirm", headers=h, json={"draft_id": m3["draft_id"]})
        assert r.json()["category"] == "outerwear" and r.json()["colours"][0]["name"] == "black"
        await c.delete(f"/items/{r.json()['id']}", headers=h)

        lst = (await c.get("/items", headers=h)).json()
        assert len(lst) == 2
        assert len((await c.get("/items?category=top", headers=h)).json()) == 1

        detail = (await c.get(f"/items/{item['id']}", headers=h)).json()
        assert detail["name"] == "Define Jacket" and detail["cost_per_wear"] is None

        # change category
        r = await c.patch(f"/items/{item['id']}", headers=h, json={"category": "top"})
        assert r.status_code == 200 and r.json()["category"] == "top", r.text
        assert (await c.patch(f"/items/{item['id']}", headers=h, json={"category": "hat"})).status_code == 422

        assert (await c.delete(f"/items/{item['id']}", headers=h)).status_code == 204
        assert (await c.get(f"/items/{item['id']}", headers=h)).status_code == 404

        # another user cannot see her items
        other = (await c.post("/auth/signup", json={"email": "o" + email, "password": "supersecret"})).json()
        oh = {"Authorization": f"Bearer {other['access_token']}"}
        assert (await c.get("/items", headers=oh)).json() == []
        assert (await c.patch(f"/items/{m2['draft_id']}", headers=oh, json={"category": "top"})).status_code == 404

        uid = (await c.get("/auth/me", headers=h)).json()["id"]
        assert any(uid in k for k in FakeStorage.files)
        assert (await c.delete("/auth/me", headers=h)).status_code == 204
        assert not any(uid in k for k in FakeStorage.files)  # all her photos are gone too (GDPR)

    asyncio.run(client(flow))


def test_studio_look_free_limit_and_premium(client, monkeypatch):
    calls = []
    fail = {"next": False}

    async def fake_ghost(photo, client, filename="photo.jpg", category=None):
        if fail["next"]:
            fail["next"] = False
            raise HTTPException(502, "enhance_failed_500")
        calls.append((photo, filename))
        return b"PNG-studio"

    monkeypatch.setattr(items_router, "ghost_mannequin", fake_ghost)
    monkeypatch.setattr(get_settings(), "free_studio_items", 2)
    monkeypatch.setattr(get_settings(), "enhancements_per_month_premium", 300)
    email = f"enh-{uuid.uuid4().hex[:8]}@example.com"

    async def add(c, h, photo=b"ORIGINAL"):
        m = (await c.post("/items/match", headers=h, files={"photo": ("top.jpg", photo, "image/jpeg")})).json()
        r = await c.post("/items/confirm", headers=h, json={"draft_id": m["draft_id"], "category": "top"})
        assert r.status_code == 201, r.text
        return r.json()

    async def flow(c):
        tok = (await c.post("/auth/signup", json={"email": email, "password": "supersecret"})).json()["access_token"]
        h = {"Authorization": f"Bearer {tok}"}
        assert (await c.get("/auth/me", headers=h)).json()["free_studio_left"] == 2

        # free: first 2 items get the studio look automatically, from her original photo
        a = await add(c, h)
        assert a["image_source"] == "enhanced" and "_enhanced" in a["image_url"]
        assert calls[-1] == (b"ORIGINAL", "photo.jpg")

        # a failed Photoroom call keeps the cutout and doesn't use up a free one
        fail["next"] = True
        b = await add(c, h)
        assert b["image_source"] == "own"
        assert (await c.get("/auth/me", headers=h)).json()["free_studio_left"] == 1

        c2 = await add(c, h)
        assert c2["image_source"] == "enhanced"
        assert (await c.get("/auth/me", headers=h)).json()["free_studio_left"] == 0

        # limit reached: new items keep the clean cutout, manual enhance is refused
        d = await add(c, h)
        assert d["image_source"] == "own" and d["can_use"] == ["own"]
        assert (await c.post(f"/items/{d['id']}/enhance", headers=h)).json()["detail"] == "free_studio_used_up"

        # Before/After still works on a studio item
        r = await c.post(f"/items/{a['id']}/image", headers=h, json={"source": "own"})
        assert r.json()["image_source"] == "own"
        r = await c.post(f"/items/{a['id']}/image", headers=h, json={"source": "enhanced"})
        assert r.json()["image_source"] == "enhanced"
        assert (await c.post(f"/items/{a['id']}/image", headers=h, json={"source": "shop"})).status_code == 422

        # Premium: every new item gets it, and older items can be enhanced
        conn = await asyncpg.connect(get_settings().database_url)
        await conn.execute("update users set is_premium = true where email = $1", email)
        await conn.close()
        assert (await c.get("/auth/me", headers=h)).json()["free_studio_left"] is None
        e = await add(c, h)
        assert e["image_source"] == "enhanced"
        assert (await c.post(f"/items/{d['id']}/enhance", headers=h)).status_code == 200

        # shop matches already have a studio photo: no Photoroom call
        n = len(calls)
        m = (await c.post("/items/match", headers=h, files={"photo": ("j.jpg", b"x", "image/jpeg")})).json()
        best = m["matches"][0]
        r = await c.post("/items/confirm", headers=h, json={
            "draft_id": m["draft_id"], "use_match": True, "product_url": best["product_url"],
            "shop_image_url": best["image_url"], "category": "outerwear"})
        assert r.json()["image_source"] == "shop" and len(calls) == n

        assert (await c.delete(f"/items/{a['id']}", headers=h)).status_code == 204

    asyncio.run(client(flow))


def test_outfits(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "free_outfits", 2)
    email = f"outfit-{uuid.uuid4().hex[:8]}@example.com"

    async def add(c, h, category):
        m = (await c.post("/items/match", headers=h, files={"photo": ("p.jpg", b"x", "image/jpeg")})).json()
        return (await c.post("/items/confirm", headers=h, json={"draft_id": m["draft_id"], "category": category})).json()

    async def flow(c):
        h = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': email, 'password': 'supersecret'})).json()['access_token']}"}
        top, bottom, shoes = [await add(c, h, cat) for cat in ("top", "bottom", "shoes")]

        # Pick mode
        r = await c.post("/outfits", headers=h, json={"name": "Office", "item_ids": [top["id"], bottom["id"]]})
        assert r.status_code == 201, r.text
        o = r.json()
        assert o["mode"] == "pick" and o["name"] == "Office"
        assert {i["slot"] for i in o["items"]} == {"top", "bottom"}

        bad = await c.post("/outfits", headers=h, json={"item_ids": [top["id"], top["id"]]})
        assert bad.status_code == 422 and bad.json()["detail"] == "duplicate_items"

        # Canvas mode
        canvas = [{"item_id": top["id"], "x": 0.5, "y": 0.3, "scale": 1.2, "rotation": 0.1, "z": 1},
                  {"item_id": shoes["id"], "x": 0.5, "y": 0.8}]
        r = await c.post("/outfits", headers=h, json={"item_ids": [top["id"], shoes["id"]], "canvas": canvas})
        assert r.status_code == 201, r.text
        c2 = r.json()
        assert c2["mode"] == "canvas" and c2["name"] == "Outfit" and c2["canvas"][0]["scale"] == 1.2

        # free limit (2 in this test)
        r = await c.post("/outfits", headers=h, json={"item_ids": [shoes["id"]]})
        assert r.status_code == 402 and r.json()["detail"] == "plan_limit_outfits"

        # bad input
        r = await c.patch(f"/outfits/{c2['id']}", headers=h, json={"canvas": canvas[:1]})
        assert r.status_code == 422 and r.json()["detail"] == "canvas_items_mismatch"

        # edit: rename, then change items (canvas resets to pick)
        r = await c.patch(f"/outfits/{c2['id']}", headers=h, json={"name": "Weekend"})
        assert r.json()["name"] == "Weekend" and r.json()["mode"] == "canvas"
        r = await c.patch(f"/outfits/{c2['id']}", headers=h, json={"item_ids": [bottom["id"], shoes["id"]]})
        assert r.json()["mode"] == "pick" and {i["slot"] for i in r.json()["items"]} == {"bottom", "shoes"}

        lst = (await c.get("/outfits", headers=h)).json()
        assert [x["name"] for x in lst] == ["Weekend", "Office"]

        # deleting an item removes it from outfits
        await c.delete(f"/items/{bottom['id']}", headers=h)
        office = (await c.get(f"/outfits/{o['id']}", headers=h)).json()
        assert [i["slot"] for i in office["items"]] == ["top"]

        # another user can't see or use her things
        oh = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': 'o' + email, 'password': 'supersecret'})).json()['access_token']}"}
        assert (await c.get(f"/outfits/{o['id']}", headers=oh)).status_code == 404
        assert (await c.delete(f"/outfits/{o['id']}", headers=oh)).status_code == 404
        r = await c.post("/outfits", headers=oh, json={"item_ids": [top["id"]]})
        assert r.status_code == 422 and r.json()["detail"] == "unknown_items"

        assert (await c.delete(f"/outfits/{o['id']}", headers=h)).status_code == 204
        assert len((await c.get("/outfits", headers=h)).json()) == 1

    asyncio.run(client(flow))


def test_add_item_from_shop_page(client):
    email = f"link-{uuid.uuid4().hex[:8]}@example.com"

    async def flow(c):
        h = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': email, 'password': 'supersecret'})).json()['access_token']}"}
        r = await c.post("/items/from-product", headers=h,
                         files={"photo": ("p.jpg", b"PHONE-PICKED-PHOTO", "image/jpeg")},
                         data={"product_url": "https://www.zara.com/fi/en/top-p1.html", "name": "Lace top",
                               "brand": "Zara", "price": "35.95", "currency": "EUR"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["product"]["name"] == "Lace top" and d["product"]["price"] == 35.95

        r = await c.post("/items/confirm", headers=h, json={
            "draft_id": d["draft_id"], "category": "top", "name": "Lace top", "brand": "Zara",
            "price": 35.95, "currency": "EUR", "product_url": d["product"]["product_url"]})
        assert r.status_code == 201, r.text
        assert r.json()["brand"] == "Zara" and r.json()["product_url"] == "https://www.zara.com/fi/en/top-p1.html"

        r = await c.post("/items/from-product", headers=h, files={"photo": ("p.jpg", b"x", "image/jpeg")},
                         data={"product_url": "javascript:alert(1)"})
        assert r.status_code == 422

    asyncio.run(client(flow))


def test_calendar(client):
    import datetime as dt
    email = f"cal-{uuid.uuid4().hex[:8]}@example.com"
    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    tomorrow = today + dt.timedelta(days=1)

    async def add(c, h, category):
        m = (await c.post("/items/match", headers=h, files={"photo": ("p.jpg", b"x", "image/jpeg")})).json()
        return (await c.post("/items/confirm", headers=h, json={"draft_id": m["draft_id"], "category": category})).json()

    async def worn(c, h, item_id):
        return (await c.get(f"/items/{item_id}", headers=h)).json()["times_worn"]

    async def flow(c):
        h = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': email, 'password': 'supersecret'})).json()['access_token']}"}
        top, bottom = await add(c, h, "top"), await add(c, h, "bottom")
        o = (await c.post("/outfits", headers=h, json={"name": "Office", "item_ids": [top["id"], bottom["id"]]})).json()

        # plan for tomorrow; can't mark a future day as worn
        r = await c.post("/calendar", headers=h, json={"date": str(tomorrow), "outfit_id": o["id"]})
        assert r.status_code == 201, r.text
        plan = r.json()
        assert plan["status"] == "planned" and plan["outfit"]["name"] == "Office"
        r = await c.patch(f"/calendar/{plan['id']}", headers=h, json={"status": "worn"})
        assert r.status_code == 422 and r.json()["detail"] == "cannot_wear_in_future"
        assert (await c.post("/calendar", headers=h, json={"date": str(tomorrow), "outfit_id": o["id"]})).status_code == 409

        # worn yesterday and today -> times worn 2
        e1 = (await c.post("/calendar", headers=h, json={"date": str(yesterday), "outfit_id": o["id"], "status": "worn"})).json()
        e2 = (await c.post("/calendar", headers=h, json={"date": str(today), "outfit_id": o["id"]})).json()
        await c.patch(f"/calendar/{e2['id']}", headers=h, json={"status": "worn"})
        assert await worn(c, h, top["id"]) == 2 and await worn(c, h, bottom["id"]) == 2
        detail = (await c.get(f"/items/{top['id']}", headers=h)).json()
        assert detail["last_worn_on"] == str(today)

        # undo today's wear -> 1, last worn = yesterday
        await c.patch(f"/calendar/{e2['id']}", headers=h, json={"status": "planned"})
        detail = (await c.get(f"/items/{top['id']}", headers=h)).json()
        assert detail["times_worn"] == 1 and detail["last_worn_on"] == str(yesterday)

        # deleting the worn entry takes the wear back too
        assert (await c.delete(f"/calendar/{e1['id']}", headers=h)).status_code == 204
        assert await worn(c, h, top["id"]) == 0

        # month view
        month = (await c.get(f"/calendar?month={tomorrow:%Y-%m}", headers=h)).json()
        assert str(tomorrow) in [e["date"] for e in month]
        assert (await c.get("/calendar?month=2026-13", headers=h)).status_code == 422

        # other users
        oh = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': 'o' + email, 'password': 'supersecret'})).json()['access_token']}"}
        assert (await c.post("/calendar", headers=oh, json={"date": str(today), "outfit_id": o["id"]})).status_code == 422
        assert (await c.delete(f"/calendar/{plan['id']}", headers=oh)).status_code == 404
        assert (await c.get(f"/calendar?month={tomorrow:%Y-%m}", headers=oh)).json() == []

    asyncio.run(client(flow))


def test_todays_outfit(client):
    email = f"today-{uuid.uuid4().hex[:8]}@example.com"

    async def add(c, h, category):
        m = (await c.post("/items/match", headers=h, files={"photo": ("p.jpg", b"x", "image/jpeg")})).json()
        return (await c.post("/items/confirm", headers=h, json={"draft_id": m["draft_id"], "category": category})).json()

    async def flow(c):
        h = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': email, 'password': 'supersecret'})).json()['access_token']}"}
        for cat in ("top", "top", "bottom"):
            await add(c, h, cat)
        r = (await c.get("/today", headers=h)).json()
        assert r["ready"] is False and r["hint"] == "add_more_items" and r["items_count"] == 3

        for cat in ("bottom", "shoes", "outerwear"):
            await add(c, h, cat)
        r = (await c.get("/today", headers=h)).json()
        assert r["ready"] is True, r
        cats = [i["category"] for i in r["items"]]
        assert "top" in cats and "bottom" in cats and "shoes" in cats
        # same suggestion all day
        assert (await c.get("/today", headers=h)).json()["items"] == r["items"]

        # shuffling is Premium
        r2 = await c.get("/today?shuffle=1", headers=h)
        assert r2.status_code == 402 and r2.json()["detail"] == "plan_limit_shuffle"

        # "I'm wearing this" -> outfit + worn today
        ids = [i["id"] for i in r["items"]]
        w = await c.post("/today/wear", headers=h, json={"item_ids": ids})
        assert w.status_code == 201, w.text
        assert (await c.get(f"/items/{ids[0]}", headers=h)).json()["times_worn"] == 1
        import datetime as dt
        month = (await c.get(f"/calendar?month={dt.date.today():%Y-%m}", headers=h)).json()
        assert any(e["status"] == "worn" and e["outfit"]["id"] == w.json()["id"] for e in month)

        # another user can't wear her items
        oh = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': 'o' + email, 'password': 'supersecret'})).json()['access_token']}"}
        assert (await c.post("/today/wear", headers=oh, json={"item_ids": ids})).status_code == 422

    asyncio.run(client(flow))


def test_suggest_rules():
    import datetime as dt
    from app.routers.today import suggest

    def item(cat, worn=0, last=None):
        return {"id": uuid.uuid4(), "category": cat, "times_worn": worn, "last_worn_on": last}

    winter, summer = dt.date(2026, 1, 15), dt.date(2026, 7, 15)
    wardrobe = [item("top"), item("bottom"), item("shoes"), item("outerwear"), item("top", 5, dt.date(2026, 1, 1))]
    w = [i["category"] for i in suggest(wardrobe, winter, "s")]
    assert "outerwear" in w
    s = [i["category"] for i in suggest(wardrobe, summer, "s")]
    assert "outerwear" not in s
    assert suggest([item("shoes"), item("bag")], summer, "s") == []  # no top+bottom or dress
    # the app's weather wins over the month
    assert "outerwear" not in [i["category"] for i in suggest(wardrobe, winter, "s", temp=22)]
    assert "outerwear" in [i["category"] for i in suggest(wardrobe, summer, "s", temp=8)]
    assert "outerwear" in [i["category"] for i in suggest(wardrobe, summer, "s", temp=17, rain=True)]
    assert "outerwear" not in [i["category"] for i in suggest(wardrobe, summer, "s", temp=17)]


def test_wishlist(client, monkeypatch):
    from app.routers import wishlist as wishlist_router

    async def fake_cut_and_tag(photo, client):
        return b"CUTOUT:" + photo, {"category": "dress", "embedding": [0.5] * 512}

    calls = []

    async def fake_ghost(photo, client, filename="photo.jpg", category=None):
        calls.append(category)
        return b"STUDIO:" + photo

    monkeypatch.setattr(wishlist_router, "cut_and_tag", fake_cut_and_tag)
    monkeypatch.setattr(wishlist_router, "ghost_mannequin", fake_ghost)
    monkeypatch.setattr(items_router, "ghost_mannequin", fake_ghost)
    monkeypatch.setattr(get_settings(), "free_wishlist", 2)
    email = f"wish-{uuid.uuid4().hex[:8]}@example.com"

    async def wish(c, h, name="Lace top", category="top"):
        return await c.post("/wishlist", headers=h, files={"photo": ("p.jpg", b"SHOP-PHOTO", "image/jpeg")},
                            data={"product_url": "https://www.zara.com/fi/en/top-p1.html", "name": name,
                                  "shop": "Zara", "price": "35.95", "currency": "EUR", "category": category,
                                  "image_url": "https://static.zara.net/top.jpg"})

    async def flow(c):
        h = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': email, 'password': 'supersecret'})).json()['access_token']}"}
        r = await wish(c, h)
        assert r.status_code == 201, r.text
        w = r.json()
        assert w["name"] == "Lace top" and w["shop"] == "Zara" and w["price"] == 35.95
        assert "storage.test/wishlist/" in w["image_url"] and w["image_url"].split("?")[0].endswith("_studio")
        assert w["studio"] is True and calls == ["top"]  # studio look, told it's a top

        assert (await wish(c, h, "Skirt", "bottom")).status_code == 201
        r = await wish(c, h, "Third")
        assert r.status_code == 402 and r.json()["detail"] == "plan_limit_wishlist"
        assert (await wish(c, h, "Hat", "hat")).status_code == 422

        lst = (await c.get("/wishlist", headers=h)).json()
        assert [x["name"] for x in lst] == ["Skirt", "Lace top"]

        # bought -> moves to wardrobe, leaves the wishlist
        r = await c.post(f"/wishlist/{w['id']}/bought", headers=h)
        assert r.status_code == 201, r.text
        item = r.json()
        assert item["name"] == "Lace top" and item["brand"] == "Zara" and item["category"] == "top"
        assert item["image_source"] == "enhanced"
        assert calls == ["top", "bottom"]  # moving to the wardrobe reused the studio picture: no new call
        assert len((await c.get("/wishlist", headers=h)).json()) == 1
        assert len((await c.get("/items", headers=h)).json()) == 1

        # other users
        other = lst[0]
        oh = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': 'o' + email, 'password': 'supersecret'})).json()['access_token']}"}
        assert (await c.delete(f"/wishlist/{other['id']}", headers=oh)).status_code == 404
        assert (await c.post(f"/wishlist/{other['id']}/bought", headers=oh)).status_code == 404

        assert (await c.delete(f"/wishlist/{other['id']}", headers=h)).status_code == 204
        assert (await c.get("/wishlist", headers=h)).json() == []

    asyncio.run(client(flow))


def test_stats(client):
    email = f"stats-{uuid.uuid4().hex[:8]}@example.com"

    async def add(c, h, category):
        m = (await c.post("/items/match", headers=h, files={"photo": ("p.jpg", b"x", "image/jpeg")})).json()
        return (await c.post("/items/confirm", headers=h, json={"draft_id": m["draft_id"], "category": category})).json()

    async def flow(c):
        import datetime as dt
        h = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': email, 'password': 'supersecret'})).json()['access_token']}"}
        s = (await c.get("/stats", headers=h)).json()
        assert s["items_total"] == 0 and s["most_worn"] == [] and s["limits"]["items"] == 50

        top, top2, bottom = await add(c, h, "top"), await add(c, h, "top"), await add(c, h, "bottom")
        o = (await c.post("/outfits", headers=h, json={"item_ids": [top["id"], bottom["id"]]})).json()
        await c.post("/calendar", headers=h, json={"date": str(dt.date.today()), "outfit_id": o["id"], "status": "worn"})

        s = (await c.get("/stats", headers=h)).json()
        assert s["items_total"] == 3 and s["by_category"] == {"top": 2, "bottom": 1}
        assert {i["id"] for i in s["most_worn"]} == {top["id"], bottom["id"]}
        assert s["never_worn_count"] == 1 and s["never_worn"][0]["id"] == top2["id"]
        assert s["outfits_total"] == 1 and s["days_logged_this_month"] == 1

    asyncio.run(client(flow))


def test_wishlist_goes_with(client, monkeypatch):
    from app.routers import wishlist as wishlist_router
    email = f"goes-{uuid.uuid4().hex[:8]}@example.com"
    style = [0.0] * 511 + [1.0]        # same look as the wish
    other = [1.0] + [0.0] * 511        # a very different look

    def tagged(embedding, colour):
        async def fake(photo, client):
            return b"CUT", {"embedding": embedding, "colours": [{"name": colour, "hex": "#000000", "share": 1.0}]}
        return fake

    async def add(c, h, category, embedding, colour):
        monkeypatch.setattr(items_router, "cut_and_tag", tagged(embedding, colour))
        m = (await c.post("/items/match", headers=h, files={"photo": ("p.jpg", b"x", "image/jpeg")})).json()
        return (await c.post("/items/confirm", headers=h, json={"draft_id": m["draft_id"], "category": category})).json()

    async def flow(c):
        h = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': email, 'password': 'supersecret'})).json()['access_token']}"}
        top_alike = await add(c, h, "top", style, "pink")       # matches by style
        await add(c, h, "top", other, "black")                  # different style, but black goes with anything
        await add(c, h, "top", other, "red")                    # different style, bright colour: no match
        await add(c, h, "bottom", style, "pink")                # same category as the wish: never counted

        monkeypatch.setattr(wishlist_router, "cut_and_tag", tagged(style, "pink"))
        w = (await c.post("/wishlist", headers=h, files={"photo": ("p.jpg", b"x", "image/jpeg")},
                          data={"product_url": "https://shop.test/skirt", "category": "bottom"})).json()

        g = (await c.get(f"/wishlist/{w['id']}/goes-with", headers=h)).json()
        assert g["available"] and g["count"] == 2 and g["outfits_unlocked"] == 2
        assert g["locked"] is True and g["items"] == []        # Free: numbers only

        conn = await asyncpg.connect(get_settings().database_url)
        await conn.execute("update users set is_premium = true where email = $1", email)
        await conn.close()
        g = (await c.get(f"/wishlist/{w['id']}/goes-with", headers=h)).json()
        assert g["locked"] is False and len(g["items"]) == 2
        assert g["items"][0]["id"] == top_alike["id"]           # closest style first

        oh = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': 'o' + email, 'password': 'supersecret'})).json()['access_token']}"}
        assert (await c.get(f"/wishlist/{w['id']}/goes-with", headers=oh)).status_code == 404

    asyncio.run(client(flow))


def test_retag_old_items(client, monkeypatch):
    email = f"retag-{uuid.uuid4().hex[:8]}@example.com"

    async def no_tags(photo, client):  # like before FashionCLIP: cut-out only
        return b"OLD-CUT", None

    async def fake_tag(cutout, client):
        assert cutout == b"OLD-CUT"
        return {"category": "top", "embedding": [0.1] * 512, "colours": [{"name": "pink", "hex": "#f0aabe", "share": 1}]}

    async def flow(c):
        h = {"Authorization": f"Bearer {(await c.post('/auth/signup', json={'email': email, 'password': 'supersecret'})).json()['access_token']}"}
        monkeypatch.setattr(items_router, "cut_and_tag", no_tags)
        m = (await c.post("/items/match", headers=h, files={"photo": ("p.jpg", b"x", "image/jpeg")})).json()
        item = (await c.post("/items/confirm", headers=h, json={"draft_id": m["draft_id"], "category": "outerwear"})).json()
        assert item["colours"] == []

        monkeypatch.setattr(items_router, "tag_image", fake_tag)
        r = (await c.post("/items/retag", headers=h)).json()
        assert r == {"items": 1, "wishes": 0, "failed": 0}
        after = (await c.get(f"/items/{item['id']}", headers=h)).json()
        assert after["category"] == "outerwear"  # her choice is kept
        assert after["colours"][0]["name"] == "pink"
        assert (await c.post("/items/retag", headers=h)).json()["items"] == 0  # nothing left to do

    asyncio.run(client(flow))
