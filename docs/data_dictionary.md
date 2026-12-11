# Healthcare reference catalogue

Schema 2.0.0. The first column is the primary key of each base table.
T is text, I is a signed 64-bit integer, B is boolean and D is a calendar date. An exclamation mark denotes a required value.

## source_edition



| Field | Type | References | Allowed values |
|---|---|---|---|
| source_edition_id | T! |  |  |
| source_product_id | T! |  |  |
| projection_version | T! |  |  |
| publisher | T! |  |  |
| source_url | T? |  |  |
| content_sha256 | T! |  |  |
| published_date | D? |  |  |
| effective_date | D? |  |  |
| source_format | T! |  | csv, ods, xlsx, json, parquet, maintained_csv |
| licence_url | T? |  |  |

## source_record



| Field | Type | References | Allowed values |
|---|---|---|---|
| source_record_id | T! |  |  |
| record_namespace | T! |  |  |
| native_identifier | T? |  |  |
| canonical_identifier | T? |  |  |
| identity_basis | T! |  | native, derived_endpoint |
| anchor_record_id | T? | source_record |  |
| derived_identity_key | T? |  |  |

## source_observation



| Field | Type | References | Allowed values |
|---|---|---|---|
| source_observation_id | T! |  |  |
| source_record_id | T! | source_record |  |
| source_edition_id | T! | source_edition |  |
| observation_origin | T! |  | independent_record, embedded_endpoint |
| source_locator | T! |  |  |
| occurrence_count | I! |  |  |
| record_kind | T! |  | organisation, site, service, practice, service_base, geography, unknown |
| native_class_code | T? |  |  |
| native_class_label | T? |  |  |
| native_status | T? |  |  |
| record_state | T! |  | active, inactive, unknown |
| state_basis | T! |  | explicit, product_scope, not_supplied |
| legal_start_date | D? |  |  |
| legal_end_date | D? |  |  |
| operational_start_date | D? |  |  |
| operational_end_date | D? |  |  |
| registration_start_date | D? |  |  |
| registration_end_date | D? |  |  |
| source_updated_date | D? |  |  |
| service_category | T? |  | hospital, gp, care_home, home_care, other |
| service_category_rule | T? |  |  |

## source_name



| Field | Type | References | Allowed values |
|---|---|---|---|
| source_name_id | T! |  |  |
| source_observation_id | T! | source_observation |  |
| source_field | T! |  |  |
| name_kind | T! |  | primary, alternative, brand, known_as, other |
| ordinal | I! |  |  |
| name_text | T! |  |  |
| name_normalised | T? |  |  |
| normalisation_version | T! |  |  |

## source_identifier



| Field | Type | References | Allowed values |
|---|---|---|---|
| source_identifier_id | T! |  |  |
| source_observation_id | T! | source_observation |  |
| source_field | T! |  |  |
| identifier_system | T! |  |  |
| identifier_value | T! |  |  |
| identifier_canonical | T? |  |  |
| identifier_role | T! |  | native_id, same_record_cross_reference, legal_registration, other |
| claim_basis | T! |  | source_asserted, validated_source_rule |
| rule_version | T? |  |  |

## source_address



| Field | Type | References | Allowed values |
|---|---|---|---|
| source_address_id | T! |  |  |
| source_observation_id | T! | source_observation |  |
| source_field | T! |  |  |
| address_role | T! |  | provider_contact, provider_registered, service_location, service_base, other_service_location, unspecified |
| ordinal | I! |  |  |
| address_line_1 | T? |  |  |
| address_line_2 | T? |  |  |
| address_line_3 | T? |  |  |
| town | T? |  |  |
| postcode | T? |  |  |
| postcode_compact | T? |  |  |
| postcode_status | T! |  | usable_shape, invalid, missing |
| country_name | T? |  |  |
| uprn | T? |  |  |
| address_text | T? |  |  |
| postcode_lookup_outcome | T! |  | current, terminated, unmatched, invalid, missing, not_attempted |
| postcode_lookup_source_edition_id | T? | source_edition |  |
| postcode_lookup_rule | T! |  |  |

## source_attribute



| Field | Type | References | Allowed values |
|---|---|---|---|
| source_attribute_id | T! |  |  |
| source_observation_id | T! | source_observation |  |
| source_field | T! |  |  |
| attribute_key | T! |  |  |
| ordinal | I! |  |  |
| value_type | T! |  | text, code, date, datetime, integer, decimal, boolean, reference |
| value_text | T? |  |  |
| value_presence | T! |  | value, supplied_blank |

## source_relationship

Endpoint observations must identify the stated endpoint and edition. Native instances and field buckets have different identity rules.

