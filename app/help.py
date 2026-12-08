"""Plain-language guide to searching, understanding and downloading the public catalogue."""

from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

from app import catalogue as reader
from app.data import ReleaseUnavailable, STALE_CACHE_WARNING, ensure_data
from app.search import CATEGORIES, releases_url
from ingest.contract import attribution_markdown
from ingest.v2.release_io import READ_ERRORS

QUERY_ERRORS = READ_ERRORS + (duckdb.Error,)
ASSETS = Path(__file__).parent / "assets"

PRODUCT_INFO = {
    "ods/etr": ("NHS England ODS", "NHS trusts"),
    "ods/ets": ("NHS England ODS", "NHS trust sites"),
    "ods/ephp": ("NHS England ODS", "Independent providers"),
    "ods/ephpsite": ("NHS England ODS", "Independent provider sites"),
    "ods/eother": ("NHS England ODS", "Other organisations"),
    "ods/wlhb": ("NHS England ODS", "Welsh health boards"),
    "ods/wlhbsite": ("NHS England ODS", "Welsh health board sites"),
    "ods/epraccur": ("NHS England ODS", "Welsh GP practices"),
    "ods/niorg": ("NHS England ODS", "Northern Ireland organisations"),
    "ods/npraccur": ("NHS England ODS", "Northern Ireland GP practices"),
    "ord/organisation": ("NHS England ODS", "Organisation role details"),
    "cqc/locations": ("Care Quality Commission", "Active locations (England)"),
    "cqc/deactivated_locations": ("Care Quality Commission", "Deactivated locations (England)"),
    "ciw/services": ("Care Inspectorate Wales", "Regulated services"),
    "phs/hospitals": ("Public Health Scotland", "NHS hospitals"),
    "phs/gp_practices": ("Public Health Scotland", "GP practices"),
    "phs/council_board": ("Public Health Scotland", "Council and health board areas"),
    "care_inspectorate/services": ("Care Inspectorate", "Regulated services (Scotland)"),
    "rqia/services": ("RQIA", "Regulated services (Northern Ireland)"),
    "maintained/ni_hsc_hospitals": ("Maintained list", "Northern Ireland HSC hospitals"),
    "ons/postcodes": ("ONS", "Great Britain postcode lookup"),
    "ons/names/CTRY": ("ONS", "Country names"),
    "ons/names/CTY": ("ONS", "County names"),
    "ons/names/RGN": ("ONS", "Region names"),
    "ons/names/LAD": ("ONS", "Local authority names"),
    "ons/names/ICB": ("ONS", "Integrated care board names"),
    "ons/names/SICBL": ("ONS", "Sub-ICB location names"),
}

STATE_LABELS = {
    "fresh": "Updated in this build",
    "included": "Included",
    "cached": "Last good copy used",
    "cached_usable": "Last good copy used",
    "last_good_copy": "Last good copy used",
    "maintained_snapshot": "Maintained list",
    "omitted": "Not included",
    "stale": "Older cached copy",
}


def _product_parts(product: str) -> tuple[str, str]:
    if product in PRODUCT_INFO:
        return PRODUCT_INFO[product]
    if product.startswith("ord/"):
        return PRODUCT_INFO["ord/organisation"]
    prefix, _, rest = product.partition("/")
    return (prefix.upper(), rest or product)


def _describe_degradation(reason: str) -> str:
    if ": " in reason:
        key, _, detail = reason.partition(": ")
        if key in PRODUCT_INFO:
            publisher, dataset = PRODUCT_INFO[key]
            label = f"{publisher}: {dataset}"
            if detail == "cached":
                return f"{label}: latest publisher file could not be fetched, so the last verified copy was used."
            if detail == "omitted":
                return f"{label}: unavailable for this build and left out of this snapshot."
            return f"{label}: {detail}."
    if reason.startswith("ORD "):
        rest = reason.removeprefix("ORD ")
        replacements = (
            ("checks success_empty:", "checks returned no extra details for"),
            ("checks not_attempted:", "checks were not attempted for"),
            ("checks failed:", "checks failed for"),
            ("enrichment: degraded", "some optional role checks were incomplete or older than usual"),
            ("enrichment: unavailable", "optional role checks were unavailable for this build"),
        )
        for raw, plain in replacements:
            if rest.startswith(raw):
                suffix = rest.removeprefix(raw).strip()
                return (f"Optional NHS England organisation role checks: {plain} {suffix} codes."
                        if raw.startswith("checks ") else f"Optional NHS England organisation role checks: {plain}.")
        return f"Optional NHS England organisation role checks: {rest}."
    return reason


