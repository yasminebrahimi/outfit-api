"""Premium "Enhance photo": ghost-mannequin studio look via the Photoroom Image Editing API.

Docs: https://docs.photoroom.com/image-editing-api-plus-plan/ghost-mannequin
Costs ~$0.10 per successful image on the Plus plan. Use a sandbox key while
developing (free, results are watermarked).
"""
from __future__ import annotations

import httpx
from fastapi import HTTPException

from app.config import get_settings

PHOTOROOM_EDIT_URL = "https://image-api.photoroom.com/v2/edit"

# What to call each category in the prompt (photos often show a model wearing a whole outfit).
GARMENT = {
    "top": "top",
    "bottom": "trousers, skirt or shorts",
    "dress": "dress",
    "outerwear": "jacket or coat",
    "shoes": "shoes",
    "bag": "bag",
    "accessory": "accessory",
}


def studio_prompt(category: str | None) -> str:
    """Keep only the chosen garment, seen straight from the front."""
    garment = GARMENT.get(category or "", "garment")
    return (f"ghost mannequin, only the {garment}, remove all other clothing and the person, "
            "straight front view, centered, symmetrical")


async def ghost_mannequin(photo: bytes, client: httpx.AsyncClient, filename: str = "photo.jpg",
                          category: str | None = None) -> bytes:
    """Original clothing photo in -> studio image with 3D 'worn' shape out (bytes).
    `category` tells Photoroom which garment to keep when the photo shows a whole outfit."""
    key = get_settings().photoroom_api_key
    if not key:
        raise HTTPException(503, "enhance_not_configured")
    r = await client.post(
        PHOTOROOM_EDIT_URL,
        headers={"x-api-key": key},
        files={"imageFile": (filename, photo)},
        data={
            "ghostMannequin.mode": "ai.auto",
            "ghostMannequin.size": "SQUARE_HD",   # 1024 x 1024, matches our wardrobe grid
            "ghostMannequin.prompt": studio_prompt(category),
        },
        timeout=120,
    )
    if r.status_code == 402:
        raise HTTPException(503, "enhance_out_of_credits")
    if r.status_code >= 400:
        raise HTTPException(502, f"enhance_failed_{r.status_code}")
    if not r.headers.get("content-type", "").startswith("image/"):
        raise HTTPException(502, "enhance_unexpected_response")
    return r.content
