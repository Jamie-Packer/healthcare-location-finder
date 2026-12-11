select e.entity_id
from {{ source('facts','search_entity') }} e
left join {{ source('facts','entity_alias') }} a using (entity_id)
group by e.entity_id
having count(*) filter (where a.is_preferred) <> 1
