"""
Photo storage (2.1): Cloudflare R2, EU jurisdiction only.

Five environment variables, all required:
  R2_ACCOUNT_ID         32 hex characters (Cloudflare account id)
  R2_ACCESS_KEY_ID      S3-style key of an Object Read & Write token for this bucket only
  R2_SECRET_ACCESS_KEY
  R2_BUCKET             e.g. greenhabit-photos (greenhabit-photos-dev locally)
  R2_JURISDICTION       must be exactly "eu"

A bucket created with the EU jurisdiction is reached only through
https://<account>.eu.r2.cloudflarestorage.com (region "auto"); the plain
endpoint answers NoSuchBucket. Anything missing or a jurisdiction other than
"eu" switches photos off (uploads answer 503) instead of ever talking to a
non-EU endpoint. Keys are never logged; describe() names only the bucket.

Tests install a fake with set_storage(); nothing here touches the network
until put/delete is called (presigning is computed locally).
"""

import os
import re
import threading
from dataclasses import dataclass, field
from typing import Mapping, Optional, Tuple

REQUIRED_JURISDICTION = "eu"
ENV_VARS = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_JURISDICTION")

_ACCOUNT_RE = re.compile(r"^[0-9a-f]{32}$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")


@dataclass(frozen=True)
class R2Config:
    account_id: str
    bucket: str
    jurisdiction: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)

    @property
    def endpoint(self) -> str:
        return f"https://{self.account_id}.{self.jurisdiction}.r2.cloudflarestorage.com"


def config_from_env(env: Optional[Mapping[str, str]] = None) -> Tuple[Optional[R2Config], str]:
    """(config, "") when photos can be on; (None, why) otherwise. `why` never contains a value."""
    env = os.environ if env is None else env
    values = {name: (env.get(name) or "").strip() for name in ENV_VARS}
    missing = [name for name, value in values.items() if not value]
    if missing:
        return None, "missing " + ", ".join(missing)
    if values["R2_JURISDICTION"] != REQUIRED_JURISDICTION:
        return None, "R2_JURISDICTION must be 'eu'"
    account = values["R2_ACCOUNT_ID"].lower()
    if not _ACCOUNT_RE.match(account):
        return None, "R2_ACCOUNT_ID is not a 32-character hex id"
    if not _BUCKET_RE.match(values["R2_BUCKET"]):
        return None, "R2_BUCKET is not a valid bucket name"
    return R2Config(account_id=account, bucket=values["R2_BUCKET"], jurisdiction=REQUIRED_JURISDICTION,
                    access_key_id=values["R2_ACCESS_KEY_ID"],
                    secret_access_key=values["R2_SECRET_ACCESS_KEY"]), ""


class R2Storage:
    """put / delete / presigned GET against one EU bucket."""

    def __init__(self, config: R2Config):
        import boto3
        from botocore.config import Config
        self.bucket = config.bucket
        self.endpoint = config.endpoint
        self._client = boto3.client(
            "s3",
            endpoint_url=config.endpoint,
            region_name="auto",
            aws_access_key_id=config.access_key_id,
            aws_secret_access_key=config.secret_access_key,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=15,
                # Checksums only where S3 requires them (Cloudflare's advice for R2).
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self._client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type,
                                CacheControl="private, max-age=600")

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self.bucket, Key=key)

    def presign_get(self, key: str, expires_in: int) -> str:
        return self._client.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=int(expires_in))


_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9.]{0,63}")


def failure(error: BaseException) -> str:
    """For logs: the exception class, plus R2's error code and HTTP status when R2 answered,
    e.g. "ClientError InvalidAccessKeyId (HTTP 403)". Never R2's message: it can name the key id."""
    parts = [type(error).__name__]
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = str((response.get("Error") or {}).get("Code") or "")
        if _ERROR_CODE.fullmatch(code):
            parts.append(code)
        elif code:
            parts.append("(unreadable code)")
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if isinstance(status, int):
            parts.append(f"(HTTP {status})")
    return " ".join(parts)


_lock = threading.Lock()
_storage = None
_reason = ""
_loaded = False


def get_storage():
    """The storage, or None when photos are off. Built once, on first use."""
    global _storage, _reason, _loaded
    if _loaded:
        return _storage
    with _lock:
        if not _loaded:
            config, _reason = config_from_env()
            _storage = R2Storage(config) if config else None
            _loaded = True
    return _storage


def set_storage(storage, reason: str = "") -> None:
    """Tests: install a fake (or None for "off")."""
    global _storage, _reason, _loaded
    with _lock:
        _storage, _reason, _loaded = storage, (reason or ("" if storage else "off in tests")), True


def reset() -> None:
    """Tests: read the environment again on next use."""
    global _storage, _reason, _loaded
    with _lock:
        _storage, _reason, _loaded = None, "", False


def describe() -> str:
    """One startup log line; never a key."""
    storage = get_storage()
    if storage is None:
        return f"R2: off ({_reason})"
    return f"R2: on ({REQUIRED_JURISDICTION}, {storage.bucket})"
