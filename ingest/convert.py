"""Turn publisher files into the small tables the models read.

Person columns (managers, named individuals, email addresses) are never written
out. Social care is limited to the adult services the England register covers.
"""

from __future__ import annotations

import csv
from io import StringIO
from pathlib import Path
import re

from ingest.v2.identity import postcode
from ingest.v2.errors import SourceSchemaError

CIW_KEEP = {
    "Care Home Service": {"Adults With Nursing", "Adults Without Nursing"},
    "Domiciliary Support Service": None,
    "Adult Placement Service": None,
}
CIW_COLUMNS = {
    "Service URN": "service_urn",
    "Service name": "name",
    "Known as": "known_as",
    "Service type": "service_type",
    "Service sub-type": "service_subtype",
    "Service address line 1": "address_1",
    "Service address line 2": "address_2",
    "Service address line 3": "address_3",
    "Service town/city": "town",
    "Service postcode": "postcode",
    "Service address UPRN": "uprn",
    "Provider address line 1": "provider_address_1",
    "Provider address line 2": "provider_address_2",
    "Provider address line 3": "provider_address_3",
    "Provider town/city": "provider_town",
    "Provider postcode": "provider_postcode",
    "Local authority": "local_authority",
    "Provider URN": "provider_urn",
    "Provider name": "provider_name",
    "Provider type": "provider_type",
    "Company number": "company_number",
    "Charity number": "charity_number",
    "Provider registration date": "provider_registered_on",
    "Last updated on": "updated",
}
CIW_AREA_LABELS = {
    "blaenau gwent","bridgend","caerphilly","cardiff","carmarthenshire","ceredigion",
    "conwy","denbighshire","flintshire","gwynedd","isle of anglesey","merthyr tydfil",
    "monmouthshire","neath port talbot","newport","pembrokeshire","powys","rhondda cynon taf",
    "swansea","torfaen","vale of glamorgan","wrexham",
}
CIW_EXTENT_FIELDS = {"other_service_postcodes":"Other service address(es)", "domiciliary_area":"Domiciliary care area"}

CARE_HOME_SUBTYPES = {
    "Older People",
    "Learning Disabilities",
    "Mental Health Problems",
    "Physical and Sensory Impairment",
    "Alcohol and Drugs Rehabilitation",
    "Respite Care and Short Breaks",
    "Blood Borne Virus",
}
INSPECTORATE_KEEP = {
    "Care Home Service": CARE_HOME_SUBTYPES,
    "Support Service": {"Care at Home"},
    "Housing Support Service": None,
    "Nurse Agency": None,
    "Adult Placement Service": None,
}
INSPECTORATE_COLUMNS = {
    "CSNumber": "service_id",
    "CareService": "service_type",
    "Subtype": "service_subtype",
    "ServiceName": "name",
    "Address_line_1": "address_1",
    "Address_line_2": "address_2",
    "Address_line_3": "address_3",
    "Service_town": "town",
    "Service_Postcode": "postcode",
    "SP_number": "provider_id",
    "ServiceProvider": "provider_name",
    "DateReg": "registered_on",
    "ServiceStatus": "status",
    "ChopUPRN": "uprn",
    "Combined_Service_": "combined_service",
    "CaseNumber_Combined": "combined_case",
    "Health_Board_Name": "health_board_name",
    "Council_Area_Name": "council_name",
}

RQIA_CATEGORIES = {
    "Nursing (NH)",
    "Residential (RC)",
    "Domiciliary Care Agency (DCA)",
    "Nursing Agency (NA)",
    "Independent Hospital (IH)",
    "Independent Hospital (IH) - Dental Treatment",
    "Independent Clinic (IC)",
    "Independent Medical Agency (IMA)",
    "Adult Placement Agency (APA)",
}
RQIA_FIELDS = {
    "Service ID": "service_id",
    "Service": "name",
    "Address Line1": "address_1",
    "Address Line2": "address_2",
    "Town": "town",
    "Postcode": "postcode",
    "Category": "category",
    "Provider": "provider_name",
}
RQIA_OPENDATA_FIELDS = {
    "Service Name": "name",
    "Address Line1": "address_1",
    "Address Line2": "address_2",
    "Town": "town",
    "Postcode": "postcode",
    "Service Type": "category",
    "Provider": "provider_name",
}
RQIA_OPTIONAL_FIELDS = {"Max Approved Places": "max_approved_places"}
RQIA_EMBEDDED_ID = re.compile(r"^(.*?)\s*\((\d+)\)\s*$")


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clean(value: object) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    return "" if text.lower() == "nan" else text


def _supplied(value: object) -> str:
    return "" if value is None else str(value)


def _keep(service_type: str, subtype: str, allowed: dict[str, set[str] | None]) -> bool:
    rule = allowed.get(service_type)
    if rule is None and service_type not in allowed:
        return False
    if rule is None:
        return True
    return subtype in rule


