"""Bounded gzip decompression helpers."""

import zlib

DEFAULT_MAX_DECOMPRESSED_BYTES = 16 * 1024 * 1024  # 16 MiB
_CHUNK_SIZE = 65536


class DecompressionLimitError(ValueError):
    """Raised when a gzip payload exceeds compressed or decompressed byte caps."""


def bounded_gunzip(
    data: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
    max_compressed_bytes: int | None = None,
) -> bytes:
    """Decompress a single- or multi-member gzip stream with strict byte caps.

    Raises:
        DecompressionLimitError: If compressed or decompressed size exceeds its cap.
        EOFError: If the payload is empty or truncated before end-of-stream.
        zlib.error: If the gzip stream is malformed.
    """
    if max_compressed_bytes is not None and len(data) > max_compressed_bytes:
        raise DecompressionLimitError(
            f"Compressed gzip payload ({len(data)} bytes) exceeds the {max_compressed_bytes} byte cap."
        )
    if not data:
        raise EOFError("Empty gzip payload")

    out = bytearray()
    view = memoryview(data)
    pos = 0
    total_len = len(data)

    while pos < total_len:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        while not decomp.eof:
            if pos >= total_len:
                break
            chunk = view[pos : pos + _CHUNK_SIZE]
            pos += len(chunk)
            remaining = max_bytes - len(out)
            piece = decomp.decompress(chunk, remaining + 1)
            out.extend(piece)
            if len(out) > max_bytes or decomp.unconsumed_tail:
                raise DecompressionLimitError(f"Decompressed gzip payload exceeds the {max_bytes} byte cap.")

        if not decomp.eof:
            tail = decomp.flush((max_bytes - len(out)) + 1)
            out.extend(tail)
            if len(out) > max_bytes:
                raise DecompressionLimitError(f"Decompressed gzip payload exceeds the {max_bytes} byte cap.")
            if not decomp.eof:
                raise EOFError("Compressed file ended before the end-of-stream marker was reached")

        if decomp.unused_data:
            pos -= len(decomp.unused_data)

        # Skip trailing NUL padding between/after members, matching stdlib gzip.
        while pos < total_len and view[pos] == 0:
            pos += 1

    return bytes(out)
