"""Regression coverage for PR description and validation-state checks."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


_REPO = Path(__file__).resolve().parent.parent
_CHECKER = _REPO / ".github" / "scripts" / "check-pr-description.js"
_WORKFLOW = _REPO / ".github" / "workflows" / "pr-description-check.yml"
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not on PATH")


def _body(
    *,
    app_ran=False,
    app_not_run=False,
    screenshot=False,
    media="",
    linked_issue="Fixes #5934",
):
    return f"""## Summary

This focused change has enough concrete summary detail for the checker.

## Linked Issue

{linked_issue}

## Type of Change

- [x] CI / tooling / configuration

## Checklist

- [x] I searched open issues and open PRs.
- [{'x' if app_ran else ' '}] I actually ran the app and verified the change works end-to-end.
- [{'x' if app_not_run else ' '}] I did not run the app/runtime validation and stated that gap in How to Test.

## How to Test

Run the focused checker regression tests and inspect their exact assertions.

## Visual / UI changes

- [{'x' if screenshot else ' '}] **Screenshot or short clip** of the running change.

### Screenshots / clips

{media}
"""


def _run_checker(files, body, *, draft=False, owner="odysseus-dev", repo="odysseus"):
    harness = r"""
const checkPrDescription = require(process.argv[1]);
const input = JSON.parse(process.argv[2]);
const calls = [];
const listFiles = async () => {};
let summary = "";
const github = {
  paginate: async (method, params) => {
    if (method !== listFiles || params.pull_number !== 42) {
      throw new Error("unexpected paginated method");
    }
    return input.files.map(filename => ({ filename }));
  },
  // No issues scope, and no write-capable pulls methods.
  rest: { pulls: { listFiles } },
};
const context = {
  payload: { pull_request: { number: 42, body: input.body, draft: input.draft } },
  repo: { owner: input.owner, repo: input.repo },
};
const core = {
  summary: {
    addRaw(message) { summary += message; return this; },
    async write() {},
  },
  warning: (message) => calls.push({ method: "warning", message }),
  setFailed: (message) => calls.push({ method: "setFailed", message }),
};
checkPrDescription({ github, context, core })
  .then(result => process.stdout.write(JSON.stringify({ result, summary, calls })))
  .catch(error => { console.error(error); process.exitCode = 1; });
"""
    payload = json.dumps({"files": files, "body": body, "draft": draft, "owner": owner, "repo": repo})
    proc = subprocess.run(
        ["node", "-e", harness, str(_CHECKER), payload],
        capture_output=True, text=True, cwd=str(_REPO), timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _failed(output):
    return any(call["method"] == "setFailed" for call in output["calls"])


@pytest.mark.parametrize(("files", "body", "classification"), [
    (["README.md"], _body(), "docs-only"),
    (["routes/example.py"], _body(app_ran=True), "backend/runtime"),
    (["static/js/example.js"], _body(
        app_ran=True, screenshot=True, media="https://github.com/user-attachments/assets/example",
    ), "UI-sensitive"),
    ([".github/workflows/example.yml"], _body(), "tooling"),
])
def test_complete_description_and_evidence_are_ready_without_write_scopes(files, body, classification):
    output = _run_checker(files, body)
    assert output["result"] == {
        "classification": classification,
        "descriptionComplete": True,
        "evidenceComplete": True,
        "readyForReview": True,
    }
    assert not output["calls"]


def test_public_repo_still_requires_linked_issue():
    output = _run_checker(["README.md"], _body(linked_issue="N/A — maintainer integration work"))
    assert _failed(output)
    assert "**Linked Issue**" in output["summary"]
    assert not output["result"]["readyForReview"]


@pytest.mark.parametrize(("linked_issue", "complete"), [
    ("N/A — maintainer integration work", True),
    ("No tracking needed", False),
])
def test_only_named_maintainer_preview_accepts_explicit_na(linked_issue, complete):
    output = _run_checker(
        ["README.md"], _body(linked_issue=linked_issue),
        owner="pewdiepie-archdaemon", repo="odysseus-maintainer-preview",
    )
    assert output["result"]["descriptionComplete"] is complete
    assert _failed(output) is not complete


def test_ui_checkbox_without_media_is_advisory_but_not_ready():
    output = _run_checker(["static/js/example.js"], _body(app_ran=True, screenshot=True))
    assert not _failed(output)
    assert not output["result"]["evidenceComplete"]
    assert not output["result"]["readyForReview"]
    assert "does not contain an actual attachment or link" in output["summary"]
    assert any(call["method"] == "warning" for call in output["calls"])


def test_screenshot_attestation_without_template_bolding_is_valid():
    body = _body(
        app_ran=True, screenshot=True, media="https://github.com/user-attachments/assets/example",
    ).replace("**Screenshot or short clip**", "Screenshot or short clip")
    assert _run_checker(["static/js/example.js"], body)["result"]["readyForReview"]


@pytest.mark.parametrize(("body", "detail"), [
    (_body(app_not_run=True), "explicitly reports that app/runtime validation was not performed"),
    (_body(), "App/runtime validation is not author-attested"),
    (_body(app_ran=True, app_not_run=True), "both checked"),
])
def test_runtime_attestation_gap_is_advisory_but_not_ready(body, detail):
    output = _run_checker(["routes/example.py"], body)
    assert not _failed(output)
    assert not output["result"]["evidenceComplete"]
    assert not output["result"]["readyForReview"]
    assert detail in output["summary"]


@pytest.mark.parametrize("filename", ("requirements.txt", "requirements-optional.txt"))
def test_requirement_manifests_require_runtime_validation(filename):
    output = _run_checker([filename], _body(app_not_run=True))
    assert output["result"]["classification"] == "backend/runtime"
    assert not output["result"]["readyForReview"]


def test_structurally_invalid_description_still_fails_hard_gate():
    output = _run_checker(["README.md"], "## Summary\nshort\n")
    assert _failed(output)
    assert "**Summary**" in output["summary"]
    assert not output["result"]["descriptionComplete"]


def test_draft_pr_not_marked_ready_even_with_a_complete_description():
    output = _run_checker(["README.md"], _body(), draft=True)
    assert not _failed(output)
    assert not output["result"]["readyForReview"]


def test_workflow_uses_only_read_permissions_and_persists_no_credentials():
    workflow = _WORKFLOW.read_text()
    assert "\n  pull_request:" in workflow
    assert "pull_request_target:" not in workflow
    assert "pull-requests: write" not in workflow
    assert "issues: write" not in workflow
    assert "contents: write" not in workflow
    assert "secrets." not in workflow
    assert "persist-credentials: false" in workflow
    assert "sparse-checkout: .github/scripts" in workflow
    assert "rest.issues" not in workflow
    assert "Check PR title (Conventional Commits)" in workflow
    assert "cancel-in-progress: true" in workflow
    assert "needs: check-description" in workflow.split("  check-mergeable:", 1)[1]
