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
| POST | /items/{id}/enhance | Premium: studio version via Photoroom (20/month), returns a preview |
| POST | /items/{id}/image | choose which picture to show: `own`, `shop` or `enhanced` (Before/After) |
| GET | /health | ok |

## Add-item flow
1. App → `POST /items/match` with the photo.
2. API → outfit-ml `remove-bg` → saves cutout as a draft → Google Lens search → top 5 matches.
3. App shows "Is this your item?".
4. App → `POST /items/confirm` with the chosen match, or with no match to keep her own photo.

## Enhance photo (Premium)
1. App → `POST /items/{id}/enhance` → API sends her **original** photo to Photoroom (`ghostMannequin.mode=ai.auto`).
2. Result saved next to her own cutout; app shows Before / After.
3. App → `POST /items/{id}/image` with her choice. She can switch back any time.
Free users get 402; Premium gets `ENHANCEMENTS_PER_MONTH_PREMIUM` (default 20), failed calls are not counted.

## Next
FashionCLIP tags/embeddings + colours on confirm · add by link · wishlist · outfits · calendar ·
today's outfit · Apple/Google sign-in · RevenueCat webhook · rate limits.
