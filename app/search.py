"""Search the current catalogue and inspect the supporting members."""

import hashlib

import streamlit as st

from app import catalogue as reader
from app.data import APP_VERSION, ReleaseUnavailable, STALE_CACHE_WARNING, currency, ensure_data
from ingest.v2.filters import canonical_filters
from ingest.v2.release_io import READ_ERRORS

GUIDE = """
1. Choose a country or service category to narrow the table.
2. Search by organisation, location, geography, postcode or identifier. Select entries to apply them as filters.
3. Open a group to see its source records, associations and records that matched the filters. Move through the result pages to open or export any matching group.
4. Download the selected groups and, for smaller selections, their member evidence.
"""

COUNTRIES = ("England", "Wales", "Scotland", "Northern Ireland")
CATEGORIES = {"hospital": "Hospital", "gp": "GP practice", "care_home": "Care home", "home_care": "Home care", "other": "Other"}
MIME_TYPES = {"csv": "text/csv", "json": "application/json",
              "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def from_key(filters):
    return {name: values[0] if name == "text" else values for name, values in filters}


@st.cache_data(max_entries=64, show_spinner=False)
def find(_catalogue, digest, text, filters):
    return reader.find(_catalogue, text, from_key(filters))


@st.cache_data(max_entries=32, show_spinner=False)
def results(_catalogue, digest, filters, page):
    return reader.results(_catalogue, from_key(filters), page)


def discovery(catalogue, filters):
    text = st.text_input("Find an organisation, location, area or code", max_chars=160).strip()
    if not text:
        return
    # The original text is retained as member evidence when a group name or code finds a group.
    base_filters = canonical_filters(filters)
    choices = find(catalogue, catalogue.manifest_sha256, text, base_filters)
    labels = {
        row[0]: f"{row[2]}{f' · {row[3]}' if row[3] else ''} · {row[1].replace('_', ' ')} · {row[5]:,} groups"
        for row in choices
    }
    token = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    picked = st.multiselect("Apply matches as filters", list(labels), format_func=labels.get,
                            key=f"entities-{catalogue.manifest_sha256[:16]}-{token}")
    if not picked:
        filters["text"] = text
        return
    chosen = [item for item in choices if item[0] in picked]
    name_groups = set()
    organisations = set()
    grouped_choices = {}
    facet_types = {"organisation": "organisation", "postcode": "postcode",
                   "country": "country", "location_group": "group"}
    for eid, kind, name, code, gid, _, group_key, member_match in chosen:
        facet = facet_types.get(kind, "area")
        value = {"group": gid, "postcode": code, "country": name}.get(facet, eid)
        if kind == "organisation":
            organisations.add(eid)
        else:
            filters.setdefault(facet, []).append(value)
        if member_match:
            filters["text"] = text
        if kind == "organisation" and group_key and group_key not in name_groups:
            name_groups.add(group_key)
            matches = reader.same_name(catalogue, group_key, from_key(base_filters))
            if len(matches) > 1:
                with st.expander(f"Organisation entries named {name}"):
                    for oid, label, native_code, count in matches:
                        enabled = st.checkbox(f"{label} · {native_code or oid[-12:]} · {count:,} groups",
                                              value=oid in picked,
                                              key=f"same-name-{catalogue.manifest_sha256}-{token}-{group_key}-{oid}")
                        grouped_choices[oid] = enabled
    organisations.difference_update(grouped_choices)
    organisations.update(oid for oid, enabled in grouped_choices.items() if enabled)
    if organisations:
        filters["organisation"] = sorted(organisations)


def show_details(catalogue, filters, frame):
    if frame.empty:
        return
    labels = {r.location_group_id: f"{r.display_name} · {r.display_postcode or 'Not recorded'}"
              for r in frame.itertuples(index=False)}
    group = st.selectbox("Inspect a group", list(labels), index=None, format_func=labels.get,
                        key=f"detail-{catalogue.manifest_sha256}")
    if group is None:
        return
    try:
        facts = reader.detail(catalogue, filters, group)
        witnesses = facts[facts.detail_kind == "filter_witness"]
        if not witnesses.empty:
            st.subheader("Records matching the filters")
            st.dataframe(witnesses[["source_record_id", "native_label", "value_text", "evidence_id"]], hide_index=True)
        st.subheader("Group member evidence")
        st.dataframe(facts[facts.detail_kind != "filter_witness"].drop(columns=["reference_build_id", "location_group_id"]),
                     hide_index=True)
        ids = facts.loc[facts.evidence_table == "source_relationship", "evidence_id"].dropna().unique()
        if len(ids) and st.checkbox("Show original assertions, dates and sources", key=f"claims-{group}"):
            st.dataframe(reader.related_claims(catalogue, group, ids), hide_index=True)
    except READ_ERRORS:
        st.error("The member evidence could not be verified or loaded.")


def downloads(catalogue, filters, frame, total, page=0):
    labels = dict(zip(frame.location_group_id, frame.display_name))
    filter_key = hashlib.sha256(repr(canonical_filters(filters)).encode()).hexdigest()
    groups = st.multiselect("Export specific groups", list(labels), format_func=labels.get,
                           key=f"export-groups-{catalogue.manifest_sha256}-{filter_key}-{page}",
                           placeholder="All filtered groups",
                           help="Choose groups from this page. Changing pages clears the selection.")
    if groups:
        st.caption(f"Export includes {len(groups):,} selected {'group' if len(groups) == 1 else 'groups'} from this page.")
    else:
        st.caption(f"Export includes all {total:,} filtered groups across the results.")
    include_detail = st.checkbox("Include member evidence", value=total <= 100)
    include_excel = st.checkbox("Prepare Excel workbook", value=False)
    selection = tuple(sorted(groups))
    token = (catalogue.manifest_sha256, canonical_filters(filters), selection, include_detail, include_excel)
    if st.session_state.get("export_parameters") != token:
        st.session_state.pop("prepared_export", None)
        st.session_state["export_parameters"] = token

    if st.button("Prepare download"):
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
            st.info(f"Member evidence has {detail_count:,} rows. Narrow the selection to export up to "
                    f"{reader.MAX_DETAIL_ROWS:,} member rows.")
        if include_excel and "locations.xlsx" not in files:
            st.info(f"Excel supports up to {reader.MAX_EXCEL_ROWS:,} combined rows for this export.")
        labels = {"groups.csv": "Group CSV", "members.csv": "Member CSV",
                  "locations.xlsx": "Excel workbook", "selection.json": "Selection metadata"}
        for name, data in files.items():
            st.download_button(labels[name], data, name, MIME_TYPES[name.rpartition(".")[2]], on_click="ignore")


def render():
    st.title("Healthcare location reference")
    st.caption(f"v{APP_VERSION} · UK")
    with st.expander("How to use"):
        st.markdown(GUIDE)
        if st.session_state.get("navigation_ready"):
            st.page_link("help.py", label="Full guide")
    try:
        catalogue = ensure_data()
    except ReleaseUnavailable as exc:
        st.error(str(exc))
        return
    st.caption(currency(catalogue))
    if catalogue.stale:
        st.warning(STALE_CACHE_WARNING)
    if catalogue.manifest["data_scope"] == "fixture":
        st.info("Development fixture catalogue")

    st.session_state.setdefault("export_parameters", None)
    country, services = st.columns(2)
    filters = {
        "country": country.multiselect("Country", COUNTRIES, placeholder="United Kingdom"),
        "category": services.multiselect("Service category", list(CATEGORIES), format_func=CATEGORIES.get,
                                         placeholder="All service categories"),
    }
    discovery(catalogue, filters)
    if filters.get("group"):
        if st.checkbox("Show other records at the selected postcodes"):
            with reader.query(catalogue, "member_filter") as db:
                postcodes = db.execute("""select distinct facet_value from member_filter where facet='postcode'
                    and location_group_id in (select unnest(?)) order by 1""",
                    [filters["group"]]).fetchall()
            if postcodes:
                filters.pop("group")
                filters.pop("text", None)
                filters["postcode"] = [p[0] for p in postcodes]
    stored = canonical_filters(filters)
    count, preview = results(catalogue, catalogue.manifest_sha256, stored, 0)
    page = 0
    if count > reader.PREVIEW_ROWS:
        pages = (count + reader.PREVIEW_ROWS - 1) // reader.PREVIEW_ROWS
        page_key = hashlib.sha256(repr(stored).encode()).hexdigest()
        page = st.number_input("Result page", min_value=1, max_value=pages, value=1, step=1,
                               key=f"page-{catalogue.manifest_sha256}-{page_key}") - 1
        if page:
            count, preview = results(catalogue, catalogue.manifest_sha256, stored, page)
    st.subheader(f"{count:,} suggested {'group' if count == 1 else 'groups'}")
    if count:
        if count > reader.PREVIEW_ROWS:
            st.caption(f"Showing {len(preview):,} groups on this page.")
        st.dataframe(preview.drop(columns=["location_group_id"]).fillna("Not recorded"),
                     hide_index=True,
                     column_config={"display_name": "Location", "display_postcode": "Postcode",
                                    "display_town": "Town", "country_names": "Countries",
                                    "service_categories": "Service categories", "member_record_count": "Records"})
        show_details(catalogue, filters, preview)
        downloads(catalogue, filters, preview, count, page)
    else:
        st.session_state.pop("prepared_export", None)

    with st.expander("Acquired historical records"):
        term = st.text_input("Search historical names, identifiers or addresses", max_chars=160)
        if term:
            try:
                with st.spinner("Checking acquired history…"):
                    frame = reader.historical(catalogue, term)
                if frame is not None:
                    st.dataframe(frame, hide_index=True)
            except READ_ERRORS:
                st.error("Acquired history could not be verified or loaded.")

    with st.expander("Other acquired names"):
        st.caption("Alternative names from source observations outside the current search.")
        term = st.text_input("Search other acquired names", max_chars=160)
        if term:
            try:
                with st.spinner("Checking other acquired names…"):
                    frame = reader.other_names(catalogue, term)
                if frame is not None:
                    st.dataframe(frame, hide_index=True)
            except READ_ERRORS:
                st.error("Other acquired names could not be verified or loaded.")


render()
