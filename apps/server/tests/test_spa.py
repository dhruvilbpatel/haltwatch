from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.app import create_app
from haltwatch_server.api.deps import get_db
from haltwatch_server.api.spa import Dashboard
from haltwatch_server.config import Settings

INDEX = "<!doctype html><title>Haltwatch</title><div id=root></div>"
SECRET = "top secret outside dist"


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(INDEX)
    (root / "assets" / "app-abc123.js").write_text("console.log('app')")
    (root / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    (tmp_path / "secret.txt").write_text(SECRET)
    return root


async def make_client(
    settings: Settings, db: AsyncSession, dist: Path | None
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings.model_copy(update={"dashboard_dist": dist}))

    async def override_db() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest.fixture
async def spa(settings: Settings, db: AsyncSession, dist: Path) -> AsyncIterator[httpx.AsyncClient]:
    async for client in make_client(settings, db, dist):
        yield client


async def test_root_serves_index_with_security_headers(spa: httpx.AsyncClient) -> None:
    response = await spa.get("/")
    assert response.status_code == 200
    assert response.text == INDEX
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "same-origin"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-request-id"]


async def test_client_routes_get_index(spa: httpx.AsyncClient) -> None:
    for path in ("/login", "/w/0190a000-0000-7000-8000-000000000001/runs", "/org/members"):
        response = await spa.get(path)
        assert response.status_code == 200, path
        assert response.text == INDEX


async def test_assets_are_cached_forever(spa: httpx.AsyncClient) -> None:
    response = await spa.get("/assets/app-abc123.js")
    assert response.status_code == 200
    assert response.text == "console.log('app')"
    assert response.headers["content-type"].startswith(
        ("text/javascript", "application/javascript")
    )
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


async def test_a_missing_asset_is_a_json_404_not_index(spa: httpx.AsyncClient) -> None:
    response = await spa.get("/assets/app-gone.js")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_other_top_level_files_are_served(spa: httpx.AsyncClient) -> None:
    response = await spa.get("/favicon.svg")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"


async def test_api_paths_keep_their_json_errors(spa: httpx.AsyncClient) -> None:
    for path in ("/api/nope", "/api", "/v1/nope", "/docs/nope", "/readyz/x"):
        response = await spa.get(path)
        assert response.status_code == 404, path
        assert response.json()["error"]["code"] == "not_found", path
    wrong_method = await spa.get("/api/auth/login")  # a POST-only route
    assert wrong_method.status_code == 405
    assert (await spa.get("/healthz")).json() == {"status": "ok"}


async def test_head_works_and_other_methods_never_get_index(spa: httpx.AsyncClient) -> None:
    head = await spa.head("/w/x/agents")
    assert head.status_code == 200
    assert head.content == b""
    post = await spa.post("/w/x/agents", json={})
    assert post.status_code in (404, 405)
    assert post.json()["error"]


async def test_encoded_traversal_never_leaks_a_file(spa: httpx.AsyncClient) -> None:
    for path in (
        "/assets/%2e%2e/%2e%2e/secret.txt",
        "/%2e%2e/secret.txt",
        "/assets/..%2f..%2fsecret.txt",
    ):
        response = await spa.get(path)
        assert SECRET not in response.text, path
        assert response.status_code in (200, 404), path


def test_dashboard_refuses_paths_outside_dist(dist: Path) -> None:
    dashboard = Dashboard(dist)
    assert dashboard.response("/assets/../../secret.txt") is None
    outside = dashboard.response("/../secret.txt")
    assert outside is not None and Path(outside.path).name == "index.html"  # type: ignore[attr-defined]
    assert dashboard.response("/assets/a\x00b.js") is None


def test_dashboard_refuses_symlinks_out_of_dist(dist: Path) -> None:
    try:
        (dist / "assets" / "link.txt").symlink_to(dist.parent / "secret.txt")
    except OSError:  # Windows without Developer Mode or admin rights
        pytest.skip("this account can't create symlinks")
    assert Dashboard(dist).response("/assets/link.txt") is None


async def test_without_a_dashboard_root_says_not_built(
    settings: Settings, db: AsyncSession
) -> None:
    async for client in make_client(settings, db, None):
        root = await client.get("/")
        assert root.status_code == 404
        assert root.json()["error"]["message"] == "Dashboard not built"
        other = await client.get("/nope")
        assert other.status_code == 404
        assert other.json()["error"]["message"] == "Not Found"


async def test_a_dist_without_index_says_not_built(
    settings: Settings, db: AsyncSession, tmp_path: Path
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    async for client in make_client(settings, db, empty):
        assert (await client.get("/")).json()["error"]["message"] == "Dashboard not built"
        assert (await client.get("/w/x")).status_code == 404


async def test_dot_segments_get_headers_of_the_resolved_file(spa: httpx.AsyncClient) -> None:
    for path in ("/x/..%2findex.html", "/assets/..%2findex.html"):
        response = await spa.get(path)
        assert response.text == INDEX, path
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"], path
        assert response.headers["x-frame-options"] == "DENY", path
        assert "immutable" not in response.headers["cache-control"], path
    favicon = await spa.get("/assets/..%2ffavicon.svg")
    assert favicon.status_code == 200
    assert favicon.headers["cache-control"] == "no-cache"


def test_dashboard_headers_follow_the_resolved_path(dist: Path) -> None:
    dashboard = Dashboard(dist)
    for path in ("/x/../index.html", "/assets/../index.html", "/index.html"):
        response = dashboard.response(path)
        assert response is not None
        assert response.headers["x-frame-options"] == "DENY", path
        assert "immutable" not in response.headers["cache-control"], path
    other = dashboard.response("/assets/../favicon.svg")
    assert other is not None and "immutable" not in other.headers["cache-control"]
