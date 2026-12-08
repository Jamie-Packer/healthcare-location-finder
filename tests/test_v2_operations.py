from datetime import date, datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import zipfile

import pytest
from openpyxl.utils.exceptions import InvalidFileException

from ingest.channel import digest, release_tag
from ingest.v2 import bridge, promote, refresh
from ingest.v2.github import GitHub
from ingest.v2 import intake
from ingest.v2.publisher import preflight


def test_lookup_exhaustion_progress_and_age(tmp_path):
    def fail(code, deadline):
        seen.append(code)
        return None,"HTTPError"
    def pass_once(codes, prior):
        ticks = iter((0,0,3))
        return bridge.sweep(codes,prior,fail,budget=2,clock=lambda: next(ticks),
                            now=lambda: "2026-11-01T09:00:00Z")
    seen = []
    codes = ["W001","W002","W003","W004"]
    start = bridge.blank()
    start.update(lookup_outcome="success_nonempty",facts={"code":"W001"},response_sha256=bridge.checksum({"code":"W001"}),
                 last_attempt_at="2026-11-01T08:00:00Z",last_success_at="2026-11-01T08:00:00Z")
    prior = {"W001":start}
    first = pass_once(codes,prior)
    assert set(seen)=={"W002","W003"}
    assert first["W001"] == prior["W001"]
    seen.clear()
    second = pass_once(codes,first)
    assert set(seen)=={"W004","W001"}
    assert second["W001"]["last_success_at"] == start["last_success_at"]
    for day,fresh in ((date(2026,11,29),"cached_usable"),(date(2026,11,30),"stale")):
        a = bridge.ledger(codes,second,day)
        assert a["requests"][0]["freshness_state"]==fresh
        assert sum(a["totals"].values())==len(codes)


def test_lookup_empty_success_is_distinct_and_resets_check(tmp_path):
    codes = ["W001"]
    result = bridge.sweep(codes,{},lambda code,deadline:(None,None),now=lambda:"2026-12-02T08:00:00Z")
    path=tmp_path/"artifact.json"
    bridge.write_artifact(path,codes,result)
    loaded=bridge.load(path,codes)
    row=bridge.ledger(codes,loaded,date(2026,12,2))["requests"][0]
    assert row["lookup_outcome"]=="success_empty" and row["source_edition_id"] is None
    assert row["cache_age_days"]==0 and row["response_sha256"]
    assert bridge.load(path, ["W001", "W002"]) == {**loaded, "W002": bridge.blank()}
    assert bridge.load(path, ["W002"]) == {"W002": bridge.blank()}


def test_cross_run_artifact_binding_rejects_wrong_branch_workflow_commit_and_age(tmp_path,monkeypatch):
    api = GitHub("example/reference",None)
    api.session.close()
    code = "W001"
    manifest = bridge.blank()
    output=tmp_path/"ord-artifact.json"
    repo = {"full_name":"example/reference"}
    now = datetime.now(timezone.utc)
    valid = dict(id=4,workflow_id=31,path=".github/workflows/ods_bridge_cache.yml",
                 head_branch="main",status="completed",conclusion="success",head_repository=repo,head_sha="a"*40)
    variants = [dict(valid,id=99,head_branch="feature"),dict(valid,id=98,workflow_id=11),
                dict(valid,id=97,conclusion="failure"),dict(valid,id=96,head_repository={"full_name":"elsewhere/reference"}),
                dict(valid,id=8),dict(valid,id=7),valid]
    def request(method,path,**kwargs):
        if path.endswith(".yml"):
            return dict(id=31,path=valid["path"])
        if path.endswith("/31/runs"):
            assert kwargs["params"]["branch"]=="main" and kwargs["params"]["status"]=="success"
            return {"workflow_runs":variants}
        run=int(path.split("/")[-2])
        return {"artifacts":[dict(id=run,expired=run==8,name="reference-v2-ord-cache",workflow_run={"id":run},
                                  expires_at=now.replace(year=now.year+1).isoformat())]}
    def download(item,path):
        monkeypatch.setenv("GITHUB_RUN_ID",str(item["id"]))
        monkeypatch.setenv("GITHUB_SHA","b"*40 if item["id"]==7 else "a"*40)
        bridge.write_artifact(path,[code],{code:manifest},branch="main")
    monkeypatch.setattr(api,"request",request)
    monkeypatch.setattr(api,"download_bridge",download)
    assert api.bridge_cache([code],"main",output,carry_forward=True)==output
    assert json.loads(output.read_text())["manifest"]["run"]=="4"


