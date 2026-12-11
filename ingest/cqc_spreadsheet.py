"""Stream a CQC spreadsheet into a CSV, dropping person columns."""

from __future__ import annotations

import csv
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from ingest.v2.errors import SourceSchemaError

TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
WIDTH = 160

ACTIVE_COLUMNS = {
    "cqc_location_id": "Location ID",
    "name": "Location Name",
    "ods_code": "Location ODS Code",
    "postcode": "Location Postal Code",
    "town": "Location City",
    "address_1": "Location Street Address",
    "address_2": "Location Address Line 2",
    "brand_name": "Brand Name",
    "uprn": "Location UPRN ID",
    "company_number": "Provider Companies House Number",
    "charity_number": "Provider Charity Number",
    "provider_registered_on": "Provider HSCA start date",
    "provider_ownership": "Provider Ownership Type",
    "provider_type": "Provider Type/Sector",
    "provider_address_1": "Provider Street Address",
    "provider_address_2": "Provider Address Line 2",
    "provider_town": "Provider City",
    "provider_postcode": "Provider Postal Code",
    "provider_id": "Provider ID",
    "provider_name": "Provider Name",
    "care_home": "Care home?",
    "sector": "Location Type/Sector",
    "primary_category": "Location Primary Inspection Category",
    "region_name": "Location Region",
    "local_authority_name": "Location Local Authority",
    "valid_from": "Location HSCA start date",
    "dormant": "Dormant (Y/N)",
}

DEACTIVATED_COLUMNS = {
    "cqc_location_id": "Location ID",
    "name": "Location Name",
    "ods_code": "Location ODS Code",
    "postcode": "Location Postal Code",
    "valid_from": "Location HSCA start date",
    "valid_to": "Location HSCA End Date",
    "provider_id": "Provider ID",
    "provider_name": "Provider Name",
}


def _element_text(element: ET.Element, parts: list[str]) -> None:
    if element.tag == TEXT + "s":
        count = int(element.get(TEXT + "c") or "1")
        parts.append(" " * count)
    elif element.tag == TEXT + "tab":
        parts.append("\t")
    elif element.tag == TEXT + "line-break":
        parts.append("\n")
    if element.text:
        parts.append(element.text)
    for child in element:
        _element_text(child, parts)
        if child.tail:
            parts.append(child.tail)


def _cell_text(cell: ET.Element) -> str:
    dated = cell.get(OFFICE + "date-value")
    if dated:
        return dated
    paragraphs: list[str] = []
    for paragraph in cell.iter(TEXT + "p"):
        parts: list[str] = []
        _element_text(paragraph, parts)
        paragraphs.append("".join(parts))
    if paragraphs:
        return "\n".join(paragraphs)
    return cell.get(OFFICE + "value") or ""


def _row_values(row: ET.Element) -> list[str]:
    values: list[str] = []
    for cell in row:
        if cell.tag not in (TABLE + "table-cell", TABLE + "covered-table-cell"):
            continue
        text = "" if cell.tag == TABLE + "covered-table-cell" else _cell_text(cell)
        repeat = int(cell.get(TABLE + "number-columns-repeated") or "1")
        room = WIDTH - len(values)
        if room <= 0:
            break
        values.extend([text] * min(repeat, room))
    return values


def _is_location_sheet(header: list[str]) -> bool:
    names = set(header)
    return "Location ID" in names and "Location Name" in names and (
        "Location Postal Code" in names or "Location ODS Code" in names
    )


def convert_locations(source: Path, dest: Path, columns: dict[str, str]) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with zipfile.ZipFile(source) as bundle, bundle.open("content.xml") as handle:
        with dest.open("w", newline="", encoding="utf-8") as outfile:
            writer = None
            selected = False
            header_index: dict[str, int] | None = None
            for event, elem in ET.iterparse(handle, events=("start", "end")):
                if event == "start" and elem.tag == TABLE + "table":
                    header_index = None
                    selected = False
                elif event == "end" and elem.tag == TABLE + "table-row":
                    values = _row_values(elem)
                    if header_index is None:
                        if values and _is_location_sheet(values) and written == 0:
                            header_index = {name.strip().casefold(): index for index, name in enumerate(values)}
                            present = [key for key, label in columns.items() if label.casefold() in header_index]
                            writer = csv.DictWriter(outfile, fieldnames=present)
                            writer.writeheader()
                            selected = True
                    elif selected:
                        row = {
                            key: values[header_index[label.casefold()]]
                            if label.casefold() in header_index and header_index[label.casefold()] < len(values)
                            else ""
                            for key, label in columns.items() if label.casefold() in header_index
                        }
                        location_id = row.get("cqc_location_id")
                        # The sheet repeats its header. That row is not a location.
                        if location_id and location_id.strip() not in ("", columns["cqc_location_id"]):
                            writer.writerow(row)
                            written += 1
                    elem.clear()
                elif event == "end" and elem.tag == TABLE + "table":
                    elem.clear()
    if written == 0:
        raise SourceSchemaError("CQC spreadsheet contains no location rows")
    return written
