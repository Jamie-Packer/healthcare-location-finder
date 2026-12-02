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
        partition by rid order by pref, product, comparable_date desc nulls last
    ) as source_rank
    from current_candidates
),
eligible as (
    select *, count(distinct oid) over (partition by rid) > 1 as observation_conflict
    from ranked where source_rank = 1
)
select * from eligible
qualify row_number() over (
    partition by rid order by
        (norm is not null and pc is not null) desc,
        norm, pc, street, ordinal, label, nid, aid, oid
) = 1
