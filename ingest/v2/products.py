"""Public projection allowlists and adapters for the current catalogue."""

import csv
import json
from pathlib import Path

from ingest.convert import CIW_COLUMNS, CIW_EXTENT_FIELDS, INSPECTORATE_COLUMNS, RQIA_FIELDS, RQIA_OPTIONAL_FIELDS, OUTPUT_FIELDS
from ingest.cqc_spreadsheet import ACTIVE_COLUMNS, DEACTIVATED_COLUMNS
from .errors import PipelineError
from .identity import calendar, canonical, normalise, has_role

SEEDS = Path(__file__).resolve().parents[2] / "dbt" / "seeds"
ODS = {
    "etr": ("organisation", "England"), "ephp": ("organisation", "England"),
    "eother": ("organisation", "England"), "wlhb": ("organisation", "Wales"),
    "niorg": ("organisation", "Northern Ireland"), "ets": ("site", None),
    "ephpsite": ("site", None), "wlhbsite": ("site", "Wales"),
    "epraccur": ("practice", "Wales"), "npraccur": ("practice", "Northern Ireland"),
}
# Each row declares the native identity field, namespace, grain and national scope.
REGISTERS = {
    "cqc/locations": ("cqc_location_id", "cqc_location", "service", "England", ACTIVE_COLUMNS),
    "cqc/deactivated_locations": ("cqc_location_id", "cqc_location", "service", "England", DEACTIVATED_COLUMNS),
    "ciw/services": ("service_urn", "ciw_service", "service", "Wales", OUTPUT_FIELDS["ciw"]),
    "care_inspectorate/services": ("service_id", "care_inspectorate_service", "service", "Scotland", INSPECTORATE_COLUMNS.values()),
    "rqia/services": ("service_id", "rqia_service", "service", "Northern Ireland", OUTPUT_FIELDS["rqia"]),
    "phs/hospitals": ("hospital_code", "phs_hospital", "site", "Scotland", OUTPUT_FIELDS["phs_hospitals"]),
    "phs/gp_practices": ("practice_code", "phs_practice", "practice", "Scotland", OUTPUT_FIELDS["phs_practices"]),
    "maintained/ni_hsc_hospitals": ("site_key", "hsc_seed_site", "site", "Northern Ireland",
                                   "name town postcode trust_code checked_on site_key".split()),
}
PRODUCTS = ["ods/" + p for p in ODS] + list(REGISTERS)
LOOKUPS = ("ons/postcodes", "phs/council_board", *("ons/names/" + k for k in ("CTRY", "CTY", "RGN", "LAD", "ICB", "SICBL")))
LOOKUP_FIELDS = {
    "ons/postcodes": "postcode_compact,country_code,region_code,county_code,local_authority_code,icb_code,sicbl_code,terminated",
    "phs/council_board": "council_code,council_name,health_board_code,health_board_name",
    **{"ons/names/" + code: "code,name,ods_code" if code in ("ICB", "SICBL") else "code,name"
       for code in ("CTRY", "CTY", "RGN", "LAD", "ICB", "SICBL")},
}
PROJECTION_VERSION = "public-fields-5"
LOOKUP_VERSION = "lookup-2"
PROVIDER_FIELDS = {"provider_name","provider_type","provider_urn","provider_id","company_number",
                   "charity_number","provider_registered_on","provider_address_1","provider_address_2","provider_address_3",
                   "provider_town","provider_postcode","provider_ownership"}
# Statutory offices have an explicit public-body label in these products.
# A corporate registration alone does not distinguish business and home addresses.
PUBLIC_OFFICE = {"NHS BODY", "LOCAL AUTHORITY", "LOCAL HEALTH BOARD"}
PROVIDER_ADDRESS_FIELDS = ("provider_address_1", "provider_address_2", "provider_address_3", "provider_town", "provider_postcode")
ODS_FIELDS = {
    "code":0, "name":1, "address_1":4, "address_2":5, "address_3":6, "town":7,
    "postcode":9, "legal_start":10, "legal_end":11, "status":12, "role":13,
}
ODS_EXTRA = {
    "ets": {"operator":14}, "ephpsite": {"operator":14},
    "epraccur": {"commissioner":14, "operator_legal_start":15, "operator_legal_end":16, "operator":23,
                  "allocation_subtype":13, "role":None, "prescribing_setting_roles":25},
    "npraccur": {"high_level_geography":3},
}


EVIDENCE_FIELDS = {
    product: set(fields) - {"max_approved_places", "other_service_postcodes", "domiciliary_area"}
    for product, (_, _, _, _, fields) in REGISTERS.items()
}


def ods_fields(product):
    fields = ODS_FIELDS | ODS_EXTRA.get(product.split("/")[1], {})
    if product in ("ods/ephp", "ods/eother"):
        # Independent and unqualified other-provider offices have no approved
        # premises/conformance use. Suppress them in publication and cache.
        return {k:v for k,v in fields.items() if k not in ("address_1","address_2","address_3","town","postcode")}
    return fields