def _format_date(value: object) -> str:
    if value is None or pd.isna(value) or not str(value).strip():
        return "-"
    return str(value)[:10]


def _format_historical(frame: pd.DataFrame) -> pd.DataFrame:
    out = pd.DataFrame(index=frame.index)
    out["Location"] = frame["location"].fillna("Not recorded")
    out["Postcode"] = frame["postcode"].fillna("Not recorded")
    out["Town"] = frame["town"].fillna("Not recorded")
    out["Service"] = [
        CATEGORIES.get(cat, "Organisation" if kind == "organisation" else "Not recorded")
        if pd.notna(cat) and cat
        else ("Organisation" if kind == "organisation" else "Not recorded")
        for cat, kind in zip(frame["service_category"], frame["record_kind"])
    ]
    out["Source"] = frame["source_product_id"].map(
        lambda p: "CQC (Deactivated)" if p == "cqc/deactivated_locations"
        else ("CQC" if p == "cqc/locations" else _product_parts(str(p))[0])
    )
    out["Code"] = frame["code"].fillna("Not recorded")
    if "record_state" in frame.columns:
        out["Status"] = frame["record_state"].map(
            lambda value: "Closed" if value == "inactive" else ("Earlier snapshot" if value == "active" else "Uncertain")
        )
    out["Start date"] = frame["start_date"].map(lambda v: _format_date(v) if pd.notna(v) else "Not recorded")
    out["End date"] = frame["end_date"].map(lambda v: _format_date(v) if pd.notna(v) else "Not recorded")
    out["Date type"] = [
        "ODS legal (1974 default)"
        if product in ("ods/npraccur", "ods/epraccur") and _format_date(start) == "1974-04-01"
        else (str(basis) if pd.notna(basis) and basis else "Not recorded")
        for product, start, basis in zip(frame["source_product_id"], frame["start_date"], frame["date_basis"])
    ]
    return out


