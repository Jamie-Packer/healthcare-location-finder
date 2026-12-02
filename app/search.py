"""Search and download current locations, with source records available on selection."""

import base64
from collections import Counter
import hashlib
from pathlib import Path

import streamlit as st

from app import catalogue as reader
from app.data import APP_VERSION, ReleaseUnavailable, STALE_CACHE_WARNING, ensure_data
from ingest.v2.filters import canonical_filters
from ingest.v2.release_io import READ_ERRORS

GUIDE = """
1. Choose a country or service, or search by name, area, postcode or code.
2. Select a row and open **Source records** to see the records behind that location.
3. Open **Download** to save all matching locations or just the selected location.
"""

COUNTRIES = ("United Kingdom", "England", "Scotland", "Wales", "Northern Ireland")
CATEGORIES = {"hospital": "Hospital", "gp": "GP practice", "care_home": "Care home", "home_care": "Home care", "other": "Other"}
MIME_TYPES = {"csv": "text/csv", "json": "application/json",
              "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
DETAIL_LABELS = {"name": "Name", "identifier": "Code", "address": "Address", "category": "Service",
                 "organisation_assertion": "Organisation", "geography": "Area"}


def from_key(filters):
    return {name: values[0] if name == "text" else values for name, values in filters}


@st.cache_data(max_entries=64, show_spinner=False)
def find(_catalogue, digest, text, filters):
    return reader.find(_catalogue, text, from_key(filters), include_locations=False)


@st.cache_data(max_entries=32, show_spinner=False)
def results(_catalogue, digest, filters, page):
    return reader.results(_catalogue, from_key(filters), page)


@st.cache_data(max_entries=32, show_spinner=False)
def detail(_catalogue, digest, filters, group):
    return reader.detail(_catalogue, from_key(filters), group)


def country_slug(name):
    return name.lower().replace(" ", "-")


def country_menu():
    selected = st.session_state.get("country", COUNTRIES[0])
    menu = f"country-menu-{country_slug(selected)}"
    rules = []
    for name in COUNTRIES:
        slug = country_slug(name)
        path = Path(__file__).parent / "assets" / "flags" / f"{slug}.svg"
        uri = "data:image/svg+xml;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
        trigger = f', .st-key-{menu} [data-testid="stPopoverButton"]' if name == selected else ""
        rules.append(f'.st-key-country-option-{slug} button{trigger} {{background-image:url("{uri}"); padding-left:2.55rem}}')
    st.html("<style>" + "".join(rules) + "</style>")
    with st.popover(selected, key=menu, width="stretch"):
        for name in COUNTRIES:
            if st.button(name, key=f"country-option-{country_slug(name)}", width="stretch"):
                st.session_state["country"] = name
                st.rerun()
    return [] if selected == COUNTRIES[0] else [selected]


def discovery(catalogue, filters):
    text = st.text_input("Search", placeholder="Name, town, postcode or code", max_chars=160).strip()
    if not text:
        return
    base_filters = canonical_filters(filters)
    choices = find(catalogue, catalogue.manifest_sha256, text, base_filters)
    names = Counter(row[6] for row in choices if row[1] == "organisation" and row[6])
    options = {}
    for eid, kind, name, code, _, _, name_key, _ in choices:
        if kind == "country" and filters.get("country"):
            continue
        facet = {"organisation": "organisation", "postcode": "postcode", "country": "country"}.get(kind, "area")
        value = {"postcode": code, "country": name}.get(facet, eid)
        suffix = f" ({code})" if code and code != name else ""
        options[eid] = (f"{name}{suffix} · {kind.replace('_', ' ').capitalize()}", facet, [value])
        if kind == "organisation" and names[name_key] > 1:
            options.setdefault(("same_name", name_key), (f"All organisations named {name}", facet, []))
    if options:
        token = hashlib.sha256(repr((text, base_filters)).encode()).hexdigest()
        picked = st.selectbox("Narrow to a place or organisation", [None, *options],
                              format_func=lambda option: options[option][0] if option else "Locations matching your search",
                              key=f"place-{catalogue.manifest_sha256}-{token}")
        if picked:
            _, facet, values = options[picked]
            if isinstance(picked, tuple):
                matches = reader.same_name(catalogue, picked[1], from_key(base_filters))
                values = [oid for oid, _, _, _ in matches]
            filters[facet] = values
            return
    filters["text"] = text


def show_details(catalogue, filters, group):
    with st.expander("Source records"):
        if group is None:
            st.write("Select a row in the table to see its source records.")
            return
        try:
            facts = detail(catalogue, catalogue.manifest_sha256, filters, group)
            records = facts[(facts.detail_kind == "identifier") & (facts.native_label == "native_id")]
            labels = {r.source_record_id: f"{r.identifier_system}: {r.value_text}" for r in records.itertuples()}
            fields = facts[facts.detail_kind.isin(DETAIL_LABELS)].copy()
            fields["Source record"] = fields.source_record_id.map(labels).fillna(fields.source_record_id)
            fields["Field"] = fields.detail_kind.map(DETAIL_LABELS)
            fields.loc[(fields.detail_kind == "name") & ~fields.current_eligible, "Field"] = "Other recorded name"
            fields.loc[(fields.detail_kind == "organisation_assertion") & ~fields.current_eligible, "Field"] = "Earlier or uncertain organisation link"
            fields["Recorded value"] = fields.value_text
            association = fields.detail_kind == "organisation_assertion"
            fields.loc[association, "Recorded value"] = fields.loc[association, "value_text"].str.cat(
                fields.loc[association, "relation_kind"].fillna("").str.replace("_", " "), sep=" · ")
            st.dataframe(fields[["Source record", "Field", "Recorded value"]].drop_duplicates(),
                         hide_index=True)
            witnesses = facts[facts.detail_kind == "filter_witness"]
            if not witnesses.empty:
                st.caption("Records matching the filters")
                matches = witnesses[["source_record_id", "value_text"]].copy()
                matches["source_record_id"] = matches.source_record_id.map(labels).fillna(matches.source_record_id)
                st.dataframe(matches.drop_duplicates().rename(columns={"source_record_id": "Source record",
                                                                       "value_text": "Matched value"}),
                             hide_index=True)
            ids = facts.loc[facts.evidence_table == "source_relationship", "evidence_id"].dropna().unique()
            if len(ids) and st.checkbox("Show original relationships and dates", key=f"claims-{group}"):
                st.dataframe(reader.related_claims(catalogue, group, ids), hide_index=True)
        except READ_ERRORS:
            st.error("The source records could not be verified or loaded.")


def downloads(catalogue, filters, group, total):
    with st.popover("Download", icon=":material/download:"):
        selected_only = bool(group) and st.checkbox("Selected location only", key=f"only-{group}")
        selection = (group,) if selected_only else ()
        st.caption("Includes the selected location." if selection else
                   f"Includes all {total:,} matching locations across every page.")
        include_detail = st.checkbox("Include source records")
        include_excel = st.checkbox("Include Excel workbook")
        token = (catalogue.manifest_sha256, canonical_filters(filters), selection, include_detail, include_excel)
        if st.session_state.get("export_parameters") != token:
            st.session_state.pop("prepared_export", None)
            st.session_state["export_parameters"] = token

        if st.button("Prepare download", type="primary"):
            try:
                with st.spinner("Preparing the export…"):
                    st.session_state["prepared_export"] = reader.exports(
                        catalogue, filters, selection, include_detail, include_excel
                    )
            except READ_ERRORS:
                st.error("The export could not be prepared from the verified build.")

        prepared = st.session_state.get("prepared_export")
        if prepared:
            files, detail_count = prepared
            if include_detail and "members.csv" not in files:
                st.info(f"The source records have {detail_count:,} rows. Narrow the results to download up to "
                        f"{reader.MAX_DETAIL_ROWS:,} rows.")
            if include_excel and "locations.xlsx" not in files:
                st.info(f"Excel supports up to {reader.MAX_EXCEL_ROWS:,} combined rows for this export.")
            labels = {"groups.csv": "Locations CSV", "members.csv": "Source records CSV",
                      "locations.xlsx": "Excel workbook", "selection.json": "Selection metadata"}
            for name, data in files.items():
                st.download_button(labels[name], data, name, MIME_TYPES[name.rpartition(".")[2]], on_click="ignore")


def render():
    heading, guide = st.columns([5, 1], vertical_alignment="center")
    heading.title("Healthcare location reference")
    if st.session_state.get("navigation_ready") and guide.button("Full guide", type="primary", width="stretch"):
        st.switch_page("help.py")
    st.caption(f"v{APP_VERSION} · UK")
    st.markdown("Find current healthcare locations and download the results.")
    with st.expander("How to use"):
        st.markdown(GUIDE)
    try:
        catalogue = ensure_data()
    except ReleaseUnavailable as exc:
        st.error(str(exc))
        return
    st.caption(f"Data as of {catalogue.manifest['evaluation_date']}")
    if catalogue.stale:
        st.warning(STALE_CACHE_WARNING)
    if catalogue.manifest["data_scope"] == "fixture":
        st.info("Development fixture catalogue")

    services, country = st.columns([3, 2])
    with services:
        categories = st.pills("Service", list(CATEGORIES), format_func=CATEGORIES.get,
                              selection_mode="multi")
    with country:
        st.html('<div class="field-label">Country</div>')
        countries = country_menu()
    filters = {"country": countries, "category": categories or []}
    discovery(catalogue, filters)
    stored = canonical_filters(filters)
    filter_key = hashlib.sha256(repr(stored).encode()).hexdigest()
    count, preview = results(catalogue, catalogue.manifest_sha256, stored, 0)
    if not count:
        st.info("No locations found. Try a shorter name, a postcode or fewer filters.")
        st.session_state.pop("prepared_export", None)
        return

    title, pagination = st.columns([3, 2], vertical_alignment="center")
    title.subheader(f"{count:,} {'location' if count == 1 else 'locations'}")
    page = 0
    if count > reader.PREVIEW_ROWS:
        pages = (count + reader.PREVIEW_ROWS - 1) // reader.PREVIEW_ROWS
        page = pagination.number_input(f"Page of {pages:,}", min_value=1, max_value=pages, value=1, step=1,
                                       key=f"page-{catalogue.manifest_sha256}-{filter_key}") - 1
        if page:
            _, preview = results(catalogue, catalogue.manifest_sha256, stored, page)
    display = preview.drop(columns=["location_group_id", "member_record_count"])
    display["service_categories"] = display.service_categories.map(
        lambda kinds: " · ".join(CATEGORIES.get(kind, kind) for kind in kinds.splitlines()), na_action="ignore"
    )
    selection = st.dataframe(display.fillna("Not recorded"),
                             key=f"locations-{catalogue.manifest_sha256}-{filter_key}-{page}",
                             on_select="rerun", selection_mode="single-row", hide_index=True,
                             column_config={"display_name": "Location", "display_postcode": "Postcode",
                                            "display_town": "Town", "country_names": "Countries",
                                            "service_categories": "Services"})
    group = preview.iloc[selection.selection.rows[0]].location_group_id if selection.selection.rows else None
    show_details(catalogue, stored, group)
    downloads(catalogue, filters, group, count)


if __name__ == "__main__":
    render()
