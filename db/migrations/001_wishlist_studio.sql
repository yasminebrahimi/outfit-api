-- 2026-12-28: wishlist items can have the studio look.
-- Run once on an existing database (new databases get it from init.sql):
--   docker compose exec -T db psql -U outfit outfit < db/migrations/001_wishlist_studio.sql
alter table wishlist_items add column if not exists studio boolean not null default false;
