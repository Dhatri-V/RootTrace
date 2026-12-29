from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from cloudrca_backend.api import JobRepository, create_app
from cloudrca_backend.pipeline import RcaPipeline
from cloudrca_backend.routing import load_routing_config
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
ROUTING_PATH = ROOT / "config" / "routing" / "aiops2025.yaml"
SAMPLE_PATH = ROOT / "backend" / "src" / "cloudrca_backend" / "web" / "sample.jsonl"


def test_api_serves_the_browser_console(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3"))

    home = client.get("/", follow_redirects=False)
    assert home.status_code in {302, 307} and home.headers["location"] == "/app/"
    page = client.get("/app/")
    assert page.status_code == 200 and '<div id="root">' in page.text and page.headers["cache-control"] == "no-cache"
    for asset, marker in (("app.js", "Roll back "), ("app.css", ".trace")):
        assert marker in client.get(f"/app/{asset}").text
    page = client.get("/ui/")
    assert page.status_code == 200 and "<title>RootTrace Console</title>" in page.text
    for asset, marker in (("app.js", "async function renderIncident"), ("app.css", ".topbar"), ("sample.jsonl", "vm-worker-08")):
        response = client.get(f"/ui/{asset}")
        assert response.status_code == 200 and marker in response.text
    script = client.get("/ui/app.js").text
    assert 'p.dataset_id ? \'<button class="btn" id="replay">Replay analysis</button>\' : ""' in script
    assert 'api(`/datasets/${encodeURIComponent(datasetId)}/analysis`, { method: "POST" })' in script
    assert 'filename: "Replay of " + title' in script
    assert 'location.hash = "#/analyze";' in script and "poll();" in script
    assert 'id="critical-alert"' in page.text
    for asset, marker in (("app.js", "cloudrca-acknowledged-incidents"), ("app.js", "AudioContext"),
                          ("app.js", "Frozen until the critical incident is acknowledged"), ("app.css", ".critical-banner")):
        assert marker in client.get(f"/ui/{asset}").text
    assert client.get("/healthz").json() == {"status": "ok"}


def test_no_console_function_replaces_another(tmp_path: Path) -> None:
    script = TestClient(create_app(tmp_path / "jobs.sqlite3")).get("/ui/app.js").text
    names = re.findall(r"^(?:async )?function (\w+)", script, re.MULTILINE)
    assert len(names) > 40 and len(names) == len(set(names)), sorted(name for name in set(names) if names.count(name) > 1)


def test_browsers_recheck_the_console_so_an_update_shows_at_once(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3"))
    for path in ("/ui/", "/ui/app.js", "/ui/app.css"):
        response = client.get(path)
        assert response.headers["cache-control"] == "no-cache"
        unchanged = client.get(path, headers={"If-None-Match": response.headers["etag"]})
        assert unchanged.status_code == 304 and unchanged.headers["cache-control"] == "no-cache"


def test_saved_example_is_complete_labelled_and_needs_no_ai(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3"))
    example = json.loads(client.get("/ui/example.json").text)
    incident, artifacts = example["incident"], example["artifacts"]
    assert incident["payload"]["analysis_outcome"] == "rca_reported" and example["analyzed_at"]
    report = next(a["payload"] for a in artifacts if a["kind"] == "report")
    assert report["incident_id"] == incident["payload"]["incident_id"] and report["runtime"]["model"]
    event_ids = {a["payload"]["event_id"] for a in artifacts if a["kind"] == "event"}
    assert set(incident["payload"]["event_ids"]) <= event_ids
    script = client.get("/ui/app.js").text
    assert "Saved example, not a live analysis" in script and 'href="#/incidents/example"' in script
    assert "tidy(x?.statement ?? x)" in script  # VM findings store symptoms as objects, database findings as text
    assert client.get("/api/v1/incidents").json()["total"] == 0  # viewing it never adds a fake incident


def test_failure_graph_tab_can_draw_the_saved_example(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3"))
    script = client.get("/ui/app.js").text
    assert 'aria-label="Failure map"' in script and "Play the failure" in script and "const GRAPH_MAX_EDGES = 30;" in script
    artifacts = client.get("/ui/example.json").json()["artifacts"]
    graph = next(a["payload"] for a in artifacts if a["kind"] == "graph")
    report = next(a["payload"] for a in artifacts if a["kind"] == "report")
    drawn = {node["event_id"] for node in graph["nodes"]}
    # Every causal step needs two graph events, or the highlighted path would have a gap.
    assert all(len({ref["reference_id"] for ref in step["evidence"]} & drawn) >= 2 for step in report["causal_chain"])


def test_incident_page_shows_the_answer_before_the_numbers(tmp_path: Path) -> None:
    script = TestClient(create_app(tmp_path / "jobs.sqlite3")).get("/ui/app.js").text
    page = script[script.index("const facts = [") :]
    order = [page.index(part) for part in ("${failureMap()}", 'id="data-panel"', 'id="panel"')]
    assert order == sorted(order)
    tabs = script[script.index("const tabs = [") :]
    assert tabs.index('["evidence"') < tabs.index('["details", "Details and score"]')  # the numbers are the last tab


def test_browser_console_includes_severity_and_business_impact_summary(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3"))
    js = client.get("/ui/app.js").text
    for marker in (
        "function incidentImpact(",
        "Severity & Business Impact",
        "Impact level",
        "Layers affected",
        "badge red",
        "badge amber",
    ):
        assert marker in js


def test_sample_incident_provides_fields_for_severity_and_impact(
    tmp_path: Path, scripted_jcode: Any, agents_for: Any
) -> None:
    database = tmp_path / "jobs.sqlite3"
    repository = JobRepository(database)
    runner = RcaPipeline(repository.dataset_content, lambda: agents_for(scripted_jcode()), load_routing_config(ROUTING_PATH))
    client = TestClient(create_app(database, runner))

    dataset = client.post("/api/v1/datasets", files={"file": ("sample.jsonl", SAMPLE_PATH.read_bytes(), "application/json")}).json()
    queued = client.post(f"/api/v1/datasets/{dataset['dataset_id']}/analysis").json()
    job = client.get(f"/api/v1/analysis-jobs/{queued['job_id']}").json()
    assert job["status"] == "completed"

    incidents = client.get("/api/v1/incidents").json()["items"]
    assert len(incidents) == 1
    detail = client.get(f"/api/v1/incidents/{incidents[0]['artifact_id']}").json()
    payload = detail["payload"]
    assert sorted(payload["affected_layers"]) == ["database", "vm_guest_os"]
    assert payload["time_window"]["start"] and payload["time_window"]["end"]

    artifacts = client.get(f"/api/v1/analysis-jobs/{job['job_id']}/artifacts").json()
    event_ids = set(payload["event_ids"])
    scoped_events = [a for a in artifacts if a["kind"] == "event" and a["payload"]["event_id"] in event_ids]
    error_or_critical = [e for e in scoped_events if str(e["payload"]["severity"]).lower() in {"error", "critical"}]
    assert len(scoped_events) == 8
    assert len(error_or_critical) == 2


def test_deployment_in_report_and_console(tmp_path: Path, scripted_jcode: Any, agents_for: Any) -> None:
    database = tmp_path / "jobs.sqlite3"
    repository = JobRepository(database)
    runner = RcaPipeline(repository.dataset_content, lambda: agents_for(scripted_jcode()),
                         load_routing_config(ROUTING_PATH), deployment_lookup=repository.latest_deployment)
    from secrets import token_urlsafe

    key = token_urlsafe()
    client = TestClient(create_app(database, runner, ingest_keys={"demo": key}))
    client.headers["X-API-Key"] = key
    record = {"service": "redis", "services_changed": ["redis"], "version": "v1", "author": "Tester", "commit": "123abcd",
              "files_changed": [], "deployed_at": "2026-10-30T10:02:00Z"}
    assert client.post("/api/v1/deployments", json=record).status_code == 200
    data = client.post("/api/v1/datasets", files={"file": ("events.jsonl", SAMPLE_PATH.read_bytes())}).json()
    job = client.post(f"/api/v1/datasets/{data['dataset_id']}/analysis").json()
    artifacts = client.get(f"/api/v1/analysis-jobs/{job['job_id']}/artifacts").json()
    report = next(a["payload"] for a in artifacts if a["kind"] == "report")
    incident = next(a["payload"] for a in artifacts if a["kind"] == "incident")
    assert report["deployment_evidence"] == incident["deployment_evidence"]
    assert report["deployment_evidence"]["matches"][0]["elapsed_seconds"] == 45
    assert "123abcd" in report["markdown"] and "Source diff unavailable" in report["markdown"]
    script = client.get("/ui/app.js").text
    for marker in ("deploymentPanel(p.deployment_evidence", 'if (!evidence) return ""', "esc(line.text)", "esc(e.message)", "esc(e.event_id)"):
        assert marker in script


def test_incident_page_offers_an_approved_rollback(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3"))
    script = client.get("/ui/app.js").text
    assert "Approve and undo" in script and "approver_name: name, version: button.dataset.rollback" in script
    assert ".alert[hidden] { display: none; }" in client.get("/ui/app.css").text
