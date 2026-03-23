import os
from types import SimpleNamespace

os.environ.setdefault("VDI_FAKE_BROWSER", "true")
os.environ.setdefault("VDI_REQUIRE_AUTH", "false")
os.environ.setdefault("VDI_REQUIRE_VPN", "false")
os.environ.setdefault("VDI_WORKSPACE_PATH", "/tmp/vdi-workspace")

from pathlib import Path

import pytest
from fastapi.testclient import TestClient  # noqa: E402

from src.main import app  # noqa: E402
from src.browser import PlaywrightBrowserRunner  # noqa: E402
from src.models import DownloadRequest  # noqa: E402


def test_browse_fake_runner():
    with TestClient(app) as client:
        resp = client.post(
            "/tasks/browse",
            json={
                "person_id": "person-1",
                "url": "https://example.com",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["telemetry"]["url"] == "https://example.com"


def test_download_fake_runner_creates_artifact():
    with TestClient(app) as client:
        resp = client.post(
            "/tasks/download",
            json={
                "person_id": "person-2",
                "url": "https://example.com/file",
                "filename": "file.txt",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["artifacts"], "expected artifact path"


def test_domain_allowlist_blocks_request():
    os.environ["VDI_DOMAIN_ALLOWLIST"] = "example.com"
    os.environ.pop("VDI_DOMAIN_DENYLIST", None)
    with TestClient(app) as client:
        resp = client.post(
            "/tasks/browse",
            json={
                "person_id": "person-3",
                "url": "https://not-example.com",
            },
        )
        assert resp.status_code == 403


def test_domain_denylist_blocks_request():
    os.environ.pop("VDI_DOMAIN_ALLOWLIST", None)
    os.environ["VDI_DOMAIN_DENYLIST"] = "example.com"
    with TestClient(app) as client:
        resp = client.post(
            "/tasks/browse",
            json={
                "person_id": "person-4",
                "url": "https://example.com",
            },
        )
        assert resp.status_code == 403


def test_domain_wildcard_allows_subdomain():
    os.environ["VDI_DOMAIN_ALLOWLIST"] = "*.example.com"
    os.environ.pop("VDI_DOMAIN_DENYLIST", None)
    with TestClient(app) as client:
        resp = client.post(
            "/tasks/browse",
            json={
                "person_id": "person-5",
                "url": "https://sub.example.com",
            },
        )
        assert resp.status_code == 200


def test_workspace_cleanup_removes_session_workspace_and_clears_artifacts():
    os.environ.pop("VDI_DOMAIN_ALLOWLIST", None)
    os.environ.pop("VDI_DOMAIN_DENYLIST", None)
    os.environ["VDI_CLEAN_WORKSPACE"] = "true"
    session_id = "session-clean-1"
    workspace = Path(os.environ["VDI_WORKSPACE_PATH"]) / "person-6" / session_id
    if workspace.exists():
        # Best-effort cleanup from prior runs.
        for _ in range(2):
            try:
                import shutil

                shutil.rmtree(workspace, ignore_errors=True)
            except Exception:
                pass
    with TestClient(app) as client:
        resp = client.post(
            "/tasks/download",
            json={
                "person_id": "person-6",
                "session_id": session_id,
                "url": "https://example.com/file",
                "filename": "file.txt",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["artifacts"] == []
        assert body["telemetry"]["workspace_cleaned"] == "true"
    assert not workspace.exists()


def test_download_emits_renderer_telemetry(monkeypatch):
    events = []

    async def fake_emit(event):
        events.append(event)

    monkeypatch.setattr("src.main._emit_renderer_telemetry", fake_emit)

    with TestClient(app) as client:
        resp = client.post(
            "/tasks/download",
            json={
                "person_id": "person-telemetry",
                "session_id": "session-telemetry",
                "url": "https://example.com/file",
                "filename": "file.txt",
            },
        )

    assert resp.status_code == 200
    assert len(events) == 2
    assert events[0]["action"] == "download"
    assert events[0]["status"] == "started"
    assert events[1]["action"] == "download"
    assert events[1]["status"] == "ok"
    assert events[1]["file_ids"] == ["file.txt"]


@pytest.mark.asyncio
async def test_playwright_context_uses_sync_timeout_setters(monkeypatch, tmp_path):
    calls = {}

    class DummyTracing:
        async def start(self, screenshots: bool, snapshots: bool):
            calls["tracing"] = (screenshots, snapshots)

    class DummyContext:
        def __init__(self):
            self.tracing = DummyTracing()

        def set_default_timeout(self, timeout: int):
            calls["default_timeout"] = timeout

        def set_default_navigation_timeout(self, timeout: int):
            calls["nav_timeout"] = timeout

    class DummyBrowser:
        async def new_context(self, **kwargs):
            calls["context_kwargs"] = kwargs
            return DummyContext()

    runner = PlaywrightBrowserRunner()

    async def fake_ensure_browser():
        return DummyBrowser()

    monkeypatch.setattr(runner, "_ensure_browser", fake_ensure_browser)

    request = SimpleNamespace(headers={})
    context = await runner._context(request, tmp_path)

    assert isinstance(context, DummyContext)
    assert calls["default_timeout"] > 0
    assert calls["nav_timeout"] == calls["default_timeout"]


@pytest.mark.asyncio
async def test_playwright_download_can_fall_back_to_direct_http(monkeypatch, tmp_path):
    class DummyResponse:
        content = b"artifact-body"

        def raise_for_status(self):
            return None

    class DummyClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            assert url == "https://example.com/file.txt"
            assert headers == {"X-Test": "1"}
            return DummyResponse()

    monkeypatch.setattr("src.browser.httpx.AsyncClient", lambda **kwargs: DummyClient())

    runner = PlaywrightBrowserRunner()
    result = await runner.download(
        DownloadRequest(
            person_id="person-7",
            url="https://example.com/file.txt",
            filename="file.txt",
            headers={"X-Test": "1"},
        ),
        tmp_path,
    )

    assert result.status == "ok"
    assert result.detail == "direct-download"
    assert result.telemetry["download_mode"] == "http"
    assert len(result.artifacts) == 1
    assert Path(result.artifacts[0]).read_text() == "artifact-body"