def test_cache_writer_distinguishes_bootstrap_from_unreadable_history(tmp_path, monkeypatch):
    api = GitHub("example/reference", None)
    output = tmp_path / "ord-artifact.json"
    previous = []
    monkeypatch.setattr(api, "bridge_runs", lambda *args, **kwargs: iter(previous))
    monkeypatch.setattr(api, "request", lambda *args, **kwargs: {"artifacts": [{
        "id": 1, "name": "reference-v2-ord-cache", "expired": False,
        "expires_at": "2099-01-01T00:00:00+00:00", "workflow_run": {"id": 1},
    }]})
    # Use the actual artifact checks. This artifact has no digest and is rejected.
    monkeypatch.setattr(bridge, "require_window", lambda _: None)
    monkeypatch.setattr(bridge, "universe", lambda *args, **kwargs: ["W001"])
    monkeypatch.setattr(bridge, "fetcher", lambda: lambda code, deadline: None)
    monkeypatch.setattr(refresh, "land_spec", lambda *args, **kwargs: None)

    refresh.prepare_bridge(api, "main", output)
    before = output.read_bytes()
    previous.append({"id": 1})
    assert api.bridge_cache(["W001"], "main", tmp_path / "monday.json") is None
    with pytest.raises(ValueError, match="no artifact verified"):
        refresh.prepare_bridge(api, "main", output)
    assert output.read_bytes() == before

    refresh.prepare_bridge(api, "main", output, allow_reseed=True)
    assert bridge.load(output, ["W001"])["W001"]["lookup_outcome"] == "not_attempted"


def test_bridge_download_verifies_bytes_and_zip_inventory(tmp_path, monkeypatch):
    api = GitHub("example/reference", None)
    output = tmp_path / "ord-artifact.json"
    payload = b'{"fixture":true}'

    def archive(name, data):
        spool = BytesIO()
        with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(name, data)
        return spool.getvalue()

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            yield data

    def get(url, *, timeout, stream):
        assert url.endswith("/repos/example/reference/actions/artifacts/123/zip")
        return Response()

    monkeypatch.setattr(api.session, "get", get)
    data = archive("ord-artifact.json", payload)
    item = dict(id=123, size_in_bytes=len(data), digest=f"sha256:{digest(data)}")
    api.download_bridge(item, output)
    assert output.read_bytes() == payload

    for overrides, error in [({"digest": None}, "Missing cache artifact digest"),
                             ({"digest": "sha256:" + "0" * 64}, "Asset verification failed"),
                             ({"size_in_bytes": len(data) - 1}, "Asset exceeds declared size")]:
        with pytest.raises(ValueError, match=error):
            api.download_bridge({**item, **overrides}, output)
        assert not output.with_suffix(".zip").exists()

    for name, content in [("unexpected.json", payload), ("ord-artifact.json", b"0" * 64_000_001)]:
        data = archive(name, content)
        with pytest.raises(ValueError, match="Invalid bridge artifact inventory"):
            api.download_bridge(dict(id=123, size_in_bytes=len(data), digest=f"sha256:{digest(data)}"), output)
        assert output.read_bytes() == payload
        assert not output.with_suffix(".zip").exists()


def test_preflight_respects_due_transition_and_changes_in_rules_or_coverage():
    source = {"product":"a","sha256":"a","projection_version":"test","state":"included"}
    current = dict(sources=[source],code_fingerprint="same",rule_versions={"policy":"1"})
    ledger = {"requests":[]}
    assert not preflight(current,ledger,None,date(2026,12,2),False)
    previous = dict(preflight_fingerprint=current["preflight_fingerprint"],next_known_transition_at="2026-12-04")
    assert preflight(current,ledger,previous,date(2026,12,3),False)
    assert not preflight(current,ledger,previous,date(2026,12,4),False)
    assert not preflight(dict(current,code_fingerprint="new"),ledger,previous,date(2026,12,3),False)
    assert not preflight(dict(current,sources=[dict(source,state="cached")]),ledger,previous,date(2026,12,3),False)


def test_required_core_gate_and_optional_history_failure(tmp_path, monkeypatch):
    from ingest.sources import CQC_DEACTIVATED

    failing = {CQC_DEACTIVATED}
    def land(session,spec,raw,projected,prior,today):
        if spec.key in failing:
            raise ValueError("unavailable")
        return {p:{"state":"included"} for p in intake.products_for(spec)}
    monkeypatch.setattr(intake,"land",land)
    ledger=intake.acquire(None,tmp_path,tmp_path,None,tmp_path/"last",date(2026,12,2))
    assert ledger["cqc/deactivated_locations"]["state"]=="omitted"
    failing.add("ods/wlhbsite.csv")
    with pytest.raises(ValueError,match="Required products unavailable: ods/wlhbsite"):
        intake.acquire(None,tmp_path,tmp_path,None,tmp_path/"last",date(2026,12,2))


