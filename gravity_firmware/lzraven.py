# SPDX-License-Identifier: GPL-2.0-or-later
"""ctypes wrapper for liblzraven (clean-room Apple LZRAVEN / 0xD05 decoder).

On Linux, loads ``liblzraven.so.0`` (or ``liblzraven.so``), matching how
``gravity_firmware.img4`` loads ``liblzfse.so.1``. On macOS, uses
``liblzraven.dylib`` when explicitly provided (via ``LIBLZRAVEN_PATH`` or
installed in the dynamic linker search path) and otherwise falls back to the
system ``libcompression.dylib`` (``COMPRESSION_LZRAVEN = 0xD05``).
"""

import ctypes
import os
import struct
import sys

__all__ = [
    "LZRAVEN_MAGIC",
    "PBZM_MAGIC",
    "COMPRESSION_LZRAVEN",
    "is_lzraven_stream",
    "decode_lzraven",
    "decode_lzraven_prefix",
    "decode_pbzm_chunk",
]

LZRAVEN_MAGIC = b"\x2b\x00\xca\xec"
PBZM_MAGIC = b"pbzm"
COMPRESSION_LZRAVEN = 0xD05

_DEFAULT_INITIAL_CAP = 8 * 1024 * 1024
_MAX_AUTO_CAP = 128 * 1024 * 1024

_LIBLZRAVEN = None
_LIBLZRAVEN_PROBED = False
_LIBCOMPRESSION = None


def is_lzraven_stream(data):
    """Return True if ``data`` begins with the LZRAVEN stream magic (0xECCA002B)."""
    return len(data) >= 4 and bytes(data[:4]) == LZRAVEN_MAGIC


def _configure_liblzraven(lib):
    lib.lzraven_decode.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    lib.lzraven_decode.restype = ctypes.c_size_t

    lib.lzraven_decode_prefix.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    lib.lzraven_decode_prefix.restype = ctypes.c_size_t

    lib.lzraven_decode_pbzm_chunk.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_size_t,
    ]
    lib.lzraven_decode_pbzm_chunk.restype = ctypes.c_size_t
    return lib


def _load_liblzraven():
    global _LIBLZRAVEN, _LIBLZRAVEN_PROBED
    if _LIBLZRAVEN_PROBED:
        return _LIBLZRAVEN
    _LIBLZRAVEN_PROBED = True

    candidates = []
    override = os.environ.get("LIBLZRAVEN_PATH")
    if override:
        candidates.append(override)
    if sys.platform == "darwin":
        candidates.append("liblzraven.dylib")
    else:
        candidates.extend(("liblzraven.so.0", "liblzraven.so"))

    for name in candidates:
        try:
            _LIBLZRAVEN = _configure_liblzraven(ctypes.CDLL(name))
            return _LIBLZRAVEN
        except OSError:
            continue
    return None


def _load_darwin_libcompression():
    global _LIBCOMPRESSION
    if _LIBCOMPRESSION is not None:
        return _LIBCOMPRESSION
    lib = ctypes.CDLL("libcompression.dylib")
    lib.compression_decode_buffer.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    lib.compression_decode_buffer.restype = ctypes.c_size_t
    _LIBCOMPRESSION = lib
    return lib


def _decode_darwin_full(cdata, raw_size):
    lib = _load_darwin_libcompression()
    src = ctypes.create_string_buffer(cdata, len(cdata))
    if raw_size is not None and raw_size > 0:
        cap = raw_size
        dst = ctypes.create_string_buffer(cap)
        n = lib.compression_decode_buffer(dst, cap, src, len(cdata), None, COMPRESSION_LZRAVEN)
        if n == 0 or (raw_size and n != raw_size):
            raise RuntimeError(f"libcompression LZRAVEN decode failed (got {n}, expected {raw_size})")
        return dst.raw[:n]

    cap = max(_DEFAULT_INITIAL_CAP, len(cdata) * 4)
    while cap <= _MAX_AUTO_CAP:
        dst = ctypes.create_string_buffer(cap)
        n = lib.compression_decode_buffer(dst, cap, src, len(cdata), None, COMPRESSION_LZRAVEN)
        if 0 < n < cap:
            return dst.raw[:n]
        cap *= 2
    raise RuntimeError("libcompression LZRAVEN decode failed or exceeded buffer limit")