def _render_how_to_use(catalogue) -> None:
    st.header("How to find and download locations")
    st.markdown(
        "Use the Search page to browse current UK healthcare locations, check which organisations "
        "are linked to a place, and export the results to CSV or Excel."
    )

    with st.container(border=True):
        st.markdown("#### 1. Filter or search")
        st.markdown(
            "Pick a UK nation (or leave **United Kingdom** selected) and click service buttons "
            "(**Hospital**, **GP practice**, **Care home**, **Home care**, **Other**). "
            "You can also search by name, area, postcode, organisation (such as **NHS Lothian**) "
            "or register code. Closer name matches appear at the top of the table."
        )

    with st.container(border=True):
        st.markdown("#### 2. Narrow to a place or organisation")
        st.markdown(
            "When you type a search, an optional dropdown lets you narrow results to a specific "
            "organisation, council, health board or postcode. You can also keep all locations that "
            "match your search text, and use the **Columns** button above the table to show or hide "
            "extra fields such as Address, County, Local authority or Register codes."
        )

    with st.container(border=True):
        st.markdown("#### 3. Check linked organisations")
        st.markdown(
            "Click any row in the results table, then open **Linked organisations** underneath to "
            "see which organisations operate, commission or are registered for that location. "
            "If you need the underlying register entries, tick **Show full register details** "
            "inside that panel."
        )

    with st.container(border=True):
        st.markdown("#### 4. Download your results")
        st.markdown(
            "The results table previews up to 100 locations so it stays quick to scroll. Open "
            "**Download** to export every matching location in your search as CSV (with an optional "
            "Excel workbook), or tick **Selected location only**."
        )

    st.subheader("Good to know before you export")
    url = releases_url(catalogue)
    full_dataset_note = (
        f"Need the full multi-table Parquet dataset or detailed register records? "
        f"[Download them directly from GitHub Releases]({url})."
        if url
        else "For the full multi-table Parquet dataset or detailed register records, download the published release files from GitHub Releases."
    )
    st.markdown(f"""
- **County / Council column:** Official ONS geography leaves County blank for unitary authorities
  (such as Brighton and Hove), London boroughs, and nations outside England. The default
  **County / Council** column shows County where one exists and falls back to Local authority
  otherwise. This is a display helper on the Search page only. Downloads keep the underlying
  geography fields separate, and you can view County and Local authority separately via **Columns**.
- **Spreadsheet tips:** When opening a CSV in Excel, import register codes as text so leading
  zeroes are not removed.
- **Full dataset:** CSV exports include every matching location in your search, and optional Excel workbooks support up to 200,000 rows.
  {full_dataset_note}
""")

    with st.expander("Download files and column dictionary"):
        st.markdown("""
When you download results from the app, you receive up to three files:

| File | What it contains |
| --- | --- |
| `groups.csv` | One row per matching location, with its representative name, address, service types, organisations and codes. |
| `locations.xlsx` | Optional (up to 200,000 rows). An Excel workbook containing the exported locations and filter summary. |
| `selection.json` | Records the catalogue build ID and the exact filters used for your download. |

##### Key columns in `groups.csv`

| Column | Meaning |
| --- | --- |
| `reference_build_id` | Identifies the exact catalogue build your export came from. |
| `location_group_id` | Identifies a location within this build. |
| `display_name` | Representative name for the location. |
| `display_address`, `display_town`, `display_postcode` | Representative address details for the location. |
| `country_names` | UK nation(s) linked to the location. |
| `service_categories` | Service types recorded for the location (hospital, GP practice, care home, home care, other). |
| `associated_organisations` | Organisations linked to the location (such as who runs or commissions it). |
| `qualified_identifiers` | Register codes supplied for the location (for example, ODS or CQC codes). |
| `geographies` | Councils, counties, regions or health areas linked to the location. |
| `match_string` | Combined keywords (names, organisations, postcodes and codes) to help with fuzzy matching. |
| `member_set_fingerprint` | A short signature showing which exact register entries contributed to this row, useful for comparing builds. |

Technical users working with the full Parquet release from GitHub can join `location_group_export.parquet`
and `group_member_detail.parquet` on **`reference_build_id`** and **`location_group_id`** together.
""")


