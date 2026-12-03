from ingest import refresh
from ingest.registry import SPECS
from ingest.sources import RemoteFile


def _remote(spec) -> RemoteFile:
    return RemoteFile(key=spec.key, url=f"https://example.invalid/{spec.key}", sha256="same")


def _previous() -> dict:
    return {
        "sources": [
            {"key": spec.key, "url": f"https://example.invalid/{spec.key}", "sha256": "same"}
            for spec in SPECS
        ]
    }


def _patch(monkeypatch, landed_hash: str) -> None:
    monkeypatch.setattr(refresh, "discover_spec", lambda session, spec: _remote(spec))
    monkeypatch.setattr(refresh, "identity_unchanged", lambda current, previous: previous is not None)
    monkeypatch.setattr(refresh, "measure_source", lambda raw, spec: 1)
    monkeypatch.setattr(
        refresh,
        "land_spec",
        lambda session, spec, refresh: RemoteFile(key=spec.key, url="", sha256=landed_hash),
    )


def test_unchanged_sources_skip_the_rebuild(monkeypatch):
    _patch(monkeypatch, "same")
    assert refresh._unchanged(None, _previous(), force=False)


def test_a_changed_source_rebuilds(monkeypatch):
    _patch(monkeypatch, "different")
    prelanded = {}
    assert not refresh._unchanged(None, _previous(), force=False, prelanded=prelanded)
    assert prelanded
    assert not refresh._unchanged(None, _previous(), force=True)


def test_can_skip_requires_normal_status_and_matching_code_fingerprint():
    from ingest.contract import SCHEMA_VERSION, contract_sha256

    good = {
        "schema_version": SCHEMA_VERSION,
        "contract_sha256": contract_sha256(),
        "code_fingerprint": refresh.code_fingerprint(),
        "build_status": "normal",
    }
    assert refresh._can_skip_for_previous(good)
    assert not refresh._can_skip_for_previous({**good, "build_status": "degraded"})
    assert not refresh._can_skip_for_previous({**good, "code_fingerprint": "old-hash"})
    assert not refresh._can_skip_for_previous({**good, "code_fingerprint": None})


def test_write_cache_excludes_missing_placeholders(tmp_path, monkeypatch):
    import zipfile

    raw = tmp_path / "raw"
    monkeypatch.setattr(refresh, "RAW", raw)
    present = raw / "ods" / "etr.csv"
    present.parent.mkdir(parents=True)
    present.write_text("row\n", encoding="utf-8")
    placeholder = raw / "phs" / "hospitals.csv"
    placeholder.parent.mkdir(parents=True)
    placeholder.write_text("hospital_code,name\n", encoding="utf-8")

    dest = tmp_path / "source-cache.zip"
    refresh._write_cache(dest, included_keys={"ods/etr.csv"})
    with zipfile.ZipFile(dest) as archive:
        names = set(archive.namelist())
    assert "ods/etr.csv" in names
    assert "phs/hospitals.csv" not in names


def test_resolve_previous_falls_back_to_latest_immutable_release(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(refresh, "PREVIOUS", tmp_path / "previous")
    monkeypatch.setattr(
        refresh,
        "_latest_immutable_tag",
        lambda session: "data-20261116T123638Z-c15bffe",
    )

    def _fake_download(session, name, dest, tag=None):
        if tag == "data-latest":
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps({"build_id": "20261116T123638Z-c15bffe"}), encoding="utf-8")
        return True

    monkeypatch.setattr(refresh, "_download_asset", _fake_download)
    manifest, tag = refresh.resolve_previous(None)
    assert tag == "data-20261116T123638Z-c15bffe"
    assert manifest["build_id"] == "20261116T123638Z-c15bffe"


def test_workflows_share_one_serial_v2_writer():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    refresh = yaml.safe_load((root/"refresh.yml").read_text(encoding="utf-8"))
    promotion = yaml.safe_load((root/"reference_v2_promote.yml").read_text(encoding="utf-8"))
    cache = yaml.safe_load((root/"ods_bridge_cache.yml").read_text(encoding="utf-8"))
    assert refresh["jobs"]["promote"]["uses"] == "./.github/workflows/reference_v2_promote.yml"
    assert promotion["jobs"]["promote"]["concurrency"] == {"group":"reference-v2-channel-promotion","cancel-in-progress":False}
    assert refresh["jobs"]["build"]["permissions"] == {"contents":"read","actions":"read"}
    assert cache["jobs"]["collect"]["permissions"] == {"contents":"read","actions":"read"}
    for name in ("refresh.yml","reference_v2_promote.yml","ods_bridge_cache.yml"):
        assert "data-latest" not in (root/name).read_text()


def test_one_scheduled_publisher_with_legacy_fallback():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    refresh = yaml.load((root / "refresh.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    call = refresh["jobs"]["legacy"]
    v2 = refresh["jobs"]["build"]
    legacy = yaml.load((root / Path(call["uses"]).name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert refresh["on"]["schedule"] == [{"cron": "0 4 * * 1"}]
    assert set(legacy["on"]) == {"workflow_call", "workflow_dispatch"}
    recovery = legacy["on"]["workflow_dispatch"]["inputs"]
    assert set(recovery) == {"force", "reset_history"}
    assert all(value["type"] == "boolean" and value["default"] == "false" for value in recovery.values())
    assert call["if"].startswith("github.event_name == 'schedule' &&")
    assert "REFERENCE_V2_PROMOTION_ENABLED != 'true'" in call["if"]
    assert "github.ref_name != " in call["if"]
    assert "REFERENCE_V2_PROMOTION_ENABLED == 'true'" in v2["if"]
    assert "github.ref_name == " in v2["if"]
    for job in legacy["jobs"].values():
        assert all(call["permissions"][key] == "write" for key in job["permissions"])
    step = next(step for step in legacy["jobs"]["build"]["steps"] if "legacy_main()" in step.get("run", ""))
    assert "inputs.force" in step["env"]["FORCE_REFRESH"]
    assert "inputs.reset_history" in step["env"]["RESET_HISTORY"]