| Field | Type | References | Allowed values |
|---|---|---|---|
| assertion_id | T! |  |  |
| source_edition_id | T! | source_edition |  |
| subject_record_id | T! | source_record |  |
| target_record_id | T! | source_record |  |
| subject_observation_id | T? | source_observation |  |
| target_observation_id | T? | source_observation |  |
| native_relationship_id | T? |  |  |
| assertion_comparison_key | T! |  |  |
| assertion_comparison_scheme | T! |  | native-instance-1, endpoint-field-bucket-1 |
| source_field_key | T? |  |  |
| source_field | T! |  |  |
| native_relation_code | T? |  |  |
| native_relation_label | T? |  |  |
| native_status | T? |  |  |
| assertion_state | T! |  | active, inactive, unknown |
| state_basis | T! |  | explicit, product_scope, not_supplied |
| target_role_code | T? |  |  |
| target_role_instance_id | T? |  |  |
| legal_start_date | D? |  |  |
| legal_end_date | D? |  |  |
| operational_start_date | D? |  |  |
| operational_end_date | D? |  |  |
| source_locator | T! |  |  |
| interpretation_kind | T! |  | operator_of_source_record, registered_provider_of_source_record, commissioner_of_source_record, geography_of_source_record, directed_by, subdivision_of, other |
| interpretation_rule | T! |  |  |

## location_group



| Field | Type | References | Allowed values |
|---|---|---|---|
| location_group_id | T! |  |  |
| display_name | T! |  |  |
| grouping_name_normalised | T? |  |  |
| grouping_postcode_compact | T? |  |  |
| display_postcode | T? |  |  |
| grouping_source_name_id | T? | source_name |  |
| grouping_source_address_id | T? | source_address |  |
| group_kind | T! |  | suggested_exact_group, source_linked_unit, source_singleton |
| resolution_status | T! |  | suggested |
| fallback_reason | T? |  | missing_name, missing_postcode, invalid_postcode, no_complete_pair |
| grouping_key_scheme | T! |  | location-name-postcode-1, location-source-fallback-1 |
| grouping_method_version | T! |  |  |
| source_preference_version | T! |  |  |
| member_record_count | I! |  |  |
| member_set_fingerprint | T! |  |  |
| member_set_fingerprint_scheme | T! |  | source-record-set-1 |

## location_record

Exactly one mapping per eligible member. Unit and representative name and address claims must be owned by one observation.

| Field | Type | References | Allowed values |
|---|---|---|---|
| location_record_id | T! |  |  |
| location_group_id | T! | location_group |  |
| source_record_id | T! | source_record |  |
| selected_observation_id | T! | source_observation |  |
| unit_anchor_record_id | T! | source_record |  |
| unit_source_name_id | T? | source_name |  |
| unit_source_address_id | T? | source_address |  |
| mapping_kind | T! |  | selection_member |
| mapping_basis | T! |  | source_singleton, source_cross_reference, legacy_validated_cross_reference, exact_name_postcode |
| method_version | T! |  |  |

## organisation



| Field | Type | References | Allowed values |
|---|---|---|---|
| organisation_id | T! |  |  |
| organisation_name | T! |  |  |
| name_basis | T! |  | source_name, identifier_fallback |
| preferred_source_name_id | T? | source_name |  |
| anchor_record_id | T! | source_record |  |
| organisation_kind | T! |  | public_nhs, statutory_other, legal_provider, operational_provider, unknown |
| identity_status | T! |  | source_specific, conformed, unresolved_endpoint |
| organisation_name_group_key | T? |  |  |
| conformance_method_version | T! |  |  |
| member_set_fingerprint | T! |  |  |
| member_set_fingerprint_scheme | T! |  | source-record-set-1 |

## organisation_record

Exactly one mapping for each observed or supported referenced organisation.

| Field | Type | References | Allowed values |
|---|---|---|---|
| organisation_record_id | T! |  |  |
| organisation_id | T! | organisation |  |
| source_record_id | T! | source_record |  |
| mapping_basis | T! |  | native_identity, qualified_identifier, verified_cross_reference, exact_name_address, derived_endpoint |
| evidence_key | T? |  |  |
| method_version | T! |  |  |

## search_entity

Qualified display codes and exactly one preferred alias. Counts include distinct currently eligible groups.

| Field | Type | References | Allowed values |
|---|---|---|---|
| entity_id | T! |  |  |
| entity_type | T! |  | organisation, location_group, postcode, country, region, county, local_authority, icb, health_board, hsc_trust_area |
| display_name | T! |  |  |
| organisation_id | T? | organisation |  |
| location_group_id | T? | location_group |  |
| code | T? |  |  |
| code_system | T? |  |  |
| entity_subtype | T? |  |  |
| search_text | T! |  |  |
| location_group_count | I! |  |  |

