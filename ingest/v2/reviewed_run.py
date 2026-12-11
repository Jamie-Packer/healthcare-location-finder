"""Validate a cross-run preparation artifact before a manual promotion."""

from datetime import datetime, timezone
import os
import re

from .github import GitHub
from .release_io import repository


def check(api, run_id, artifact, branch):
    if not re.fullmatch(r"[1-9]\d*", run_id):
        raise ValueError("Use the exact prepare run and attempt artifact")
    match = re.fullmatch(rf"reference-v2-r{run_id}-a([1-9]\d*)", artifact)
    if not match:
        raise ValueError("Use the exact prepare run and attempt artifact")
    attempt = match[1]
    completed = api.request("GET",f"/actions/runs/{run_id}")
    workflow = api.request("GET","/actions/workflows/refresh.yml")
    if (completed["workflow_id"]!=workflow["id"] or completed["path"]!=".github/workflows/refresh.yml"
            or completed["head_branch"]!=branch or completed["head_repository"]["full_name"].lower()!=api.repo.lower()
            or completed["status"]!="completed"):
        raise ValueError("The preparation run is outside the configured successful publisher workflow")
    jobs=api.request("GET",f"/actions/runs/{run_id}/attempts/{attempt}/jobs",params={"per_page":100})["jobs"]
    prepared=[job for job in jobs if job["name"]=="build"]
    if len(prepared)!=1 or prepared[0]["status"]!="completed" or prepared[0]["conclusion"]!="success":
        raise ValueError("The preparation run is outside the configured successful publisher workflow")
    record = api.request("GET",f"/actions/runs/{run_id}/artifacts",params={"name":artifact})["artifacts"]
    if len(record)!=1 or record[0]["name"]!=artifact or record[0]["expired"] or (
            datetime.fromisoformat(record[0]["expires_at"])<=datetime.now(timezone.utc)):
        raise ValueError("The selected prepared artifact is unavailable")
    return completed["head_sha"]


if __name__ == "__main__":
    from .refresh import output_fields

    api = GitHub(repository(),os.environ["GH_TOKEN"])
    output_fields(commit=check(api,os.environ["RUN_ID"],os.environ["ARTIFACT"],os.environ["PUBLISHER_BRANCH"]))
