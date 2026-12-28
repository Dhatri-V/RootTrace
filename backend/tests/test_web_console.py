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
    script = client.get("/ui/app.js").text
    assert 'p.dataset_id ? \'<button class="btn" id="replay">Replay analysis</button>\' : ""' in script
    assert 'api(`/datasets/${encodeURIComponent(datasetId)}/analysis`, { method: "POST" })' in script
    assert 'filename: "Replay of " + title' in script
    assert 'location.hash = "#/analyze";' in script and "poll();" in script
    assert 'data-fix-execute="${index}"' in script and 'data-fix-approval="${index}"' in script
    assert 'api(`${path}/approval`' in script and 'api(`${path}/execute`' in script
    assert "Recovered" in script and "Not recovered" in script
    assert client.get("/healthz").json() == {"status": "ok"}
