"""Bound DuckDB queries and exports over verified serving and evidence files."""

from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from ingest.channel import digest
from ingest.v2.filters import FILTER_VERSION, canonical_filters, qualifying_routes, witnesses
from ingest.v2.identity import normalise, postcode
from ingest.v2.package import checked_asset
from ingest.v2.storage import literal

MAX_DETAIL_ROWS = 200_000
MAX_EXCEL_ROWS = 200_000
PREVIEW_ROWS = 100
SERVING = ("search_entity", "organisation", "member_filter", "location_group_export")
DETAIL_ORDER = "location_group_id, source_record_id, detail_kind, evidence_id, value_text, native_label"
SUMMARY_ORDER = "display_name, location_group_id"


@contextmanager
def query(catalogue, *tables):
    # Parquet projection and predicate pushdown keep wide evidence off the hot path.
    with duckdb.connect() as db:
        db.execute("set threads=2")
        db.execute("set memory_limit='384MB'")
        db.execute("set enable_progress_bar=false")
        db.create_function("norm", normalise, ["VARCHAR"], "VARCHAR", null_handling="special")
        for name in tables:
            db.execute(f"create view {name} as select * from read_parquet({literal(catalogue.asset(name))})")
        yield db


def available_facets(filters, facets):
    active = dict(canonical_filters(filters))
    searches = [(filters, [facet for facet in facets if facet not in active])]
    # A new value in an active facet is an OR alternative. It must satisfy
    # the other facets on its own route.
    searches.extend(({k: v for k, v in filters.items() if k != facet}, [facet])
                    for facet in facets if facet in active)
    queries, params = [], []
    for route_filters, candidate_facets in searches:
        if not candidate_facets:
            continue
        routes, args = qualifying_routes(route_filters)
        queries.append(f"""select distinct m.facet,m.facet_value from member_filter m join ({routes}) r
            using(source_record_id) where m.facet in ({','.join('?' for _ in candidate_facets)})
            and (m.address_id is null or r.address_id is null or m.address_id=r.address_id)""")
        params.extend([*args, *candidate_facets])
    return " union all ".join(queries), params


def find(catalogue, text, facets, *, include_locations=True):
    value = normalise(text)
    if not value:
        return []
    sql, params = witnesses({**facets, "text": text})
    base_sql, base_params = available_facets(facets, ("organisation", "postcode", "country", "area"))
    restricted = bool(canonical_filters(facets))
    with query(catalogue, *SERVING) as db:
        # Discover a typed entity or a member-scoped name/code. The match mode
        # controls whether choosing a group also applies the original member term.
        return db.execute(f"""
            with member_hits as (select distinct location_group_id from ({sql})),
                 available as ({base_sql}),
                 matching as (
                    select e.entity_id, e.entity_type, e.display_name, e.code, e.code_system,
                           e.location_group_id, e.location_group_count,
                           o.organisation_name_group_key, false member_match
                    from search_entity e left join organisation o using(organisation_id)
                    where e.entity_type <> 'location_group'
                    and (contains(e.search_text, ?) or contains(norm(e.display_name), ?)
                         or contains(upper(e.code), ?))
                    and (not ? or exists(select 1 from available a where
                           a.facet=case e.entity_type when 'organisation' then 'organisation'
                              when 'postcode' then 'postcode' when 'country' then 'country' else 'area' end
                           and a.facet_value=case e.entity_type when 'postcode' then e.code
                              when 'country' then e.display_name else e.entity_id end))
                    union all
                    select e.entity_id, e.entity_type, e.display_name, s.display_postcode,
                           null, e.location_group_id, e.location_group_count, null, true
                    from member_hits m join search_entity e using(location_group_id)
                    join location_group_export s using(location_group_id)
                    where ?
                 )
            select entity_id, entity_type, display_name, code, location_group_id, location_group_count,
                   organisation_name_group_key, member_match
            from matching order by (norm(display_name) = ?) desc, display_name, entity_type, entity_id
            limit 50
        """, [*params, *base_params, value, value, value.replace(" ", ""), restricted,
              include_locations, value]).fetchall()


