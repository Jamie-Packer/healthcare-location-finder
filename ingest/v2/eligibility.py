"""Evaluate organisation fields and relationship evidence for one build date."""

from .storage import literal

POLICY = "relationship-current-1"

# A declared single-valued slot can supersede a prior value or become blank.
# Timestamp order is meaningful only when every remaining comparable
# observation has its own publisher-supplied update date.
SLOTS = """
    select a.source_attribute_id, a.source_field, a.value_text, a.value_presence,
           o.source_record_id, o.source_observation_id, o.record_state,
           o.source_updated_date, e.source_product_id,
           k('fs1',e.source_product_id,o.source_record_id,a.source_field) source_field_key
    from source_attribute a join source_observation o using(source_observation_id)
    join source_edition e using(source_edition_id) where a.attribute_key='provider_field'
"""


def linked_assertions(db, evaluation):
    day = "date " + literal(evaluation)
    db.execute(f"""create table provider_slots as
        with supplied as ({SLOTS}), comparable as (
            select *, case when count(*) filter(where source_updated_date is null)
                 over (partition by source_field_key)=0
                 then max(source_updated_date) over(partition by source_field_key) end latest
            from supplied where record_state='active'
        )
        select *, latest is null or source_updated_date=latest as supported,
        count(distinct value_text) filter(where latest is null or source_updated_date=latest)
            over (partition by source_field_key)
        + max(case when value_presence='supplied_blank' and (latest is null or source_updated_date=latest)
                   then 1 else 0 end) over(partition by source_field_key) > 1 as conflict
        from comparable""")
    db.execute("""create table incompatible_instances as select assertion_comparison_key
        from source_relationship where assertion_comparison_scheme='native-instance-1'
        group by assertion_comparison_key having count(distinct row(subject_record_id,target_record_id,native_relation_code))>1""")
    db.execute(f"""create table linked_assertions as
        with facts as (
            select distinct r.*,l.location_group_id gid,s.source_product_id product,
                o.record_state subject_state, o.operational_start_date subject_start,
                o.legal_start_date subject_legal_start,o.registration_start_date subject_registration_start,
                o.operational_end_date subject_end, o.legal_end_date subject_legal_end,
                o.registration_end_date subject_registration_end,
                f.supported slot_supported, f.conflict slot_conflict,
                coalesce(b.freshness,p.freshness,
                  case when s.source_product_id like 'maintained/%' then 'maintained_snapshot' else 'unknown' end) freshness,
                coalesce(r.operational_start_date>{day},false) or coalesce(r.legal_start_date>{day},false) future,
                coalesce(r.operational_end_date<={day},false) or coalesce(r.legal_end_date<={day},false) ended,
                ii.assertion_comparison_key is not null instance_conflict
            from source_relationship r join location_record l on l.source_record_id=r.subject_record_id
            join source_edition s using(source_edition_id)
            left join source_observation o on r.subject_observation_id=o.source_observation_id
            left join provider_slots f on r.source_field_key=f.source_field_key and r.subject_observation_id=f.source_observation_id
            left join incompatible_instances ii on ii.assertion_comparison_key=r.assertion_comparison_key
            left join bridge_age b on b.edition=r.source_edition_id
            left join product_freshness p on p.product=s.source_product_id
        ), evaluated as (
            select *, case
                when freshness='stale' then 'stale_input'
                when instance_conflict or slot_conflict or
                     (state_basis='explicit' and assertion_state='active' and ended)
                     then 'conflicting_evidence'
                when future or greatest(subject_start,subject_legal_start,subject_registration_start)>{day}
                     then 'not_yet_effective'
                when ended or assertion_state='inactive' or subject_state='inactive' then 'explicit_ended'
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