def _render_data_model() -> None:
    st.header("How locations, records and organisations fit together")
    st.markdown("""
One row in the app represents a **location** in the current catalogue. Different public registers
can list the same place, such as an NHS site directory and a care regulator. We group their records
together when they share a compatible identifier or have the exact same standardised name and full
postcode.

A location can link to several organisations, and one organisation can link to many locations.
Each link keeps the **role** reported by its register, because one organisation may operate or
register a service while a different NHS body pays for ("commissions") it.
""")

    diagram_level = st.segmented_control(
        "Diagram detail",
        options=["Simple overview", "Tables explained", "Detailed ERD"],
        default="Simple overview",
        selection_mode="single",
        key="help-diagram-level",
    )
    if diagram_level == "Detailed ERD":
        st.image(ASSETS / "relationships_erd.svg", width="stretch")
        st.caption(
            "Crow's-foot diagram of key Parquet tables (location_group_export, group_member_detail, "
            "organisation and source_edition, out of 24 tables in the full GitHub release). The app's "
            "groups.csv download comes directly from location_group_export.parquet."
        )
    elif diagram_level == "Tables explained":
        st.image(ASSETS / "relationships_tables.svg", width="stretch")
        st.caption(
            "Plain-English summary of the key tables powering Search, Linked organisations and downloads, "
            "what one row represents in each, and how they connect."
        )
    else:
        st.image(ASSETS / "relationships.svg", width="stretch")
        st.caption(
            "High-level view of how records from public registers are grouped into locations "
            "and connected to organisations and geographic areas."
        )

    with st.expander("Matching rules and geographic details"):
        st.markdown("""
- **How organisations are matched (and why duplicates can appear):** Organisations are only merged
  across registers when they share a verified identifier, such as a UK Companies House number or a
  validated NHS England ODS and CQC cross-reference. They are never merged on name alone. Because
  of this high-confidence bar, the same real-world organisation can appear more than once if two
  registers do not share a code for it. When multiple organisations share a name, the Search page
  dropdown offers an **All organisations named ...** option so you can select them together.
- **When location codes match by coincidence:** A CQC code and an ODS code that happen to look the
  same are only linked if they also agree on the full postcode and have a supported provider link.
  Having the same NHS trust run two services is not enough on its own to merge them into one place.
- **Multiple services at the same address:** Select a location on the Search page, open
  **Linked organisations**, and tick **Show full register details** whenever you need to tell
  apart separate services registered at the same premises.
- **Combining filters on grouped locations:** When a location combines records from more than one
  register, combining filters (such as **Hospital** plus a postcode) requires a single register
  record to confirm both. This prevents a hospital at one address from matching a separate
  clinic's postcode just because both share a location row.
- **How areas are assigned:** Area filters can come either from a record's postcode lookup or from
  an area published directly by the register. Administrative counties and health areas do not
  always match. For example, the county of Kent and the Kent and Medway health area cover
  different boundaries.
""")

    with st.expander("All 24 Parquet tables in the full GitHub release"):
        st.markdown("""
The diagrams above focus on the **serving tables** that power the app and exports. The full
Parquet release on GitHub includes **24 tables** across five layers (see `docs/data_dictionary.md`
in the repository for every column definition):

| Layer | Count | Tables | Purpose |
| --- | --- | --- | --- |
| **App and export serving** | 4 | `location_group_export`, `group_member_detail`, `member_filter`, `reference_term` | Ready-to-query tables for location lookup, exports, filtering and older records. |
| **Resolved entities** | 4 | `location_group`, `location_record`, `organisation`, `organisation_record` | Core grouped locations and resolved organisations linked back to source records. |
| **Search and link projections** | 4 | `search_entity`, `entity_alias`, `entity_identifier`, `entity_location` | Selectable places, names, codes and organisation/area relationships. |
| **Raw source facts** | 8 | `source_edition`, `source_record`, `source_observation`, `source_name`, `source_identifier`, `source_address`, `source_attribute`, `source_relationship` | Unmodified claims, dates and provenance captured from each public file. |
| **Audit and change trail** | 4 | `resolution_decision`, `resolution_evidence`, `identity_changes`, `entity_changes` | Why records were merged or kept apart, plus what changed since the previous build. |
""")


