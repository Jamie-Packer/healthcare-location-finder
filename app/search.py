"""Search and download current locations, with linked organisations available on selection."""

import base64
from collections import Counter
import hashlib
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

from app import catalogue as reader
from app.data import APP_VERSION, ReleaseUnavailable, STALE_CACHE_WARNING, ensure_data
from ingest.v2.filters import canonical_filters
from ingest.v2.identity import normalise
from ingest.v2.release_io import READ_ERRORS, repository

QUERY_ERRORS = READ_ERRORS + (duckdb.Error,)
ENTITY_TYPE_LABELS = {"icb": "ICB", "hsc_trust_area": "HSC trust area"}

GUIDE = """
1. Choose a country or service, or search by name, area, postcode, organisation or code.
2. Click any row and open **Linked organisations** to see which organisations are associated with that location.
3. Open **Download** to export every matching location (or just the selected location).
"""

COUNTRIES = ("United Kingdom", "England", "Scotland", "Wales", "Northern Ireland")
CATEGORIES = {"hospital": "Hospital", "gp": "GP practice", "care_home": "Care home", "home_care": "Home care", "other": "Other"}
MIME_TYPES = {"csv": "text/csv", "json": "application/json",
              "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
DETAIL_LABELS = {"name": "Name", "identifier": "Code", "address": "Address", "category": "Service",
                 "organisation_assertion": "Organisation", "geography": "Area"}
RELATION_LABELS = {
    "operator_of_source_record": "Operates service",
    "registered_provider_of_source_record": "Registered provider",
    "commissioner_of_source_record": "Commissioner",
    "geography_of_source_record": "Health area",
    "directed_by": "Directed by",
    "subdivision_of": "Parent organisation",
    "other": "Associated organisation",
}
SYSTEM_LABELS = {
    "ods": "NHS England ODS",
    "cqc_location": "CQC",
    "ciw_service": "Care Inspectorate Wales",
    "care_inspectorate_service": "Care Inspectorate",
    "rqia_service": "RQIA",
    "phs_hospital": "Public Health Scotland",
    "phs_practice": "Public Health Scotland",
    "hsc_seed_site": "HSC hospital list",
}
COLUMN_OPTIONS = (
    ("display_name", "Location"),
    ("display_postcode", "Postcode"),
    ("display_town", "Town"),
    ("county_or_council", "County / Council"),
    ("country_names", "Country"),
    ("service_categories", "Services"),
    ("linked_organisations", "Linked orgs"),
    ("display_address", "Address"),
    ("county", "County"),
    ("local_authority", "Local authority"),
    ("health_area", "Health area"),
    ("organisation_names", "Organisation names"),
    ("member_record_count", "Register records"),
    ("qualified_identifiers", "Register codes"),
)
DEFAULT_COLUMNS = (
    "display_name",
    "display_postcode",
    "display_town",
    "county_or_council",
    "country_names",
    "service_categories",
    "linked_organisations",
)


def releases_url(catalogue=None):
    repo = getattr(catalogue, "repo", None)
    if not repo:
        try:
            repo = repository()
        except Exception:
            return None
    tag = getattr(catalogue, "release_tag", None)
    if tag:
        return f"https://github.com/{repo}/releases/tag/{tag}"
    return f"https://github.com/{repo}/releases"


def from_key(filters):
    return {name: values[0] if name == "text" else values for name, values in filters}


def _extract_geo(text, prefixes):
    if pd.isna(text) or not text:
        return None
    found = []
    for line in str(text).splitlines():
        kind, sep, rest = line.partition(": ")
        if sep and kind in prefixes:
            name = rest.rsplit(" (", 1)[0].strip()
            if name and name not in found:
                found.append(name)
    return " · ".join(found) if found else None


def _extract_org_names(text):
    if pd.isna(text) or not text:
        return []
    found = []
    for line in str(text).splitlines():
        name = line.rsplit(" (", 1)[0].strip()
        if name and name not in found:
            found.append(name)
    return found


def _format_preview(preview):
    frame = pd.DataFrame(index=preview.index)
    frame["display_name"] = preview["display_name"]
    frame["display_postcode"] = preview["display_postcode"]
    frame["display_town"] = preview["display_town"]
    counties = preview["geographies"].map(lambda value: _extract_geo(value, {"county"}))
    councils = preview["geographies"].map(lambda value: _extract_geo(value, {"local_authority"}))
    frame["county"] = counties
    frame["local_authority"] = councils
    frame["county_or_council"] = counties.fillna(councils)
    frame["country_names"] = preview["country_names"].map(
        lambda value: " · ".join(str(value).splitlines()), na_action="ignore"
    )
    frame["service_categories"] = preview["service_categories"].map(
        lambda kinds: " · ".join(CATEGORIES.get(kind, kind) for kind in str(kinds).splitlines()),
        na_action="ignore",
    )
    org_lists = preview["associated_organisations"].map(_extract_org_names)
    frame["linked_organisations"] = (
        preview["organisation_count"].fillna(0).astype(int)
        if "organisation_count" in preview.columns
        else org_lists.map(len)
    )
    frame["display_address"] = preview["display_address"]
    frame["health_area"] = preview["geographies"].map(
        lambda value: _extract_geo(value, {"icb", "health_board", "hsc_trust_area"})
    )
    frame["organisation_names"] = org_lists.map(lambda names: " · ".join(names) if names else None)
    frame["member_record_count"] = preview["member_record_count"]
    frame["qualified_identifiers"] = preview["qualified_identifiers"].map(
        lambda value: " · ".join(str(value).splitlines()), na_action="ignore"
    )
    return frame


@st.cache_data(max_entries=64, show_spinner=False)
def find(_catalogue, digest, text, filters):
    return reader.find(_catalogue, text, from_key(filters), include_locations=False)


@st.cache_data(max_entries=32, show_spinner=False)
def results(_catalogue, digest, filters):
    return reader.results(_catalogue, from_key(filters), 0)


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
    text = st.text_input("Search", placeholder="Name, area, postcode, organisation or code", max_chars=160).strip()
    if not text:
        return True
    if not normalise(text):
        return False
    base_filters = canonical_filters(filters)
    choices = find(catalogue, catalogue.manifest_sha256, text, base_filters)
    names = Counter(row[6] for row in choices if row[1] == "organisation" and row[6])
    raw_labels = {}
    for eid, kind, name, code, _, site_count, name_key, _ in choices:
        if kind == "country" and filters.get("country"):
            continue
        facet = {"organisation": "organisation", "postcode": "postcode", "country": "country"}.get(kind, "area")
        value = {"postcode": code, "country": name}.get(facet, eid)
        suffix = f" ({code})" if code and code != name else ""
        kind_label = ENTITY_TYPE_LABELS.get(kind, kind.replace("_", " ").capitalize())
        base_label = f"{name}{suffix} · {kind_label}"
        raw_labels[eid] = (base_label, facet, [value], name_key, name, site_count)

    label_counts = Counter(item[0] for item in raw_labels.values())
    options = {}
    seen_labels = set()
    for eid, (base_label, facet, values, name_key, name, site_count) in raw_labels.items():
        if facet == "organisation" and name_key and names[name_key] > 1:
            group_label = f"All organisations named {name}"
            if ("same_name", name_key) not in options:
                options[("same_name", name_key)] = (group_label, facet, [])
                seen_labels.add(group_label)
        label = base_label
        if label_counts[base_label] > 1 or label in seen_labels:
            token_tail = eid.split(":", 1)[-1].rsplit("_", 1)[-1]
            sites_note = f", {site_count} {'site' if site_count == 1 else 'sites'}" if site_count is not None else ""
            width = 6
            label = f"{base_label} [id {token_tail[:width]}{sites_note}]"
            while label in seen_labels and width < len(token_tail):
                width += 4
                label = f"{base_label} [id {token_tail[:width]}{sites_note}]"
        seen_labels.add(label)
        options[eid] = (label, facet, values)
    if options:
        token = hashlib.sha256(repr((text, base_filters)).encode()).hexdigest()
        picked = st.selectbox(
            "Narrow to a specific place or organisation (optional)",
            [None, *options],
            format_func=lambda option: options[option][0] if option else "All locations matching your search",
            key=f"place-{catalogue.manifest_sha256}-{token}",
        )
        if picked:
            _, facet, values = options[picked]
            if isinstance(picked, tuple):
                matches = reader.same_name(catalogue, picked[1], from_key(base_filters))
                values = [oid for oid, _, _, _ in matches]
            filters[facet] = values
            return True
    filters["text"] = text
    return True


def column_picker():
    with st.popover("Columns", icon=":material/view_column:", width="stretch"):
        st.caption("Choose which columns to show in the table.")
        selected = []
        for key, label in COLUMN_OPTIONS:
            checked = st.checkbox(
                label,
                value=st.session_state.get(f"col-{key}", key in DEFAULT_COLUMNS),
                key=f"col-{key}",
            )
            if checked:
                selected.append(key)
        if not selected:
            st.caption("Location is always shown when no other columns are ticked.")
            return ["display_name"]
        return selected


def show_details(catalogue, filters, group, location_name=None):
    with st.expander("Linked organisations"):
        if group is None:
            st.write("Select a row in the table above to see which organisations are linked to that location.")
            return
        try:
            facts = detail(catalogue, catalogue.manifest_sha256, filters, group)
            records = facts[(facts.detail_kind == "identifier") & (facts.native_label == "native_id")]
            source_labels = {
                r.source_record_id: SYSTEM_LABELS.get(r.identifier_system, r.identifier_system or "Public register")
                for r in records.itertuples()
            }
            record_codes = {
                r.source_record_id: f"{r.identifier_system}: {r.value_text}"
                for r in records.itertuples()
            }

            orgs = facts[facts.detail_kind == "organisation_assertion"].copy()
            if location_name:
                st.caption(f"Organisations associated with **{location_name}**")
            if orgs.empty:
                st.info("No linked organisations are recorded for this location.")
            else:
                orgs["Organisation"] = orgs["value_text"]
                orgs["Role"] = orgs["relation_kind"].map(
                    lambda value: RELATION_LABELS.get(value, str(value).replace("_", " ").capitalize())
                    if pd.notna(value) and value else "Associated organisation"
                )
                orgs["Reported by"] = orgs["source_record_id"].map(source_labels).fillna("Public register")
                orgs["Status"] = orgs["current_eligible"].map(lambda ok: "Current" if ok else "Earlier or uncertain")
                orgs["ID"] = orgs["organisation_id"].map(
                    lambda oid: str(oid).rsplit("_", 1)[-1][:6] if pd.notna(oid) and oid else "-"
                )
                deduped = orgs.drop_duplicates(subset=["organisation_id", "Role", "Reported by", "Status"])
                cols = ["Organisation", "Role", "Reported by"]
                if deduped.groupby("Organisation")["organisation_id"].nunique().gt(1).any():
                    cols.insert(1, "ID")
                if not deduped["current_eligible"].all():
                    cols.append("Status")
                st.dataframe(deduped[cols], hide_index=True, width="stretch")

            if st.checkbox("Show full register details (names, codes and addresses)", key=f"raw-details-{group}"):
                fields = facts[facts.detail_kind.isin(DETAIL_LABELS)].copy()
                fields["Source record"] = fields.source_record_id.map(record_codes).fillna(fields.source_record_id)
                fields["Field"] = fields.detail_kind.map(DETAIL_LABELS)
                fields.loc[(fields.detail_kind == "name") & ~fields.current_eligible, "Field"] = "Other recorded name"
                fields.loc[(fields.detail_kind == "organisation_assertion") & ~fields.current_eligible, "Field"] = "Earlier or uncertain organisation link"
                fields.loc[(fields.detail_kind == "geography") & ~fields.current_eligible, "Field"] = "Earlier or uncertain area"
                fields["Recorded value"] = fields.value_text
                category_rows = fields.detail_kind == "category"
                fields.loc[category_rows, "Recorded value"] = fields.loc[category_rows, "value_text"].map(
                    lambda value: CATEGORIES.get(value, value)
                )
                association = fields.detail_kind == "organisation_assertion"
                fields.loc[association, "Recorded value"] = fields.loc[association, "value_text"].str.cat(
                    fields.loc[association, "relation_kind"].map(
                        lambda value: RELATION_LABELS.get(value, str(value).replace("_", " ").capitalize())
                        if pd.notna(value) and value else "Associated organisation"
                    ), sep=" · ")
                st.dataframe(fields[["Source record", "Field", "Recorded value"]].drop_duplicates(),
                             hide_index=True, width="stretch")
                witnesses = facts[facts.detail_kind == "filter_witness"]
                if not witnesses.empty:
                    st.caption("Records matching the filters")
                    matches = witnesses[["source_record_id", "value_text"]].copy()
                    matches["source_record_id"] = matches.source_record_id.map(record_codes).fillna(matches.source_record_id)
                    st.dataframe(matches.drop_duplicates().rename(columns={"source_record_id": "Source record",
                                                                           "value_text": "Matched value"}),
                                 hide_index=True, width="stretch")
                ids = facts.loc[facts.evidence_table == "source_relationship", "evidence_id"].dropna().unique()
                if len(ids) and st.checkbox("Show original relationship dates", key=f"claims-{group}"):
                    st.dataframe(reader.related_claims(catalogue, group, ids), hide_index=True, width="stretch")
        except QUERY_ERRORS:
            st.error("The linked organisations could not be verified or loaded.")


def downloads(catalogue, filters, group, total):
    with st.popover("Download", icon=":material/download:"):
        selected_only = bool(group) and st.checkbox("Selected location only", key=f"only-{group}")
        selection = (group,) if selected_only else ()
        if selection:
            st.caption("Exports the selected location only as CSV.")
        elif total > reader.PREVIEW_ROWS:
            st.caption(
                f"Exports all {total:,} matching locations as CSV (not just the first {reader.PREVIEW_ROWS} shown above)."
            )
        else:
            st.caption(f"Exports all {total:,} matching {'location' if total == 1 else 'locations'} as CSV.")

        include_excel = st.checkbox(
            "Also create an Excel workbook (.xlsx)",
            help="Creates an Excel workbook alongside the CSV.",
        )
        token = (catalogue.manifest_sha256, canonical_filters(filters), selection, include_excel)
        if st.session_state.get("export_parameters") != token:
            st.session_state.pop("prepared_export", None)
            st.session_state["export_parameters"] = token

        if st.button("Prepare download", type="primary"):
            try:
                with st.spinner("Preparing the export…"):
                    st.session_state["prepared_export"] = reader.exports(
                        catalogue, filters, selection, False, include_excel
                    )
            except QUERY_ERRORS:
                st.error("The export could not be prepared from the verified build.")

        prepared = st.session_state.get("prepared_export")
        if prepared:
            files, _ = prepared
            if include_excel and "locations.xlsx" not in files:
                st.info(f"Excel supports up to {reader.MAX_EXCEL_ROWS:,} rows for this export.")
            labels = {
                "groups.csv": "Locations (CSV)",
                "locations.xlsx": "Excel workbook (.xlsx)",
                "selection.json": "Filter summary (JSON)",
            }
            for name, data in files.items():
                if name in labels:
                    st.download_button(labels[name], data, name, MIME_TYPES[name.rpartition(".")[2]], on_click="ignore")

        url = releases_url(catalogue)
        if url:
            st.caption(
                f"Need the full multi-table Parquet dataset or detailed register records? "
                f"[Get it from GitHub Releases]({url})."
            )


def render():
    heading, guide = st.columns([5, 1], vertical_alignment="center")
    heading.title("Healthcare location reference")
    if st.session_state.get("navigation_ready") and guide.button("Full guide", type="primary", width="stretch"):
        st.switch_page("help.py")

    try:
        catalogue = ensure_data()
    except ReleaseUnavailable as exc:
        st.caption(f"v{APP_VERSION} · UK")
        st.error(str(exc))
        return

    st.caption(f"v{APP_VERSION} · UK · Release: {catalogue.manifest['evaluation_date']}")
    st.markdown("Find current healthcare locations and download the results.")
    with st.expander("How to use"):
        st.markdown(GUIDE)
    if catalogue.stale:
        st.warning(STALE_CACHE_WARNING)
    if catalogue.manifest["data_scope"] == "fixture":
        st.info("Development fixture catalogue")

    services, country = st.columns([3, 2], vertical_alignment="top")
    with services:
        categories = st.pills("Service", list(CATEGORIES), format_func=CATEGORIES.get,
                              selection_mode="multi")
    with country:
        st.html('<div class="field-label">Country</div>')
        countries = country_menu()
    filters = {"country": countries, "category": categories or []}
    try:
        searchable = discovery(catalogue, filters)
        if not searchable:
            st.info("No locations found. Try a shorter name, a postcode or fewer filters.")
            st.session_state.pop("prepared_export", None)
            return
        stored = canonical_filters(filters)
        filter_key = hashlib.sha256(repr(stored).encode()).hexdigest()
        count, preview = results(catalogue, catalogue.manifest_sha256, stored)
    except QUERY_ERRORS:
        st.error("The reference catalogue could not be verified or queried.")
        return
    if not count:
        st.info("No locations found. Try a shorter name, a postcode or fewer filters.")
        st.session_state.pop("prepared_export", None)
        return

    title, controls = st.columns([4, 1], vertical_alignment="center")
    title.subheader(f"{count:,} {'location' if count == 1 else 'locations'}")
    with controls:
        visible_columns = column_picker()
    if count > reader.PREVIEW_ROWS:
        st.caption(
            f"Showing the first {reader.PREVIEW_ROWS:,} locations. "
            f"Use filters to narrow the list, or open Download to export all {count:,}."
        )

    formatted = _format_preview(preview)
    display = formatted[visible_columns].copy()
    for col in visible_columns:
        if col not in ("linked_organisations", "member_record_count"):
            display[col] = display[col].fillna("Not recorded")

    column_labels = dict(COLUMN_OPTIONS)
    table_kwargs = {"height": 460} if len(display) > 10 else {}
    selection = st.dataframe(
        display,
        key=f"locations-{catalogue.manifest_sha256}-{filter_key}",
        on_select="rerun",
        selection_mode="single-row",
        hide_index=True,
        width="stretch",
        **table_kwargs,
        column_config={
            col: st.column_config.NumberColumn(
                column_labels[col],
                format="%d",
                width="small",
                help="Number of organisations linked to this location" if col == "linked_organisations" else None,
            )
            if col in ("linked_organisations", "member_record_count")
            else st.column_config.TextColumn(
                column_labels[col],
                width="medium" if col == "display_name" else ("small" if col in ("display_postcode", "country_names") else None),
            )
            for col in visible_columns
        },
    )
    if selection.selection.rows:
        chosen = preview.iloc[selection.selection.rows[0]]
        group = chosen.location_group_id
        location_name = chosen.display_name
    else:
        group = None
        location_name = None
    show_details(catalogue, stored, group, location_name)
    downloads(catalogue, filters, group, count)


if __name__ == "__main__":
    render()
