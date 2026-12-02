from datetime import date, datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import zipfile

import pytest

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