def stable_metadata(v2_release):
    manifest=json.loads((v2_release/"manifest.json").read_bytes())
    return dict(manifest,build_id="20261202T090000Z-123456789abc-r61-a2",
                built_at="2026-12-02T09:00:00+00:00",data_scope="full",commit="123456789abc"+"a"*28,
                worktree_dirty=False,required_core_complete=True,acquisition_mode="checked",
                producing_run="61",producing_attempt="2",enrichment_state="degraded")


def test_review_build_guard(v2_release):
    m=stable_metadata(v2_release)
    assert promote.check_build(m,"stable") == release_tag(m["build_id"])
    for invalid in ({"worktree_dirty":True},{"required_core_complete":False},{"acquisition_mode":"pinned"},
                    {"producing_attempt":"3"},{"commit":"a"*40},{"data_scope":"fixture"}):
        with pytest.raises(ValueError):
            promote.check_build(dict(m,**invalid),"stable")


class Writer:
    def __init__(self):
        self.raw = None
        self.sha = None
        self.race = False
        self.releases = {}

    def pointer(self):
        return self.raw,self.sha

    def update_pointer(self, raw, expected, message):
        if self.race or self.sha != expected:
            raise ValueError("Conflict")
        self.raw = raw
        # The store can use any valid Git blob revision.
        self.sha = digest(raw)[:40]

    def release(self,tag):
        return self.releases.get(tag)

    def create_draft(self,tag,commit,body,prerelease):
        release=dict(tag=tag,body=body,prerelease=prerelease,draft=True,assets={})
        self.releases[tag]=release
        return release

    def assets(self,release):
        return release["assets"]

    def upload(self,release,path):
        assert path.name not in release["assets"]
        record=promote.asset(path)
        release["assets"][path.name]=dict(name=path.name,size=record["bytes"],digest="sha256:"+record["sha256"])

    def publish(self,release):
        release["draft"]=False
        return release


def test_idempotent_release_and_pointer_cas(v2_release,tmp_path,monkeypatch):
    api=Writer()
    m=stable_metadata(v2_release)
    root=tmp_path/"prepared"
    root.mkdir()
    for name in (*m["assets"], *m["metadata"]):
        (root/name).write_bytes(b"test "+name.encode())
    manifest=root/"manifest.json"
    manifest.write_text(json.dumps(m),encoding="utf-8")
    original=digest(manifest.read_bytes())
    monkeypatch.setattr(promote,"verify",lambda *_:m)
    assert promote.publish(api,expected=None,expected_manifest=original,root=root,work=tmp_path)==release_tag(m["build_id"])
    raw,sha=api.pointer()
    assert json.loads(raw)["promotion_sequence"]==1
    assert promote.publish(api,expected=sha,expected_manifest=original,root=root,work=tmp_path)==release_tag(m["build_id"])
    assert api.pointer()==(raw,sha)
    with pytest.raises(ValueError,match="stale"):
        promote.publish(api,expected=None,expected_manifest=original,root=root,work=tmp_path)
    (root/"coverage.md").write_bytes(b"changed")
    with pytest.raises(ValueError,match="Existing release bytes differ"):
        promote.publish(api,expected=sha,expected_manifest=original,root=root,work=tmp_path)
    old=dict(m,build_id="20261201T090000Z-123456789abc-r60-a1",built_at="2026-12-01T09:00:00+00:00",
             evaluation_date="2026-12-01",producing_run="60",producing_attempt="1")
    old_raw=json.dumps(old).encode()
    def rollback(api,tag,expected,scratch):
        (scratch/"manifest.json").write_bytes(old_raw)
        return old,digest(old_raw)
    monkeypatch.setattr(promote,"existing_release",rollback)
    api.race=True
    with pytest.raises(ValueError,match="Conflict"):
        promote.publish(api,expected=sha,expected_manifest=digest(old_raw),kind="rollback",
                        tag=release_tag(old["build_id"]),reason="Restore verified data",work=tmp_path)
    assert api.pointer()==(raw,sha)
    api.race=False
    promote.publish(api,expected=sha,expected_manifest=digest(old_raw),kind="rollback",
                    tag=release_tag(old["build_id"]),reason="Restore verified data",work=tmp_path)
    decision=json.loads(api.raw)
    assert decision["promotion_kind"]=="rollback" and decision["promotion_sequence"]==2 and decision["previous_pointer_sha"]==sha


