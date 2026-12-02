import json
from pathlib import Path

from ingest.contract import attribution_markdown
from ingest.v2.metadata_schema import SCHEMAS
from ingest.v2.package import dictionary
from ingest.v2.schema import contract

ROOT = Path(__file__).resolve().parents[1]


def test_dictionary_matches_the_contract():
    saved = (ROOT / "docs" / "data_dictionary.md").read_text(encoding="utf-8")
    assert saved == dictionary()


def test_generated_machine_contract_and_metadata_schemas():
    docs = ROOT / "docs"
    assert json.loads((docs / "reference_contract.json").read_text(encoding="utf-8")) == json.loads(json.dumps(contract()))
    for name, schema in SCHEMAS.items():
        filename = name.replace(".json", ".schema.json")
        assert json.loads((docs / filename).read_text(encoding="utf-8")) == schema


def test_attribution_names_the_sources():
    text = attribution_markdown(2026)
    assert "Open Government Licence" in text
    assert "Care Quality Commission" in text
    assert "2026" in text