def protect_provider_address(row):
    if normalise(row.get("provider_ownership") or row.get("provider_type")) not in PUBLIC_OFFICE:
        for field in PROVIDER_ADDRESS_FIELDS:
            row.pop(field, None)


def projection_path(product):
    return product + (".parquet" if product in LOOKUPS else ".jsonl")


def project_file(raw, product, path, *, require_evidence=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8", newline="\n") as out:
        for locator, row in read_product(raw, product, require_evidence=require_evidence):
            out.write(canonical([locator, sorted(row.items())]) + "\n")
            count += 1
    if not count:
        raise PipelineError(f"Empty projection for {product}")
    return count


def read_projection(path, product):
    fields = ods_fields(product) if product.startswith("ods/") else REGISTERS[product][4]
    identity = properties(product)[0]
    last_locator = 0
    with path.open(encoding="utf-8") as source:
        for line in source:
            locator, pairs = json.loads(line)
            row = dict(pairs)
            if (type(locator) is not int or locator <= last_locator or len(row) != len(pairs)
                    or not row.keys() <= set(fields) or not row.get(identity, "").strip()
                    or any(not isinstance(value, str) for value in row.values())):
                raise PipelineError(f"Invalid cached projection for {product}")
            last_locator = locator
            declared = len(row)
            protect_provider_address(row)
            if len(row) != declared:
                raise PipelineError(f"Invalid provider address in {product} projection")
            yield locator, row


def properties(product):
    if product.startswith("ods/"):
        kind, country = ODS[product.split("/")[1]]
        return "code", "ods", kind, country
    return REGISTERS[product][:4]


NATIVE_FIELDS = {
    "cqc/locations": ACTIVE_COLUMNS, "cqc/deactivated_locations": DEACTIVATED_COLUMNS,
    "ciw/services": {out:native for native,out in CIW_COLUMNS.items()} | CIW_EXTENT_FIELDS,
    "care_inspectorate/services": {out:native for native,out in INSPECTORATE_COLUMNS.items()},
    "rqia/services": {out:native for native,out in (RQIA_FIELDS | RQIA_OPTIONAL_FIELDS).items()},
    "phs/hospitals": dict(hospital_code="HospitalCode",name="HospitalName",health_board_code="HealthBoard",
                          council_code="CouncilArea",postcode="Postcode",
                          **{f"address_{i}":f"AddressLine{i}" for i in range(1,5)}),
    "phs/gp_practices": dict(practice_code="PracticeCode",name="GPPracticeName",health_board_code="HB",practice_type="PracticeType",
                             postcode="Postcode",**{f"address_{i}":f"AddressLine{i}" for i in range(1,5)}),
}


def source_field(product, field):
    if product.startswith("ods/"):
        column = ods_fields(product).get(field)
        if column is not None:
            return f"column:{column+1}"
    return NATIVE_FIELDS.get(product, {}).get(field, field)


def read_product(root, product, *, require_evidence=False):
    ods = product.startswith("ods/")
    path = SEEDS / "ni_hsc_hospitals.csv" if product.startswith("maintained/") else root / (product + ".csv")
    with path.open(newline="", encoding="utf-8-sig", errors="strict") as handle:
        if ods:
            minimum = 10
            if require_evidence:
                from .intake import REGISTRY
                minimum = max(minimum, REGISTRY[product].minimum_columns,
                              max(i for i in ods_fields(product).values() if i is not None) + 1)
            for i, values in enumerate(csv.reader(handle), 1):
                if len(values) < minimum or not values[0].strip():
                    raise PipelineError(f"Invalid {product} identity at row {i}")
                row = {name: values[index] for name, index in ods_fields(product).items()
                       if index is not None and index < len(values)}
                if product == "ods/epraccur":
                    if not row["code"].upper().startswith("W") or not has_role(row.get("prescribing_setting_roles"), "RO76"):
                        continue
                yield i, row
        else:
            reader = csv.DictReader(handle)
            fields = REGISTERS[product][4]
            native = REGISTERS[product][0]
            if not {native, "name"}.issubset(reader.fieldnames or []):
                raise PipelineError(f"Missing identity/name in {product}")
            if require_evidence:
                missing = EVIDENCE_FIELDS[product] - set(reader.fieldnames or [])
                if missing:
                    raise PipelineError(f"{product} missing evidence columns: " + ", ".join(sorted(missing)))
            for i, raw in enumerate(reader, 2):
                row = {k:raw[k] for k in fields if k in raw and raw[k] is not None}
                if row[native] == "Location ID":
                    continue
                if not row[native].strip():
                    raise PipelineError(f"Missing identity in {product} row {i}")
                if product == "ciw/services" and row.get("updated", "").strip() and calendar(row["updated"]) is None:
                    raise PipelineError(f"Invalid CIW update date at row {i}")
                protect_provider_address(row)
                yield i, row
