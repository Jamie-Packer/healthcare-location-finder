"""Evaluate organisation fields and relationship evidence for one build date."""

from .storage import literal

POLICY = "relationship-current-3"


def observation_eligibility(db, evaluation):
    """Evaluate narrow native lifecycle contradictions without changing claims."""
    day = "date " + literal(evaluation)
    db.execute(f"""create or replace view eligible_site_observations as
        select o.source_observation_id, o.source_record_id from source_observation o
        join source_edition e using(source_edition_id)
        where o.record_state='active' and o.record_kind in ('site','service','practice','service_base')
          and e.source_product_id not like 'ord/%' and site_in_scope(e.source_product_id,o.native_class_code)
          and not (e.source_product_id='cqc/locations' and exists (
              select 1 from source_observation ended join source_edition archive on archive.source_edition_id=ended.source_edition_id
              where ended.source_record_id=o.source_record_id and archive.source_product_id='cqc/deactivated_locations'
                and ended.registration_start_date=o.registration_start_date
                and ended.registration_end_date<= {day}
                and ended.registration_end_date>=ended.registration_start_date))""")
    db.execute("create table if not exists bridge_age(edition varchar,freshness varchar)")
    organisation_observation_eligibility(db, evaluation)


def freshness_context(db, ledger, sources=()):
    """Use the same accepted freshness inputs in projection and wire checking."""
    db.execute("create or replace table bridge_age(edition varchar,freshness varchar)")
    ages = [(r['source_edition_id'], r['freshness_state']) for r in ledger['requests'] if r['source_edition_id']]
    if ages:
        db.executemany("insert into bridge_age values (?,?)", ages)
    db.execute("create or replace table product_freshness(product varchar, freshness varchar)")
    if sources:
        db.executemany("insert into product_freshness values (?,?)", [
            (s['product'], 'maintained_snapshot' if s['product'].startswith('maintained/') else
             'cached_usable' if s['state'] == 'cached' else 'fresh' if s.get('checked_at') else 'unknown')
            for s in sources])
    db.execute("""insert into product_freshness select 'maintained/ni_hsc_hospitals','maintained_snapshot'
        where not exists(select 1 from product_freshness where product='maintained/ni_hsc_hospitals')""")


def organisation_observation_eligibility(db, evaluation):
    day = "date " + literal(evaluation)
    db.execute("""create or replace view fresh_independent_organisations as
        select o.*,coalesce(o.source_updated_date,e.effective_date) comparable_date,
            case when o.operational_start_date is not null or o.operational_end_date is not null
                 then o.operational_start_date else o.legal_start_date end applicable_start,
            case when o.operational_start_date is not null or o.operational_end_date is not null
                 then o.operational_end_date else o.legal_end_date end applicable_end
        from source_observation o join source_edition e using(source_edition_id)
        where o.record_kind='organisation' and o.observation_origin='independent_record'
        and not exists(select 1 from bridge_age b where b.edition=o.source_edition_id and b.freshness='stale')""")
    # Only an independently observed organisation can contradict an endpoint.
    # An archived service's embedded provider is not a closure of that provider.
    # Independently supported renewal remains eligible; unknown/missing targets
    # and unrelated earlier registrations do not veto owner-supplied assertions.
    db.execute(f"""create or replace view contradicted_organisation_targets as
        select distinct t.source_record_id from fresh_independent_organisations t
        where ((t.record_state='inactive' or exists(select 1 from source_attribute a
                    where a.source_observation_id=t.source_observation_id and a.attribute_key='observation_date_issue'
                    and a.value_text='status_date_conflict')) and (
                t.applicable_end<= {day}
                or upper(t.native_status) in ('CLOSED','INACTIVE','CANCELLED','DEACTIVATED','ARCHIVED'))
            or exists(select 1 from source_attribute a where a.source_observation_id=t.source_observation_id
                      and a.attribute_key='observation_date_issue' and a.value_text='not_yet_effective'))
          and not exists(select 1 from fresh_independent_organisations active
              where active.source_record_id=t.source_record_id and active.record_state='active'
              and not exists(select 1 from source_attribute a where a.source_observation_id=active.source_observation_id
                  and a.attribute_key='observation_date_issue')
              and (active.applicable_start is null or active.applicable_start<= {day})
              and (active.applicable_end is null or active.applicable_end> {day})
              and (active.applicable_start>t.applicable_end
                   or ((active.applicable_start is null or t.applicable_end is null)
                       and active.comparable_date>t.comparable_date
                       and active.comparable_date>coalesce(t.applicable_end,t.comparable_date))))""")

