with mapped as (
    select source_record_id, count(*) as records
    from {{ source('facts','organisation_record') }} group by 1
)
select *
from {{ ref('organisation_universe') }} supplied full join mapped using (source_record_id)
where supplied.source_record_id is null or mapped.records is distinct from 1