def _render_sources(catalogue) -> None:
    st.header("Public registers and UK coverage")
    st.markdown(
        "The catalogue is normally rebuilt every **Monday** from official public registers across "
        "all four UK nations. Each publisher updates its own register on its own schedule."
    )

    st.markdown("""
| Nation | Register & source | What it includes | Format | How it is fetched |
| --- | --- | --- | --- | --- |
| **England** | [NHS England ODS](https://www.odsdatasearchandexport.nhs.uk/) | NHS trusts, hospitals, independent healthcare providers and sites | CSV | Direct report download (`api/getReport`) |
| **England** | [Care Quality Commission (CQC)](https://www.cqc.org.uk/about-us/transparency/using-cqc-data) | Active and deactivated health and care locations | OpenDocument (`.ods`) | Web page file discovery |
| **Wales** | [NHS England ODS](https://www.odsdatasearchandexport.nhs.uk/) | NHS health board sites and GP practices | CSV | Direct report download (`api/getReport`) |
| **Wales** | [Care Inspectorate Wales (CIW)](https://digital.careinspectorate.wales/api/DataExport) | Regulated adult care services | CSV | Direct export download |
| **Scotland** | Public Health Scotland ([Hospitals](https://www.opendata.nhs.scot/dataset/hospital-codes), [GPs](https://www.opendata.nhs.scot/dataset/gp-practice-contact-details-and-list-sizes), [Geography](https://www.opendata.nhs.scot/dataset/geography-codes-and-labels)) | NHS hospitals, GP practices and council/health board areas | CSV | Open data catalogue API (CKAN) |
| **Scotland** | [Care Inspectorate](https://www.careinspectorate.com/index.php/publications-statistics/93-public/datastore) | Regulated adult care services | CSV | Web page file discovery |
| **Northern Ireland** | [NHS England ODS](https://www.odsdatasearchandexport.nhs.uk/) | GP practices and HSC organisations | CSV | Direct report download (`api/getReport`) |
| **Northern Ireland** | [RQIA](https://www.rqia.org.uk/register/) (fallback: [OpenDataNI](https://admin.opendatani.gov.uk/dataset/rqia-regulated-services)) | Regulated care and healthcare services | Excel (`.xlsx`) | Web page file discovery |
| **Northern Ireland** | Maintained HSC hospital list | Checked list of HSC hospitals (with its own review date) | CSV (maintained in repo) | Manually maintained |
| **Great Britain** | [ONS Open Geography Portal (NSPL)](https://geoportal.statistics.gov.uk/) | Postcode-to-area lookup (country, region, county, council, ICB) | ZIP of CSVs | Open data catalogue API (ArcGIS) |
""")

    st.subheader("Coverage limits to keep in mind")
    st.markdown("""
- **Independent hospitals and clinics in Wales and Scotland** are not comprehensively covered, as those inspectorates do not publish a bulk open list.
- **Welsh GP branch surgeries** and the **Northern Ireland community estate** are not included.
- **Home care addresses** are usually the service's office or administrative base rather than where care is delivered.
- **Independent dental-treatment sites** registered with RQIA appear under **Other**.
- **Northern Ireland postcode geography:** ONS Northern Ireland postcode lookup data has separate reuse terms and is excluded from public downloads and recovery caches. Northern Ireland services, their source addresses, towns, postcodes and postcode search all remain available. Council and health-area filters derived purely from that lookup are unavailable, while independently published register areas and country filters remain. The lookup is marked **not attempted**, which does *not* mean an NI postcode is invalid, unmatched or closed. Missing or unmatched postcodes can also leave geography gaps elsewhere in the UK.
""")

    st.divider()
    st.subheader("Licence and attribution")
    st.markdown("This application is released under the MIT licence. Source attribution accompanies every download build.")
    if catalogue is not None:
        attribution = attribution_markdown(int(catalogue.manifest["built_at"][:4]))
        st.markdown(attribution.removeprefix("# Attribution\n\n"))


def _render_build_status(catalogue) -> None:
    st.header("Current build status")
    st.markdown(
        "Check when this catalogue snapshot was evaluated, whether every source file loaded "
        "normally, and the row counts and publisher dates behind this build."
    )

    if catalogue is None:
        st.info("Build details are unavailable because the catalogue could not be loaded.")
        return

    manifest = catalogue.manifest
    sources = manifest.get("sources", [])
    publishers = {_product_parts(p["product"])[0] for p in sources}

    loaded_count = sum(1 for p in sources if p.get("state") != "omitted")
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Evaluated (UTC)", _format_date(manifest.get("evaluation_date")))
    col2.metric("Publishers", len(publishers))
    col3.metric("Source files loaded", loaded_count)
    col4.metric("Source lookups", str(manifest.get("enrichment_state") or "-").replace("_", " ").capitalize())
    st.caption(f"Build ID: `{manifest.get('build_id', '-')}`")

    reasons = manifest.get("degradation_reasons") or []
    if reasons:
        details = "\n".join(f"- {_describe_degradation(r)}" for r in reasons)
        st.warning(f"**Notices for this build**\n\n{details}")
    else:
        st.success("All public source files were fetched normally for this build, with no fallbacks or missing files.")

    st.subheader("Source files in this build")
    rows = [
        {
            "Publisher": _product_parts(p["product"])[0],
            "Source file": _product_parts(p["product"])[1],
            "Status": STATE_LABELS.get(p.get("state", ""), p.get("state") or "-"),
            "Rows": p.get("rows"),
            "Publisher date": _format_date(p.get("published_date")),
            "Last checked": _format_date(p.get("checked_at")),
        }
        for p in sources
    ]
    st.dataframe(rows, hide_index=True, width="stretch")


