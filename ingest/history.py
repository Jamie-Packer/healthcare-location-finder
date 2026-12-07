"""Keep dbt snapshot rows across ephemeral build machines."""

from __future__ import annotations

from pathlib import Path

import duckdb
from ingest.geography import public_postcodes

SNAPSHOT = "snap_location"
REQUIRED = {
    "location_id",
    "name",
    "parent_name",
    "dbt_scd_id",
    "dbt_updated_at",
    "dbt_valid_from",
    "dbt_valid_to",
}
ADDED = {
    "postcode": "VARCHAR",
    "ods_code": "VARCHAR",
    "nhs_code": "VARCHAR",
    "service_type": "VARCHAR",
    "regulator_id": "VARCHAR",
    "country_name": "VARCHAR",
    "health_area_code": "VARCHAR",
    "health_area_source": "VARCHAR",
}


def _public_geography(connection):
    # Older snapshots lack the provenance needed to retain a BT area mapping.
    # Native source-area assertions stay available when explicitly identified.
    present = {r[0] for r in connection.execute(f"describe {SNAPSHOT}").fetchall()}
    for name in ('health_area_code', 'health_area_source'):
        if name not in present:
            connection.execute(f"alter table {SNAPSHOT} add column {name} VARCHAR")
    connection.execute(f"""update {SNAPSHOT} set health_area_code=null
        where not ({public_postcodes('postcode')})
        and coalesce(health_area_source,'')<>'source_record'""")


def _sql_path(path: Path) -> str:
    return path.as_posix().replace("'", "''")


def restore_history(database: Path, history: Path) -> bool:
    """Load a previous snapshot export. Returns false when there is nothing to load."""
    if not history.exists() or history.stat().st_size == 0:
        print("no previous location history", flush=True)
        return False
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect(database.as_posix())
    try:
        columns = {
            row[0]
            for row in connection.sql(
                f"describe select * from read_parquet('{_sql_path(history)}')"
            ).fetchall()
        }
        if not REQUIRED <= columns:
            print("previous location history does not match this snapshot; starting again", flush=True)
            return False
        connection.execute(
            f"create or replace table {SNAPSHOT} as select * from read_parquet('{_sql_path(history)}')"
        )
        present = {row[0] for row in connection.execute(f"describe {SNAPSHOT}").fetchall()}
        for name, kind in ADDED.items():
            if name not in present:
                connection.execute(f"alter table {SNAPSHOT} add column {name} {kind}")
        _public_geography(connection)
        present = {row[0] for row in connection.execute(f"describe {SNAPSHOT}").fetchall()}
        if "nhs_code" in present and "ods_code" in present:
            connection.execute(
                f"update {SNAPSHOT} set nhs_code = ods_code "
                "where nhs_code is null and ods_code is not null"
            )
    finally:
        connection.close()
    print(f"restored {history.name}", flush=True)
    return True


def export_history(database: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Match dbt's read-write connection. A read-only connect in the same
    # process is rejected while that connection is still open.
    connection = duckdb.connect(database.as_posix())
    try:
        tables = {row[0] for row in connection.execute("show tables").fetchall()}
        if SNAPSHOT not in tables:
            raise RuntimeError(f"{SNAPSHOT} was not created")
        _public_geography(connection)
        connection.execute(
            f"copy (select * from {SNAPSHOT}) to '{_sql_path(dest)}' (format parquet)"
        )
    finally:
        connection.close()
    print(f"wrote {dest.name}", flush=True)