def test_bridge_carries_surviving_site_and_direct_targets_across_universe_changes(tmp_path):
    code, retired, added, target = "W001", "W002", "W003", "7A4"
    stamp = "2026-11-01T08:00:00Z"
    response = {
        "code": code, "name": "Example Welsh site", "status": "Active", "record_class": "RC2",
        "updated": None, "dates": [], "roles": [], "premises": {},
        "relationships": [{"code": "RE6", "instance": "A", "status": "Active", "target": target,
                           "target_role": "RO142", "role_instance": None, "dates": []}],
    }
    prior = {
        code: dict(bridge.blank(), lookup_outcome="success_nonempty", last_attempt_at=stamp,
                   facts=response, last_success_at=stamp, response_sha256=bridge.checksum(response)),
        target: dict(bridge.blank(), lookup_outcome="failed", last_attempt_at=stamp, failure_reason="HTTPError"),
    }
    path = tmp_path/"ord.json"
    bridge.write_artifact(path, [code, retired], prior, branch="main")
    carried = bridge.load(path, [code, added], branch="main")
    assert carried == {**prior, added:bridge.blank()}
    ledger = bridge.ledger([code, added], carried, date(2026,11,29))
    assert ledger["totals"] == {"failed":1, "not_attempted":1, "success_nonempty":1}
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["manifest"]["eligible_codes"] = [code, added]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="eligible lookup universe"):
        bridge.load(path, [code, added], branch="main")


def test_reviewed_forward_accepts_a_prepared_build_after_promote_fails():
    from ingest.v2.reviewed_run import check

    class Api:
        def __init__(self, conclusion):
            self.conclusion = conclusion
            self.repo = "example/reference"

        def request(self, method, path, params=None, **kwargs):
            if path == "/actions/workflows/refresh.yml":
                return {"id": 9}
            if path == "/actions/runs/12/attempts/1/jobs":
                return {"jobs": [{"name": "build", "status": "completed", "conclusion": self.conclusion},
                                 {"name": "promote", "status": "completed", "conclusion": "failure"}]}
            if path == "/actions/runs/12/attempts/2/jobs":
                return {"jobs": [{"name": "build", "status": "completed", "conclusion": "failure"}]}
            if path.endswith("/artifacts"):
                return {"artifacts": [{"name": "reference-v2-r12-a1", "expired": False,
                                       "expires_at": "2099-01-01T00:00:00+00:00"}]}
            return {"workflow_id": 9, "path": ".github/workflows/refresh.yml", "head_branch": "main",
                    "head_repository": {"full_name": "Example/Reference"}, "status": "completed",
                    "run_attempt": 2, "conclusion": "failure", "head_sha": "abc123"}

    assert check(Api("success"), "12", "reference-v2-r12-a1", "main") == "abc123"
    with pytest.raises(ValueError, match="successful publisher workflow"):
        check(Api("failure"), "12", "reference-v2-r12-a1", "main")
    with pytest.raises(ValueError, match="successful publisher workflow"):
        check(Api("success"), "12", "reference-v2-r12-a2", "main")


@pytest.mark.parametrize("exception", [KeyError("shape"), IndexError("markup"), TypeError("shape"),
                                       pytest.param(InvalidFileException("format"), id="invalid-workbook")])
def test_unexpected_product_error_restores_cache_and_attempts_later_products(tmp_path, monkeypatch, exception):
    first = intake.SPECS[0]
    product = intake.products_for(first)[0]
    prior = {"sources": [{"product": product, "state": "included", "last_success_at": "2026-12-01T00:00:00Z"}]}
    last = tmp_path / "last"
    cached = last / intake.projection_path(product)
    cached.parent.mkdir(parents=True)
    cached.write_text("verified projection")
    attempted = []

    def land(session, spec, *args, **kwargs):
        attempted.append(spec.key)
        if spec == first:
            raise exception
        return {p: {"state": "included"} for p in intake.products_for(spec)}

    monkeypatch.setattr(intake, "land", land)
    monkeypatch.setattr(intake, "valid_prior", lambda *args: True)
    projected = tmp_path / "projected"
    result = intake.acquire(None, tmp_path, projected, prior, last, date(2026, 12, 2))
    assert len(attempted) == len(intake.SPECS)
    assert result[product]["state"] == "cached"
    assert result[product]["last_success_at"] == prior["sources"][0]["last_success_at"]
    assert result[product]["failure_detail"].startswith(product + ": " + type(exception).__name__)
    assert (projected / intake.projection_path(product)).read_bytes() == cached.read_bytes()


