"""Public projection allowlists and adapters for the current catalogue."""

import csv
from pathlib import Path

from ingest.convert import CIW_COLUMNS, INSPECTORATE_COLUMNS, RQIA_FIELDS, OUTPUT_FIELDS
from ingest.cqc_spreadsheet import ACTIVE_COLUMNS, DEACTIVATED_COLUMNS
from .identity import normalise

SEEDS = Path(__file__).resolve().parents[2] / "dbt" / "seeds"
ODS = {
    "etr": ("organisation", "England"), "ephp": ("organisation", "England"),
    "eother": ("organisation", "England"), "wlhb": ("organisation", "Wales"),
    "niorg": ("organisation", "Northern Ireland"), "ets": ("site", "England"),
    "ephpsite": ("site", "England"), "wlhbsite": ("site", "Wales"),
    "epraccur": ("practice", "Wales"), "npraccur": ("practice", "Northern Ireland"),
}
# Each row declares the native identity field, namespace, grain and national scope.
REGISTERS = {
    "cqc/locations": ("cqc_location_id", "cqc_location", "service", "England", ACTIVE_COLUMNS),
    "cqc/deactivated_locations": ("cqc_location_id", "cqc_location", "service", "England", DEACTIVATED_COLUMNS),
    "ciw/services": ("service_urn", "ciw_service", "service", "Wales", CIW_COLUMNS.values()),
    "care_inspectorate/services": ("service_id", "care_inspectorate_service", "service", "Scotland", INSPECTORATE_COLUMNS.values()),
    "rqia/services": ("service_id", "rqia_service", "service", "Northern Ireland", RQIA_FIELDS.values()),
    "phs/hospitals": ("hospital_code", "phs_hospital", "site", "Scotland", OUTPUT_FIELDS["phs_hospitals"]),
    "phs/gp_practices": ("practice_code", "phs_practice", "practice", "Scotland", OUTPUT_FIELDS["phs_practices"]),
    "maintained/ni_hsc_hospitals": ("site_key", "hsc_seed_site", "site", "Northern Ireland",
                                   "name town postcode trust_code checked_on site_key".split()),
}
PRODUCTS = ["ods/" + p for p in ODS] + list(REGISTERS)
PROVIDER_FIELDS = {"provider_name","provider_type","provider_urn","provider_id","company_number",
                   "charity_number","provider_registered_on","provider_address_1","provider_address_2",
                   "provider_town","provider_postcode","provider_ownership"}
# Contact addresses are eligible only for positively identified corporate organisations.
CORPORATE = {"LIMITED COMPANY", "COMPANY", "NHS BODY", "LOCAL AUTHORITY", "CORPORATE BODY"}


def properties(product):
    if product.startswith("ods/"):
        kind, country = ODS[product.split("/")[1]]
        return "code", "ods", kind, country
    return REGISTERS[product][:4]


def read_product(root, product):
    ods = product.startswith("ods/")
    path = SEEDS / "ni_hsc_hospitals.csv" if product.startswith("maintained/") else root / (product + ".csv")
    with path.open(newline="", encoding="utf-8-sig", errors="strict") as handle:
        if ods:
            for i, values in enumerate(csv.reader(handle), 1):
                if len(values) < 10 or not values[0].strip():
                    raise ValueError(f"Invalid {product} identity at row {i}")
                def field(index):
                    return values[index] if index < len(values) else None
                row = {name: field(index) for name, index in {
                    "code":0,"name":1,"address_1":4,"address_2":5,"address_3":6,"town":7,
                    "postcode":9,"legal_start":10,"legal_end":11,"status":12,"role":13,
                }.items()}
                if product == "ods/epraccur":
                    if not row["code"].upper().startswith("W") or field(25) != "RO76":
                        continue
                    row.update(commissioner=field(14), operator=field(23), primary_role=field(25))
                if product in ("ods/ets","ods/ephpsite"):
                    row["operator"] = field(14)
                if product == "ods/npraccur":
                    row.update(alternative=field(4),address_1=field(5),address_2=field(6),address_3=None)
                if properties(product)[2] == "organisation" and product == "ods/ephp":
                    # Independent provider products can include individual providers.
                    for key in ("address_1","address_2","address_3","town","postcode"):
                        row.pop(key, None)
                yield i, {k:v for k,v in row.items() if v is not None}
        else:
            reader = csv.DictReader(handle)
            fields = REGISTERS[product][4]
            native = REGISTERS[product][0]
            if not {native, "name"}.issubset(reader.fieldnames or []):
                raise ValueError(f"Missing identity/name in {product}")
            for i, raw in enumerate(reader, 2):
                row = {k:raw[k] for k in fields if k in raw and raw[k] is not None}
                if row[native] == "Location ID":
                    continue
                if not row[native].strip():
                    raise ValueError(f"Missing identity in {product} row {i}")
                if normalise(row.get("provider_ownership") or row.get("provider_type")) not in CORPORATE:
                    for key in ("provider_address_1","provider_address_2","provider_town","provider_postcode"):
                        row.pop(key, None)
                yield i, row
