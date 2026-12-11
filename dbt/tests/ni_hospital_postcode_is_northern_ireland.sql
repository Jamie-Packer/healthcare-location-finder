select hospital.name, hospital.postcode
from {{ ref('ni_hsc_hospitals') }} as hospital
where not coalesce(regexp_full_match(upper(replace(hospital.postcode, ' ', '')), 'BT[0-9]{1,2}[0-9][A-Z]{2}'), false)
