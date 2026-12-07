import io
import os
import uuid
import re
import logging

import boto3
from botocore.client import Config

import config

logger = logging.getLogger(__name__)


def _secure_filename(filename: str) -> str:
    filename = os.path.basename(filename or '')
    filename = filename.replace(' ', '_')
    filename = re.sub(r'[^a-zA-Z0-9_.-]', '', filename)
    return filename or 'unnamed_file'


def upload_file(file_storage, folder: str, target_bucket: str = None,
                key_name: str = None) -> str:
    """Upload a werkzeug FileStorage to the configured S3 bucket.

    By default the object is stored as `<folder>/<uuid>-<original name>`.
    Pass `key_name` to store it as `<folder>/<key_name>` instead — the caller
    is then responsible for making the name unique within `folder`.

    Returns the public URL. Raises RuntimeError on failure.
    """
    bucket = target_bucket or config.S3_BUCKET_NAME
    if not bucket:
        raise RuntimeError("S3 not configured (Bucket name missing)")

    s3 = boto3.client(
        service_name='s3',
        aws_access_key_id=config.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=config.AWS_SECRET_ACCESS_KEY,
        endpoint_url=config.S3_ENDPOINT_URL or None,
        config=Config(signature_version='s3v4'),
    )

    if key_name:
        unique = _secure_filename(key_name)
    else:
        sanitized = _secure_filename(file_storage.filename)
        unique = f"{uuid.uuid4().hex}-{sanitized}"
    key = f"{folder}/{unique}"

    content = file_storage.read()
    s3.upload_fileobj(
        io.BytesIO(content),
        bucket,
        key,
        ExtraArgs={"ContentType": file_storage.mimetype or 'application/octet-stream'},
    )

    if config.S3_ENDPOINT_URL:
        url = f"{config.S3_ENDPOINT_URL}/{bucket}/{key}"
    else:
        url = f"https://{bucket}.s3.{config.AWS_REGION}.amazonaws.com/{key}"

    logger.info(f"File uploaded to {url}")
    return url


def _key_from_url(file_url: str, bucket: str) -> str:
    """Extract the S3 object key from a stored file URL.

    Handles both path-style ({endpoint}/{bucket}/{key}) and
    virtual-hosted ({bucket}.s3.{region}.amazonaws.com/{key}) URLs.
    """
    # Strip protocol + host, keep the path
    path = re.sub(r'^https?://[^/]+/', '', file_url or '')
    # Path-style URLs include the bucket name as the first path segment
    prefix = f"{bucket}/"
    if path.startswith(prefix):
        path = path[len(prefix):]
    return path.lstrip('/')


# Content-Type to send when a bill is opened in the browser (inline view), so
# PDFs open in the PDF viewer and pictures show as pictures.
INLINE_CONTENT_TYPES = {
    'pdf': 'application/pdf',
    'png': 'image/png',
    'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg',
    'gif': 'image/gif',
    'webp': 'image/webp',
    'bmp': 'image/bmp',
}


def content_type_for(filename: str, fallback: str = None) -> str:
    """Best Content-Type for a file name (by extension), else `fallback`."""
    ext = (filename or '').rsplit('.', 1)[-1].lower() if '.' in (filename or '') else ''
    return INLINE_CONTENT_TYPES.get(ext) or fallback or 'application/octet-stream'


def _header_filename(name: str) -> str:
    """File name that is safe inside a Content-Disposition header."""
    return re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(name or '')) or 'file'


def generate_presigned_url(file_url: str, target_bucket: str = None,
                           expires: int = 3600, download_name: str = None,
                           inline: bool = False, content_type: str = None) -> str:
    """Return a short-lived signed URL for a private S3 object.

    Lets the browser read an object in a private bucket without making the
    bucket public. Returns None if the URL/bucket can't be resolved.

    * default (old behaviour): `download_name` given -> the browser downloads
      the file ("attachment") under that name.
    * inline=True: the browser OPENS the file in a new tab ("inline"), with the
      Content-Type taken from the file name (pdf, png, jpg, jpeg, gif, webp,
      bmp) or `content_type` - PDFs in the PDF viewer, images as images.
    """
    if not file_url:
        return None

    bucket = target_bucket or config.S3_BUCKET_NAME
    if not bucket:
        logger.warning("generate_presigned_url: S3 bucket not configured")
        return None

    key = _key_from_url(file_url, bucket)
    if not key:
        logger.warning(f"generate_presigned_url: could not derive key from {file_url}")
        return None

    try:
        s3 = boto3.client(
            service_name='s3',
            aws_access_key_id=config.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=config.AWS_SECRET_ACCESS_KEY,
            endpoint_url=config.S3_ENDPOINT_URL or None,
            config=Config(signature_version='s3v4'),
        )
        params = {'Bucket': bucket, 'Key': key}
        if inline:
            name = _header_filename(download_name or key)
            params['ResponseContentDisposition'] = f'inline; filename="{name}"'
            params['ResponseContentType'] = content_type_for(name, content_type)
        elif download_name:
            params['ResponseContentDisposition'] = f'attachment; filename="{_header_filename(download_name)}"'
        return s3.generate_presigned_url('get_object', Params=params, ExpiresIn=expires)
    except Exception as e:
        logger.error(f"generate_presigned_url failed for {bucket}/{key}: {e}")
        return None


