from __future__ import annotations

from pathlib import Path

from cloudrca_backend.api import create_app
from fastapi.testclient import TestClient


def test_api_serves_the_browser_console(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3"))

    home = client.get("/", follow_redirects=False)
    assert home.status_code in {302, 307} and home.headers["location"] == "/ui/"
    page = client.get("/ui/")
    assert page.status_code == 200 and "<title>CloudRCA Console</title>" in page.text
    for asset, marker in (("app.js", "async function renderIncident"), ("app.css", ".topbar"), ("sample.jsonl", "vm-worker-08")):
        response = client.get(f"/ui/{asset}")
        assert response.status_code == 200 and marker in response.text
    assert client.get("/healthz").json() == {"status": "ok"}
