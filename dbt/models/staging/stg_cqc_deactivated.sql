-- Archived CQC locations. Kept for history; excluded from current marts.
with source as (
    select * from {{ read_header_csv('cqc/deactivated_locations.csv') }}
)

select
    nullif(trim(cqc_location_id), '') as cqc_location_id,
    nullif(trim(name), '') as name,
    nullif(upper(trim(ods_code)), '') as ods_code,
    nullif(trim(postcode), '') as postcode,
    {{ cqc_date('valid_from') }} as valid_from,
    {{ cqc_date('valid_to') }} as valid_to
from source
where nullif(trim(cqc_location_id), '') is not null
    and trim(cqc_location_id) <> 'Location ID'
