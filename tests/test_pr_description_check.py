"""Regression coverage for PR description and validation-state checks."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml


_REPO = Path(__file__).resolve().parent.parent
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


def _workflow():
    # The YAML 1.1 safe loader treats "on" as a boolean; preserve it as a key.
    return yaml.load(_WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def _run(job, *, files=(), body="", title="", draft=False, owner="isyuricunha", repo="mnerys"):
    script = _workflow()["jobs"][job]["steps"][0]["with"]["script"]
    harness = r"""
const input = JSON.parse(process.argv[1]);
const calls = [];
const listFiles = async () => { throw new Error("must use paginate"); };
const github = {
  paginate: async (method, params) => {
    if (method !== listFiles) throw new Error("unexpected API call");
    calls.push({ method: "listFiles", params });
    return input.files.map(filename => ({ filename }));
  },
  rest: { pulls: { listFiles } },
};
const context = {
  payload: { pull_request: { number: 42, body: input.body, title: input.title, draft: input.draft } },
  repo: { owner: input.owner, repo: input.repo },
};
const core = Object.fromEntries(["info", "warning", "setFailed"].map(method =>
  [method, message => calls.push({ method, message })]));
const AsyncFunction = Object.getPrototypeOf(async function() {}).constructor;
new AsyncFunction("github", "context", "core", input.script)(github, context, core)
  .then(() => process.stdout.write(JSON.stringify(calls)))
  .catch((error) => {
    console.error(error);
    process.exitCode = 1;
  });
"""
    result = subprocess.run(
        ["node", "-e", harness, json.dumps({
            "files": files, "body": body, "title": title, "draft": draft,
            "owner": owner, "repo": repo, "script": script,
        })],
        capture_output=True,
        text=True,
        cwd=_REPO,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _messages(calls, method):
    return "\n".join(call["message"] for call in calls if call["method"] == method)


def _description(files, body, **kwargs):
    return _run("check-description", files=files, body=body, **kwargs)


@pytest.mark.parametrize(("files", "body", "classification"), [
    (["README.md"], _body(), "docs-only"),
    (["routes/example.py"], _body(app_ran=True), "backend/runtime"),
    (["static/js/example.js"], _body(app_ran=True, screenshot=True,
                                     media="https://github.com/user-attachments/assets/example"), "UI-sensitive"),
    ([".github/workflows/example.yml"], _body(), "tooling"),
])
def test_complete_metadata_has_no_advisories(files, body, classification):
    calls = _description(files, body)
    assert not _messages(calls, "setFailed")
    assert not _messages(calls, "warning")
    assert f"Changed-file classification: {classification}." in _messages(calls, "info")
    assert "evidence sections are complete" in _messages(calls, "info")
    assert [call for call in calls if call["method"] == "listFiles"] == [{
        "method": "listFiles", "params": {
            "owner": "isyuricunha", "repo": "mnerys", "pull_number": 42, "per_page": 100,
        },
    }]


@pytest.mark.parametrize(("body", "keeps_private_exception", "expected_failure"), [
    (_body(linked_issue="N/A — maintainer integration work"), False, "**Linked Issue**"),
    (_body(linked_issue="N/A — maintainer integration work"), True, None),
    (_body(linked_issue="No tracking needed"), True, "**Linked Issue**"),
    ("## Summary\nshort\n", False, "**Summary**"),
    (_body().replace("- [x] CI", "- [ ] CI"), False, "**Type of Change**"),
    (_body().replace("- [x] I searched", "- [ ] I searched"), False, "**Checklist**"),
    (_body().replace("Run the focused checker regression tests and inspect their exact assertions.",
                     "<!-- not evidence -->"), False, "**How to Test**"),
])
def test_description_preserves_hard_gates(body, keeps_private_exception, expected_failure):
    target = {"owner": "pewdiepie-archdaemon", "repo": "odysseus-maintainer-preview"} if keeps_private_exception else {}
    result = _messages(_description(["README.md"], body, **target), "setFailed")
    if expected_failure:
        assert expected_failure in result
    else:
        assert not result


@pytest.mark.parametrize(("files", "body", "expected_warning"), [
    (["routes/example.py"], _body(), "App/runtime validation is not author-attested"),
    (["services/example.py"], _body(app_not_run=True), "explicitly reports that app/runtime validation was not performed"),
    (["services/example.py"], _body(app_ran=True, app_not_run=True), "both checked"),
    (["requirements.txt"], _body(), "App/runtime validation is not author-attested"),
    (["requirements-optional.txt"], _body(), "App/runtime validation is not author-attested"),
    (["static/js/example.js"], _body(app_ran=True, screenshot=True), "does not contain an actual attachment or link"),
    (["static/js/example.js"], _body(app_ran=True, media="https://example.org/demo"), "screenshot/clip checkbox is not checked"),
])
def test_evidence_gaps_remain_nonblocking_advisories(files, body, expected_warning):
    calls = _description(files, body)
    warning = _messages(calls, "warning")
    assert expected_warning in warning
    assert "author attestations, not execution evidence" in warning
    assert not _messages(calls, "setFailed")


def test_screenshot_box_does_not_require_markdown_emphasis():
    body = _body(app_ran=True, screenshot=True, media="https://example.org/demo")
    body = body.replace("**Screenshot or short clip**", "Screenshot or short clip")
    assert not _messages(_description(["static/js/example.js"], body), "warning")


def test_draft_still_validates_without_reporting_readiness():
    calls = _description(["README.md"], _body(), draft=True)
    assert "Draft PR: not ready for review." in _messages(calls, "info")
    assert not _messages(calls, "setFailed")


@pytest.mark.parametrize(("title", "ok"), [
    ("fix(search): handle empty query", True),
    ("feat!: change public contract", True),
    ("refactor: simplify code", True),
    ("Merge this please", False),
    ("fix(metadata):", False),
])
def test_title_passes_or_fails_without_api_calls_or_echoing_title(title, ok):
    calls = _run("check-title", title=title)
    assert {call["method"] for call in calls} == ({"info"} if ok else {"setFailed"})
    assert title not in calls[0]["message"]


def test_workflow_uses_read_only_events_permissions_and_pinned_action():
    cfg = _workflow()
    assert cfg["name"] == "ci / PR checks"
    assert set(cfg["on"]) == {"pull_request"}
    assert cfg["on"]["pull_request"]["types"] == [
        "opened", "edited", "synchronize", "reopened", "ready_for_review", "converted_to_draft",
    ]
    assert cfg["concurrency"] == {
        "group": "pr-description-${{ github.event.pull_request.number }}",
        "cancel-in-progress": "true",
    }
    assert cfg["permissions"] == {}
    assert set(cfg["jobs"]) == {"check-description", "check-title"}
    assert cfg["jobs"]["check-description"]["name"] == "Check PR description"
    assert cfg["jobs"]["check-description"]["permissions"] == {"pull-requests": "read"}
    assert cfg["jobs"]["check-title"]["name"] == "Check PR title (Conventional Commits)"
    assert cfg["jobs"]["check-title"]["permissions"] == {}
    for job in cfg["jobs"].values():
        assert job["if"] == "github.event.pull_request.user.type != 'Bot'"
        assert len(job["steps"]) == 1
        step = job["steps"][0]
        assert step["uses"] == "actions/github-script@3a2844b7e9c422d3c10d287c895573f7108da1b3"
        assert set(step["with"]) == {"script"}
        assert "${{" not in step["with"]["script"]