def test_source_change_acceptance_is_scoped_recorded_and_cannot_bypass_schema(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from ingest.v2.errors import PipelineError

    product = "cqc/locations"
    spec = intake.REGISTRY[product]
    projected = tmp_path / "projected"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    with pytest.raises(PipelineError, match="manual dispatch"):
        refresh.source_overrides(product, "Reviewed scope expansion")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    accepted = refresh.source_overrides(product, "Reviewed scope expansion")
    for products, reason in [(product, ""), ("unknown", "reason"), ("ons/postcodes", "reason")]:
        with pytest.raises(PipelineError):
            refresh.source_overrides(products, reason)
    monkeypatch.setattr(intake, "land_spec", lambda *args, **kwargs: SimpleNamespace(
        url="https://example.invalid/source", raw_sha256="a", sha256="a", raw_bytes=1, size=1,
        publisher_date=None, edition=None, last_modified=None))
    monkeypatch.setattr(intake, "prepare_cqc_file", lambda *args, **kwargs: None)
    monkeypatch.setattr(intake, "measure_source", lambda *args: 200)
    monkeypatch.setattr(intake, "registry_shape", lambda *args: None)
    prior = {product: {"raw_rows": 100}}
    with pytest.raises(PipelineError, match="row count"):
        intake.land(None, spec, tmp_path, projected, prior, date(2026, 12, 2))
    monkeypatch.setattr(intake, "project_file", lambda *args, **kwargs: 200)
    row = intake.land(None, spec, tmp_path, projected, prior, date(2026, 12, 2), accepted)[product]
    assert row["band_override"] and row["override_reason"] == accepted[product]

    def broken_schema(*args, **kwargs):
        assert kwargs["require_evidence"]
        raise PipelineError("Missing evidence columns")

    monkeypatch.setattr(intake, "project_file", broken_schema)
    with pytest.raises(PipelineError, match="Missing evidence"):
        intake.land(None, spec, tmp_path, projected, prior, date(2026, 12, 2), accepted)


def test_quiet_weeks_refresh_success_clock_before_cache_grace_is_consumed():
    source = dict(product="ods/ets", sha256="a", projection_version="test", state="included",
                  last_success_at="2026-12-15T00:00:00Z")
    current = dict(sources=[source], code_fingerprint="same", rule_versions={})
    ledger = {"requests": []}
    preflight(current, ledger, None, date(2026, 12, 15), False)
    prior = dict(current, sources=[dict(source, last_success_at="2026-12-01T00:00:00Z")])
    assert preflight(current, ledger, prior, date(2026, 12, 14), False)
    assert not preflight(current, ledger, prior, date(2026, 12, 15), False)
    prior["sources"][0]["last_success_at"] = source["last_success_at"]
    assert preflight(current, ledger, prior, date(2026, 12, 22), False)


def test_degradation_summary_includes_products_bridge_and_maintained_review(tmp_path, monkeypatch):
    from ingest.v2.operations import degradation, summary, workflow_status

    manifest = dict(sources=[dict(product="ods/ets", state="cached"), dict(product="cqc/deactivated_locations", state="omitted")],
                    enrichment_state="degraded", maintained_review={"state": "review_overdue"})
    ledger = {"requests": [{"freshness_state": "stale", "lookup_outcome": "success_nonempty"}]}
    reasons = degradation(manifest, ledger)
    assert len(reasons) == 5
    assert len(degradation(manifest, ledger, bridge_enabled=False)) == 3
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    workflow_status(degraded="true", reasons="; ".join(reasons))
    summary("Reference refresh", reasons)
    assert "degraded=true" in (tmp_path / "outputs").read_text()
    assert all(reason in (tmp_path / "summary").read_text() for reason in reasons)


def test_public_diagnostics_retain_internal_details_and_hide_upstream_text():
    import requests
    from ingest.v2.errors import PipelineError, failure_detail

    assert failure_detail(PipelineError("Invalid catalogue: unit pair")) == "Invalid catalogue: unit pair"
    response = requests.Response()
    response.status_code = 503
    exc = requests.HTTPError("https://example.invalid/?token=secret", response=response)
    assert failure_detail(exc) == "HTTPError HTTP 503"
    assert "secret" not in failure_detail(KeyError("secret"))


def test_contract_upgrade_refresh_does_not_reuse_old_cache_and_promotes_monotonically(v2_release, tmp_path, monkeypatch):
    from ingest.channel import read_pointer
    from ingest.v2.publisher import build
    from ingest.v2.schema import fingerprint

    api = Writer()
    api.repo = "example/reference"
    api.session = None
    old_build = "20261201T090000Z-123456789abc-r60-a1"
    old_manifest = dict(build_id=old_build, schema_version="2.0.0", contract_sha256="a" * 64)
    old_bytes = json.dumps(old_manifest).encode()
    pointer = dict(channel="reference-v2", schema_version="2.0.0", contract_sha256="a" * 64,
                   build_id=old_build, immutable_release_tag=release_tag(old_build), manifest_asset="manifest.json",
                   manifest_sha256=digest(old_bytes), promoted_at="2026-12-01T10:00:00Z", promotion_sequence=7,
                   previous_build_id=old_build, previous_pointer_sha="a" * 40, promotion_kind="forward")
    api.raw, api.sha = json.dumps(pointer).encode(), "b" * 40
    with pytest.raises(ValueError, match="Incompatible"):
        read_pointer(api.raw, fingerprint())

    def download(session, url, path, **kwargs):
        assert path.name == "manifest.json"  # Never fetch an incompatible cache or table.
        path.write_bytes(old_bytes)

    monkeypatch.setattr(refresh, "download", download)
    monkeypatch.setattr(refresh, "acquire", lambda *args, **kwargs: {})
    fixture_raw = Path(__file__).resolve().parents[1] / "dbt/fixtures"

    def fixture_build(raw, out, **kwargs):
        assert kwargs["accepted"] is None and kwargs["v1"] is None
        return build(fixture_raw, out, fixtures=True, **kwargs)

    monkeypatch.setattr(refresh, "build", fixture_build)
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    root, report = tmp_path / "candidate", tmp_path / "report.json"
    refresh.refresh(api, root, report, now=datetime(2026, 12, 2, tzinfo=timezone.utc))
    assert json.loads((root / "release_diff.json").read_text())["comparison_kind"] == "incompatible_baseline"
    assert "comparison_kind=incompatible_baseline" in outputs.read_text()
    assert "review_required=true" in outputs.read_text()
    m = stable_metadata(root)
    (root / "manifest.json").write_text(json.dumps(m))
    monkeypatch.setattr(promote, "verify", lambda *args: m)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    with pytest.raises(ValueError, match="Scheduled publication requires an adjacent comparison"):
        promote.publish(api, expected="b" * 40, expected_manifest=digest((root / "manifest.json").read_bytes()), root=root, work=tmp_path)
    assert api.releases == {} and api.sha == "b" * 40
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    promote.publish(api, expected="b" * 40, expected_manifest=digest((root / "manifest.json").read_bytes()), root=root, work=tmp_path)
    upgraded = read_pointer(api.raw, fingerprint(), previous=(7, digest(json.dumps(pointer).encode())))
    assert upgraded["promotion_sequence"] == 8 and upgraded["previous_contract_sha256"] == "a" * 64


def test_known_pre_cutover_bridge_shape_is_normalised_then_validated(tmp_path):
    code = "W001"
    stamp = "2026-12-01T09:00:00Z"
    entry = dict(bridge.blank(), lookup_outcome="success_empty", last_attempt_at=stamp,
                 last_success_at=stamp, response_sha256=bridge.checksum(None))
    path = tmp_path / "ord.json"
    bridge.write_artifact(path, [code], {code: entry})
    artifact = json.loads(path.read_text())
    del artifact["manifest"]["eligible_codes"]
    artifact["entries"][code]["lookup_outcome"] = "not_attempted"
    artifact["manifest"]["entries_sha256"] = bridge.checksum(artifact["entries"])
    path.write_text(json.dumps(artifact))
    assert bridge.load(path, [code])[code] == entry
    artifact["entries"][code]["last_attempt_at"] = None
    artifact["manifest"]["entries_sha256"] = bridge.checksum(artifact["entries"])
    path.write_text(json.dumps(artifact))
    with pytest.raises(ValueError, match="outcome or timestamps"):
        bridge.load(path, [code])


def test_bridge_parser_shape_error_is_a_per_code_failure(monkeypatch):
    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"Organisation": {"OrgId": {"extension": "W001"}, "GeoLoc": []}}

    class Session:
        def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(bridge.requests, "Session", Session)
    assert bridge.fetcher()("W001", bridge.time.monotonic() + 10) == (None, "AttributeError")


