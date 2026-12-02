with dated as (
    select *, coalesce(source_updated_date, effective_date) as comparable_date,
        max(coalesce(source_updated_date, effective_date)) filter (where state = 'active')
            over (partition by rid, product) as latest_comparable_date
    from {{ ref('profiles') }}
    where kind = 'organisation'
), eligible as (
    select * from dated
    where state <> 'active' or comparable_date is null or comparable_date = latest_comparable_date
)
select
    r.source_record_id as rid,
    r.record_namespace as ns,
    r.canonical_identifier as code,
    r.identity_basis,
    p.nid,
    p.oid,
    p.label,
    p.norm,
    p.product,
    p.state,
    p.native_class_label,
    (
        select min(a.value_text)
        from {{ source('facts','source_attribute') }} a
        where a.source_observation_id = p.oid and a.attribute_key = 'provider_ownership'
    ) as provider_ownership
from {{ source('facts','source_record') }} r
join {{ ref('organisation_universe') }} u using (source_record_id)
left join eligible p on p.rid = r.source_record_id
qualify row_number() over (
    partition by r.source_record_id
    order by case when p.state = 'active' then 0 else 1 end,
             p.nid is null, p.product like 'ord/%', p.product,
             p.comparable_date desc nulls last, p.label, p.nid, p.oid
) = 1
