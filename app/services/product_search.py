"""Find the user's item in online shops (Google Lens via SerpApi)."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException

from app.config import get_settings

SERPAPI_URL = "https://serpapi.com/search.json"
TOP_N = 5
PREFERRED_SHOPS = ("lululemon", "zalando", "hm.com", "zara", "boozt", "stockmann", "asos", "mango", "cos")


@dataclass
class Match:
    title: str
    shop: str
    product_url: str
    image_url: str
    price: float | None
    currency: str | None
    rank: int


async def lens_search(image_url: str, client: httpx.AsyncClient) -> list[dict]:
    key = get_settings().serpapi_key
    if not key:
        raise HTTPException(503, "product_search_not_configured")
    r = await client.get(
        SERPAPI_URL,
        params={"engine": "google_lens", "url": image_url, "type": "products",
                "country": "fi", "hl": "en", "api_key": key},
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("visual_matches", [])


def to_matches(raw: list[dict], top_n: int = TOP_N) -> list[Match]:
    """Drop results without link/image, remove duplicates, rank, keep the best."""
    seen: set[tuple[str, str]] = set()
    out: list[Match] = []
    for i, v in enumerate(raw):
        link, image = v.get("link"), v.get("image") or v.get("thumbnail")
        if not link or not image:
            continue
        key = (v.get("title", "").strip().lower(), urlparse(link).netloc)
        if key in seen:
            continue
        seen.add(key)
        price = v.get("price") or {}
        out.append(Match(
            title=v.get("title", "").strip(),
            shop=v.get("source") or urlparse(link).netloc,
            product_url=link,
            image_url=image,
            price=price.get("extracted_value"),
            currency=price.get("currency"),
            rank=i,
        ))

    def score(m: Match) -> float:
        s = -m.rank
        if m.price is not None:
            s += 3
        if any(p in m.product_url.lower() for p in PREFERRED_SHOPS):
            s += 3
        return s

    return sorted(out, key=score, reverse=True)[:top_n]
