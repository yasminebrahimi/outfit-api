"""Client for the outfit-ml endpoint on Hugging Face."""
from __future__ import annotations

import base64

import httpx
from fastapi import HTTPException

from app.config import get_settings


async def remove_background(photo: bytes, client: httpx.AsyncClient) -> bytes:
    """Photo in -> transparent WebP cutout out. Raises 422 if no item is found."""
    s = get_settings()
    if not s.ml_endpoint_url:
        raise HTTPException(503, "ml_endpoint_not_configured")
    r = await client.post(
        s.ml_endpoint_url,
        headers={"Authorization": f"Bearer {s.hf_token}"},
        json={"inputs": base64.b64encode(photo).decode(), "parameters": {"task": "remove-bg"}},
        timeout=90,  # first call after scale-to-zero can be slow
    )
    if r.status_code >= 500:
        raise HTTPException(502, "ml_endpoint_error")
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise HTTPException(422, data["error"])
    if data.get("warning") == "no_item_found":
        raise HTTPException(422, "no_item_found")
    return base64.b64decode(data["image"])


async def cut_and_tag(photo: bytes, client: httpx.AsyncClient) -> tuple[bytes, dict | None]:
    """Background removal + FashionCLIP tags in one endpoint call.

    Tags = {"category", "confidence", "colours": [{name, hex, share}], "embedding": [512 floats]}.
    Tags are a bonus: if they're missing or odd, we return None and adding the item still works.
    """
    s = get_settings()
    if not s.ml_endpoint_url:
        raise HTTPException(503, "ml_endpoint_not_configured")
    r = await client.post(
        s.ml_endpoint_url,
        headers={"Authorization": f"Bearer {s.hf_token}"},
        json={"inputs": base64.b64encode(photo).decode(), "parameters": {"task": "remove-bg", "tag": True}},
        timeout=90,
    )
    if r.status_code >= 500:
        raise HTTPException(502, "ml_endpoint_error")
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise HTTPException(422, data["error"])
    if data.get("warning") == "no_item_found":
        raise HTTPException(422, "no_item_found")
    return base64.b64decode(data["image"]), clean_tags(data.get("tags"))


CATEGORIES = {"outerwear", "top", "bottom", "dress", "shoes", "bag", "accessory"}


def clean_tags(tags) -> dict | None:
    """Keep only well-formed fields from the endpoint's tags."""
    if not isinstance(tags, dict):
        return None
    out = {}
    if tags.get("category") in CATEGORIES:
        out["category"] = tags["category"]
        out["confidence"] = float(tags.get("confidence") or 0)
    emb = tags.get("embedding")
    if isinstance(emb, list) and len(emb) == 512 and all(isinstance(x, (int, float)) for x in emb):
        out["embedding"] = [float(x) for x in emb]
    cols = tags.get("colours")
    if isinstance(cols, list):
        out["colours"] = [
            {"name": str(c["name"])[:20], "hex": str(c.get("hex", ""))[:7], "share": float(c.get("share", 0))}
            for c in cols[:5] if isinstance(c, dict) and c.get("name")
        ]
    return out or None


async def tag_image(cutout: bytes, client: httpx.AsyncClient) -> dict | None:
    """FashionCLIP tags for an existing cut-out (no background removal)."""
    s = get_settings()
    if not s.ml_endpoint_url:
        raise HTTPException(503, "ml_endpoint_not_configured")
    r = await client.post(
        s.ml_endpoint_url,
        headers={"Authorization": f"Bearer {s.hf_token}"},
        json={"inputs": base64.b64encode(cutout).decode(), "parameters": {"task": "tag"}},
        timeout=90,
    )
    if r.status_code >= 500:
        raise HTTPException(502, "ml_endpoint_error")
    r.raise_for_status()
    data = r.json()
    return None if data.get("error") else clean_tags(data)
