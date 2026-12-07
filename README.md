# Healthcare location reference

Look up healthcare locations across the UK and export suggested groups, their contributing source records and the evidence behind a selection. Version **0.5.0** uses reference schema **2.0.0**.

Search by organisation, location name, area, postcode or qualified code. Service and geography filters use evidence from the same contributing member. Each group shows a representative source name and address, and the member details show which claims matched. Downloads include a group table, optional member evidence and the filters used.

## Coverage

| Nation | Products |
|---|---|
| England | NHS England organisation and site reports and Care Quality Commission registered services |
| Wales | NHS England health-board and GP practice reports and Care Inspectorate Wales adult services |
| Scotland | Public Health Scotland hospitals, GP practices and area lookups, plus selected Care Inspectorate adult services |
| Northern Ireland | NHS England organisation and GP practice reports, RQIA registered services and the maintained HSC hospital list |
| Great Britain postcode geography | Office for National Statistics National Statistics Postcode Lookup and area names |

The maintained Northern Ireland hospital list represents its reviewed entries. Independent Welsh and Scottish hospital registers are outside the current acquisition profile. The build carries coverage, retained history, edition dates and optional lookup outcomes. Until a Welsh site has usable relationship evidence, its operator is unknown.

Northern Ireland records retain their source addresses, towns, postcodes and postcode search. Public downloads and recovery caches exclude NI NSPL rows and derived geography under its separate reuse terms. Country and independently published register areas remain available. See [geography coverage](docs/reference_bundle.md#public-geography-coverage).

## Run locally

Use Python 3.12 and install the build dependencies to prepare a verified catalogue. PowerShell example:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-build.txt
.\.venv\Scripts\python -m ingest.build --fixtures --out data/build/example-v2
.\.venv\Scripts\python -m ingest.bundle verify data/build/example-v2
$env:LOCATIONS_MART_DIR = (Resolve-Path data/build/example-v2).Path
.\.venv\Scripts\python -m streamlit run app/streamlit_app.py
```

This example selects the fixture catalogue explicitly. To use an acquired build, set `LOCATIONS_MART_DIR` to that verified release directory. With the variable unset, the app reads the public v2 channel and its pinned assets. A failed check displays the last verified compatible build with a currency warning, or an unavailable message on a cold start.

Other entry points:

- `python -m ingest.build --raw <source-directory> --out <new-directory>` prepares a local preview from pinned files.
- `python -m ingest.refresh --out <new-directory>` acquires public products, applies coverage checks and prepares a verified package.
- `python -m ingest.bundle verify <release-directory>` verifies wire files, projections and their evidence.
- `python -m pytest` runs the regression suite.

See the [reference bundle guide](docs/reference_bundle.md) for the contract, source projection and release procedure. The [dictionary](docs/data_dictionary.md) lists columns and constraints.

## Attribution

The code uses the [MIT License](LICENSE). Each release supplies product-specific attribution and links in `ATTRIBUTION.md` and its manifest. Preserve that attribution with extracts. [Open Government Licence](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/), [ONS geography licences](https://www.ons.gov.uk/methodology/geography/licences).