def same_name(catalogue, key, facets):
    sql, params = available_facets(facets, ("organisation",))
    with query(catalogue, "search_entity", "organisation", "member_filter") as db:
        return db.execute(f"""select e.entity_id,e.display_name,e.code,e.location_group_count
            from search_entity e join organisation o using(organisation_id)
            where o.organisation_name_group_key = ? and (not ? or exists(
                select 1 from ({sql}) f where f.facet_value=e.entity_id
            )) order by e.display_name,e.entity_id""",
            [key, bool(canonical_filters(facets)), *params]).fetchall()


def scope(db, filters, selection=()):
    sql, params = witnesses(filters)
    db.execute("create temporary table matched_members as " + sql, params)
    db.execute("create temporary table matched_groups as select distinct reference_build_id,location_group_id from matched_members")
    if selection:
        db.execute("delete from matched_groups where location_group_id not in (select unnest(?))", [list(selection)])
    db.execute("""create temporary view summary as select s.* from location_group_export s
        join matched_groups using(reference_build_id,location_group_id)""")


def results(catalogue, filters, page=0):
    with query(catalogue, "member_filter", "location_group_export") as db:
        scope(db, filters)
        total = db.execute("select count(*) from summary").fetchall()[0][0]
        term = normalise(filters.get("text"))
        if term:
            order = (
                "(coalesce(norm(display_name), '') = ?) desc, "
                "starts_with(coalesce(norm(display_name), ''), ?) desc, "
                "contains(' ' || coalesce(norm(display_name), '') || ' ', ' ' || ? || ' ') desc, "
                "contains(coalesce(norm(display_name), ''), ?) desc, "
                "contains(coalesce(norm(display_town), ''), ?) desc, "
                f"{SUMMARY_ORDER}"
            )
            params = [term, term, term, term, term, max(page, 0) * PREVIEW_ROWS]
        else:
            order = SUMMARY_ORDER
            params = [max(page, 0) * PREVIEW_ROWS]
        preview = db.execute(f"""with org_counts as (
                   select location_group_id, count(distinct facet_value) as organisation_count
                   from member_filter where facet='organisation' group by 1
               )
               select s.location_group_id, s.display_name, s.display_address, s.display_postcode,
                      s.display_town, s.country_names, s.service_categories, s.member_record_count,
                      coalesce(o.organisation_count, 0) as organisation_count,
                      s.associated_organisations, s.qualified_identifiers, s.geographies
               from summary s left join org_counts o using(location_group_id)
               order by {order} limit {PREVIEW_ROWS} offset ?""",
               params).df()
    return total, preview


def detail_view(db, filters):
    facet_witness = "where false" if not canonical_filters(filters) else ""
    db.execute(f"""create temporary view detail as
        select d.* from group_member_detail d join matched_groups using(reference_build_id,location_group_id)
        union all
        select reference_build_id,location_group_id,source_record_id,source_observation_id,
            'filter_witness',evidence_table,evidence_id,facet,term_text,null,null,null,true,{literal(FILTER_VERSION)}
        from matched_members join matched_groups using(reference_build_id,location_group_id) {facet_witness}""")


def detail(catalogue, filters, group):
    with query(catalogue, "member_filter", "location_group_export", "group_member_detail") as db:
        scope(db, filters, (group,))
        detail_view(db, filters)
        return db.execute(f"select * from detail order by {DETAIL_ORDER}").df()


def related_claims(catalogue, group, ids):
    with query(catalogue, "source_relationship", "source_edition", "entity_location", "source_attribute") as db:
        return db.execute("""select r.*, e.publisher, e.source_product_id, e.published_date,
                l.association_state,l.eligibility_basis,l.freshness_state,l.evaluation_date,
                a.value_text as native_intervals
            from source_relationship r join source_edition e using(source_edition_id)
            join entity_location l using(assertion_id)
            left join source_attribute a on a.source_observation_id=r.subject_observation_id
                and a.source_field=r.source_locator||'.Date' and a.attribute_key='native_relationship_intervals'
            where l.location_group_id=? and r.assertion_id in (select unnest(?))
            order by r.assertion_id""", [group, list(ids)]).df()