# A declared single-valued slot can supersede a prior value or become blank.
# Strictly older dated values yield to the latest comparable date. Undated
# siblings remain supported and can still conflict with that latest value.
SLOTS = """
    select a.source_attribute_id, a.source_field, a.value_text, a.value_presence,
           o.source_record_id, o.source_observation_id, o.record_state,
           coalesce(o.source_updated_date,e.effective_date) as source_updated_date, e.source_product_id,
           k('fs1',e.source_product_id,o.source_record_id,a.source_field) source_field_key
    from source_attribute a join source_observation o using(source_observation_id)
    join source_edition e using(source_edition_id) where a.attribute_key='provider_field'
"""

CURRENT_SLOTS = f"""
    select *, source_updated_date is null or source_updated_date=latest as supported
    from (select *, max(source_updated_date) over(partition by source_field_key) as latest
          from ({SLOTS}) supplied where record_state='active') comparable
"""


def current_organisations(db, ledger):
    """Keep native active state separate from expiry of the fetched evidence."""
    db.execute("create table stale_organisation_editions(edition varchar)")
    stale = [(r["source_edition_id"],) for r in ledger["requests"]
             if r["source_edition_id"] and r["freshness_state"] == "stale"]
    if stale:
        db.executemany("insert into stale_organisation_editions values (?)", stale)
    db.execute("""create view current_organisation_observations as
        with dated as (select o.*,e.source_product_id,
            coalesce(o.source_updated_date,e.effective_date) comparable_date,
            max(coalesce(o.source_updated_date,e.effective_date)) filter(where o.record_state='active')
                over(partition by o.source_record_id,e.source_product_id) latest
            from source_observation o join source_edition e using(source_edition_id)
            where o.record_kind='organisation')
        select o.source_observation_id,o.source_record_id from dated o
        where o.record_state='active' and (o.comparable_date is null or o.comparable_date=o.latest)
          and not exists(select 1 from stale_organisation_editions s where s.edition=o.source_edition_id)
          and not exists(select 1 from contradicted_organisation_targets t where t.source_record_id=o.source_record_id)
          and (o.observation_origin='independent_record' or exists(
              select 1 from linked_assertions r where r.target_observation_id=o.source_observation_id
              and r.evaluated_state='current'))""")
    db.execute("""create view current_organisations as
        select distinct m.organisation_id from organisation_record m
        join current_organisation_observations o using(source_record_id)
        union select distinct e.organisation_id from organisation_record e
        join source_relationship r on r.target_record_id=e.source_record_id
        join entity_location l using(assertion_id) where l.current_eligible""")


