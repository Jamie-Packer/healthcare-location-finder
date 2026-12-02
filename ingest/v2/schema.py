"""Ordered exchange types and public interface recipes."""

from hashlib import sha256
import json

VERSION = "2.0.0"
TABLES = {
    "source_edition": (
        "source_edition_id:T! source_product_id:T! projection_version:T! publisher:T! "
        "source_url:T? content_sha256:T! published_date:D? effective_date:D? source_format:T! "
        "licence_url:T? "
    ),
    "source_record": (
        "source_record_id:T! record_namespace:T! native_identifier:T? canonical_identifier:T? "
        "identity_basis:T! anchor_record_id:T? derived_identity_key:T? "
    ),
    "source_observation": (
        "source_observation_id:T! source_record_id:T! source_edition_id:T! observation_origin:T! "
        "source_locator:T! occurrence_count:I! record_kind:T! native_class_code:T? "
        "native_class_label:T? native_status:T? record_state:T! state_basis:T! legal_start_date:D? "
        "legal_end_date:D? operational_start_date:D? operational_end_date:D? "
        "registration_start_date:D? registration_end_date:D? source_updated_date:D? "
        "service_category:T? service_category_rule:T? "
    ),
    "source_name": (
        "source_name_id:T! source_observation_id:T! source_field:T! name_kind:T! ordinal:I! "
        "name_text:T! name_normalised:T? normalisation_version:T! "
    ),
    "source_identifier": (
        "source_identifier_id:T! source_observation_id:T! source_field:T! identifier_system:T! "
        "identifier_value:T! identifier_canonical:T? identifier_role:T! claim_basis:T! "
        "rule_version:T? "
    ),
    "source_address": (
        "source_address_id:T! source_observation_id:T! source_field:T! address_role:T! ordinal:I! "
        "address_line_1:T? address_line_2:T? address_line_3:T? town:T? postcode:T? "
        "postcode_compact:T? postcode_status:T! country_name:T? uprn:T? address_text:T? "
        "postcode_lookup_outcome:T! postcode_lookup_source_edition_id:T? postcode_lookup_rule:T! "
    ),
    "source_attribute": (
        "source_attribute_id:T! source_observation_id:T! source_field:T! attribute_key:T! "
        "ordinal:I! value_type:T! value_text:T? value_presence:T! "
    ),
    "source_relationship": (
        "assertion_id:T! source_edition_id:T! subject_record_id:T! target_record_id:T! "
        "subject_observation_id:T? target_observation_id:T? native_relationship_id:T? "
        "assertion_comparison_key:T! assertion_comparison_scheme:T! source_field_key:T? "
        "source_field:T! native_relation_code:T? native_relation_label:T? native_status:T? "
        "assertion_state:T! state_basis:T! target_role_code:T? target_role_instance_id:T? "
        "legal_start_date:D? legal_end_date:D? operational_start_date:D? operational_end_date:D? "
        "source_locator:T! interpretation_kind:T! interpretation_rule:T! "
    ),
    "location_group": (
        "location_group_id:T! display_name:T! grouping_name_normalised:T? "
        "grouping_postcode_compact:T? display_postcode:T? grouping_source_name_id:T? "
        "grouping_source_address_id:T? group_kind:T! resolution_status:T! fallback_reason:T? "
        "grouping_key_scheme:T! grouping_method_version:T! source_preference_version:T! "
        "member_record_count:I! member_set_fingerprint:T! member_set_fingerprint_scheme:T! "
    ),
    "location_record": (
        "location_record_id:T! location_group_id:T! source_record_id:T! selected_observation_id:T! "
        "unit_anchor_record_id:T! unit_source_name_id:T? unit_source_address_id:T? mapping_kind:T! "
        "mapping_basis:T! method_version:T! "
    ),
    "organisation": (
        "organisation_id:T! organisation_name:T! name_basis:T! preferred_source_name_id:T? "
        "anchor_record_id:T! organisation_kind:T! identity_status:T! "
        "organisation_name_group_key:T? conformance_method_version:T! member_set_fingerprint:T! "
        "member_set_fingerprint_scheme:T! "
    ),
    "organisation_record": (
        "organisation_record_id:T! organisation_id:T! source_record_id:T! mapping_basis:T! "
        "evidence_key:T? method_version:T! "
    ),
    "search_entity": (
        "entity_id:T! entity_type:T! display_name:T! organisation_id:T? location_group_id:T? "
        "code:T? code_system:T? entity_subtype:T? search_text:T! location_group_count:I! "
    ),
    "entity_alias": (
        "alias_id:T! entity_id:T! alias_text:T! alias_normalised:T? alias_scope:T! "
        "source_record_id:T? source_name_id:T? is_preferred:B! derivation_rule:T? "
    ),
    "entity_identifier": (
        "entity_identifier_id:T! entity_id:T! identifier_system:T! identifier_value:T! "
        "identifier_scope:T! source_record_id:T? source_identifier_id:T? identifier_origin:T! "
        "derivation_rule:T? "
    ),
    "entity_location": (
        "entity_location_id:T! entity_id:T! location_group_id:T! association_type:T! "
        "relation_kind:T! assertion_id:T? source_record_id:T? source_address_id:T? "
        "lookup_source_edition_id:T? evidence_observation_id:T? association_evidence_key:T! "
        "extent:T! derivation_rule:T! association_state:T! eligibility_basis:T! "
        "current_eligible:B! evaluation_date:D! freshness_state:T! geography_basis:T? "
    ),
    "identity_changes": (
        "identity_change_id:T! previous_build_id:T? build_id:T! entity_kind:T! "
        "previous_entity_id:T? entity_id:T? change_kind:T! evidence_source_record_id:T? "
        "evidence_source_field_key:T? interpretation_status:T! change_reason:T! "
        "scope_comparison:T! "
    ),
    "entity_changes": (
        "entity_change_id:T! previous_build_id:T? build_id:T! record_type:T! record_id:T! "
        "change_kind:T! previous_fingerprint:T? fingerprint:T? change_reason:T! "
    ),
    "resolution_decision": (
        "resolution_decision_id:T! decision_kind:T! left_record_id:T! right_record_id:T? "
        "location_group_id:T? decision_outcome:T! rule_version:T! reason_code:T! "
        "decision_group_key:T? "
    ),
    "resolution_evidence": (
        "resolution_evidence_id:T! resolution_decision_id:T! evidence_side:T! evidence_role:T! "
        "evidence_table:T! evidence_id:T! "
    ),
}
INTERFACES = {
    "reference-term-1": "reference_term_id:T! reference_build_id:T! term_kind:T! evidence_scope:T! entity_id:T? location_group_id:T? organisation_id:T? source_record_id:T? source_observation_id:T? claim_table:T? claim_id:T? entity_location_id:T? source_projection_table:T! source_projection_id:T! source_projection_field:T! term_text:T! term_normalised:T? identifier_system:T? normalisation_version:T! derivation_rule:T? current_eligible:B! is_historical:B! match_input_fingerprint:T! match_input_fingerprint_scheme:T!",
    "group-export-1": "reference_build_id:T! location_group_id:T! display_name:T! display_address:T? display_town:T? display_postcode:T? grouping_postcode_compact:T? country_names:T? service_categories:T? member_record_count:I! identifier_unit_count:I! associated_organisations:T? qualified_identifiers:T? geographies:T? member_set_fingerprint:T! match_string:T! keyword_recipe_version:T! stopword_policy_version:T!",
    "group-member-detail-1": "reference_build_id:T! location_group_id:T! source_record_id:T? source_observation_id:T? detail_kind:T! evidence_table:T? evidence_id:T? native_label:T? value_text:T! identifier_system:T? organisation_id:T? relation_kind:T? current_eligible:B! derivation_rule:T?",
}
SQL_TYPES = dict(T="VARCHAR", D="DATE", I="BIGINT", B="BOOLEAN")
METADATA = ("acquisition_status.json", "release_diff.json", "coverage.md", "ATTRIBUTION.md", "data_dictionary.md")


