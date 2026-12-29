"""Open the permanent fix on GitHub: a pull request that reverts the bad change, for an engineer to review and merge.

RootTrace never merges. GitHub itself builds the revert, so nothing the AI wrote is ever used as code.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .redaction import redact_text

TIMEOUT = 20
EVIDENCE_LINES = 5
REVERT = """mutation($id: ID!, $title: String!, $body: String!) {
  revertPullRequest(input: {pullRequestId: $id, title: $title, body: $body}) { revertPullRequest { number url } }
}"""


class GitHubError(RuntimeError):
    """A problem with GitHub, described for the engineer."""


@dataclass(frozen=True, slots=True)
class GitHub:
    repository: str
    token: str = field(repr=False)
    api: str = "https://api.github.com"

    def call(self, path: str, payload: Mapping[str, object] | None = None) -> Any:
        request = urllib.request.Request(
            f"{self.api}{path}", data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "User-Agent": "RootTrace"},
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            reason = {401: "The token was refused.", 403: "The token may not do this.", 404: "The repository or commit was not found."}
            raise GitHubError(f"{reason.get(error.code, 'The request failed.')} GitHub answered {error.code}.") from None
        except (OSError, ValueError) as error:
            raise GitHubError(f"GitHub did not answer properly ({type(error).__name__}).") from None


def load_github(environ: Mapping[str, str]) -> GitHub | None:
    """Fix pull requests stay off unless the server names both the repository and a token."""
    repository, token = environ.get("CLOUDRCA_FIX_REPOSITORY", "").strip(), environ.get("CLOUDRCA_FIX_GITHUB_TOKEN", "").strip()
    if not repository and not token:
        return None
    if not token or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        raise ValueError("Set both CLOUDRCA_FIX_REPOSITORY (owner/name) and CLOUDRCA_FIX_GITHUB_TOKEN, or neither.")
    return GitHub(repository, token)


def _block(text: object) -> str:
    """Logs and AI text go in a code block, where a mention, link or "closes #1" has no effect. Secrets are hidden."""
    return "```text\n" + redact_text(str(text)).replace("`", "'") + "\n```"


def describe(report: Mapping[str, Any], events: Sequence[Mapping[str, Any]], rollback: Mapping[str, Any], approver: str) -> str:
    change, restored = rollback["change"], rollback.get("restored") or {}
    cited = {item.get("reference_id") for item in report.get("evidence") or []}
    lines = [f"{item['timestamp']} {item.get('service')}: {item['message']}" for item in events if item.get("event_id") in cited]
    score = (report.get("confidence") or {}).get("score")
    orders = f"before {rollback.get('orders_before')}, after {rollback.get('orders_after')}"
    return "\n".join((
        "RootTrace opened this after an approved rollback fixed the shop. It takes the bad change out of the code too.",
        "\n**An engineer must review and merge it.** RootTrace never merges. Check that nothing else depends on the change.",
        "\n## Root cause", _block(report.get("probable_root_cause") or "Not recorded"),
        f"Confidence: {score if score is not None else 'not recorded'}",
        "\n## Suspected commit", change["commit"],
        _block(f"{change.get('version')} by {change.get('author') or 'unknown'}, deployed {change.get('deployed_at')}\n{change.get('summary') or ''}"),
        "\n## Evidence", _block("\n".join(lines[:EVIDENCE_LINES]) or "The report cites no log line."),
        "\n## Proof that undoing it works",
        _block(f"Rolled back to {restored.get('restored_version')}. Test order results: {orders}."),
        "\n## Approved by", _block(approver),
    ))


def open_fix(github: GitHub, report: Mapping[str, Any], events: Sequence[Mapping[str, Any]], rollback: Mapping[str, Any], approver: str) -> dict[str, object]:
    """Return the number and link of the one pull request that reverts the rolled-back commit."""
    commit = str(rollback["change"]["commit"])
    # shortcut: reverts the pull request that this commit merged, extend it once one deployment can carry several.
    merged = [
        item for item in github.call(f"/repos/{github.repository}/commits/{commit}/pulls")
        if item.get("merged_at") and item.get("merge_commit_sha") == commit
    ]
    if not merged:
        raise GitHubError("This commit did not come from a merged pull request, so an engineer must undo it by hand.")
    bad = merged[0]
    # GitHub names the revert branch like this. It finds one opened by a person, or one whose answer was lost.
    owner = github.repository.partition("/")[0]
    head = urllib.parse.quote(f"{owner}:revert-{bad['number']}-{bad['head']['ref']}")
    existing = github.call(f"/repos/{github.repository}/pulls?state=all&head={head}")
    if existing:
        return {"number": existing[0]["number"], "url": existing[0]["html_url"], "message": "This fix already had a pull request."}
    answer = github.call("/graphql", {"query": REVERT, "variables": {
        "id": bad["node_id"], "title": f"Revert #{bad['number']}: it broke the shop", "body": describe(report, events, rollback, approver),
    }})
    if answer.get("errors"):
        problem = redact_text(str(answer["errors"][0].get("message", "")))[:300]
        raise GitHubError(f"GitHub could not build the fix: {problem}")
    created = answer["data"]["revertPullRequest"]["revertPullRequest"]
    return {"number": created["number"], "url": created["url"], "message": "An engineer must review and merge it."}
