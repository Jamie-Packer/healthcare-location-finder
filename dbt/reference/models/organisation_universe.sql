select source_record_id
from {{ source('facts','source_observation') }}
where record_kind = 'organisation'
union
select target_record_id
from {{ source('facts','source_relationship') }} r
where interpretation_kind <> 'geography_of_source_record'
  and not exists (
      select 1 from {{ source('facts','source_observation') }} o
      where o.source_record_id = r.target_record_id
        and o.record_kind in ('site','service','practice','service_base','geography')
  )
