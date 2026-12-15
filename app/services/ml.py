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