def download_bytes(file_url: str, target_bucket: str = None) -> bytes:
    """Fetch an object's raw bytes from S3 given its stored URL.

    Returns the bytes, or None if it can't be fetched. Used to embed
    previously-uploaded bills into the auto-generated claim PDF.
    """
    if not file_url:
        return None

    bucket = target_bucket or config.S3_BUCKET_NAME
    if not bucket:
        logger.warning("download_bytes: S3 bucket not configured")
        return None

    key = _key_from_url(file_url, bucket)
    if not key:
        logger.warning(f"download_bytes: could not derive key from {file_url}")
        return None

    try:
        s3 = boto3.client(
            service_name='s3',
            aws_access_key_id=config.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=config.AWS_SECRET_ACCESS_KEY,
            endpoint_url=config.S3_ENDPOINT_URL or None,
            config=Config(signature_version='s3v4'),
        )
        obj = s3.get_object(Bucket=bucket, Key=key)
        return obj['Body'].read()
    except Exception as e:
        logger.error(f"download_bytes failed for {bucket}/{key}: {e}")
        return None


def delete_file(file_url: str, target_bucket: str = None) -> bool:
    """Delete an object from S3 given its stored URL.

    Returns True on success, False otherwise. Never raises so callers
    can attempt deletion without disrupting the main flow.
    """
    if not file_url:
        return False

    bucket = target_bucket or config.S3_BUCKET_NAME
    if not bucket:
        logger.warning("delete_file: S3 bucket not configured")
        return False

    key = _key_from_url(file_url, bucket)
    if not key:
        logger.warning(f"delete_file: could not derive key from {file_url}")
        return False

    try:
        s3 = boto3.client(
            service_name='s3',
            aws_access_key_id=config.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=config.AWS_SECRET_ACCESS_KEY,
            endpoint_url=config.S3_ENDPOINT_URL or None,
            config=Config(signature_version='s3v4'),
        )
        s3.delete_object(Bucket=bucket, Key=key)
        logger.info(f"Deleted S3 object {bucket}/{key}")
        return True
    except Exception as e:
        logger.error(f"delete_file failed for {bucket}/{key}: {e}")
        return False


# ── Generic byte-level helpers (used by the IPO agent) ─────────────────────

def _client():
    return boto3.client(
        service_name='s3',
        aws_access_key_id=config.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=config.AWS_SECRET_ACCESS_KEY,
        endpoint_url=config.S3_ENDPOINT_URL or None,
        config=Config(signature_version='s3v4'),
    )


def url_for_key(key: str, target_bucket: str = None) -> str:
    bucket = target_bucket or config.S3_BUCKET_NAME
    if config.S3_ENDPOINT_URL:
        return f"{config.S3_ENDPOINT_URL}/{bucket}/{key}"
    return f"https://{bucket}.s3.{config.AWS_REGION}.amazonaws.com/{key}"


def upload_bytes(key: str, data: bytes, content_type: str = 'application/octet-stream',
                 target_bucket: str = None) -> str:
    """Upload raw bytes to an exact key (caller owns uniqueness). Returns the URL."""
    bucket = target_bucket or config.S3_BUCKET_NAME
    if not bucket:
        raise RuntimeError("S3 not configured (Bucket name missing)")
    _client().upload_fileobj(io.BytesIO(data), bucket, key, ExtraArgs={"ContentType": content_type})
    url = url_for_key(key, bucket)
    logger.info(f"Uploaded {len(data)} bytes to {url}")
    return url


def object_exists(key: str, target_bucket: str = None) -> bool:
    bucket = target_bucket or config.S3_BUCKET_NAME
    try:
        _client().head_object(Bucket=bucket, Key=key)
        return True
    except Exception:  # noqa: BLE001
        return False