def test_failure_report_retains_acquisition_details(tmp_path, monkeypatch):
    import sys
    from ingest.v2.errors import PipelineError

    report = tmp_path / "diagnostics.json"
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    monkeypatch.setattr(sys, "argv", ["refresh", "--out", str(tmp_path / "out"), "--report", str(report)])
    monkeypatch.setattr(refresh, "GitHub", lambda *args: None)

    def fail(*args, **kwargs):
        report.write_text(json.dumps({"sources": [{"product": "ods/ets", "state": "omitted",
                                                   "failure_detail": "ods/ets: HTTPError HTTP 503"}]}))
        raise PipelineError("Required products unavailable: ods/ets")

    monkeypatch.setattr(refresh, "refresh", fail)
    with pytest.raises(SystemExit, match="Required products unavailable: ods/ets"):
        refresh.main()
    data = json.loads(report.read_text())
    assert data["action"] == "fail" and data["sources"][0]["failure_detail"].endswith("HTTP 503")
    assert data["failure_detail"] == "Required products unavailable: ods/ets"
    assert "failure_detail=Required products unavailable: ods/ets" in outputs.read_text()


def test_daylight_artifact_failure_is_visible_with_usable_release_cache(tmp_path, monkeypatch):
    from types import SimpleNamespace

    cache = tmp_path / "cache"
    cache.mkdir()
    cached = cache / "ord-artifact.json"
    cached.write_text("verified release cache")
    monkeypatch.setattr(bridge, "universe", lambda *args: ["W001"])
    monkeypatch.setattr(bridge, "load", lambda *args, **kwargs: {"W001": bridge.blank()})
    api = SimpleNamespace(bridge_cache=lambda *args: None)
    path, warnings = refresh.bridge_input(api, tmp_path, tmp_path, cache, tmp_path, "main", date(2026, 12, 2))
    assert path == cached and warnings == ["ORD daylight artifact unavailable: using verified release cache"]
    api.bridge_cache = lambda *args: tmp_path / "verified-daylight.json"
    assert refresh.bridge_input(api, tmp_path, tmp_path, cache, tmp_path, "main", date(2026, 12, 2))[1] == []

    current = dict(sources=[], code_fingerprint="same", rule_versions={}, ord_bridge_enabled=True, acquisition_warnings=[])
    ledger = {"requests": []}
    preflight(current, ledger, None, date(2026, 12, 2), False)
    previous = dict(current)
    assert preflight(current, ledger, previous, date(2026, 12, 2), False)
    assert not preflight(dict(current, acquisition_warnings=warnings), ledger, previous, date(2026, 12, 2), False)
    assert not preflight(dict(current, ord_bridge_enabled=False), ledger, previous, date(2026, 12, 2), False)


