"""Tests that need no database, storage or network."""
import uuid

import pytest
from fastapi import HTTPException

from app.security import create_token, decode_token, hash_password, verify_password
from app.services.product_search import to_matches


def test_password_hash_roundtrip():
    h = hash_password("correct horse")
    assert h != "correct horse"
    assert verify_password("correct horse", h)
    assert not verify_password("wrong", h)


def test_token_roundtrip():
    uid = uuid.uuid4()
    assert decode_token(create_token(uid)) == uid


def test_bad_token_rejected():
    with pytest.raises(HTTPException) as e:
        decode_token("not-a-token")
    assert e.value.status_code == 401


def test_matches_dedupe_filter_and_rank():
    raw = [
        {"title": "Some blog", "link": "https://blog.example/post", "source": "blog", "image": "https://x/2.jpg"},
        {"title": "Define Jacket", "link": "https://shop.lululemon.com/p/define", "source": "lululemon",
         "image": "https://x/1.jpg", "price": {"extracted_value": 118, "currency": "€"}},
        {"title": "Define Jacket", "link": "https://shop.lululemon.com/p/define?c=2", "source": "lululemon",
         "image": "https://x/1b.jpg"},
        {"title": "no image", "link": "https://a.example"},
    ]
    m = to_matches(raw)
    assert [x.title for x in m] == ["Define Jacket", "Some blog"]
    assert m[0].price == 118 and m[0].shop == "lululemon"


def test_matches_respects_top_n():
    raw = [{"title": f"t{i}", "link": f"https://s{i}.example/p", "image": "https://x.jpg"} for i in range(10)]
    assert len(to_matches(raw, top_n=5)) == 5


def test_ghost_mannequin_request_shape(monkeypatch):
    import asyncio
    import httpx
    from app.config import get_settings
    from app.services import enhance

    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-api-key")
        seen["body"] = request.content
        return httpx.Response(200, content=b"\x89PNG...", headers={"content-type": "image/png"})

    monkeypatch.setattr(get_settings(), "photoroom_api_key", "sandbox_test")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await enhance.ghost_mannequin(b"photo-bytes", c, category="top")

    assert asyncio.run(run()) == b"\x89PNG..."
    assert seen["url"] == "https://image-api.photoroom.com/v2/edit"
    assert seen["key"] == "sandbox_test"
    assert b'name="ghostMannequin.mode"' in seen["body"] and b"ai.auto" in seen["body"]
    assert b'name="imageFile"' in seen["body"]
    assert b'name="ghostMannequin.prompt"' in seen["body"] and b"only the top" in seen["body"]


def test_ghost_mannequin_not_configured(monkeypatch):
    import asyncio
    import httpx
    from app.config import get_settings
    from app.services import enhance
    monkeypatch.setattr(get_settings(), "photoroom_api_key", "")

    async def run():
        async with httpx.AsyncClient() as c:
            await enhance.ghost_mannequin(b"x", c)

    with pytest.raises(HTTPException) as e:
        asyncio.run(run())
    assert e.value.status_code == 503


def test_local_storage_roundtrip_and_signed_links(tmp_path, monkeypatch):
    import asyncio
    from urllib.parse import parse_qs, urlparse
    from app.config import get_settings
    from app.services.storage import LocalStorage, verify_signature

    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path))
    st = LocalStorage()

    async def run():
        await st.put("items/u1/a.webp", b"img")
        await st.copy("items/u1/a.webp", "items/u1/b.webp")
        assert await st.get("items/u1/b.webp") == b"img"
        url = await st.signed_url("items/u1/a.webp", expires_in=60)
        await st.delete("items/u1/a.webp")
        assert not (tmp_path / "items/u1/a.webp").exists()
        return url

    url = asyncio.run(run())
    q = parse_qs(urlparse(url).query)
    assert urlparse(url).path == "/files/items/u1/a.webp"
    assert verify_signature("items/u1/a.webp", int(q["exp"][0]), q["sig"][0])
    assert not verify_signature("items/u1/OTHER.webp", int(q["exp"][0]), q["sig"][0])   # can't reuse for other files
    assert not verify_signature("items/u1/a.webp", 1, q["sig"][0])                       # expired


def test_local_storage_blocks_path_escape(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services.storage import LocalStorage
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path))
    with pytest.raises(ValueError):
        LocalStorage().path("../../etc/passwd")


def test_local_storage_delete_folder(tmp_path, monkeypatch):
    import asyncio
    from app.config import get_settings
    from app.services.storage import LocalStorage
    monkeypatch.setattr(get_settings(), "local_storage_dir", str(tmp_path))
    st = LocalStorage()

    async def run():
        await st.put("items/u1/a.webp", b"a")
        await st.put("items/u1/b.webp", b"b")
        await st.put("items/u2/c.webp", b"c")
        await st.delete_folder("items/u1/")
        await st.delete_folder("items/nobody/")  # no folder: no error

    asyncio.run(run())
    assert not (tmp_path / "items/u1").exists() and (tmp_path / "items/u2/c.webp").exists()


def test_clean_tags_keeps_only_good_fields():
    from app.services.ml import clean_tags
    good = clean_tags({"category": "top", "confidence": 0.9, "embedding": [0.1] * 512,
                       "colours": [{"name": "black", "hex": "#191919", "share": 0.8}]})
    assert good["category"] == "top" and len(good["embedding"]) == 512 and good["colours"][0]["name"] == "black"
    odd = clean_tags({"category": "hat", "embedding": [0.1] * 10, "colours": "black"})
    assert odd is None or ("category" not in odd and "embedding" not in odd)
    assert clean_tags(None) is None
