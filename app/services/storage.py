"""Image storage.

- "local": files in a folder on your computer (development). Links are signed and
  served by the API at /files/..., so they expire just like real signed URLs.
- "s3": any S3-compatible service, e.g. Cloudflare R2 (production).

Postgres stores only the key (e.g. items/<user_id>/<item_id>.webp), never the image.
"""
from __future__ import annotations

import hashlib
import hmac
import shutil
import time
from functools import lru_cache
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from app.config import get_settings


# ---------- local folder (development) ----------
def _sign(key: str, expires: int) -> str:
    secret = get_settings().jwt_secret.encode()
    return hmac.new(secret, f"{key}:{expires}".encode(), hashlib.sha256).hexdigest()


def verify_signature(key: str, expires: int, sig: str) -> bool:
    return expires >= int(time.time()) and hmac.compare_digest(_sign(key, expires), sig)


class LocalStorage:
    def __init__(self) -> None:
        self.root = Path(get_settings().local_storage_dir).resolve()

    def path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root not in p.parents:
            raise ValueError("invalid key")
        return p

    async def put(self, key: str, data: bytes, content_type: str = "image/webp") -> None:
        p = self.path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        await run_in_threadpool(p.write_bytes, data)

    async def get(self, key: str) -> bytes:
        return await run_in_threadpool(self.path(key).read_bytes)

    async def copy(self, src: str, dst: str) -> None:
        await self.put(dst, await self.get(src))

    async def delete(self, key: str) -> None:
        self.path(key).unlink(missing_ok=True)

    async def delete_folder(self, prefix: str) -> None:
        """Delete everything under a prefix like 'items/<user_id>/'."""
        p = self.path(prefix.rstrip("/"))
        if p.is_dir():
            await run_in_threadpool(shutil.rmtree, p)

    async def signed_url(self, key: str, expires_in: int = 3600) -> str:
        exp = int(time.time()) + expires_in
        return f"{get_settings().public_base_url}/files/{key}?exp={exp}&sig={_sign(key, exp)}"


# ---------- S3 / Cloudflare R2 (production) ----------
@lru_cache
def _s3():
    import boto3
    from botocore.config import Config
    s = get_settings()
    return boto3.client("s3", endpoint_url=s.s3_endpoint or None, aws_access_key_id=s.s3_access_key,
                        aws_secret_access_key=s.s3_secret_key, region_name=s.s3_region,
                        config=Config(signature_version="s3v4"))


class S3Storage:
    def __init__(self) -> None:
        self.bucket = get_settings().s3_bucket

    async def put(self, key: str, data: bytes, content_type: str = "image/webp") -> None:
        await run_in_threadpool(_s3().put_object, Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    async def get(self, key: str) -> bytes:
        obj = await run_in_threadpool(_s3().get_object, Bucket=self.bucket, Key=key)
        return obj["Body"].read()

    async def copy(self, src: str, dst: str) -> None:
        await run_in_threadpool(_s3().copy_object, Bucket=self.bucket, Key=dst,
                                CopySource={"Bucket": self.bucket, "Key": src})

    async def delete(self, key: str) -> None:
        await run_in_threadpool(_s3().delete_object, Bucket=self.bucket, Key=key)

    async def delete_folder(self, prefix: str) -> None:
        """Delete every object whose key starts with prefix (1000 at a time)."""
        def run():
            pages = _s3().get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix)
            for page in pages:
                keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                if keys:
                    _s3().delete_objects(Bucket=self.bucket, Delete={"Objects": keys, "Quiet": True})
        await run_in_threadpool(run)

    async def signed_url(self, key: str, expires_in: int = 3600) -> str:
        return await run_in_threadpool(_s3().generate_presigned_url, "get_object",
                                       Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_in)


Storage = LocalStorage | S3Storage


def get_storage():
    return S3Storage() if get_settings().storage_backend == "s3" else LocalStorage()
