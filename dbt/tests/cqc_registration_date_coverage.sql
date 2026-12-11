-- A retained native date must survive the v1 calendar-day projection.
with active as (
    select count(*) filter (where nullif(trim(raw.valid_from), '') is not null) supplied,
           count(*) filter (where nullif(trim(raw.valid_from), '') is not null and s.valid_from is not null) parsed
    from {{ read_header_csv('cqc/locations.csv') }} raw
    join {{ ref('stg_cqc_locations') }} s on trim(raw.cqc_location_id) = s.cqc_location_id
), archived as (
    select count(*) filter (where nullif(trim(raw.valid_from), '') is not null) supplied,
           count(*) filter (where nullif(trim(raw.valid_from), '') is not null and s.valid_from is not null) parsed
    from {{ read_header_csv('cqc/deactivated_locations.csv') }} raw
    join {{ ref('stg_cqc_deactivated') }} s on trim(raw.cqc_location_id) = s.cqc_location_id
), ends as (
    select count(*) filter (where nullif(trim(raw.valid_to), '') is not null) supplied,
           count(*) filter (where nullif(trim(raw.valid_to), '') is not null and s.valid_to is not null) parsed
    from {{ read_header_csv('cqc/deactivated_locations.csv') }} raw
    join {{ ref('stg_cqc_deactivated') }} s on trim(raw.cqc_location_id) = s.cqc_location_id
)
select * from (select * from active union all select * from archived union all select * from ends) coverage
where supplied > 0 and 10 * parsed < 9 * supplied
