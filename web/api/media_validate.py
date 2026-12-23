"""Checks on untrusted media that run before any decoder.

Only file headers are parsed here, in plain Python: the magic bytes must
match the extension, and the dimensions declared by the header must be within
limits. Nothing in this module decodes pixel data.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from typing import BinaryIO

_MAX_HEADER_ITEMS = 4096


class InvalidMedia(ValueError):
    """The file is not acceptable media. ``status`` is the HTTP status to report."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Limits:
    max_file_bytes: int = 1024 * 1024 * 1024
    max_dimension: int = 16384
    max_pixels: int = 200_000_000

    @classmethod
    def from_env(cls) -> Limits:
        return cls(
            max_file_bytes=int(os.environ.get("CK_MEDIA_MAX_FILE_MB", "1024").strip()) * 1024 * 1024,
            max_dimension=int(os.environ.get("CK_MEDIA_MAX_DIMENSION", "16384").strip()),
            max_pixels=int(os.environ.get("CK_MEDIA_MAX_PIXELS", "200000000").strip()),
        )

    def check_dimensions(self, width: int, height: int) -> None:
        if width <= 0 or height <= 0:
            raise InvalidMedia("Media header declares an empty image")
        if width > self.max_dimension or height > self.max_dimension or width * height > self.max_pixels:
            raise InvalidMedia(f"Media dimensions {width}x{height} exceed the allowed maximum", 413)