@pytest.mark.parametrize("comparison", ["first_v2", "incompatible_baseline", None, "unknown"])
def test_first_or_uncompared_build_cannot_publish_on_schedule(v2_release, tmp_path, monkeypatch, comparison):
    api = Writer()
    m = stable_metadata(v2_release)
    if comparison is None:
        m.pop("comparison_kind")
    else:
        m["comparison_kind"] = comparison
    root = tmp_path / "candidate"
    root.mkdir()
    (root / "manifest.json").write_text(json.dumps(m))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    with pytest.raises(ValueError, match="Scheduled publication requires an adjacent comparison"):
        promote.publish(api, expected=None, expected_manifest=digest((root / "manifest.json").read_bytes()), root=root)
    assert api.raw is None and api.releases == {}


def test_adjacent_scheduled_update_requires_the_actual_channel_baseline(v2_release, tmp_path, monkeypatch):
    api = Writer()
    m = stable_metadata(v2_release)
    root = tmp_path / "candidate"
    root.mkdir()
    for name in (*m["assets"], *m["metadata"]):
        (root / name).write_bytes(b"fixture")
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps(m))
    monkeypatch.setattr(promote, "verify", lambda *args: m)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    promote.publish(api, expected=None, expected_manifest=digest(manifest.read_bytes()), root=root)
    previous_raw, previous_sha = api.pointer()
    previous = m["build_id"]
    m = dict(m, build_id="20261203T090000Z-123456789abc-r62-a1", built_at="2026-12-03T09:00:00Z",
             evaluation_date="2026-12-03", producing_run="62", producing_attempt="1", comparison_kind="adjacent_v2")
    manifest.write_text(json.dumps(m))
    diff = root / "release_diff.json"
    diff.write_text(json.dumps({"comparison_kind": "adjacent_v2", "previous_build_id": "unrelated"}))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    with pytest.raises(ValueError, match="does not reference the current accepted build"):
        promote.publish(api, expected=previous_sha, expected_manifest=digest(manifest.read_bytes()), root=root)
    assert api.pointer() == (previous_raw, previous_sha) and len(api.releases) == 1
    diff.write_text(json.dumps({"comparison_kind": "adjacent_v2", "previous_build_id": previous}))
    promote.publish(api, expected=previous_sha, expected_manifest=digest(manifest.read_bytes()), root=root)
    assert json.loads(api.raw)["promotion_sequence"] == 2