def _write(dest: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if rows:
        present = set().union(*(row.keys() for row in rows))
        fieldnames = [field for field in fieldnames if field in present]
    with dest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


CIW_REQUIRED = (
    "Service URN",
    "Service name",
    "Service type",
    "Service sub-type",
    "Service postcode",
    "Provider name",
)
INSPECTORATE_REQUIRED = (
    "CSNumber",
    "CareService",
    "Subtype",
    "ServiceName",
    "Service_Postcode",
    "ServiceStatus",
)
PHS_HOSPITAL_REQUIRED = ("HospitalCode", "HospitalName", "Postcode", "HealthBoard", "CouncilArea",
                         "AddressLine1", "AddressLine2", "AddressLine3", "AddressLine4")
PHS_PRACTICE_REQUIRED = ("PracticeCode", "GPPracticeName", "Postcode", "HB", "PracticeType",
                         "AddressLine1", "AddressLine2", "AddressLine3", "AddressLine4")
PHS_BOARD_REQUIRED = ("CA", "HB", "HBName")


def _require_headers(fieldnames: list[str] | None, required: tuple[str, ...], label: str) -> None:
    present = {name.strip() for name in (fieldnames or []) if name}
    missing = [name for name in required if name not in present]
    if missing:
        raise SourceSchemaError(f"{label} is missing columns: " + ", ".join(missing))


def _mapped_rows(
    source: Path,
    columns: dict[str, str],
    allowed: dict[str, set[str] | None],
    required: tuple[str, ...],
    label: str,
    status_column: str | None = None,
) -> list[dict[str, str]]:
    reader = csv.DictReader(StringIO(_read_text(source)))
    _require_headers(reader.fieldnames, required, label)
    rows: list[dict[str, str]] = []
    for record in reader:
        if status_column is not None:
            status = _clean(record.get(status_column)).lower()
            if status not in {"", "active"}:
                continue
        service_type = _clean(record.get("Service type") or record.get("CareService"))
        subtype = _clean(record.get("Service sub-type") or record.get("Subtype"))
        if not _keep(service_type, subtype, allowed):
            continue
        mapped = {out_name: _supplied(record[header]) for header, out_name in columns.items() if header in record}
        if _clean(mapped.get("service_urn") or mapped.get("service_id")):
            if label == "CIW register":
                # Retain structured clues, not the remaining free text.
                other = record.get(CIW_EXTENT_FIELDS["other_service_postcodes"])
                if other:
                    tokens = re.findall(r"\b[A-Z]{1,2}[0-9][A-Z0-9]?\s?[0-9][A-Z]{2}\b", other, re.I)
                    mapped["other_service_postcodes"] = "\n".join(t for t in tokens if postcode(t))
                area = _clean(record.get(CIW_EXTENT_FIELDS["domiciliary_area"]))
                if area.casefold() in CIW_AREA_LABELS:
                    mapped["domiciliary_area"] = area
            rows.append(mapped)
    return rows


def convert_ciw(source: Path, dest: Path) -> int:
    rows = _mapped_rows(source, CIW_COLUMNS, CIW_KEEP, CIW_REQUIRED, "CIW register")
    return _write(dest, [*CIW_COLUMNS.values(),*CIW_EXTENT_FIELDS], rows)


def convert_care_inspectorate(source: Path, dest: Path) -> int:
    rows = _mapped_rows(
        source,
        INSPECTORATE_COLUMNS,
        INSPECTORATE_KEEP,
        INSPECTORATE_REQUIRED,
        "Care Inspectorate register",
        status_column="ServiceStatus",
    )
    return _write(dest, list(INSPECTORATE_COLUMNS.values()), rows)


def _rqia_header(rows: list[tuple]) -> tuple[int, str] | None:
    for index, row in enumerate(rows[:15]):
        values = [_clean(cell) for cell in row]
        if "Service ID" in values and "Postcode" in values:
            return index, "rqia"
        if "Service Name" in values and "Service Type" in values and "Postcode" in values:
            return index, "opendatani"
    return None


def convert_rqia(source: Path, dest: Path) -> int:
    import openpyxl

    workbook = openpyxl.load_workbook(source, read_only=True, data_only=True)
    try:
        sheet = workbook[workbook.sheetnames[0]]
        grid = [tuple(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()
    located = _rqia_header(grid)
    if located is None:
        raise SourceSchemaError("RQIA register has no Service ID header")
    header_at, layout = located
    headers = [_clean(cell) for cell in grid[header_at]]
    required_fields = RQIA_FIELDS if layout == "rqia" else RQIA_OPENDATA_FIELDS
    indexes = {label: headers.index(label) for label in required_fields if label in headers}
    missing = [label for label in required_fields if label not in indexes]
    if missing:
        raise SourceSchemaError("RQIA register is missing " + ", ".join(missing))
    indexes.update({label:headers.index(label) for label in RQIA_OPTIONAL_FIELDS if label in headers})
    fields = required_fields | RQIA_OPTIONAL_FIELDS
    rows: list[dict[str, str]] = []
    for raw in grid[header_at + 1:]:
        record = {
            label: _supplied(raw[index] if index < len(raw) else "")
            for label, index in (
                (label, indexes[header]) for header, label in fields.items() if header in indexes
            )
        }
        if layout == "opendatani":
            match = RQIA_EMBEDDED_ID.match(_clean(record["name"]))
            if match:
                record["name"] = match.group(1).strip()
                record["service_id"] = match.group(2)
            else:
                record["service_id"] = ""
        if not _clean(record["service_id"]):
            continue
        if record["category"].strip() not in RQIA_CATEGORIES:
            continue
        if not record.get("max_approved_places","").strip().isdecimal():
            record.pop("max_approved_places",None)
        rows.append(record)
    if layout == "opendatani" and not rows:
        raise SourceSchemaError("RQIA OpenDataNI register has no embedded Service IDs")
    return _write(dest, list((RQIA_FIELDS | RQIA_OPTIONAL_FIELDS).values()), rows)


def _csv_records(source: Path, required: tuple[str, ...], label: str) -> list[dict[str, str]]:
    reader = csv.DictReader(StringIO(_read_text(source)))
    _require_headers(reader.fieldnames, required, label)
    return [
        {name.strip(): _supplied(value) for name, value in row.items() if name}
        for row in reader
    ]


def convert_phs_hospitals(source: Path, dest: Path) -> int:
    rows = []
    for record in _csv_records(source, PHS_HOSPITAL_REQUIRED, "PHS hospitals"):
        code = record.get("HospitalCode", "")
        name = record.get("HospitalName", "")
        if not code:
            continue
        rows.append({
            "hospital_code": code,
            "name": name,
            "address_1": record.get("AddressLine1", ""),
            "address_2": record.get("AddressLine2", ""),
            "address_3": record.get("AddressLine3", ""),
            "address_4": record.get("AddressLine4", ""),
            "postcode": record.get("Postcode", ""),
            "health_board_code": record.get("HealthBoard", ""),
            "council_code": record.get("CouncilArea", ""),
        })
    return _write(dest, list(rows[0].keys()) if rows else [
        "hospital_code", "name", "address_1", "address_2", "address_3", "address_4",
        "postcode", "health_board_code", "council_code",
    ], rows)


def convert_phs_practices(source: Path, dest: Path) -> int:
    rows = []
    for record in _csv_records(source, PHS_PRACTICE_REQUIRED, "PHS practices"):
        code = record.get("PracticeCode", "")
        name = record.get("GPPracticeName", "")
        if not code:
            continue
        rows.append({
            "practice_code": code,
            "practice_type": record.get("PracticeType", ""),
            "name": name,
            "address_1": record.get("AddressLine1", ""),
            "address_2": record.get("AddressLine2", ""),
            "address_3": record.get("AddressLine3", ""),
            "address_4": record.get("AddressLine4", ""),
            "postcode": record.get("Postcode", ""),
            "health_board_code": record.get("HB", ""),
        })
    fields = [
        "practice_code", "practice_type", "name", "address_1", "address_2", "address_3", "address_4",
        "postcode", "health_board_code",
    ]
    return _write(dest, fields, rows)


def convert_phs_boards(source: Path, dest: Path) -> int:
    seen: set[str] = set()
    rows = []
    for record in _csv_records(source, PHS_BOARD_REQUIRED, "PHS boards"):
        if record.get("CADateArchived") or record.get("HBDateArchived"):
            continue
        code = record.get("CA", "")
        board = record.get("HB", "")
        name = record.get("HBName", "")
        if not code or not board or code in seen:
            continue
        seen.add(code)
        rows.append({
            "council_code": code,
            "council_name": record.get("CAName", ""),
            "health_board_code": board,
            "health_board_name": name,
        })
    return _write(
        dest,
        ["council_code", "council_name", "health_board_code", "health_board_name"],
        rows,
    )


CONVERTERS = {
    "ciw": convert_ciw,
    "care_inspectorate": convert_care_inspectorate,
    "rqia": convert_rqia,
    "phs_hospitals": convert_phs_hospitals,
    "phs_practices": convert_phs_practices,
    "phs_boards": convert_phs_boards,
}

OUTPUT_FIELDS = {
    "ciw": [*CIW_COLUMNS.values(),*CIW_EXTENT_FIELDS],
    "care_inspectorate": list(INSPECTORATE_COLUMNS.values()),
    "rqia": list((RQIA_FIELDS | RQIA_OPTIONAL_FIELDS).values()),
    "phs_hospitals": [
        "hospital_code", "name", "address_1", "address_2", "address_3", "address_4",
        "postcode", "health_board_code", "council_code",
    ],
    "phs_practices": [
        "practice_code", "practice_type", "name", "address_1", "address_2", "address_3", "address_4",
        "postcode", "health_board_code",
    ],
    "phs_boards": ["council_code", "council_name", "health_board_code", "health_board_name"],
}
