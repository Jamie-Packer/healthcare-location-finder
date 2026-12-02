with current_candidates as (
    select *, case
        when count(*) filter (where coalesce(source_updated_date, effective_date) is null)
            over (partition by rid, product) = 0
        then coalesce(source_updated_date, effective_date)
    end as comparable_date
    from {{ ref('profiles') }}
    where state = 'active'
      and kind in ('site','service','practice','service_base')
      and coalesce(native_class_code,'') not like '%RO31%'
      and product not like 'ord/%'
      and (address_role is null or address_role in ('service_location','service_base'))
),
ranked as (
    select *, dense_rank() over (
        partition by rid order by (norm is not null and pc is not null) desc, pref, product
    ) as source_rank
    from current_candidates
),
preferred as (
    select *, max(comparable_date) over (partition by rid) as latest_comparable_date
    from ranked where source_rank = 1
),
eligible as (
    select *, count(distinct oid) filter (where latest_comparable_date is null or comparable_date = latest_comparable_date)
        over (partition by rid) > 1 as observation_conflict
    from preferred
    where latest_comparable_date is null or comparable_date = latest_comparable_date
)
select * from eligible
qualify row_number() over (
    partition by rid order by
        comparable_date desc nulls last, norm, pc, street, ordinal, label, nid, aid, oid
) = 1
