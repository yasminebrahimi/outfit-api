from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database
    database_url: str = "postgresql://outfit:outfit@localhost:5432/outfit"

    # Auth
    jwt_secret: str = "dev-only-secret-change-me-in-production-0123456789"
    jwt_expires_minutes: int = 60 * 24 * 30

    # Image storage: "local" (a folder, for development) or "s3" (Cloudflare R2 in production)
    storage_backend: str = "local"
    local_storage_dir: str = "local_storage"
    public_base_url: str = "http://localhost:8000"   # used to build local file links
    s3_endpoint: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_bucket: str = "outfit-images"
    s3_region: str = "auto"

    # ML endpoint (outfit-ml on Hugging Face)
    ml_endpoint_url: str = ""
    hf_token: str = ""

    # Product search
    serpapi_key: str = ""

    # Photo enhancement (Photoroom Image Editing API, Plus plan)
    photoroom_api_key: str = ""
    free_studio_items: int = 10                 # free users: first N items get the studio look (~$0.10 each)
    enhancements_per_month_premium: int = 300   # Premium: studio on every item; safety cap per month

    # Free-plan limits
    free_items: int = 50
    free_outfits: int = 20
    free_wishlist: int = 10
    goes_with_min_similarity: float = 0.6  # FashionCLIP cosine similarity for "goes with" (tune on real data)
    free_searches_per_month: int = 10


@lru_cache
def get_settings() -> Settings:
    return Settings()
