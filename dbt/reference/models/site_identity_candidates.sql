with candidates as (
    select s.rid, s.code, i.identifier_canonical, i.source_identifier_id as claim,
           i.identifier_role, s.kind, s.category, s.observation_conflict,
           count(distinct i.identifier_canonical) filter (where i.identifier_role = 'same_record_cross_reference')
               over (partition by s.rid) > 1 as source_conflict
    from {{ ref('selected') }} s
    join {{ source('facts','source_identifier') }} i on i.source_observation_id = s.oid
    where s.ns = 'cqc_location'
      and i.identifier_role in ('native_id','same_record_cross_reference')
    qualify dense_rank() over (
        partition by s.rid order by (i.identifier_role = 'same_record_cross_reference') desc
    ) = 1
)
select
    candidates.*,
    ods.rid as target,
    ods.observation_conflict as target_conflict,
    oi.source_identifier_id as target_claim
from candidates
join {{ ref('selected') }} ods on ods.code = candidates.identifier_canonical
    and ods.product in ('ods/ets','ods/ephpsite','ods/wlhbsite')
join {{ source('facts','source_identifier') }} oi on oi.source_observation_id = ods.oid and oi.identifier_role = 'native_id'
