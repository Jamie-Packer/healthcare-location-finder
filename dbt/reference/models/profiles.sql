select
    r.source_record_id as rid,
    r.record_namespace as ns,
    r.canonical_identifier as code,
    o.source_observation_id as oid,
    o.record_kind as kind,
    e.source_product_id as product,
    o.record_state as state,
    o.native_class_code,
    o.native_class_label,
    o.service_category as category,
    o.source_updated_date,
    e.effective_date,
    n.source_name_id as nid,
    n.name_text as label,
    n.name_normalised as norm,
    a.source_address_id as aid,
    a.postcode_compact as pc,
    a.postcode_status,
    a.address_role,
    a.ordinal,
    concat_ws(' ', a.address_line_1, a.address_line_2, a.address_line_3, a.town) as street,
    case
        when e.source_product_id in (
            'ods/ets','ods/wlhbsite','ods/epraccur','ods/npraccur',
            'phs/hospitals','phs/gp_practices','maintained/ni_hsc_hospitals') then 1
        when e.source_product_id in (
            'cqc/locations','cqc/deactivated_locations','ciw/services',
            'care_inspectorate/services','rqia/services') then 2
        when e.source_product_id = 'ods/ephpsite' then 3
        else 4
    end as pref
from {{ source('facts','source_observation') }} o
join {{ source('facts','source_record') }} r using (source_record_id)
join {{ source('facts','source_edition') }} e using (source_edition_id)
left join {{ source('facts','source_name') }} n
    on n.source_observation_id = o.source_observation_id and n.name_kind = 'primary'
left join {{ source('facts','source_address') }} a
    on a.source_observation_id = o.source_observation_id
   and ((o.record_kind = 'organisation' and a.address_role in ('provider_registered','provider_contact'))
        or (o.record_kind <> 'organisation' and a.address_role in ('service_location','service_base')))
