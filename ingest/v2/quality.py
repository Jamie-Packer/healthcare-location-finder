"""Relative evidence-loss guards against the accepted compatible catalogue."""

from ingest.validate import within_band
from ingest.geography import public_postcodes
from .errors import PipelineError


def evidence_metrics(db, prefix=""):
    observations = f"""select e.source_product_id product, o.source_observation_id oid,
        o.registration_start_date, o.registration_end_date, o.source_updated_date from {prefix}source_observation o
        join {prefix}source_edition e using(source_edition_id) where o.observation_origin='independent_record'"""
    # Attribute each metric to its contributing product. No fixed national totals.
    queries = {
        "observations": f"select product, count(*) from ({observations}) group by 1",
        "postcode_filled": f"""select o.product, count(distinct o.oid) from ({observations}) o
            join {prefix}source_address a on a.source_observation_id=o.oid
            where a.postcode_compact is not null group by 1""",
        "address_filled": f"""select o.product, count(distinct o.oid) from ({observations}) o
            join {prefix}source_address a on a.source_observation_id=o.oid
            where a.address_line_1 is not null group by 1""",
        "registration_start_filled": f"select product,count(*) from ({observations}) where registration_start_date is not null group by 1",
        "registration_end_filled": f"select product,count(*) from ({observations}) where registration_end_date is not null group by 1",
        "source_updated_filled": f"select product,count(*) from ({observations}) where source_updated_date is not null group by 1",
        "locations": f"""select o.product,count(*) from {prefix}location_record l
            join ({observations}) o on o.oid=l.selected_observation_id group by 1""",
        "groups": f"""select o.product,count(distinct l.location_group_id) from {prefix}location_record l
            join ({observations}) o on o.oid=l.selected_observation_id group by 1""",
        "provider_assertions": f"""select e.source_product_id,count(*) from {prefix}source_relationship r
            join {prefix}source_edition e using(source_edition_id)
            where r.interpretation_kind='registered_provider_of_source_record' group by 1""",
        "site_crossrefs": f"""select o.product,count(distinct o.oid) from ({observations}) o
            join {prefix}source_identifier i on i.source_observation_id=o.oid
            where i.identifier_system='ods' and i.identifier_role='same_record_cross_reference' group by 1""",
    }
    result = {}
    for name, query in queries.items():
        for product, count in db.execute(query).fetchall():
            result.setdefault(product, {})[name] = count
    for product, system, role, count in db.execute(f"""select e.source_product_id,
            i.identifier_system,i.identifier_role,count(*) from {prefix}source_identifier i
            join {prefix}source_observation o using(source_observation_id)
            join {prefix}source_edition e using(source_edition_id) group by 1,2,3""").fetchall():
        result.setdefault(product, {})[f"identifiers/{system}/{role}"] = count
    # Remove NI postcode areas on both sides, but compare current country
    # coverage across its lookup-to-register fallback. Native evidence and
    # all other association routes retain their ordinary guards.
    for product, kind, count, current, optional_current in db.execute(f"""select e.source_product_id,
            l.association_type || '/' || l.relation_kind,count(*),count(*) filter(where l.current_eligible),
            count(*) filter(where l.current_eligible and exists (
                select 1 from {prefix}source_observation target join {prefix}source_edition te using(source_edition_id)
                where target.source_record_id=r.target_record_id and target.observation_origin='independent_record'
                and te.source_product_id like 'ord/%'))
            from {prefix}entity_location l
            left join {prefix}source_relationship r using(assertion_id)
            left join {prefix}source_address a using(source_address_id)
            join {prefix}source_observation o on o.source_observation_id=coalesce(
                l.evidence_observation_id,r.subject_observation_id,a.source_observation_id)
            join {prefix}source_edition e on e.source_edition_id=o.source_edition_id
            join {prefix}search_entity target on target.entity_id=l.entity_id
            where l.association_type<>'self'
            and not (coalesce(l.geography_basis='postcode_lookup',false)
                     and not ({public_postcodes('a.postcode_compact')})
                     and not (target.entity_type='country' and l.current_eligible)) group by 1,2""").fetchall():
        result.setdefault(product, {})["associations/" + kind] = count
        result[product]["current_associations/" + kind] = current
        result[product]["ord_sensitive_current_associations/" + kind] = optional_current
    return result


def check_regression(current, previous, overrides, omitted=(), *, optional_degraded=False):
    violations = []
    for product in sorted(current.keys() | previous.keys()):
        # Optional ORD coverage remains measured and reported, independently
        # of the required-core evidence-loss gate.
        if product.startswith("ord/") or product in overrides or product in omitted:
            continue
        before, after = previous.get(product, {}), current.get(product, {})
        for metric in sorted(before.keys() | after.keys()):
            if metric.startswith('ord_sensitive_current_associations/'):
                continue
            old, new = before.get(metric, 0), after.get(metric, 0)
            allowance = before.get('ord_sensitive_' + metric, 0) if (
                optional_degraded and metric.startswith('current_associations/')) else 0
            if not within_band(new + min(allowance, max(old-new, 0)), old, 0.25, 40):
                violations.append(f"{product} {metric}: {old} -> {new}")
        old_rows, new_rows = before.get("observations", 0), after.get("observations", 0)
        for metric in ("postcode_filled", "address_filled", "registration_start_filled", "registration_end_filled", "source_updated_filled", "site_crossrefs"):
            if old_rows >= 40 and new_rows >= 40:
                old_rate, new_rate = before.get(metric, 0) / old_rows, after.get(metric, 0) / new_rows
                # Compare integer ratios so an exact ten-point change stays
                # on the boundary regardless of floating-point rounding.
                lost = before.get(metric, 0) * new_rows - after.get(metric, 0) * old_rows
                if 10 * lost > old_rows * new_rows:
                    violations.append(f"{product} {metric} fill: {old_rate:.1%} -> {new_rate:.1%}")
    if violations:
        raise PipelineError("Evidence regression exceeds the 25%/40-row or 10-point fill band: " + "; ".join(violations))
