# outfit-api

FastAPI backend for the outfit planner. The Flutter app talks only to this API.

- **PostgreSQL + pgvector** — all data (`db/init.sql`)
- **Image storage** — a local folder in development, Cloudflare R2 (S3-compatible) in production. Postgres stores only keys.
- **outfit-ml** on Hugging Face — background removal (and FashionCLIP next)
- **Google Lens via SerpApi** — "Is this your item?" shop matching
- **Photoroom Image Editing API** — Premium "Enhance photo" (ghost mannequin studio look, ~$0.10/image)

## Run locally
Needs Docker Desktop.

    conda create -n outfit-api python=3.12 -y
    conda activate outfit-api
    pip install -r requirements-dev.txt
    cp .env.example .env          # then set JWT_SECRET (and ML/SerpApi keys when you have them)
    docker compose up -d          # database
    uvicorn app.main:app --reload

Open http://localhost:8000/docs to try every endpoint in the browser.
Uploaded images are saved in `local_storage/` (git-ignored).

## Tests
    pytest
Unit tests always run; the end-to-end test runs when the Docker database is up
(storage, ML, Lens and Photoroom are faked, so no keys are needed).

## Endpoints (so far)
| Method | Path | What |
|---|---|---|
| POST | /auth/signup | email + password → token |
| POST | /auth/login | → token |
| GET | /auth/me | current user |
| DELETE | /auth/me | delete account (GDPR) |
| POST | /items/match | photo → background removed → shop matches + own cutout |
| POST | /items/confirm | save item with the shop match or her own photo |
| GET | /items | list (optional `?category=`) |
| GET | /items/{id} | detail incl. cost per wear |
| DELETE | /items/{id} | delete item + its images |
| POST | /items/{id}/enhance | studio version via Photoroom (free: first 10 items; Premium: every item) |
| POST | /items/{id}/image | choose which picture to show: `own`, `shop` or `enhanced` (Before/After) |
| GET | /health | ok |

## Add-item flow
1. App → `POST /items/match` with the photo.
2. API → outfit-ml `remove-bg` → saves cutout as a draft → Google Lens search → top 5 matches.
3. App shows "Is this your item?".
4. App → `POST /items/confirm` with the chosen match, or with no match to keep her own photo.

## Studio look (Photoroom ghost mannequin)
- **Automatic on confirm**: free users' first `FREE_STUDIO_ITEMS` (default 10) items, and every item for Premium,
  get the studio version straight away (`image_source = enhanced`). Shop matches already have a studio photo.
- After the free ones are used up, items keep the clean BiRefNet cutout; `GET /auth/me` shows `free_studio_left`.
- `POST /items/{id}/enhance` makes a studio version for an older item (same limits).
- `POST /items/{id}/image` switches between `own`, `shop` and `enhanced` (Before / After). Always reversible.
- Failed Photoroom calls are never counted, and never block adding an item.

## Next
FashionCLIP tags/embeddings + colours on confirm · add by link · wishlist · outfits · calendar ·
today's outfit · Apple/Google sign-in · RevenueCat webhook · rate limits.