def test_promotion_failure_emits_safe_cause_for_issue(tmp_path, monkeypatch):
    import sys
    import requests

    monkeypatch.setattr(sys, "argv", ["promote", "--kind", "forward", "--root", str(tmp_path)])
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setattr(promote, "GitHub", lambda *args: None)
    (tmp_path / "manifest.json").write_text("{}")
    response = requests.Response()
    response.status_code = 403

    def fail(*args, **kwargs):
        raise requests.HTTPError("https://example.invalid/?token=secret", response=response)

    monkeypatch.setattr(promote, "publish", fail)
    with pytest.raises(SystemExit, match="HTTPError HTTP 403"):
        promote.main()
    assert "failure_detail=HTTPError HTTP 403" in (tmp_path / "outputs").read_text()
    assert "secret" not in (tmp_path / "outputs").read_text()


def test_bridge_fetcher_rejects_malformed_projection_per_code(tmp_path, monkeypatch):
    import requests

    class Reply:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    payloads = {
        "W001": {"Organisation": {"OrgId": {"extension": "W001"}, "Name": "Good Site", "Status": "Active", "orgRecordClass": "RC2"}},
        "W002": {"Organisation": {"OrgId": {"extension": "W002"}, "Name": "Bad Site", "Status": True, "orgRecordClass": "RC2"}},
    }
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kwargs: Reply(payloads[url.rsplit("/", 1)[-1]]))
    entries = bridge.sweep(["W001", "W002"], {}, bridge.fetcher(), now=lambda: "2026-12-02T09:00:00Z")
    assert entries["W001"]["lookup_outcome"] == "success_nonempty"
    assert entries["W002"]["lookup_outcome"] == "failed"
    path = tmp_path / "ord-artifact.json"
    bridge.write_artifact(path, ["W001", "W002"], entries, branch="main")
    loaded = bridge.load(path, ["W001", "W002"], branch="main")
    assert loaded["W001"]["facts"]["name"] == "Good Site" and loaded["W002"]["facts"] is None


def test_refresh_across_utc_midnight_uses_completion_evaluation_day(tmp_path, monkeypatch):
    captured = {}

    class DummyApi:
        repo = "example/reference"
        session = None

        def pointer(self):
            return None, None

    def fake_acquire(session, raw, projected, previous, cache, today, **kwargs):
        return {
            "ods/ets": {"state": "included", "last_success_at": "2026-12-03T00:00:02+00:00"},
        }

    def fake_build(raw, out, **kwargs):
        captured["now"] = kwargs["now"]
        (tmp_path / "report.json").write_text(json.dumps({"action": "skip", "degradation_reasons": []}))
        return None

    monkeypatch.setattr(refresh, "acquire", fake_acquire)
    monkeypatch.setattr(refresh, "migration_baseline", lambda api, root: None)
    monkeypatch.setattr(refresh, "build", fake_build)
    refresh.refresh(
        DummyApi(),
        tmp_path / "candidate",
        tmp_path / "report.json",
        now=datetime(2026, 12, 2, 23, 59, 58, tzinfo=timezone.utc),
    )
    assert captured["now"].date() == date(2026, 12, 3)


def test_stage_release_cleans_up_starter_draft_assets(v2_release, tmp_path, monkeypatch):
    api = Writer()
    m = stable_metadata(v2_release)
    root = tmp_path / "candidate"
    root.mkdir()
    for name in (*m["assets"], *m["metadata"]):
        (root / name).write_bytes(b"fixture")
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps(m))
    tag = release_tag(m["build_id"])
    body = f"Reference build {m['build_id']}\n\nManifest SHA-256 {digest(manifest.read_bytes())}"
    draft = api.create_draft(tag, m["commit"], body, prerelease=False)
    draft["assets"]["reference_term.parquet"] = {"id": 999, "name": "reference_term.parquet", "size": 0, "state": "starter"}
    deleted = []
    api.delete_asset = lambda item: (deleted.append(item["name"]), draft["assets"].pop(item["name"], None))
    monkeypatch.setattr(promote, "verify", lambda *args: m)
    promote.stage_release(api, root, digest(manifest.read_bytes()), "stable", tmp_path / "scratch")
    assert deleted == ["reference_term.parquet"]
    assert not api.releases[tag]["draft"]
