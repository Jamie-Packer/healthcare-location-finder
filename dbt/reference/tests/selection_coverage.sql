with supplied as (
    select rid as source_record_id from {{ ref('selected') }}
), mapped as (
    select source_record_id, count(*) as records
    from {{ source('facts','location_record') }} group by 1
)
select *
from supplied full join mapped using (source_record_id)
where supplied.source_record_id is null or mapped.records is distinct from 1