def _read(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise InvalidMedia("Truncated media header")
    return data


def _png(stream: BinaryIO) -> list[tuple[int, int]]:
    head = _read(stream, 33)
    if head[8:16] != b"\x00\x00\x00\x0dIHDR":
        raise InvalidMedia("Malformed PNG header")
    return [struct.unpack(">II", head[16:24])]


def _jpeg(stream: BinaryIO) -> list[tuple[int, int]]:
    stream.seek(2)
    for _ in range(_MAX_HEADER_ITEMS):
        byte = _read(stream, 1)
        if byte != b"\xff":
            continue  # decoders skip stray bytes between segments
        while byte == b"\xff":
            byte = _read(stream, 1)
        marker = byte[0]
        if marker in (0x00, 0x01) or 0xD0 <= marker <= 0xD8:
            continue
        if marker in (0xD9, 0xDA):
            break
        length = struct.unpack(">H", _read(stream, 2))[0]
        if length < 2:
            raise InvalidMedia("Malformed JPEG header")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            _, height, width = struct.unpack(">BHH", _read(stream, 5))
            return [(width, height)]
        stream.seek(length - 2, os.SEEK_CUR)
    raise InvalidMedia("JPEG header has no frame size")


def _webp(stream: BinaryIO) -> list[tuple[int, int]]:
    head = _read(stream, 30)
    chunk = head[12:16]
    if chunk == b"VP8X":
        width = int.from_bytes(head[24:27], "little") + 1
        height = int.from_bytes(head[27:30], "little") + 1
    elif chunk == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
        width, height = (value & 0x3FFF for value in struct.unpack("<HH", head[26:30]))
    elif chunk == b"VP8L" and head[20] == 0x2F:
        bits = struct.unpack("<I", head[21:25])[0]
        width, height = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    else:
        raise InvalidMedia("Malformed WebP header")
    return [(width, height)]


def _tiff(stream: BinaryIO) -> list[tuple[int, int]]:
    head = _read(stream, 8)
    order = "<" if head[:2] == b"II" else ">"
    big = struct.unpack(order + "H", head[2:4])[0] == 43
    if big:
        offset = struct.unpack(order + "Q", _read(stream, 8))[0]
        count_fmt, entry_size, value_at = "Q", 20, 12
    else:
        offset = struct.unpack(order + "I", head[4:8])[0]
        count_fmt, entry_size, value_at = "H", 12, 8
    if offset >= os.fstat(stream.fileno()).st_size:
        raise InvalidMedia("Truncated media header")
    stream.seek(offset)
    count = struct.unpack(order + count_fmt, _read(stream, struct.calcsize(count_fmt)))[0]
    if count > _MAX_HEADER_ITEMS:
        raise InvalidMedia("Malformed TIFF header")
    tags: dict[int, int] = {}
    for _ in range(count):
        entry = _read(stream, entry_size)
        tag, kind = struct.unpack(order + "HH", entry[:4])
        fmt = {3: "H", 4: "I", 16: "Q"}.get(kind)
        if tag in (256, 257, 322, 323) and fmt:
            tags[tag] = struct.unpack(order + fmt, entry[value_at : value_at + struct.calcsize(fmt)])[0]
    if 256 not in tags or 257 not in tags:
        raise InvalidMedia("TIFF header has no image size")
    sizes = [(tags[256], tags[257])]
    if 322 in tags or 323 in tags:
        # Tile buffers are allocated from these, independently of the image size.
        sizes.append((tags.get(322, 0), tags.get(323, 0)))
    return sizes


def _exr_string(stream: BinaryIO) -> bytes:
    out = bytearray()
    while (byte := _read(stream, 1)) != b"\x00":
        out += byte
        if len(out) > 256:
            raise InvalidMedia("Malformed EXR header")
    return bytes(out)


def _exr(stream: BinaryIO) -> list[tuple[int, int]]:
    stream.seek(8)
    size = None
    for _ in range(_MAX_HEADER_ITEMS):
        name = _exr_string(stream)
        if not name:
            break
        kind = _exr_string(stream)
        length = struct.unpack("<I", _read(stream, 4))[0]
        if length > 16 * 1024 * 1024:
            raise InvalidMedia("Malformed EXR header")
        if name == b"dataWindow" and kind == b"box2i" and length == 16:
            xmin, ymin, xmax, ymax = struct.unpack("<iiii", _read(stream, 16))
            size = (xmax - xmin + 1, ymax - ymin + 1)
        else:
            _read(stream, length)
    else:
        raise InvalidMedia("Malformed EXR header")
    if size is None:
        raise InvalidMedia("EXR header has no data window")
    return [size]


def _bmp(stream: BinaryIO) -> list[tuple[int, int]]:
    head = _read(stream, 26)
    if struct.unpack("<I", head[14:18])[0] == 12:
        return [struct.unpack("<HH", head[18:22])]
    width, height = struct.unpack("<ii", head[18:26])
    return [(abs(width), abs(height))]


def _dpx(stream: BinaryIO) -> list[tuple[int, int]]:
    head = _read(stream, 780)
    order = ">" if head[:4] == b"SDPX" else "<"
    return [struct.unpack(order + "II", head[772:780])]


_TIFF_MAGIC = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")
_IMAGE_TYPES = {
    ".png": (lambda h: h.startswith(b"\x89PNG\r\n\x1a\n"), _png),
    ".jpg": (lambda h: h.startswith(b"\xff\xd8\xff"), _jpeg),
    ".jpeg": (lambda h: h.startswith(b"\xff\xd8\xff"), _jpeg),
    ".webp": (lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP", _webp),
    ".tif": (lambda h: h.startswith(_TIFF_MAGIC), _tiff),
    ".tiff": (lambda h: h.startswith(_TIFF_MAGIC), _tiff),
    ".exr": (lambda h: h.startswith(b"\x76\x2f\x31\x01"), _exr),
    ".bmp": (lambda h: h.startswith(b"BM"), _bmp),
    ".dpx": (lambda h: h[:4] in (b"SDPX", b"XPDS"), _dpx),
}


def image_size(path: str, limits: Limits, ext: str | None = None) -> tuple[int, int]:
    """Validate an image file from its header and return (width, height)."""
    ext = (ext or os.path.splitext(path)[1]).lower()
    if ext not in _IMAGE_TYPES:
        raise InvalidMedia("Unsupported image type")
    matches, parse = _IMAGE_TYPES[ext]
    try:
        with open(path, "rb") as stream:
            if os.fstat(stream.fileno()).st_size > limits.max_file_bytes:
                raise InvalidMedia("Media file is too large", 413)
            if not matches(stream.read(16)):
                raise InvalidMedia("File content does not match its extension")
            stream.seek(0)
            sizes = parse(stream)
    except (OSError, struct.error) as exc:
        raise InvalidMedia("Unreadable media file") from exc
    for width, height in sizes:
        limits.check_dimensions(width, height)
    return sizes[0]


def _is_iso_media(head: bytes) -> bool:
    return head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot")


def _is_mpegts(head: bytes) -> bool:
    return any(len(head) > at + 188 and head[at] == 0x47 and head[at + 188] == 0x47 for at in (0, 4))


# extension -> (content check, ffmpeg demuxer)
_VIDEO_TYPES = {
    ".mp4": (_is_iso_media, "mov"),
    ".mov": (_is_iso_media, "mov"),
    ".m4v": (_is_iso_media, "mov"),
    ".avi": (lambda h: h[:4] == b"RIFF" and h[8:12] == b"AVI ", "avi"),
    ".mkv": (lambda h: h.startswith(b"\x1a\x45\xdf\xa3"), "matroska"),
    ".webm": (lambda h: h.startswith(b"\x1a\x45\xdf\xa3"), "matroska"),
    # MXF allows a run-in of up to 64 KiB before the header partition key.
    ".mxf": (lambda h: b"\x06\x0e\x2b\x34\x02\x05\x01\x01" in h, "mxf"),
    ".ts": (_is_mpegts, "mpegts"),
    ".m2ts": (_is_mpegts, "mpegts"),
}


def video_format(path: str) -> str:
    """Check a video's magic bytes and return the only ffmpeg demuxer allowed for it."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in _VIDEO_TYPES:
        raise InvalidMedia("Unsupported video type")
    matches, demuxer = _VIDEO_TYPES[ext]
    try:
        with open(path, "rb") as stream:
            head = stream.read(65536 + 16)
    except OSError as exc:
        raise InvalidMedia("Unreadable media file") from exc
    if not matches(head):
        raise InvalidMedia("File content does not match its extension")
    return demuxer
