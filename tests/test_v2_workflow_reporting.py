"""Exercise the checked-in reporting scripts with an offline GitHub API stub."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def javascript(source):
    if NODE is None:
        pytest.skip("Node is needed to execute github-script locally")
    return json.loads(subprocess.run([NODE, "-"], input=source, text=True, capture_output=True, check=True).stdout)


@pytest.mark.parametrize("event,env,action,expected,body_text", [
    ("schedule", {"BUILD_RESULT": "failure", "FAILURE_DETAIL": "Required products unavailable: ods/ets"}, "", ["comment"], "ods/ets"),
    ("schedule", {"BUILD_RESULT": "success", "PROMOTE_RESULT": "failure", "FAILURE_DETAIL": "HTTPError HTTP 403"}, "prepared", ["comment"], "HTTP 403"),
    ("schedule", {"BUILD_RESULT": "success", "REVIEW_REQUIRED": "true"}, "prepared", ["comment", "failed"], "manual forward promotion"),
    ("schedule", {"BUILD_RESULT": "success", "PROMOTE_RESULT": "success", "DEGRADED": "true", "REASONS": "ods/ets: cached"}, "prepared", ["comment", "failed"], "ods/ets: cached"),
    ("schedule", {"BUILD_RESULT": "success"}, "skip", ["comment", "close"], "Closing"),
    ("workflow_dispatch", {"BUILD_RESULT": "success"}, "prepared", [], ""),
    ("workflow_dispatch", {"BUILD_RESULT": "success"}, "skip", [], ""),
    ("workflow_dispatch", {"BUILD_RESULT": "success", "PROMOTE_RESULT": "success"}, "prepared", [], ""),
    ("schedule", {"BUILD_RESULT": "success", "PROMOTE_RESULT": "success"}, "prepared", ["comment", "close"], "Closing"),
    ("workflow_dispatch", {"REVIEWED_RESULT": "success"}, "", ["comment", "close"], "Closing"),
])
def test_refresh_issue_reports_cause_and_manual_review(event, env, action, expected, body_text):
    script = workflow("refresh.yml")["jobs"]["report"]["steps"][0]["with"]["script"]
    script = script.replace("${{ needs.build.outputs.action }}", action)
    values = {"BUILD_RESULT": "skipped", "PROMOTE_RESULT": "skipped", "REVIEWED_RESULT": "skipped", **env}
    result = javascript("""
        const calls = [], bodies = [];
        const process = {env: ENV};
        const context = {eventName: EVENT, repo: {owner: 'example', repo: 'reference'}, serverUrl: 'https://example.invalid', runId: 1};
        const github = {rest: {issues: {
            listForRepo: async () => ({data: [{number: 1, title: 'Reference v2 refresh needs attention'}]}),
            createComment: async ({body}) => {calls.push('comment'); bodies.push(body);},
            create: async ({body}) => {calls.push('create'); bodies.push(body);},
            update: async () => calls.push('close')
        }}};
        const core = {setFailed: () => calls.push('failed')};
        (async () => { SCRIPT
            console.log(JSON.stringify({calls, bodies}));
        })();
    """.replace("ENV", json.dumps(values)).replace("EVENT", json.dumps(event)).replace("SCRIPT", script))
    assert result["calls"] == expected
    if body_text:
        assert any(body_text in body for body in result["bodies"])


@pytest.mark.parametrize("event,comparison,release_kind,allowed", [
    ("schedule", "adjacent_v2", "artifact", True),
    ("schedule", "first_v2", "artifact", False),
    ("schedule", "incompatible_baseline", "artifact", False),
    ("schedule", "", "artifact", False),
    ("workflow_dispatch", "first_v2", "artifact", False),
    ("workflow_dispatch", "first_v2", "candidate", True),
])
def test_scheduled_promotion_workflow_condition(event, comparison, release_kind, allowed):
    condition = workflow("refresh.yml")["jobs"]["promote"]["if"]
    source = """
        const needs = {build: {outputs: {action: 'prepared', comparison_kind: COMPARISON}}};
        const github = {event_name: EVENT};
        const inputs = {release_kind: KIND};
        console.log(JSON.stringify(Boolean(CONDITION)));
    """.replace("COMPARISON", json.dumps(comparison)).replace("EVENT", json.dumps(event))
    source = source.replace("KIND", json.dumps(release_kind)).replace("CONDITION", condition)
    assert javascript(source) is allowed


def test_failure_and_review_outputs_are_wired_through_jobs():
    refresh = workflow("refresh.yml")["jobs"]
    promotion = workflow("reference_v2_promote.yml")
    assert refresh["build"]["outputs"]["failure_detail"] == "${{ steps.prepare.outputs.failure_detail }}"
    assert refresh["build"]["outputs"]["review_required"] == "${{ steps.prepare.outputs.review_required }}"
    env = refresh["report"]["steps"][0]["env"]
    for job in ("build", "promote", "reviewed"):
        assert f"needs.{job}.outputs.failure_detail" in env["FAILURE_DETAIL"]
    assert "github.event_name == 'schedule'" in env["REVIEW_REQUIRED"]
    assert promotion["jobs"]["promote"]["outputs"]["failure_detail"] == "${{ steps.publish.outputs.failure_detail }}"
    assert promotion["on"]["workflow_call"]["outputs"]["failure_detail"]["value"] == "${{ jobs.promote.outputs.failure_detail }}"
    reviewed_if = refresh["reviewed"]["if"]
    assert "REFERENCE_V2_PROMOTION_ENABLED == 'true'" in reviewed_if
    assert "REFERENCE_V2_PUBLISHER_BRANCH" in reviewed_if
    prepare_env = next(step["env"] for step in refresh["build"]["steps"] if step.get("id") == "prepare")
    assert "inputs.accept_source_change" not in prepare_env["SOURCE_CHANGE_REASON"]
    assert "inputs.reason" in prepare_env["SOURCE_CHANGE_REASON"]