def historical(catalogue, text):
    value = normalise(text)
    if not value:
        return None
    with query(catalogue, "reference_term") as db:
        return db.execute("""select reference_build_id, reference_term_id, term_text, term_kind, evidence_scope,
                identifier_system, source_record_id, source_observation_id, claim_table, claim_id
            from reference_term where is_historical and
            (contains(term_normalised, ?) or contains(upper(term_text), ?)
             or (term_kind='postcode' and term_normalised=?))
            order by term_text, source_record_id, reference_term_id limit 100""",
            [value, text.strip().upper(), postcode(text)]).df()


def historical_records(catalogue, text):
    value = normalise(text)
    if not value:
        return None
    with query(catalogue, "reference_term", "source_observation", "source_record",
               "source_edition", "source_name", "source_address") as db:
        return db.execute("""with matched as (
                select source_observation_id, min(term_text) as fallback_name
                from reference_term
                where is_historical and source_observation_id is not null and
                (contains(term_normalised, ?) or contains(upper(term_text), ?)
                 or (term_kind='postcode' and term_normalised=?))
                group by 1
            ),
            names as (
                select source_observation_id, name_text,
                       row_number() over (partition by source_observation_id
                           order by (name_kind='primary') desc, ordinal, source_name_id) as rn
                from source_name
                where source_observation_id in (select source_observation_id from matched)
            ),
            addrs as (
                select source_observation_id, postcode, town,
                       row_number() over (partition by source_observation_id
                           order by (address_role in ('service_location','service_base')) desc,
                                    ordinal, source_address_id) as rn
                from source_address
                where source_observation_id in (select source_observation_id from matched)
            )
            select coalesce(n.name_text, m.fallback_name) as location,
                   a.postcode, a.town, o.service_category, o.record_kind, o.record_state,
                   e.source_product_id, r.native_identifier as code,
                   case when o.registration_start_date is not null or o.registration_end_date is not null then o.registration_start_date
                        when o.operational_start_date is not null or o.operational_end_date is not null then o.operational_start_date
                        when o.legal_start_date is not null or o.legal_end_date is not null then o.legal_start_date
                        else null end as start_date,
                   case when o.registration_start_date is not null or o.registration_end_date is not null then o.registration_end_date
                        when o.operational_start_date is not null or o.operational_end_date is not null then o.operational_end_date
                        when o.legal_start_date is not null or o.legal_end_date is not null then o.legal_end_date
                        else null end as end_date,
                   case when o.registration_start_date is not null or o.registration_end_date is not null then 'Registration'
                        when o.operational_start_date is not null or o.operational_end_date is not null then 'Operational'
                        when o.legal_start_date is not null or o.legal_end_date is not null then 'ODS legal'
                        else null end as date_basis
            from matched m
            join source_observation o using(source_observation_id)
            join source_record r using(source_record_id)
            join source_edition e using(source_edition_id)
            left join names n on n.source_observation_id = m.source_observation_id and n.rn = 1
            left join addrs a on a.source_observation_id = m.source_observation_id and a.rn = 1
            order by (coalesce(norm(coalesce(n.name_text, m.fallback_name)), '') = ?) desc,
                     starts_with(coalesce(norm(coalesce(n.name_text, m.fallback_name)), ''), ?) desc,
                     contains(coalesce(norm(coalesce(n.name_text, m.fallback_name)), ''), ?) desc,
                     end_date desc nulls last, location, code
            limit 101""",
            [value, text.strip().upper(), postcode(text), value, value, value]).df()


def other_names(catalogue, text):
    value = normalise(text)
    if not value:
        return None
    with query(catalogue, "group_member_detail", "location_group_export") as db:
        return db.execute("""select d.value_text as recorded_name, g.display_name as group_name,
            g.display_postcode, d.native_label as name_evidence, d.source_record_id,
            d.source_observation_id, d.evidence_id, d.location_group_id
            from group_member_detail d join location_group_export g using(reference_build_id,location_group_id)
            where d.detail_kind='name' and not d.current_eligible and contains(norm(d.value_text), ?)
            order by d.value_text, d.location_group_id, d.evidence_id limit 100""", [value]).df()


