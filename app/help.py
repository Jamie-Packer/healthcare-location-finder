"""Public guide to the current location catalogue."""

from pathlib import Path

import streamlit as st
from streamlit.components.v1 import html

from app.data import ReleaseUnavailable, currency, ensure_data
from ingest.contract import attribution_markdown

st.title("Full guide")
if st.session_state.get("navigation_ready"):
    st.page_link("search.py", label="Back to search")

st.header("How to use the search")
st.markdown("""
1. Narrow the table by country and service category. Leave a filter empty to include every value in that facet.
2. Search for a name, area, postcode or code and apply matching entries. Choices within a facet are alternatives.
3. Inspect a suggested group to see its records and the evidence that satisfied your filters.
4. Prepare a group CSV or Excel workbook. Select **Include member evidence** to add the member table for smaller extracts.
""")

st.header("What you can find")
st.markdown("""
Current source records form suggested groups. Where a source explicitly links records at compatible grain, the records
form one identifier-linked unit. Units with the same normalised primary name and full postcode share a suggested group.
An incomplete pair leaves a source-anchored entry. Alternative names and codes can find individual group members.

**How the records relate**
""")
html((Path(__file__).parent / "assets" / "relationships.html").read_text(encoding="utf-8"), height=370)

st.markdown("""
- **Source observation** records a publisher's supplied name, identifier, address, classification and dates.
- **Suggested group** collects current records for convenient selection. Group membership and relationships can vary by build.
- **Organisation association** describes a publisher's assertion about a member. The recorded role and source qualify its extent.
- **Postcode and area** come from member addresses, a source area field or the declared country of a product.
  Terminology and areas follow the supplying register or postcode lookup edition. Unitary areas can appear as local authorities.
- **Acquired history** is searched separately. It includes inactive observations and observations from the same product with a date strictly older than the selected member observation. Coverage depends on the editions acquired.
- **Other acquired names** include distinct names from unselected active observations, such as an undated register row or an ORD profile. Member evidence shows the source product and claim. The main search uses names from selected member observations.

Service and geography filters must agree on a contributing record. Compatible address evidence is required when filters
depend on an address. The summary keeps the group's representative display details. Inspect the filter witnesses to
see which records qualified. Search suggestions can use any compatible address. Member evidence shows the geography
type and basis. Use **Show other records at the selected postcodes** to discover nearby catalogue entries.

For RQIA independent hospitals, the broad Hospital category uses the registered service name. The separate dental-treatment category appears under Other.
""")

st.header("How current the data is")
try:
    catalogue = ensure_data()
except ReleaseUnavailable:
    st.write("The catalogue is currently unavailable.")
    year = None
else:
    st.write(currency(catalogue))
    year = int(catalogue.manifest["built_at"][:4])
    sources = catalogue.manifest["sources"]
    st.dataframe([{"Product": p["product"], "Coverage": p["state"], "Rows": p["rows"],
                   "Publisher date": p.get("published_date"), "Last checked": p.get("checked_at")}
                  for p in sources], hide_index=True)
st.write("The scheduled core refresh starts on Mondays at 04:00 UTC. The evaluation date records the build's view of currency.")

st.header("Sources and licence")
st.markdown("""
| Coverage | Sources |
|---|---|
| England | NHS England ODS and Care Quality Commission |
| Wales | NHS England ODS and Care Inspectorate Wales |
| Scotland | Public Health Scotland and the Care Inspectorate |
| Northern Ireland | NHS England ODS, RQIA and the maintained HSC hospital list |
| Geography | Office for National Statistics postcode and area lookups |
""")
if year:
    st.markdown(attribution_markdown(year))
st.write("The application is available under the MIT licence. Source attribution accompanies each release.")

st.header("Columns and downloads")
st.markdown("""
| Fields | Meaning |
|---|---|
| reference_build_id, location_group_id | Use both to join group and detail exports. |
| Display name, address, town and postcode | The representative name and address of the suggested group. |
| Member and unit counts | The number of contributing source records and identifier-linked units. |
| Countries, categories, organisations, qualified identifiers and geographies | Readable lists. Organisation labels include their roles and geography labels include their basis. |
| member_set_fingerprint | A comparison of the exact set of contributing source IDs. |
| match_string | Broad group keyword assistance from names, aliases, current associated organisations, postcodes and qualified codes. |
| Evidence table, evidence ID, member and observation | The original claim path for a detail row. Filter witnesses show the evidence used by the selection. |

Empty optional values appear as **Not recorded** in the preview and as null fields in exports. Use **Export specific groups** to limit a download to groups selected on the current page. Changing pages clears that selection. With no groups selected, the download includes all filtered groups across all pages. When importing CSV into a spreadsheet,
use text columns for identifiers. Excel and member exports have a 200,000-row limit. The exported selection metadata records the build,
filters and filter-rule version.
""")
