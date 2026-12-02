select e.entity_id
from {{ source('facts','search_entity') }} e
left join {{ source('facts','entity_location') }} p using (entity_id)
group by e.entity_id, e.location_group_count
having e.location_group_count <> count(distinct p.location_group_id) filter (where p.current_eligible)
