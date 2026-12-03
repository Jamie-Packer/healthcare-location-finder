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


def validate_relations(db):
    """Execute the dbt singular tests over the same resolved candidate tables."""
    from .errors import PipelineError

    templates = Environment(loader=FileSystemLoader(MODELS.parent / "tests"), undefined=StrictUndefined)
    for path in sorted((MODELS.parent / "tests").glob("*.sql")):
        sql = templates.get_template(path.name).render(source=lambda _, table: table, ref=lambda name: name)
        if db.execute(f"select 1 from ({sql}) failures limit 1").fetchone():
            raise PipelineError(f"Relational test failed: {path.stem}")
