with current_candidates as (
    select *, coalesce(source_updated_date, effective_date) as comparable_date
    from {{ ref('profiles') }}
    where oid in (select source_observation_id from {{ source('facts','eligible_site_observations') }})
      and kind in ('site','service','practice','service_base')
      and site_in_scope(product, native_class_code)
      and product not like 'ord/%'
      and (address_role is null or address_role in ('service_location','service_base'))
), ranked as (
    select *, dense_rank() over (partition by rid order by pref, product) as source_rank
    from current_candidates
), preferred as (
    select *, max(comparable_date) over (partition by rid) as latest_comparable_date
    from ranked where source_rank = 1
)
select *, count(distinct oid) over (partition by rid) > 1 as observation_conflict
from preferred
-- An undated claim remains unresolved alongside the latest dated one.
where comparable_date is null or comparable_date = latest_comparable_date
