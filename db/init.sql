-- Outfit planner database (plain PostgreSQL 16 + pgvector).
-- Runs automatically the first time the local Docker database starts.
-- Access control lives in the API: every query filters by user_id.

create extension if not exists vector;
create extension if not exists citext;

create table users (
  id            uuid primary key default gen_random_uuid(),
  email         citext unique not null,
  password_hash text,                      -- null for Apple/Google-only accounts
  display_name  text,
  city          text,
  is_premium    boolean not null default false,
  studio_used   int not null default 0,      -- free studio images used (lifetime)
  created_at    timestamptz not null default now()
);

create type item_category as enum ('outerwear','top','bottom','dress','shoes','bag','accessory');
create type image_source  as enum ('own','shop','enhanced');

create table items (
  id            uuid primary key default gen_random_uuid(),
  user_id       uuid not null references users(id) on delete cascade,
  image_key     text,                       -- object-storage key of her own cutout
  enhanced_key  text,                       -- AI-enhanced (ghost mannequin) version, Premium
  image_source  image_source not null default 'own',
  shop_image_url text,                      -- shop photo, shown from the shop's site
  product_url   text,
  brand         text,
  name          text,
  category      item_category,
  colours       jsonb not null default '[]',
  seasons       text[] not null default '{}',
  occasions     text[] not null default '{}',
  price         numeric(10,2),
  currency      text,
  times_worn    int not null default 0,
  last_worn_on  date,
  embedding     vector(512),
  created_at    timestamptz not null default now()
);
create index on items(user_id);
create index on items using hnsw (embedding vector_cosine_ops);

create table wishlist_items (
  id           uuid primary key default gen_random_uuid(),
  user_id      uuid not null references users(id) on delete cascade,
  product_url  text not null,
  image_url    text,
  shop         text,
  title        text,
  price        numeric(10,2),
  currency     text,
  category     item_category,
  embedding    vector(512),
  price_alert  boolean not null default false,
  studio       boolean not null default false,  -- has a studio-look picture
  created_at   timestamptz not null default now()
);
create index on wishlist_items(user_id);

create table outfits (
  id            uuid primary key default gen_random_uuid(),
  user_id       uuid not null references users(id) on delete cascade,
  name          text not null default 'Outfit',
  occasion      text,
  canvas_layout jsonb,
  created_at    timestamptz not null default now()
);
create table outfit_items (
  outfit_id uuid not null references outfits(id) on delete cascade,
  item_id   uuid not null references items(id) on delete cascade,
  slot      item_category not null,
  primary key (outfit_id, item_id)
);
create table collections (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references users(id) on delete cascade,
  name text not null
);
create table collection_outfits (
  collection_id uuid not null references collections(id) on delete cascade,
  outfit_id     uuid not null references outfits(id) on delete cascade,
  primary key (collection_id, outfit_id)
);

create type entry_status as enum ('planned','worn');
create table calendar_entries (
  id        uuid primary key default gen_random_uuid(),
  user_id   uuid not null references users(id) on delete cascade,
  outfit_id uuid not null references outfits(id) on delete cascade,
  date      date not null,
  status    entry_status not null default 'planned'
);
create index on calendar_entries(user_id, date);

create table usage (
  user_id  uuid not null references users(id) on delete cascade,
  month    date not null,
  ml_calls int not null default 0,
  searches int not null default 0,
  enhancements int not null default 0,
  primary key (user_id, month)
);

-- Marking an outfit worn updates its items (times worn, cost per wear)
create function on_entry_worn() returns trigger language plpgsql as $$
begin
  if new.status = 'worn' and (tg_op = 'INSERT' or old.status <> 'worn') then
    update items i set times_worn = i.times_worn + 1,
                       last_worn_on = greatest(coalesce(i.last_worn_on, new.date), new.date)
      from outfit_items oi where oi.outfit_id = new.outfit_id and oi.item_id = i.id;
  end if;
  return new;
end $$;
create trigger calendar_worn after insert or update of status on calendar_entries
  for each row execute function on_entry_worn();
