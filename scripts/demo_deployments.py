"""Run from the repository root. Local, disposable API and console with no model credentials."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from cloudrca_backend.api import JobRepository, create_app
from cloudrca_backend.pipeline import build_production_pipeline
from fastapi.testclient import TestClient


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="keep the temporary console open on port 8010")
    args = parser.parse_args()
    samples = Path("config/samples")
    with TemporaryDirectory() as temp:
        db = Path(temp) / "demo.db"
        repo = JobRepository(db)
        runner = build_production_pipeline(
            repo.dataset_content, {"CLOUDRCA_SOURCE_ROOT": str(Path.cwd())}, deployment_lookup=repo.latest_deployment
        )
        from secrets import token_urlsafe

        key = token_urlsafe()
        app = create_app(db, runner, ingest_keys={"demo": key})
        with TestClient(app, headers={"X-API-Key": key}) as client:
            for line in (samples / "deployments.jsonl").read_text().splitlines():
                client.post("/api/v1/deployments", json=json.loads(line)).raise_for_status()
            content = (samples / "deployment_errors.jsonl").read_bytes()
            dataset = client.post("/api/v1/datasets", files={"file": ("demo.jsonl", content)})
            dataset.raise_for_status()
            client.post(f"/api/v1/datasets/{dataset.json()['dataset_id']}/analysis").raise_for_status()
            incident = client.get("/api/v1/incidents").json()["items"][0]
            match = incident["payload"]["deployment_evidence"]["matches"][0]
            print(match["service"], match["comparison"], match["reasons"])
            print(match["errors"])
            hits = [line for line in match["lines"] if line["references"]]
            if not hits:
                raise SystemExit("Demo requires the full RootTrace checkout with commits eba823c and 1398b9f.")
            print(hits)
        if args.serve:
            print(f"http://127.0.0.1:8010/ui/#/incidents/{incident['artifact_id']}")
            uvicorn.run(app, host="127.0.0.1", port=8010)


if __name__ == "__main__":
    main()