def linked_assertions(db, evaluation):
    day = "date " + literal(evaluation)
    db.execute(f"""create table provider_slots as
        select *, count(distinct value_text) filter(where supported)
            over (partition by source_field_key)
        + max(case when value_presence='supplied_blank' and supported
                   then 1 else 0 end) over(partition by source_field_key) > 1 as conflict
        from ({CURRENT_SLOTS}) comparable""")
    db.execute("""create table incompatible_instances as
        select assertion_comparison_key from source_relationship where assertion_comparison_scheme='native-instance-1'
        group by assertion_comparison_key having
            count(distinct row(subject_record_id,target_record_id,native_relation_code,target_role_code))>1
        union
        select distinct a.assertion_comparison_key from source_relationship a join source_relationship b
          on a.assertion_comparison_key=b.assertion_comparison_key and a.source_edition_id=b.source_edition_id
        where a.assertion_comparison_scheme='native-instance-1'
          and a.assertion_state='active' and b.assertion_state='inactive'
          and coalesce(case when a.operational_start_date is not null or a.operational_end_date is not null
                           then a.operational_start_date else a.legal_start_date end,date '0001-01-01')
              < coalesce(case when b.operational_start_date is not null or b.operational_end_date is not null
                              then b.operational_end_date else b.legal_end_date end,date '9999-12-31')
          and coalesce(case when b.operational_start_date is not null or b.operational_end_date is not null
                           then b.operational_start_date else b.legal_start_date end,date '0001-01-01')
              < coalesce(case when a.operational_start_date is not null or a.operational_end_date is not null
                              then a.operational_end_date else a.legal_end_date end,date '9999-12-31')""")
    db.execute(f"""create table linked_assertions as
        with facts as (
            select distinct r.*,l.location_group_id gid,s.source_product_id product,
                o.record_state subject_state, dates.subject_issue,
                exists(select 1 from contradicted_organisation_targets t where t.source_record_id=r.target_record_id) target_conflict,
                (o.record_state='active' and o.record_kind in ('site','service','practice','service_base')
                 and s.source_product_id not like 'ord/%' and not exists(select 1 from eligible_site_observations a
                     where a.source_observation_id=o.source_observation_id)) subject_conflict,
                coalesce(issue.value_text='invalid_applicable_interval', false) malformed_relationship,
                coalesce(issue.value_text='unselected_invalid_interval', false) uncertain_relationship,
                f.supported slot_supported, f.conflict slot_conflict,
                coalesce(b.freshness,p.freshness,
                  case when s.source_product_id like 'maintained/%' then 'maintained_snapshot' else 'unknown' end) freshness,
                coalesce((case when r.operational_start_date is not null or r.operational_end_date is not null
                    then r.operational_start_date else r.legal_start_date end)>{day},false) future,
                coalesce((case when r.operational_start_date is not null or r.operational_end_date is not null
                    then r.operational_end_date else r.legal_end_date end)<={day},false) ended,
                ii.assertion_comparison_key is not null instance_conflict
            from source_relationship r join location_record l on l.source_record_id=r.subject_record_id
            join source_edition s using(source_edition_id)
            left join source_observation o on r.subject_observation_id=o.source_observation_id
            left join (select source_observation_id,min(value_text) as subject_issue from source_attribute
                       where attribute_key='observation_date_issue' group by 1) dates
                on dates.source_observation_id=r.subject_observation_id
            left join source_attribute issue on issue.source_observation_id=r.subject_observation_id
                and issue.attribute_key='relationship_date_issue'
                and issue.source_field=case when s.source_product_id='ods/epraccur' then r.source_field
                    else r.source_locator||'.Date' end
            left join provider_slots f on r.source_field_key=f.source_field_key and r.subject_observation_id=f.source_observation_id
            left join incompatible_instances ii on ii.assertion_comparison_key=r.assertion_comparison_key
            left join bridge_age b on b.edition=r.source_edition_id
            left join product_freshness p on p.product=s.source_product_id
        ), evaluated as (
            select *, case
                when instance_conflict or slot_conflict or subject_conflict or target_conflict or subject_issue='status_date_conflict' or
                     (state_basis='explicit' and assertion_state='active' and ended and not malformed_relationship)
                     then 'conflicting_evidence'
                when assertion_state='inactive' or subject_state='inactive' or (ended and not malformed_relationship)
                     then 'explicit_ended'
                when malformed_relationship then 'no_current_evidence'
                when future or subject_issue='not_yet_effective' then 'not_yet_effective'
                when uncertain_relationship then 'no_current_evidence'
                when freshness='stale' then 'stale_input'
                when slot_supported=false then 'no_current_evidence'
                when assertion_state='unknown' or subject_state='unknown' then 'no_current_evidence'
                when product like 'maintained/%' then 'maintained_snapshot'
                when state_basis='explicit' then 'explicit_current'
                else 'active_register_scope' end basis
            from facts
        )
        select *,case basis when 'stale_input' then 'unknown' when 'conflicting_evidence' then 'conflicted'
            when 'explicit_ended' then 'historical' when 'not_yet_effective' then 'future'
            when 'no_current_evidence' then 'unknown' else 'current' end evaluated_state
        from evaluated""")


def verify_relationship_eligibility(db):
    """Recompute dispositions from canonical facts, including omitted routes."""
    from .checks import reject

    reject(db, 'canonical relationship eligibility', f"""with expected as (
        select distinct 'org:'||m.organisation_id entity_id,r.gid location_group_id,
            r.subject_record_id source_record_id,r.assertion_id,r.interpretation_kind relation_kind,
            {literal(POLICY)} derivation_rule,r.evaluated_state association_state,r.basis eligibility_basis,
            r.evaluated_state='current' current_eligible,r.freshness freshness_state
        from linked_assertions r join organisation_record m on m.source_record_id=r.target_record_id
        where r.interpretation_kind<>'geography_of_source_record'
    ), actual as (
        select entity_id,location_group_id,source_record_id,assertion_id,relation_kind,derivation_rule,
            association_state,eligibility_basis,current_eligible,freshness_state
        from entity_location where association_type='organisation_assertion'
    ) (select * from expected except all select * from actual)
      union all (select * from actual except all select * from expected)""")
