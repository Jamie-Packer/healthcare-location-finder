select * from {{ ref('site_observations') }}
qualify row_number() over (
    partition by rid order by
        (norm is not null and pc is not null) desc, comparable_date desc nulls last,
        norm, pc, street, ordinal, label, nid, aid, oid
) = 1
