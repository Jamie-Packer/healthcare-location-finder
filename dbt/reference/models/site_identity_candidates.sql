with classes as (
    select rid, bool_and(kind = 'service') as source_compatible
    from {{ ref('site_observations') }} group by rid
), candidates as (
    select distinct s.rid, s.code, i.identifier_canonical, i.source_identifier_id as claim,
           i.identifier_role, s.kind, s.category, s.observation_conflict,
           classes.source_compatible,
           count(distinct i.identifier_canonical) filter (where i.identifier_role = 'same_record_cross_reference')
               over (partition by s.rid) > 1 as source_conflict
    from {{ ref('selected') }} s
    join classes on classes.rid = s.rid
    join {{ ref('site_observations') }} p on p.rid = s.rid
    join {{ source('facts','source_identifier') }} i on i.source_observation_id = p.oid
    where s.ns = 'cqc_location'
      and (i.identifier_role = 'same_record_cross_reference'
           or (i.identifier_role = 'native_id' and p.oid = s.oid))
    qualify dense_rank() over (
        partition by s.rid order by (i.identifier_role = 'same_record_cross_reference') desc
    ) = 1
)
select
    candidates.*,
    ods.rid as target,
    ods.observation_conflict as target_observation_conflict,
    count(distinct ods.rid) over (partition by candidates.rid, candidates.identifier_canonical) > 1 as target_conflict,
    oi.source_identifier_id as target_claim
from candidates
join {{ ref('selected') }} ods on ods.code = candidates.identifier_canonical
    and ods.product in ('ods/ets','ods/ephpsite','ods/wlhbsite')
join {{ source('facts','source_identifier') }} oi on oi.source_observation_id = ods.oid and oi.identifier_role = 'native_id'
