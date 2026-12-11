"""Executable schemas for the release's versioned acquisition and comparison metadata."""

from collections import Counter
import re

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError

from ingest.channel import SHA256
from .errors import PipelineError
from .operations import enrichment_state
from .bridge import AGE_DAYS, OUTCOMES, VERSION as BRIDGE_VERSION, instant

VERSION = "1.0.0"
TEXT = {"type":"string","minLength":1}
NULL_TEXT = {"type":["string","null"],"minLength":1}
SHA = {"type":"string","pattern":f"^{SHA256}$"}
NULL_SHA = {"anyOf":[SHA,{"type":"null"}]}
DATE_TIME = {"type":["string","null"],"format":"date-time"}
AGE = {"type":["integer","null"],"minimum":0}
BOOL = {"type":"boolean"}


def object_schema(fields, **extra):
    return {"type":"object", "properties":fields,"required":list(fields),"additionalProperties":False,**extra}


ACQUISITION = object_schema({
    "schema_version":{"const":VERSION}, "projection_version":{"const":BRIDGE_VERSION},
    "age_days":{"const":AGE_DAYS}, "universe_sha256":SHA,
    "totals":{"type":"object","propertyNames":{"enum":list(OUTCOMES)},
              "additionalProperties":{"type":"integer","minimum":0}},
    "requests":{"type":"array","items":object_schema({
        "product_id":{"const":"ord/organisation"},"record_namespace":{"const":"ods"},
        "canonical_identifier":{"type":"string","pattern":"^[A-Z0-9]{2,12}$"},
        "lookup_outcome":{"enum":list(OUTCOMES)},"response_sha256":NULL_SHA,
        "source_edition_id":NULL_TEXT,"last_attempt_at":DATE_TIME,"last_success_at":DATE_TIME,
        "cache_used":BOOL,"cache_age_days":AGE,"freshness_state":{"enum":["fresh","cached_usable","stale","unknown"]},
        "failure_reason":NULL_TEXT,
    }, allOf=[
        {"if":{"properties":{"lookup_outcome":{"enum":["success_empty","success_nonempty"]}}},
         "then":{"properties":{"last_attempt_at":TEXT,"last_success_at":TEXT,"response_sha256":SHA,
                               "failure_reason":{"type":"null"}}}},
        {"if":{"properties":{"lookup_outcome":{"const":"success_nonempty"}}},
         "then":{"properties":{"source_edition_id":TEXT}}},
        {"if":{"properties":{"lookup_outcome":{"const":"success_empty"}}},
         "then":{"properties":{"source_edition_id":{"type":"null"}}}},
        {"if":{"properties":{"lookup_outcome":{"const":"failed"}}},
         "then":{"properties":{"last_attempt_at":TEXT,"failure_reason":TEXT}}},
        {"if":{"properties":{"lookup_outcome":{"const":"not_attempted"}}},
         "then":{"properties":{k:{"type":"null"} for k in ("last_attempt_at","last_success_at","failure_reason")}}},
        {"if":{"properties":{"last_success_at":{"type":"null"}}},
         "then":{"properties":{"cache_age_days":{"type":"null"},"freshness_state":{"const":"unknown"},
                               "response_sha256":{"type":"null"},"source_edition_id":{"type":"null"},
                               "cache_used":{"const":False}}},
         "else":{"properties":{"cache_age_days":{"type":"integer"},"response_sha256":SHA}}},
    ])},
})

DIFF = {
    "type":"object", "required":["schema_version","comparison_kind","identity_change_details","v1_migration"],
    "additionalProperties":False,
    "properties":{
        "schema_version":{"const":VERSION},
        "comparison_kind":{"enum":["adjacent_v2","first_v2","incompatible_baseline"]},
        "previous_build_id":TEXT,
        "unavailable_reason":TEXT,
        "identity_change_details":{"type":"object","additionalProperties":{"type":"object","required":["reasons"],
                                         "properties":{"reasons":{"type":"array","items":TEXT,"minItems":1}}}},
        "v1_migration":{"type":"object","properties":{"status":{"enum":["compared","unavailable"]}},
                        "required":["status"], "allOf":[
                            {"if":{"properties":{"status":{"const":"compared"}}},
                             "then":{"required":["build_id","contract_sha256","bundle_sha256","cache_sha256","locations","direct_links"]}},
                            {"if":{"properties":{"status":{"const":"unavailable"}}},"then":{"required":["reason"]}},
                        ]},
        "semantic_inputs":{"type":"object"},
        "semantic_input_profiles":{"type":"object","additionalProperties":TEXT},
        "changed_claims":{"type":"object"},
        "native_instance_conflicts":{"type":"array","items":TEXT},
        "native_instance_conflict_details":{"type":"object","additionalProperties":{"type":"object"}},
    },
    "allOf":[
        {"if":{"properties":{"comparison_kind":{"const":"adjacent_v2"}}},
         "then":{"required":["previous_build_id"]},"else":{"not":{"required":["previous_build_id"]}}},
    ],
}

SCHEMAS = {"acquisition_status.json":ACQUISITION,"release_diff.json":DIFF}
VALIDATORS = {name:Draft202012Validator(schema,format_checker=FormatChecker()) for name,schema in SCHEMAS.items()}


def verify_json(acquisition,diff,manifest):
    for name,payload in (("acquisition_status.json",acquisition),("release_diff.json",diff)):
        try:
            VALIDATORS[name].validate(payload)
        except ValidationError as exc:
            path = ".".join(map(str,exc.absolute_path))
            raise PipelineError(f"Invalid {name} at {path or 'root'} ({exc.validator})") from None
    requests = acquisition["requests"]
    codes = [r["canonical_identifier"] for r in requests]
    if codes!=sorted(set(codes)) or acquisition["totals"]!=dict(Counter(r["lookup_outcome"] for r in requests)):
        raise PipelineError("Acquisition ledger inventory mismatch")
    if diff["comparison_kind"]!=manifest["comparison_kind"]:
        raise PipelineError("Comparison kind differs from manifest")
    if manifest.get("enrichment_state") != enrichment_state(acquisition):
        raise PipelineError("Enrichment state differs from usable lookup evidence")
    for row in requests:
        if row["last_success_at"]:
            success = instant(row["last_success_at"])
            attempt = instant(row["last_attempt_at"]) if row["last_attempt_at"] else None
            age = (instant(manifest["built_at"]).date()-success.date()).days
            state = ("stale" if age>AGE_DAYS else "fresh" if age==0 and row["lookup_outcome"].startswith("success")
                     else "cached_usable")
            if (attempt is None or success>attempt or age!=row["cache_age_days"] or state!=row["freshness_state"]
                    or (row["lookup_outcome"].startswith("success") and success != attempt)):
                raise PipelineError("Lookup age and freshness disagree with the successful check")
            if row["cache_used"] != (row["source_edition_id"] is not None and state!="fresh"):
                raise PipelineError("Lookup cache use disagrees with the included projection")
