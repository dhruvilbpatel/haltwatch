"""Reading request bodies with a size cap, before and after gzip decompression."""

import zlib

from starlette.requests import Request

from haltwatch_server.errors import AppError, PayloadTooLargeError, UnsupportedMediaTypeError

MAX_BODY_BYTES = 5 * 1024 * 1024
GZIP_WBITS = 16 + zlib.MAX_WBITS


async def read_body(request: Request, limit: int = MAX_BODY_BYTES) -> bytes:
    """The request body, gunzipped if needed. More than `limit` bytes either way is a 413."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise PayloadTooLargeError()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise PayloadTooLargeError()
        chunks.append(chunk)
    raw = b"".join(chunks)

    encoding = request.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        return raw
    if encoding != "gzip":
        raise UnsupportedMediaTypeError("Only gzip content encoding is supported")
    decompressor = zlib.decompressobj(wbits=GZIP_WBITS)
    try:
        body = decompressor.decompress(raw, limit + 1)
    except zlib.error as exc:
        raise AppError("Body is not valid gzip") from exc
    if len(body) > limit or decompressor.unconsumed_tail:
        raise PayloadTooLargeError()
    return body
