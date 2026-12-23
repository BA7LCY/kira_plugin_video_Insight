"""Name cached media files and detect file extensions.

Adapted from the upstream parser utility.  The original imported AstrBot's
media_utils for MIME sniffing; this version keeps the small amount of detection
needed by the parser downloaders local to the plugin.
"""

from __future__ import annotations

from hashlib import md5
from mimetypes import guess_extension
from pathlib import Path
from urllib.parse import urlparse

# Extensions used by downloads when the URL has no useful suffix.
MEDIA_MIME_EXTENSIONS: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/avif": ".avif",
    "image/heic": ".heic",
    "image/svg+xml": ".svg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/flac": ".flac",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
    "audio/amr": ".amr",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
}


def generate_file_name(url: str, default_suffix: str = "") -> str:
    """Generate a stable file name for a download.

    Args:
        url: Resource URL, including any query parameters.
        default_suffix: File suffix to use when the URL path has none.

    Returns:
        The hashed URL followed by the selected suffix.
    """
    suffix = Path(urlparse(url).path).suffix or default_suffix
    url_hash = md5(url.encode()).hexdigest()[:16]
    return f"{url_hash}{suffix}"


def detect_image_mime_type(header: bytes) -> str | None:
    """Return the image MIME type implied by the file header, if known."""
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.startswith(b"BM"):
        return "image/bmp"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand in {b"avif", b"avis"}:
            return "image/avif"
        if brand in {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"}:
            return "image/heic"
    return None


def detect_audio_mime_type(header: bytes) -> str:
    """Return the audio MIME type implied by the file header, or an empty string."""
    if header.startswith(b"ID3"):
        return "audio/mpeg"
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0:
        # MP3 frame sync; other codecs can use the same prefix, so keep this
        # fallback conservative.
        return "audio/mpeg"
    if header.startswith(b"fLaC"):
        return "audio/flac"
    if header.startswith(b"OggS"):
        return "audio/ogg"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "audio/wav"
    if header.startswith(b"#!AMR"):
        return "audio/amr"
    if len(header) >= 12 and header[4:8] == b"ftyp" and header[8:12] in {
        b"M4A ",
        b"M4B ",
    }:
        return "audio/mp4"
    if header.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in header[:64].lower():
        return "audio/webm"
    return ""


def detect_file_suffix(path: Path, *, content_type: str | None = None) -> str | None:
    """Infer a file extension from the payload header and HTTP metadata.

    Args:
        path: Local file to inspect.
        content_type: Content-Type supplied by the HTTP response, if available.

    Returns:
        A file extension with its leading dot, or None if the format is unknown.
    """
    try:
        with path.open("rb") as file:
            header = file.read(64)
    except OSError:
        header = b""

    if header.startswith(b"%PDF-"):
        return ".pdf"
    if header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand in {b"M4A ", b"M4B "}:
            return ".m4a"
        if brand == b"qt  ":
            return ".mov"
        if (content_type or "").partition(";")[0].strip().lower() == "audio/mp4":
            return ".m4a"
        if brand.startswith((b"iso", b"mp4")) or brand in {b"avc1", b"M4V ", b"MSNV"}:
            return ".mp4"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        if b"webm" in header:
            return ".webm"
        if b"matroska" in header:
            return ".mkv"

    mime = detect_image_mime_type(header)
    if mime is None:
        audio_mime = detect_audio_mime_type(header)
        # MP4 and Ogg containers can carry video as well as audio.
        if audio_mime not in {"", "audio/mp4", "audio/ogg"}:
            mime = audio_mime
    if mime is None:
        mime = (content_type or "").partition(";")[0].strip().lower()
    if mime in {"", "application/octet-stream", "binary/octet-stream"}:
        return None
    if mime == "audio/mp4":
        return ".m4a"
    return MEDIA_MIME_EXTENSIONS.get(mime) or guess_extension(mime)
