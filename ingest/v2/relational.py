"""Run the shared dbt relational stages on the publisher's typed DuckDB inputs."""

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

MODELS = Path(__file__).resolve().parents[2] / "dbt" / "reference" / "models"
DAG = ("profiles", "site_observations", "selected", "organisation_universe", "organisation_observations", "organisation_profiles",
       "site_identity_candidates")
TEMPLATES = Environment(loader=FileSystemLoader(MODELS), undefined=StrictUndefined)


def selection_stages(db):
    for model in DAG:
        sql = TEMPLATES.get_template(model + ".sql").render(source=lambda _, table: table, ref=lambda name: name)
        db.execute(f"create table {model} as {sql}")
