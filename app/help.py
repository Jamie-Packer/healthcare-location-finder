"""Guide to searching, downloading and understanding the public catalogue."""

from pathlib import Path

import streamlit as st

from app import catalogue as reader
from app.data import ReleaseUnavailable, STALE_CACHE_WARNING, currency, ensure_data
from ingest.contract import attribution_markdown
from ingest.v2.release_io import READ_ERRORS

st.title("Full guide")
if st.session_state.get("navigation_ready"):
    st.page_link("search.py", label="Back to search", icon=":material/arrow_back:")

st.header("Find and download locations")
st.markdown("""
1. **Browse or search.** Choose a country, or leave **United Kingdom** selected. Use the service buttons
   to find hospitals, GP practices, care homes or other services. Try searching for **Cardiff**,
   **NHS Lothian**, a postcode, a clinic name or a register code.
2. **Choose a place if you need to narrow the search.** The suggestions can include an organisation,
   a postcode or an area such as a council or health board. Type a postcode to see the locations at that postcode.
3. **See the source records.** Select a table row, then open **Source records** below the table to see
   the names, codes, addresses and organisation links that the registers supplied.
4. **Download.** Open **Download** and prepare a CSV, with optional source records and Excel.
   The download covers all matching locations across the result pages. With a row selected you can choose
   **Selected location only**.
""")

st.header("What a location represents")
st.markdown("""
One row shows a location as it appears in this edition of the catalogue. Several registers can describe
the same place. We bring their records together when they have a compatible shared identifier or the
same standardised name and full postcode. You can check the underlying records when you need to
distinguish services registered at the same premises.

A coincidentally equal CQC and ODS code needs an agreed full postcode and a supported provider link.
The same trust running both services is not enough to establish that they occupy the same place.

A location can have links to several organisations. One organisation can link to many locations.
Each link carries the role reported by its source. For example, the organisation that runs a service
can differ from the one that commissions it. A health area can describe where the service is located.
""")
st.image(Path(__file__).parent / "assets" / "relationships.svg", width=680)
st.markdown("""
When you combine filters, a single source record must support them together. A row with a hospital
at one address and a clinic at another only qualifies for **Hospital** plus a postcode if the hospital
record supports that postcode. **Source records** shows which records matched.
""")

st.header("Coverage and limits")
st.markdown("""
| Area | What the catalogue includes |
| --- | --- |
| England | NHS and independent sector records from NHS England ODS, plus locations registered with the Care Quality Commission (CQC). |
| Wales | NHS health board sites and GP practices from ODS, plus adult care services from Care Inspectorate Wales. |
| Scotland | NHS hospitals and GP practices from Public Health Scotland, plus regulated adult services from the Care Inspectorate. |
| Northern Ireland | GP practices from ODS, regulated services from RQIA and a maintained HSC hospital list. |
| Geography | Great Britain postcode geography from the Office for National Statistics, plus independently published register areas where available. |

Coverage varies by register. In particular, the catalogue does not have a comprehensive register of
independent hospitals and clinics in Wales and Scotland, Welsh GP branch surgeries or the Northern Ireland
community estate. The maintained HSC hospital list has its own review date. Home care addresses are
typically service offices or bases. Independent dental-treatment sites registered under RQIA appear under **Other**.

Area filters can follow a record's postcode or a published register area. In England, the county of Kent
and the Kent and Medway health area cover different places. Source records show which area was used.

Northern Ireland postcode lookup data is excluded from public downloads and recovery caches because
it has separate reuse terms. NI services, their source addresses, towns and postcodes, and postcode
search remain available. Council and health-area filters derived only from that lookup are unavailable;
independently published register areas and country information remain. The lookup is shown as
**not attempted**, so this gap does not imply that an NI postcode is invalid, unmatched or terminated.
Missing or unmatched postcodes can also leave gaps in geography elsewhere in the UK.
""")

st.header("Source dates and older records")
st.markdown("""
The catalogue is usually rebuilt on Mondays. Each register has its own publication schedule.

A closure for the same CQC registration prevents an older active copy being shown as current.
A later registration can still be current. Organisation links with contradictory closure or future-start
evidence are kept for inspection and withheld from current discovery. Expired optional checks cannot
resolve a closure; a renewal needs fresh, later evidence. Provider names copied from a service are
current only when that service still supports the particular provider claim.
The evaluation date tells you when the build assessed the records. Earlier editions cover only what
the catalogue has acquired. A registration may end when a service moves or changes provider.
""")
try:
    catalogue = ensure_data()
except ReleaseUnavailable:
    st.info("The catalogue is currently unavailable.")
    catalogue = None
else:
    if catalogue.stale:
        st.warning(STALE_CACHE_WARNING)
    with st.expander("Register dates and coverage"):
        st.write(currency(catalogue))
        st.dataframe([{"Register": p["product"], "Coverage": p["state"], "Rows": p["rows"],
                       "Publisher date": p.get("published_date"), "Last checked": p.get("checked_at")}
                      for p in catalogue.manifest["sources"]], hide_index=True)
    with st.expander("Look up older or uncertain records"):
        lookups = {
            "Older records": (reader.historical, "Search inactive records or older names, codes and addresses."),
            "Other recorded names": (reader.other_names, "Search names supplied by a different observation of a current record."),
            "Status and dates disagree": (reader.date_conflicts, "Search records with an active status and an end date that has passed."),
        }
        kind = st.radio("Records to search", list(lookups))
        lookup, description = lookups[kind]
        st.caption(description)
        term = st.text_input("Search source evidence", max_chars=160).strip()
        if term:
            try:
                matches = lookup(catalogue, term)
                if matches is None or matches.empty:
                    st.info("No matching records found.")
                else:
                    st.dataframe(matches, hide_index=True)
            except READ_ERRORS:
                st.error("The source evidence could not be verified or loaded.")

st.header("Download fields and licence")
st.markdown("""
- The locations file shows the representative name and address, service types, associated organisations
  and codes. The optional source records file preserves the original claims and their evidence IDs.
- Join the files using **reference_build_id** and **location_group_id** together. The selection metadata
  records the build and filters. Import register codes as text to keep leading zeroes.
- **match_string** is a combined search aid made from names, associated organisations, postcodes and codes.
  The **member_set_fingerprint** lets you compare which source records contribute to a row.
- Excel supports up to 200,000 total data rows. A separate source records CSV supports up to 200,000 rows.
  Use the filters to narrow a larger download.

The application uses the MIT licence. Source attribution accompanies every download build.
""")
if catalogue is not None:
    st.markdown(attribution_markdown(int(catalogue.manifest["built_at"][:4])))
