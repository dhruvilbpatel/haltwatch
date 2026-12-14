"""Serving the built dashboard from the same origin as the API.

The router answers API paths. A GET or HEAD it doesn't match reaches this module through
the 404 handler, so API routes, their 405s and their JSON errors never change.
"""

from pathlib import Path

from starlette.responses import FileResponse, Response

API_PREFIXES = ("/api/", "/v1/", "/docs/", "/healthz/", "/readyz/")
API_PATHS = frozenset({"/api", "/v1", "/docs", "/healthz", "/readyz", "/openapi.json"})

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    ),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}
INDEX_HEADERS = {"Cache-Control": "no-cache", **SECURITY_HEADERS}
ASSET_HEADERS = {
    "Cache-Control": "public, max-age=31536000, immutable",
    "X-Content-Type-Options": "nosniff",
}
FILE_HEADERS = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}


def is_api_path(path: str) -> bool:
    return path in API_PATHS or path.startswith(API_PREFIXES)


class Dashboard:
    def __init__(self, dist: Path) -> None:
        self.root = dist.resolve()
        self.index = self.root / "index.html"

    @property
    def built(self) -> bool:
        return self.index.is_file()

    def response(self, path: str) -> Response | None:
        """A file from dist, else index.html for client routes; None means a plain 404."""
        if is_api_path(path):
            return None
        relative = path.lstrip("/")
        if relative:
            file = self._file(relative)
            if file is not None and file != self.index:
                under_assets = file.is_relative_to(self.root / "assets")
                return FileResponse(file, headers=ASSET_HEADERS if under_assets else FILE_HEADERS)
            if file is None and (
                relative.startswith("assets/") or self._resolves_under_assets(relative)
            ):
                return None  # a missing bundle must fail loudly, not load index.html
        if not self.built:
            return None
        return FileResponse(self.index, headers=INDEX_HEADERS)

    def _resolves_under_assets(self, relative: str) -> bool:
        try:
            return (self.root / relative).resolve().is_relative_to(self.root / "assets")
        except (OSError, ValueError):
            return True

    def _file(self, relative: str) -> Path | None:
        try:
            candidate = (self.root / relative).resolve()
        except (OSError, ValueError):  # ValueError: an embedded NUL byte
            return None
        if not candidate.is_relative_to(self.root) or not candidate.is_file():
            return None
        return candidate
