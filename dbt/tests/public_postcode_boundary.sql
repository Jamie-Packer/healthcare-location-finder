select postcode_compact
from {{ ref('stg_nspl_postcodes') }}
where starts_with(upper(postcode_compact), 'BT')