## entity_alias

A native claim must belong to the declared entity or member. Derived aliases require a versioned rule.

| Field | Type | References | Allowed values |
|---|---|---|---|
| alias_id | T! |  |  |
| entity_id | T! | search_entity |  |
| alias_text | T! |  |  |
| alias_normalised | T? |  |  |
| alias_scope | T! |  | entity, member_record |
| source_record_id | T? | source_record |  |
| source_name_id | T? | source_name |  |
| is_preferred | B! |  |  |
| derivation_rule | T? |  |  |

## entity_identifier

Preserve qualified native issuer and owner. An unbacked identifier requires a versioned derivation.

| Field | Type | References | Allowed values |
|---|---|---|---|
| entity_identifier_id | T! |  |  |
| entity_id | T! | search_entity |  |
| identifier_system | T! |  |  |
| identifier_value | T! |  |  |
| identifier_scope | T! |  | entity, member_record |
| source_record_id | T? | source_record |  |
| source_identifier_id | T? | source_identifier |  |
| identifier_origin | T! |  | source_assigned, manually_maintained, derived |
| derivation_rule | T? |  |  |

## entity_location

A qualified route binds the member to its assertion, address, lookup edition or selected observation. Eligibility requires current and usable evidence.

| Field | Type | References | Allowed values |
|---|---|---|---|
| entity_location_id | T! |  |  |
| entity_id | T! | search_entity |  |
| location_group_id | T! | location_group |  |
| association_type | T! |  | self, organisation_assertion, geography, postcode |
| relation_kind | T! |  | self, operator_of_source_record, registered_provider_of_source_record, commissioner_of_source_record, geography_of_source_record, directed_by, subdivision_of, other |
| assertion_id | T? | source_relationship |  |
| source_record_id | T? | source_record |  |
| source_address_id | T? | source_address |  |
| lookup_source_edition_id | T? | source_edition |  |
| evidence_observation_id | T? | source_observation |  |
| association_evidence_key | T! |  |  |
| extent | T! |  | self, source_record, geography |
| derivation_rule | T! |  |  |
| association_state | T! |  | current, historical, future, unknown, conflicted |
| eligibility_basis | T! |  | explicit_current, active_register_scope, maintained_snapshot, explicit_ended, not_yet_effective, no_current_evidence, conflicting_evidence, stale_input, self, source_geography, postcode_lookup, source_country, product_country |
| current_eligible | B! |  |  |
| evaluation_date | D! |  |  |
| freshness_state | T! |  | fresh, cached_usable, stale, maintained_snapshot, unknown |
| geography_basis | T? |  | source_area, postcode_lookup, source_country, product_country |

## identity_changes

The preceding build and current build bind structural candidates and field trails.

| Field | Type | References | Allowed values |
|---|---|---|---|
| identity_change_id | T! |  |  |
| previous_build_id | T? |  |  |
| build_id | T! |  |  |
| entity_kind | T! |  | location_group, organisation |
| previous_entity_id | T? |  |  |
| entity_id | T? |  |  |
| change_kind | T! |  | unchanged_key, membership_changed, rekey_candidate, split_candidate, consolidation_candidate, field_value_changed, added, absent |
| evidence_source_record_id | T? |  |  |
| evidence_source_field_key | T? |  |  |
| interpretation_status | T! |  | structural_only |
| change_reason | T! |  | unchanged, new_higher_ranked_anchor, anchor_absent, grouping_name_changed, grouping_postcode_changed, grouping_rule_changed, membership_changed, provider_text_changed, fallback_became_usable, fallback_became_unusable, introduced, absent, unresolved_overlap |
| scope_comparison | T! |  | same_member_set, changed_member_set, ambiguous_overlap, not_comparable |

## entity_changes

The ec1 key binds the previous build, current build, record type, record ID, change kind and change reason in that order. Each introduced or absent comparison identity has one event. Its fingerprint hashes the ordered reason and domain fingerprint pairs. For identities present in both builds, each changed domain has its own event.

| Field | Type | References | Allowed values |
|---|---|---|---|
| entity_change_id | T! |  |  |
| previous_build_id | T? |  |  |
| build_id | T! |  |  |
| record_type | T! |  | organisation, location_group, source_record, assertion, assertion_field, mapping, geography |
| record_id | T! |  |  |
| change_kind | T! |  | added, absent, attributes_changed, membership_changed, provenance_changed, rule_changed |
| previous_fingerprint | T? |  |  |
| fingerprint | T? |  |  |
| change_reason | T! |  | native_fact_changed, provider_text_changed, classification_changed, lookup_changed, eligibility_changed, membership_changed, provenance_changed, rule_changed, introduced, absent |

