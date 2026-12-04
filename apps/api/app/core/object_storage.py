"""Google Cloud Storage helper, driven by Application Default Credentials.

Production runs on a GCE VM whose default service account
(`…-compute@developer.gserviceaccount.com`) holds `roles/storage.objectUser` on
each of our buckets (least privilege — see PRODUCTION.md "Service account
access"), and the API container can reach the metadata
server — so `google.auth.default()` / `storage.Client()` work in-container with
no key file at all. That same ADC path also works on a maintainer's machine that
has run `gcloud auth application-default login`.

Everything here is defensive: a storage hiccup must never crash the request that
happened to touch object storage. Callers get a falsy/None result and decide.

Signed URLs are the one awkward case. ADC on a GCE VM has no private key in
hand, so a blob cannot self-sign; instead we sign through the IAM
`signBlob` API using the VM service account's own identity (it now holds
`roles/iam.serviceAccountTokenCreator` on itself). `generate_signed_url` does
this transparently when handed the SA email and a fresh access token.
"""

from __future__ import annotations

import logging
from datetime import timedelta

logger = logging.getLogger(__name__)

_client = None


def _get_client():
    """Lazily build and cache a module-level `storage.Client()`.

    `google.auth.default()` (called inside `storage.Client()`) picks up the VM
    service account via the metadata server, or the local ADC file in dev.
    """
    global _client
    if _client is None:
        from google.cloud import storage

        _client = storage.Client()
    return _client


def public_url(bucket: str, key: str) -> str:
    """The canonical public object URL for a public-read bucket."""
    return f"https://storage.googleapis.com/{bucket}/{key}"


def upload_object(
    *,
    bucket: str,
    key: str,
    body: bytes,
    content_type: str,
    cache_control: str | None = None,
    metadata: dict[str, str] | None = None,
) -> None:
    """Write `body` to `gs://{bucket}/{key}`.

    *metadata* is stored as the object's custom metadata (`x-goog-meta-*`) and
    read back with `object_metadata` — how a publisher remembers what it last
    wrote without a table of its own.

    Raises on failure so callers that care (image upload) can surface a 502;
    the read/delete/sign helpers below swallow instead.
    """
    client = _get_client()
    blob = client.bucket(bucket).blob(key)
    if cache_control is not None:
        blob.cache_control = cache_control
    if metadata is not None:
        blob.metadata = metadata
    blob.upload_from_string(body, content_type=content_type)


def object_metadata(*, bucket: str, key: str) -> dict[str, str] | None:
    """The custom metadata of `gs://{bucket}/{key}` (`{}` when it has none), or
    None when the object does not exist. Raises on a storage failure, so a caller
    cannot mistake an outage for "never written"."""
    blob = _get_client().bucket(bucket).get_blob(key)
    if blob is None:
        return None
    return dict(blob.metadata or {})


def download_object(*, bucket: str, key: str) -> bytes | None:
    """The bytes of `gs://{bucket}/{key}`, or None when it does not exist.

    Read with the server's own credentials, so a caller serving an object
    through our domain keeps working once the bucket stops being public-read.
    Raises on a storage failure, so an outage is not mistaken for a 404."""
    blob = _get_client().bucket(bucket).get_blob(key)
    if blob is None:
        return None
    return blob.download_as_bytes()


def object_exists(*, bucket: str, key: str) -> bool:
    """Whether `gs://{bucket}/{key}` exists. Raises on a storage failure, so a
    caller cannot mistake an outage for "the customer sent a key we never
    minted"."""
    return bool(_get_client().bucket(bucket).blob(key).exists())


def copy_object(*, bucket: str, src_key: str, dst_key: str) -> None:
    """Server-side copy within one bucket; the copy keeps the source's content
    type and cache-control. Raises on failure (a missing source included).

    There is no rename in GCS: a "move" is this followed by `delete_object` on
    the source, which the caller sequences so a half-done move can be undone.
    """
    gcs_bucket = _get_client().bucket(bucket)
    gcs_bucket.copy_blob(gcs_bucket.blob(src_key), gcs_bucket, dst_key)


def delete_object(*, bucket: str, key: str) -> None:
    """Delete an object, treating a missing object as success."""
    try:
        from google.api_core.exceptions import NotFound

        try:
            _get_client().bucket(bucket).blob(key).delete()
        except NotFound:
            return
    except Exception:
        logger.exception("failed to delete gs://%s/%s", bucket, key)
        raise


def signed_url(
    *,
    bucket: str,
    key: str,
    expires_seconds: int = 3600,
    download_filename: str | None = None,
) -> str | None:
    """A short-lived V4 signed GET URL, or None on any failure.

    With *download_filename* the URL carries `response-content-disposition:
    attachment`, so following it saves the file under that name instead of
    showing it — the only way to force a download from another origin, where
    the browser ignores `<a download>`.

    ADC on GCE has no private key, so we sign via IAM: take the creds + SA
    email from `google.auth.default()`, mint a fresh access token, and let
    `generate_signed_url` call the IAM `signBlob` API with them.
    """
    try:
        import google.auth
        from google.auth.transport.requests import Request

        creds, _ = google.auth.default()
        creds.refresh(Request())

        email = getattr(creds, "service_account_email", None)
        if not email or email == "default":
            email = _metadata_service_account_email() or email
        if not email:
            logger.warning("cannot resolve service account email for signing")
            return None

        blob = _get_client().bucket(bucket).blob(key)
        return blob.generate_signed_url(
            version="v4",
            expiration=timedelta(seconds=expires_seconds),
            method="GET",
            service_account_email=email,
            access_token=creds.token,
            response_disposition=(
                _attachment(download_filename) if download_filename else None
            ),
        )
    except Exception:
        logger.exception("failed to sign gs://%s/%s", bucket, key)
        return None


def _attachment(filename: str) -> str:
    """A Content-Disposition for *filename*: an ASCII fallback plus the
    RFC 5987 UTF-8 form, so an Arabic or accented name survives."""
    from urllib.parse import quote

    ascii_name = filename.encode("ascii", "ignore").decode().replace('"', "") or "file"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def _metadata_service_account_email() -> str | None:
    """Ask the GCE metadata server for the default SA email."""
    try:
        from google.auth.compute_engine import _metadata
        from google.auth.transport.requests import Request

        return _metadata.get(
            Request(),
            "instance/service-accounts/default/email",
        )
    except Exception:
        logger.exception("metadata server did not return an SA email")
        return None
