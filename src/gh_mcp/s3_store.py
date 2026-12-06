"""Optional S3 persistence for graph builds: repo bundles and graph.json in one bucket.

Enabled only when all four AWS_* variables are set (a self-hosted rustfs endpoint
counts — any S3-compatible store serving path-style). Unset, or boto3 missing,
``graph_build`` runs exactly as before and nothing leaves the local disk.

Key layout (bucket name is a hardcoded constant on purpose: the rustfs grant is a
whole-bucket readwrite policy, so containment must not be operator-configurable):

    owner/repo/<commit>.bundle          one git bundle snapshot of that commit
    owner/repo/<commit>/graph.json      the graphify extraction of that commit

Integrity: every upload stores the content's SHA-256 as object metadata, and every
download re-hashes the file and compares against it. Every upload also reads the
stored metadata back and compares it with the local hash before calling itself done
— a PUT's own acknowledgement is not proof of what the store now serves. The ETag
is never trusted — its meaning depends on the server and on the multipart shape of
the upload.

Pitfall map (vault decision-0001): existence checks use ``head_object`` on the one
exact key (never a prefix listing, never ``head_bucket``); downloads go through
``download_file`` so objects stream in chunks instead of landing whole in memory;
uploads pass a file path to a single-object PUT — no opened streams, no multipart.
``list_prefix`` (for history pruning) paginates ListObjectsV2, and anything derived
from a listing is matched against an exact key pattern before it is ever deleted.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

BUCKET = "gh-mcp-data"

ENDPOINT_ENV = "AWS_ENDPOINT_URL"
ACCESS_KEY_ENV = "AWS_ACCESS_KEY_ID"
SECRET_ENV = "AWS_SECRET_ACCESS_KEY"
REGION_ENV = "AWS_DEFAULT_REGION"
_S3_ENV = (ENDPOINT_ENV, ACCESS_KEY_ENV, SECRET_ENV, REGION_ENV)

_SHA256_META = "sha256"

_INSTALL_HINT = (
    "Install it into this server's environment with: uv sync --extra s3 (or pip install gh-mcp[s3]). Then restart the MCP server."
)


class S3StoreError(Exception):
    """A failure reported to the caller as a tool error. The message is user-facing."""


def s3_configured(env: Mapping[str, str] | None = None) -> bool:
    """S3 is on only when every one of the four AWS_* variables carries a value; missing one means off."""
    environ = os.environ if env is None else env
    return all(environ.get(name, "").strip() for name in _S3_ENV)


def bundle_key(owner: str, repo: str, commit: str) -> str:
    return f"{owner}/{repo}/{commit}.bundle"


def graph_key(owner: str, repo: str, commit: str) -> str:
    return f"{owner}/{repo}/{commit}/graph.json"


def _is_not_found(exc: BaseException) -> bool:
    """A missing object, read off botocore's ClientError shape without importing botocore."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    code = (response.get("Error") or {}).get("Code")
    return status == 404 or code in ("404", "NoSuchKey", "NotFound")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class S3Store:
    """Object operations against the one bucket. Every boto3 failure leaves here as S3StoreError."""

    def __init__(self, client: Any, bucket: str = BUCKET, upload_config: Any = None) -> None:
        self._client = client
        self._bucket = bucket
        self._upload_config = upload_config

    def _uri(self, key: str) -> str:
        return f"s3://{self._bucket}/{key}"

    def _friendly(self, operation: str, key: str, exc: BaseException) -> S3StoreError:
        return S3StoreError(
            f"{operation} on {self._uri(key)} failed: {exc}. "
            "Check the rustfs endpoint URL and the AWS_* credentials — they need readwrite permission on the bucket."
        )

    def _head(self, key: str) -> dict[str, Any] | None:
        """The head_object response, or None when exactly this key does not exist."""
        try:
            return self._client.head_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            if _is_not_found(exc):
                return None
            raise self._friendly("Checking", key, exc) from exc

    def has(self, key: str) -> bool:
        """Exact-key existence: one head_object, no prefix listing (byte-prefix keys can collide)."""
        return self._head(key) is not None

    def download(self, key: str, dest: Path) -> None:
        """Stream the object to a file with download_file (chunked, never whole-object in memory),
        then verify the content SHA-256 against the metadata written at upload time."""
        response = self._head(key)
        if response is None:
            raise S3StoreError(f"{self._uri(key)} does not exist in the S3 store.")
        expected = (response.get("Metadata") or {}).get(_SHA256_META)
        if not expected:
            raise S3StoreError(
                f"{self._uri(key)} carries no sha256 metadata, so its integrity cannot be checked. "
                "Delete the object and rebuild to upload a fresh copy."
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._client.download_file(self._bucket, key, str(dest))
        except Exception as exc:
            raise self._friendly("Downloading", key, exc) from exc
        digest = _sha256_file(dest)
        if digest != expected:
            dest.unlink(missing_ok=True)
            raise S3StoreError(
                f"{self._uri(key)} failed its integrity check: the downloaded content hashes to {digest} "
                f"but {expected} was stored with it. The stored copy is damaged; rebuild with rebuild=true to replace it."
            )

    def upload(self, key: str, path: Path) -> None:
        """Put one file as one single-object PUT — a path argument (replayable on retry), no open
        streams, and no multipart, which self-hosted S3 serves poorly under concurrency —
        then head the object back and compare its sha256 metadata with the local hash.

        A mismatch means the store is not serving what was just put (a mangling or
        misbehaving endpoint): the bad object is deleted so no poisoned mirror entry
        survives, and the upload reports failure — the caller's next build retries.
        """
        digest = _sha256_file(path)
        extra_args = {"Metadata": {_SHA256_META: digest}}
        try:
            self._client.upload_file(str(path), self._bucket, key, ExtraArgs=extra_args, Config=self._upload_config)
        except Exception as exc:
            raise self._friendly("Uploading", key, exc) from exc
        stored = ((self._head(key) or {}).get("Metadata") or {}).get(_SHA256_META)
        if stored != digest:
            try:
                self.delete(key)  # best effort: a delete failure must not mask the read-back error
            except S3StoreError as exc:
                logging.getLogger(__name__).warning("Could not delete the mismatched object %s: %s", self._uri(key), exc)
            raise S3StoreError(
                f"{self._uri(key)} failed its upload read-back: the store reports sha256 {stored or 'none'} "
                f"where the uploaded file hashes to {digest}. The stored copy was removed where possible; "
                "rebuild to upload a fresh one."
            ) from None

    def list_prefix(self, prefix: str) -> list[tuple[str, datetime]]:
        """All (key, last-modified) pairs under a prefix, paginated via ListObjectsV2.

        For pruning old mirror history. Callers must still match keys against an exact
        pattern before acting on them (P4: a listing is a byte prefix, not a promise).
        """
        entries: list[tuple[str, datetime]] = []
        token: str | None = None
        try:
            while True:
                kwargs: dict[str, Any] = {"Bucket": self._bucket, "Prefix": prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                response = self._client.list_objects_v2(**kwargs)
                entries.extend((item["Key"], item["LastModified"]) for item in response.get("Contents") or [])
                if not response.get("IsTruncated"):
                    break
                token = response.get("NextContinuationToken")
        except Exception as exc:
            raise self._friendly("Listing", prefix, exc) from exc
        return entries

    def delete(self, key: str) -> None:
        """Delete one exact key. The caller decides which keys are deletable; this never
        accepts or expands a prefix."""
        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            raise self._friendly("Deleting", key, exc) from exc


def s3_store_from_env(env: Mapping[str, str] | None = None) -> S3Store | None:
    """The store, or None when S3 is off: an unset variable or an uninstalled boto3 both degrade
    to local-only behavior (with one warning logged, so a misconfigured deployment is visible)."""
    environ = os.environ if env is None else env
    if not s3_configured(environ):
        return None
    try:
        import boto3
        from boto3.s3.transfer import TransferConfig
        from botocore.config import Config
    except ImportError:
        logging.getLogger(__name__).warning(
            "The S3 variables (%s) are set but boto3 is not installed; graph builds stay local-only. %s",
            ", ".join(_S3_ENV),
            _INSTALL_HINT,
        )
        return None
    client = boto3.client(
        "s3",
        endpoint_url=environ[ENDPOINT_ENV].strip(),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 2}),
    )
    # Thresholds far above any bundle size keep every upload a single PUT; bundles
    # beyond 5 GB cannot round-trip S3's object limit anyway.
    single_put = TransferConfig(multipart_threshold=8 * 1024**3, multipart_chunksize=8 * 1024**3, use_threads=False)
    return S3Store(client, upload_config=single_put)
