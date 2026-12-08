# Healthcare location reference

A public UK healthcare location reference dataset and Streamlit lookup app. Search current healthcare locations across England, Wales, Scotland and Northern Ireland, inspect their linked organisations and underlying register records, and export locations with matching keywords for downstream fuzzy matching.

Version **0.5.0** uses reference schema **2.0.0**.

## What the app provides

- **Search and filter:** Filter by UK nation and service type (hospital, GP practice, care home, home care, other), or search by location name, area, postcode, organisation or register code. Combined filters require evidence from the same contributing register record and compatible address route.
- **Inspect linked organisations:** Select any row in the results table (previewing up to 100 matches with customisable columns) to see the organisations linked to that location by role, with full register details and original relationship dates available on demand.
- **Export results:** Download every matching location across the full filtered result set as CSV (`groups.csv`), with an optional Excel workbook (`locations.xlsx`, up to 200,000 rows) and a filter summary (`selection.json`). The full 24-table Parquet release and member-level evidence (`group_member_detail.parquet`) are published on GitHub Releases.
- **Full guide and older records:** Built-in tabbed guide covering usage, data model diagrams, public sources, current build health, and an opt-in lookup for closed or inactive register records with their native date types.

## UK coverage

| Nation / scope | Public sources |
| --- | --- |
| **England** | NHS England ODS organisation and site reports, plus Care Quality Commission (CQC) active and deactivated locations |
| **Wales** | NHS England ODS health-board and GP practice reports, plus Care Inspectorate Wales (CIW) regulated adult services |
| **Scotland** | Public Health Scotland (PHS) hospitals, GP practices and council/health board lookups, plus selected Care Inspectorate adult services |
| **Northern Ireland** | NHS England ODS organisation and GP practice reports, RQIA regulated services, and a maintained HSC hospital list |
| **Great Britain geography** | Office for National Statistics (ONS) National Statistics Postcode Lookup (NSPL) and area name lookups |

**Coverage notes:**

- Independent Welsh and Scottish hospital registers, Welsh GP branch surgeries, and the Northern Ireland community estate are outside the current acquisition profile. The maintained Northern Ireland hospital list covers its reviewed entries.
- Until a Welsh site has usable relationship evidence, its operator is recorded as unknown.
- Northern Ireland records retain their source addresses, towns, postcodes and postcode search. Public downloads and recovery caches exclude NI NSPL postcode lookup rows and derived geography under ONS reuse terms; country and independently published register areas remain available. See [public geography coverage](docs/reference_bundle.md#public-geography-coverage).

## Run locally

Requires Python 3.12+ and Streamlit 1.65+ (installed via `requirements.txt` or `requirements-build.txt`). PowerShell example using the bundled fixture dataset:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe -m ingest.build --fixtures --out data/build/example-v2
.\.venv\Scripts\python.exe -m ingest.bundle verify data/build/example-v2
$env:LOCATIONS_MART_DIR = (Resolve-Path data/build/example-v2).Path
.\.venv\Scripts\python.exe -m streamlit run app/streamlit_app.py
```

Set `LOCATIONS_MART_DIR` to any locally verified build directory to run against that release. When `LOCATIONS_MART_DIR` is unset, the app reads the public v2 release channel and its hash-verified assets (falling back to the last verified compatible cached build with a warning if refresh fails).

## Build and verification commands

| Command | Purpose |
| --- | --- |
| `python -m ingest.build --raw <source-dir> --out <out-dir>` | Build a verified local release from pinned source files |
| `python -m ingest.refresh --out <out-dir>` | Acquire public registers, run coverage checks and build a verified package |
| `python -m ingest.bundle verify <release-dir>` | Independently verify manifest checksums, wire files, projections and evidence |
| `python -m pytest` | Run the automated regression test suite |

## Documentation

- [Reference bundle guide](docs/reference_bundle.md): publication contract, source projection rules, freshness/degradation policy and channel promotion/rollback procedures.
- [Data dictionary](docs/data_dictionary.md): full table, column, key and constraint definitions for all 24 Parquet tables.

## Licence and attribution

The code is released under the [MIT License](LICENSE). Each data release includes product-specific attribution and links in `ATTRIBUTION.md` and `manifest.json`; preserve that attribution with any extracts.

Public source data is used under the [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/) and applicable [ONS geography licences](https://www.ons.gov.uk/methodology/geography/licences).