def _decode_darwin_prefix(cdata, max_length):
    """Decode leading complete LZRAVEN block(s) via macOS buffer-only libcompression."""
    if len(cdata) < 12 or not is_lzraven_stream(cdata):
        raise RuntimeError("Truncated or invalid LZRAVEN prefix")
    off = 8
    blocks = 0
    while off + 4 <= len(cdata):
        bhdr = struct.unpack_from("<I", cdata, off)[0]
        if bhdr == 0:
            return _decode_darwin_full(cdata[:off + 4], None)[:max_length]
        payload_size = bhdr >> 12
        if off + 4 + payload_size > len(cdata):
            break
        off += 4 + payload_size
        blocks += 1
        # One complete LZRAVEN block is up to 512 KiB; stop once we have enough
        # blocks to cover max_length (or all complete blocks present in cdata).
        if blocks * 512 * 1024 >= max_length:
            break
    if blocks == 0:
        raise RuntimeError("LZRAVEN prefix does not contain a complete block")
    synthetic = bytes(cdata[:off]) + b"\x00\x00\x00\x00"
    return _decode_darwin_full(synthetic, None)[:max_length]


def decode_lzraven(cdata, raw_size=None):
    """Decompress a complete LZRAVEN (0xD05) stream."""
    if not cdata:
        return b""
    lib = _load_liblzraven()
    if lib is not None:
        src = ctypes.create_string_buffer(cdata, len(cdata))
        if raw_size is not None and raw_size > 0:
            dst = ctypes.create_string_buffer(raw_size)
            n = lib.lzraven_decode(dst, raw_size, src, len(cdata))
            if n == 0 and len(cdata) != 12:
                raise RuntimeError(f"liblzraven decode failed for {len(cdata)}-byte stream")
            if n != raw_size:
                raise RuntimeError(f"liblzraven decode size mismatch (got {n}, expected {raw_size})")
            return dst.raw[:n]
        cap = max(_DEFAULT_INITIAL_CAP, len(cdata) * 4)
        while cap <= _MAX_AUTO_CAP:
            dst = ctypes.create_string_buffer(cap)
            n = lib.lzraven_decode(dst, cap, src, len(cdata))
            if n > 0 or len(cdata) == 12:
                return dst.raw[:n]
            cap *= 2
        raise RuntimeError(f"liblzraven decode failed for {len(cdata)}-byte stream")

    if sys.platform == "darwin":
        return _decode_darwin_full(cdata, raw_size)

    raise RuntimeError(
        "liblzraven.so.0 not found; install the liblzraven package to decompress "
        "macOS 27+ pbzm/LZRAVEN OTA payloads"
    )


def decode_lzraven_prefix(cdata, max_length=262144):
    """Decompress up to ``max_length`` leading bytes from a (possibly truncated) LZRAVEN stream."""
    if not cdata or max_length <= 0:
        return b""
    lib = _load_liblzraven()
    if lib is not None:
        src = ctypes.create_string_buffer(cdata, len(cdata))
        dst = ctypes.create_string_buffer(max_length)
        n = lib.lzraven_decode_prefix(dst, max_length, src, len(cdata))
        if n == 0:
            raise RuntimeError(f"liblzraven prefix decode failed for {len(cdata)}-byte prefix")
        return dst.raw[:n]

    if sys.platform == "darwin":
        return _decode_darwin_prefix(cdata, max_length)

    raise RuntimeError(
        "liblzraven.so.0 not found; install the liblzraven package to decompress "
        "macOS 27+ pbzm/LZRAVEN OTA payloads"
    )


def decode_pbzm_chunk(raw, expected_unc=None):
    """Decompress a single pbzm chunk payload (LZRAVEN or stored raw)."""
    if expected_unc is not None and expected_unc > 0 and len(raw) == expected_unc:
        return raw
    if is_lzraven_stream(raw):
        return decode_lzraven(raw, raw_size=expected_unc)
    return raw
