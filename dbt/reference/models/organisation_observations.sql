with dated as (
    select *, coalesce(source_updated_date, effective_date) as comparable_date,
        max(coalesce(source_updated_date, effective_date)) filter (where state = 'active')
            over (partition by rid, product) as latest_comparable_date
    from {{ ref('profiles') }}
    where kind = 'organisation'
)
select * exclude (latest_comparable_date) from dated
where state <> 'active' or comparable_date is null or comparable_date = latest_comparable_date
