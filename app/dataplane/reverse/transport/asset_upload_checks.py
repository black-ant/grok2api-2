"""Upload validation, size limits and upstream response parsing."""

import asyncio
import base64
import binascii
import ipaddress
import mimetypes
import re
import socket
from urllib.parse import urlparse
import orjson
from curl_cffi import CurlMime
from app.platform.config.snapshot import get_config
from app.platform.errors import UpstreamError, ValidationError




_DEFAULT_INPUT_MAX_BYTES = 20 * 1024 * 1024

_FILENAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

def _input_max_bytes() -> int:
    configured_mb = get_config("asset.input_max_mb", 20)
    try:
        megabytes = max(1, int(configured_mb))
    except (TypeError, ValueError):
        megabytes = _DEFAULT_INPUT_MAX_BYTES // (1024 * 1024)
    return megabytes * 1024 * 1024

def _validate_mime(
    mime: str,
    filename: str,
    allowed_mime_prefixes: tuple[str, ...] | None,
) -> str:
    normalized = (mime or "application/octet-stream").split(";", 1)[0].strip().lower()
    if normalized in {"", "application/octet-stream"}:
        guessed = _mime_from_name(filename, "")
        if guessed:
            normalized = guessed
    if not allowed_mime_prefixes:
        return normalized

    if any(normalized.startswith(prefix.lower()) for prefix in allowed_mime_prefixes):
        return normalized

    allowed = ", ".join(allowed_mime_prefixes)
    raise ValidationError(
        f"Input file must use one of these MIME families: {allowed}",
        param="content",
    )
def _validate_decoded_size(size: int) -> None:
    max_bytes = _input_max_bytes()
    if size > max_bytes:
        limit_mb = max_bytes // (1024 * 1024)
        raise ValidationError(
            f"Input file exceeds the {limit_mb} MB limit",
            param="content",
        )
def _validate_public_host(host: str) -> None:
    normalized = host.rstrip(".").lower()
    if (
        normalized in {"localhost", "localhost.localdomain"}
        or normalized.endswith((".localhost", ".local", ".internal"))
    ):
        raise ValidationError("Input URL must resolve to a public host", param="content")

    try:
        addresses = [ipaddress.ip_address(normalized)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(normalized, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValidationError(
                "Input URL host could not be resolved",
                param="content",
            ) from exc
        addresses = []
        for info in infos:
            try:
                addresses.append(ipaddress.ip_address(info[4][0]))
            except (IndexError, ValueError):
                continue

    if not addresses or any(not address.is_global for address in addresses):
        raise ValidationError("Input URL must resolve to a public host", param="content")
async def _validate_remote_url(value: str) -> None:
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValidationError("File input must be an HTTP(S) URL or data URI", param="content")
    if parsed.username or parsed.password:
        raise ValidationError("Input URL credentials are not supported", param="content")
    await asyncio.to_thread(_validate_public_host, parsed.hostname)
async def _read_limited_response(response, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_content():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            raise ValidationError(
                f"Input file exceeds the {limit_mb} MB limit",
                param="content",
            )
        chunks.append(chunk)
    return b"".join(chunks)
def _mime_from_name(filename: str, fallback: str = "application/octet-stream") -> str:
    mime, _ = mimetypes.guess_type(filename)
    return mime or fallback
def parse_data_uri(data_uri: str) -> tuple[str, str, str]:
    """Split a data URI into (filename, base64_content, mime_type).

    Raises ``ValidationError`` on invalid input.
    """
    if not data_uri.startswith("data:"):
        raise ValidationError("File input must be a URL or data URI", param="content")

    try:
        header, b64 = data_uri.split(",", 1)
    except ValueError:
        raise ValidationError("Malformed data URI: missing comma separator", param="content")

    if ";base64" not in header:
        raise ValidationError("Data URI must be base64-encoded", param="content")

    mime = header[5:].split(";", 1)[0].strip() or "application/octet-stream"
    b64  = re.sub(r"\s+", "", b64)
    if not b64:
        raise ValidationError("Data URI has empty payload", param="content")

    try:
        decoded_size = len(base64.b64decode(b64, validate=True))
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValidationError("Data URI payload is not valid base64", param="content") from exc
    _validate_decoded_size(decoded_size)

    ext  = mime.split("/")[-1] if "/" in mime else "bin"
    return f"file.{ext}", b64, mime
def _is_challenge_403(exc: UpstreamError) -> bool:
    """Tell a browser-session challenge apart from a policy rejection.

    grok.com answers an unusable browser session with 403 before the
    application layer is built: the body is empty or a Cloudflare HTML page.
    Structured JSON 403s are policy decisions and must not be replayed.
    """
    if exc.status != 403:
        return False
    body = str(exc.details.get("body") or "").strip()
    if not body:
        return True
    head = body[:400].lower()
    return body.startswith("<") or "just a moment" in head or "<html" in head
def _safe_filename(filename: str) -> str:
    cleaned = _FILENAME_CONTROL_RE.sub("_", filename or "").strip()
    return cleaned or "upload.bin"
def _build_upload_form(
    filename:    str,
    mime:        str,
    raw:         bytes,
    file_source: str | None,
) -> CurlMime:
    form = CurlMime()
    form.addpart(
        name         = "file",
        content_type = mime,
        filename     = _safe_filename(filename),
        data         = raw,
    )
    if file_source:
        form.addpart(name="file_source", data=file_source.encode("utf-8"))
    return form
def _terminal_error_text(terminal: object) -> str:
    """Flatten a v2 terminal error into one readable line."""
    if isinstance(terminal, dict):
        for key in ("message", "error", "code", "reason"):
            value = str(terminal.get(key) or "").strip()
            if value:
                return value[:160]
        return ""
    if isinstance(terminal, str):
        return terminal.strip()[:160]
    return ""
def _parse_upload_response(body_bytes: bytes) -> tuple[str, str]:
    """Return ``(file_id, file_uri)`` from an upload-file-v2 response.

    A 2xx status only means the gateway accepted the request; the body still has
    to carry a file reference. Every other shape is reported as a 502 so the
    client sees a failed upload instead of a successful response with an error
    object inside.
    """
    try:
        result = orjson.loads(body_bytes)
    except orjson.JSONDecodeError as exc:
        raise UpstreamError(
            "Asset upload response was not valid JSON",
            status = 502,
            body   = body_bytes.decode("utf-8", "replace")[:300],
        ) from exc
    if not isinstance(result, dict):
        raise UpstreamError("Asset upload response was not an object", status=502)

    terminal = result.get("terminalError")
    if terminal not in (None, "", False, 0, {}, []):
        reason = _terminal_error_text(terminal)
        raise UpstreamError(
            f"Asset upload was rejected upstream: {reason}" if reason
            else "Asset upload was rejected upstream",
            status = 502,
            body   = orjson.dumps(terminal).decode("utf-8", "replace")[:300],
        )

    metadata = result.get("fileMetadata")
    if not isinstance(metadata, dict):
        metadata = {}
    # fileMetadataId is what image-edit needs; chat also accepts the upload task
    # id when the metadata record is still being built asynchronously.
    file_id = (
        str(metadata.get("fileMetadataId") or "")
        or str(metadata.get("fileId") or "")
        or str(result.get("uploadId") or "")
        or str(result.get("fileMetadataId") or "")
    )
    file_uri = str(metadata.get("fileUri") or result.get("fileUri") or "")
    if not file_id and not file_uri:
        raise UpstreamError("Asset upload returned no file reference", status=502)
    return file_id, file_uri