def date_conflicts(catalogue, text):
    value = normalise(text)
    if not value:
        return None
    with query(catalogue, "source_attribute", "source_observation", "source_name", "source_address",
               "source_record", "source_edition", "source_identifier") as db:
        return db.execute("""select label.name_text as location, r.native_identifier as source_code,
                e.source_product_id as source, o.native_status as supplied_status,
                'Status and dates disagree' as issue,
                o.legal_end_date, o.operational_end_date, o.registration_end_date, o.source_observation_id
            from source_attribute a join source_observation o using(source_observation_id)
            join source_record r using(source_record_id) join source_edition e using(source_edition_id)
            left join lateral (select n.name_text from source_name n where n.source_observation_id=o.source_observation_id
                order by (n.name_kind='primary') desc, n.ordinal, n.source_name_id limit 1) label on true
            where a.attribute_key='observation_date_issue' and a.value_text='status_date_conflict'
              and o.record_state='unknown' and o.record_kind in ('site','service','practice','service_base')
              and (exists (select 1 from source_name n where n.source_observation_id=o.source_observation_id
                          and contains(n.name_normalised, ?))
                   or exists (select 1 from source_identifier i where i.source_observation_id=o.source_observation_id
                          and (contains(upper(i.identifier_value), ?) or i.identifier_canonical=?))
                   or exists (select 1 from source_address p where p.source_observation_id=o.source_observation_id
                          and (p.postcode_compact=? or contains(norm(p.address_line_1), ?))))
            order by location, source_code, o.source_observation_id limit 100""",
            [value, text.strip().upper(), text.strip().upper(), postcode(text), value]).df()


def excel(db, summary, detail_sql, metadata):
    book = Workbook(write_only=True)
    for label, sql in (("Groups", summary), ("Member detail", detail_sql)):
        if sql is None:
            continue
        sheet = book.create_sheet(label)
        result = db.execute(sql)
        sheet.append([field[0] for field in result.description])
        while batch := result.fetchmany(4096):
            for row in batch:
                values = []
                for value in row:
                    if isinstance(value, str):
                        cell = WriteOnlyCell(sheet, value=value)
                        cell.data_type = "s"
                        values.append(cell)
                    else:
                        values.append(value)
                sheet.append(values)
    sheet = book.create_sheet("Selection")
    for name, value in metadata.items():
        sheet.append([name, json.dumps(value, ensure_ascii=False)])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def exports(catalogue, filters, selection, include_detail, include_excel):
    tables = ["member_filter", "location_group_export"]
    if include_detail:
        tables.append("group_member_detail")
    assets = catalogue.manifest.get("assets")
    if assets:
        manifest_path = catalogue.root / "manifest.json"
        if digest(manifest_path.read_bytes()) != catalogue.manifest_sha256:
            raise ValueError("Cached manifest has changed")
        for name in tables:
            checked_asset(catalogue.asset(name), assets[name + ".parquet"])
    with query(catalogue, *tables) as db, TemporaryDirectory() as tmp:
        scope(db, filters, selection)
        summary_sql = f"select * from summary order by {SUMMARY_ORDER}"
        count = db.execute("select count(*) from summary").fetchall()[0][0]
        detail_count = 0
        detail_sql = None
        if include_detail:
            detail_view(db, filters)
            detail_count = db.execute("select count(*) from detail").fetchall()[0][0]
            if detail_count <= MAX_DETAIL_ROWS:
                detail_sql = f"select * from detail order by {DETAIL_ORDER}"
        metadata = dict(reference_build_id=catalogue.manifest["build_id"], manifest_sha256=catalogue.manifest_sha256,
                        filter_rule=FILTER_VERSION, filters=dict(canonical_filters(filters)),
                        selected_groups=list(selection), summary_rows=count, member_detail_rows=detail_count)
        files = {}
        for name, sql in (("groups.csv", summary_sql), ("members.csv", detail_sql)):
            if sql:
                dest = Path(tmp) / name
                db.execute(f"copy ({sql}) to {literal(dest)} (format csv, header true)")
                files[name] = dest.read_bytes()
        if include_excel and count + detail_count <= MAX_EXCEL_ROWS:
            files["locations.xlsx"] = excel(db, summary_sql, detail_sql, metadata)
        files["selection.json"] = json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8")
        return files, detail_count