def columns(table):
    return [tuple(field.split(":")) for field in (TABLES | INTERFACES)[table].split()]


def primary(table):
    return columns(table)[0][0]


def create_tables(db):
    for table in TABLES:
        fields = [f'"{name}" {SQL_TYPES[kind[0]]}' + (" NOT NULL" if kind.endswith("!") else "")
                  for name, kind in columns(table)]
        db.execute(f"CREATE TABLE {table} ({', '.join(fields)})")


# References with role-specific names. Ordinary references use the target primary key.
ROLES = {
    "anchor_record_id": "source_record", "subject_record_id": "source_record",
    "target_record_id": "source_record", "left_record_id": "source_record",
    "right_record_id": "source_record", "unit_anchor_record_id": "source_record",
    "subject_observation_id": "source_observation", "target_observation_id": "source_observation",
    "selected_observation_id": "source_observation", "evidence_observation_id": "source_observation",
    "grouping_source_name_id": "source_name", "unit_source_name_id": "source_name",
    "preferred_source_name_id": "source_name", "grouping_source_address_id": "source_address",
    "unit_source_address_id": "source_address", "lookup_source_edition_id": "source_edition",
    "postcode_lookup_source_edition_id": "source_edition",
}


def references(table):
    targets = {primary(t): t for t in TABLES} | ROLES
    return {n: targets[n] for n, _ in columns(table) if n in targets and n != primary(table)
            and table not in ("entity_changes", "identity_changes")}


def fingerprint():
    payload = [VERSION, list(TABLES.items()), list(INTERFACES.items()), ROLES, ENUMS, RECIPES]
    return sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


RECIPES = ["member-filter-1", "group-keywords-1", "keyword-stopwords-1", "match-input-1",
           "scope-input-1", "name-norm-1", "uk-postcode-1", "source-record-set-1"]
ENUMS = {
    "identity_basis": "native derived_endpoint", "record_state": "active inactive unknown",
    "state_basis": "explicit product_scope not_supplied",
    "observation_origin": "independent_record embedded_endpoint",
    "record_kind": "organisation site service practice service_base geography unknown",
    "service_category": "hospital gp care_home home_care other",
    "address_role": "provider_contact provider_registered service_location service_base other_service_location unspecified",
    "postcode_status": "usable_shape invalid missing",
    "postcode_lookup_outcome": "current terminated unmatched invalid missing not_attempted",
    "association_state": "current historical future unknown conflicted",
    "association_type": "self organisation_assertion geography postcode",
    "freshness_state": "fresh cached_usable stale maintained_snapshot unknown",
    "interpretation_kind": "operator_of_source_record registered_provider_of_source_record commissioner_of_source_record geography_of_source_record directed_by subdivision_of other",
    "identifier_role": "native_id same_record_cross_reference legal_registration other",
    "name_kind": "primary alternative brand known_as other", "alias_scope": "entity member_record",
    "identifier_scope": "entity member_record", "value_presence": "value supplied_blank",
    "decision_outcome": "accepted rejected ambiguous withheld", "mapping_kind": "selection_member",
    "resolution_status": "suggested", "group_kind": "suggested_exact_group source_linked_unit source_singleton",
    "organisation_kind": "public_nhs statutory_other legal_provider operational_provider unknown",
    "identity_status": "source_specific conformed unresolved_endpoint",
}
