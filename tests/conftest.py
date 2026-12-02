from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def fixture_mart() -> Path:
    from ingest.build import dbt_build

    return dbt_build(fixtures=True)


@pytest.fixture(scope="session")
def v2_release(tmp_path_factory):
    from datetime import datetime, timezone

    from ingest.v2.publisher import build

    out = tmp_path_factory.mktemp("reference") / "release"
    build(ROOT / "dbt" / "fixtures", out, fixtures=True,
          now=datetime(2026, 12, 2, tzinfo=timezone.utc))
    return out