def _render_history(catalogue) -> None:
    st.header("Look up older records")
    st.markdown(
        "The main Search page shows **current** locations as of this build's evaluation date. "
        "Use the search below to check closed or inactive locations published by public registers. "
        "Today this covers closed Care Quality Commission (CQC) locations in England and closed NHS "
        "England ODS records across England, Wales and Northern Ireland. Devolved care inspectorates "
        "(CIW, Care Inspectorate and RQIA) and Public Health Scotland publish current snapshots only."
    )

    if catalogue is None:
        st.info("The catalogue is currently unavailable, so older records cannot be searched right now.")
    else:
        term = st.text_input(
            "Search older records",
            placeholder="Enter a location name, postcode or register code",
            max_chars=160,
            key="help-historical-term",
        ).strip()
        if term:
            try:
                matches = reader.historical_records(catalogue, term)
                if matches is None or matches.empty:
                    st.info("No matching older records found.")
                else:
                    truncated = len(matches) > 100
                    shown = matches.iloc[:100] if truncated else matches
                    if truncated:
                        st.caption(
                            "Showing the first 100 matching older records. "
                            "Try a more specific name, postcode or code to narrow the list."
                        )
                    st.dataframe(_format_historical(shown), hide_index=True, width="stretch")
                    st.caption(
                        "Dates follow each register's own date type (CQC registration dates, NHS ODS legal dates "
                        "or operational dates; ODS Welsh and Northern Ireland GP practice files default missing "
                        "start dates to 1974-04-01)."
                    )
            except QUERY_ERRORS:
                st.error("The older records could not be verified or loaded.")

    with st.expander("How dates and closures are assessed"):
        st.markdown("""
- **Closures override older active copies.** A closure notice for a CQC registration stops an
  older active copy from appearing as current, though a later registration for the same place can
  still be current.
- **Conflicting or future organisation links are held back.** Links with contradictory closure
  dates or future start dates are kept for inspection rather than shown in current search.
- **Renewals need fresh evidence.** Expired optional checks cannot override a closure. Newer
  evidence is required before a service is treated as current again.
- **Provider names stay tied to their source.** A provider name copied from a service is treated
  as current only while that service still supports that provider claim.
- **Scope of history.** Older records here come from what publishers currently include as closed
  or inactive, rather than a full UK-wide archive across past builds. A registration can also end
  simply because a service moved premises or changed provider.
""")


def render() -> None:
    heading, back = st.columns([5, 1], vertical_alignment="center")
    heading.title("Full guide")
    if st.session_state.get("navigation_ready") and back.button("Back to search", type="primary", width="stretch"):
        st.switch_page("search.py")

    st.markdown(
        "Everything you need to search, check and download UK healthcare locations."
    )

    try:
        catalogue = ensure_data()
    except ReleaseUnavailable:
        st.info("The catalogue is currently unavailable.")
        catalogue = None
    else:
        if catalogue.stale:
            st.warning(STALE_CACHE_WARNING)

    tab_use, tab_model, tab_sources, tab_status, tab_history = st.tabs([
        "How to use",
        "How the data works",
        "Sources & coverage",
        "Build status",
        "Older records",
    ])
    with tab_use:
        _render_how_to_use(catalogue)
    with tab_model:
        _render_data_model()
    with tab_sources:
        _render_sources(catalogue)
    with tab_status:
        _render_build_status(catalogue)
    with tab_history:
        _render_history(catalogue)


if __name__ == "__main__":
    render()