## resolution_decision



| Field | Type | References | Allowed values |
|---|---|---|---|
| resolution_decision_id | T! |  |  |
| decision_kind | T! |  | location_identity_link, organisation_identity_link, location_group_assignment |
| left_record_id | T! | source_record |  |
| right_record_id | T? | source_record |  |
| location_group_id | T? | location_group |  |
| decision_outcome | T! |  | accepted, rejected, ambiguous, withheld |
| rule_version | T! |  |  |
| reason_code | T! |  | explicit_cross_reference, legacy_validated_cross_reference, qualified_identifier, exact_name_address, exact_name_postcode, unusable_grouping_key, ambiguous_target, incompatible_grain, conflicting_identifier, insufficient_evidence, component_conflict |
| decision_group_key | T? |  |  |

## resolution_evidence

Evidence table and ID bind a valid decision side or tested component.

| Field | Type | References | Allowed values |
|---|---|---|---|
| resolution_evidence_id | T! |  |  |
| resolution_decision_id | T! | resolution_decision |  |
| evidence_side | T! |  | left, right, component |
| evidence_role | T! |  | identity_claim, chosen_name, chosen_address, supporting_assertion, conflicting_claim, classification, component_member |
| evidence_table | T! |  | source_record, source_observation, source_name, source_identifier, source_address, source_attribute, source_relationship |
| evidence_id | T! |  |  |

## reference-term-1

Exact projection value, field and claim owner are required. Historical paths retain source evidence and are opt-in.

| Field | Type | References | Allowed values |
|---|---|---|---|
| reference_term_id | T! |  |  |
| reference_build_id | T! |  |  |
| term_kind | T! |  |  |
| evidence_scope | T! |  |  |
| entity_id | T? |  |  |
| location_group_id | T? |  |  |
| organisation_id | T? |  |  |
| source_record_id | T? |  |  |
| source_observation_id | T? |  |  |
| claim_table | T? |  |  |
| claim_id | T? |  |  |
| entity_location_id | T? |  |  |
| source_projection_table | T! |  |  |
| source_projection_id | T! |  |  |
| source_projection_field | T! |  |  |
| term_text | T! |  |  |
| term_normalised | T? |  |  |
| identifier_system | T? |  |  |
| normalisation_version | T! |  |  |
| derivation_rule | T? |  |  |
| current_eligible | B! |  |  |
| is_historical | B! |  |  |
| match_input_fingerprint | T! |  |  |
| match_input_fingerprint_scheme | T! |  |  |

## group-export-1



| Field | Type | References | Allowed values |
|---|---|---|---|
| reference_build_id | T! |  |  |
| location_group_id | T! |  |  |
| display_name | T! |  |  |
| display_address | T? |  |  |
| display_town | T? |  |  |
| display_postcode | T? |  |  |
| grouping_postcode_compact | T? |  |  |
| country_names | T? |  |  |
| service_categories | T? |  |  |
| member_record_count | I! |  |  |
| identifier_unit_count | I! |  |  |
| associated_organisations | T? |  |  |
| qualified_identifiers | T? |  |  |
| geographies | T? |  |  |
| member_set_fingerprint | T! |  |  |
| match_string | T! |  |  |
| keyword_recipe_version | T! |  |  |
| stopword_policy_version | T! |  |  |

## group-member-detail-1

Every native claim has a matching owner and build. Filtered joins use build and group together.

| Field | Type | References | Allowed values |
|---|---|---|---|
| reference_build_id | T! |  |  |
| location_group_id | T! |  |  |
| source_record_id | T? |  |  |
| source_observation_id | T? |  |  |
| detail_kind | T! |  |  |
| evidence_table | T? |  | source_observation, source_name, source_identifier, source_address, source_relationship, entity_location |
| evidence_id | T? |  |  |
| native_label | T? |  |  |
| value_text | T! |  |  |
| identifier_system | T? |  |  |
| organisation_id | T? |  |  |
| relation_kind | T? |  | self, operator_of_source_record, registered_provider_of_source_record, commissioner_of_source_record, geography_of_source_record, directed_by, subdivision_of, other |
| current_eligible | B! |  |  |
| derivation_rule | T? |  |  |

## member-filter-1



| Field | Type | References | Allowed values |
|---|---|---|---|
| reference_build_id | T! |  |  |
| location_group_id | T! |  |  |
| source_record_id | T! |  |  |
| source_observation_id | T! |  |  |
| facet | T! |  |  |
| facet_value | T! |  |  |
| term_text | T! |  |  |
| evidence_table | T! |  | source_observation, source_name, source_identifier, entity_location |
| evidence_id | T! |  |  |
| address_id | T? |  |  |
| term_normalised | T? |  |  |
