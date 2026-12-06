# Healthcare reference bundle

## Verify and load a build

The publication contract is **2.0.0**. The [dictionary](data_dictionary.md) and [machine-readable contract](reference_contract.json) define the ordered 20-table inventory, types, keys and versioned reader recipes. The registry in `ingest/v2/schema.py` generates both.

1. Fetch `channel.json` from the configured repository's `reference-v2-channel` branch. Each pointer identifies an immutable release by tag and pins its manifest by SHA-256.
2. Download the named `manifest.json`, check its exact-byte hash and confirm its build ID, schema and supported contract hash. Download the needed assets from the same release and verify each against the pinned manifest.
3. To verify a complete build, put all Parquet files, metadata and the source cache in one directory. Use the same build ID for all joins. Keep previous compatible releases for repeatable comparisons.

```powershell
python -m ingest.bundle verify <release-directory>
```

The release contains 20 base Parquet tables, four Parquet serving assets and standalone manifest, attribution, dictionary, coverage, acquisition and comparison files. Keys and qualified codes are text. Parquet preserves native nulls and calendar dates. Acquisition times are UTC strings. The first build has typed-empty adjacent-build comparison tables. The separate `source-cache.zip` holds last-good acquisition inputs.

## Read the evidence

- `source_record` is the qualified identity. `source_observation` identifies retained facts in a particular `source_edition`. Name, identifier, address and attribute claims point to their owning observation. Assertions point to source record endpoints and retain native relationship types, dates and edition.
- `location_record` maps eligible records to suggested groups and their identifier-linked units. It records the selected observation and exact name/address claims used for grouping. Suggested groups use the normalised primary name and full postcode when a coherent pair is available. Unit members retain their individual native identities.
- `organisation_record` binds source identities to organisation records. A supported cross-reference or qualified registration can join compatible records. Exact organisation-name groups are a picker aid. The optional address comparison uses a coherent name and retained office address agreed by the current candidates in the preferred product. Older offices cannot supply a pair. Conflicting candidates that would otherwise match are recorded with their evidence. `--org-name-address` is for review builds and remains disabled in scheduled builds.
- `entity_location` retains each projected assertion or geography route and its member. Use `current_eligible` for current discovery. The reason, freshness and evaluation date explain the status. Count distinct groups after applying member filters.
- `resolution_decision` and `resolution_evidence` retain direct candidate edges, the evidence checked and unit group assignments. Adjacent changes identify supported overlap and source-field trails. Group keys can change when the chosen pair changes. Organisation keys can change when the governing source anchor changes. Keep actual members and exact build IDs when retaining a selection.
- `entity_changes` reports a single introduction or absence per comparison identity. On identities present in both builds it reports separate changed domains, such as native facts and classification. Use the published change IDs and reasons when joining adjacent-build evidence.

Current organisation aliases, identifiers and conformance evidence use the same observation supersession rule. Within a product, strictly older dated active observations yield to the latest comparable date; tied and undated observations remain candidates. Single-valued provider fields use that rule for both current eligibility and change history. Undated disagreement remains a conflict. Superseded claims stay in the source evidence.

`reference-term-1` carries exact native or derived term attribution. Historical terms require explicit opt-in. `group-export-1` has one summary per qualifying group. `group-member-detail-1` preserves its member, claim and witness paths. Join summary to detail on `reference_build_id` and `location_group_id`. Member filters use OR within a facet and AND across facets on the same member and compatible address route. The export's broad keyword string combines member names, current organisation names, compact postcodes and qualified native identifiers. Components follow stable member, evidence-kind and native-role order, independent of regenerated edition/claim IDs. The postcode discovery route uses source address syntax and retains the lookup outcome in member detail. Only current lookup results support current postcode-derived geography.

The app initially loads the search entity, organisation, member filter and location summary assets. Select a result row to inspect its source records. The Full guide provides opt-in lookups for older records, other recorded names and status/date conflicts. Historical terms include inactive observations and strictly older comparable observations of a selected location member from the same product. Names repeated in that member's selected observation stay current, and the original claims remain in the evidence tables. Conflicts are read directly from the retained facts without a current location assignment. Other names from unselected active observations retain their source claim and product and have separate inspection paths. Each asset uses the accepted manifest checksum. Exports include selection JSON or an Excel worksheet with the build ID and filter parameters. The Excel workbook supports up to 200,000 total data rows and member CSV supports up to 200,000 member rows.

## Comparison and historical provider lookup

`release_diff.json.semantic_input_profiles` labels `match-input-1` as **current_eligible_only**. A zero delta does not establish unchanged historical matching inputs. Historical consumers compare the fingerprints of their selected opt-in terms, or retain the full build binding. Identity and scope comparisons do not authorise reuse of a saved assignment.

A reused native relationship instance with incompatible endpoints or role semantics is listed in `native_instance_conflicts`. `native_instance_conflict_details` cites previous/current build IDs and exact assertion paths. This warning does not automatically reject an independently supported newer relationship. Within one edition, contradictory active/inactive statuses on one overlapping instance are conflicted and ineligible; independent instances and non-overlapping intervals remain separate evidence.

Archive-only embedded providers can have unknown operating state and no owned historical term. Their names/codes are retained in canonical facts. To find the source's historical provider evidence, join a deactivated-location assertion's `target_observation_id` to `source_name` or `source_identifier`. Keep the assertion, provider observation and build together. For example:

```sql
select r.assertion_id, r.subject_record_id as location_record_id,
       r.target_record_id as provider_record_id, r.target_observation_id,
       n.source_name_id, n.name_text, o.record_state
from source_relationship r
join source_edition e using (source_edition_id)
join source_observation o on o.source_observation_id=r.target_observation_id
join source_name n on n.source_observation_id=r.target_observation_id
where e.source_product_id='cqc/deactivated_locations';
```

This records that the archived source named that provider; it does not establish operating status at an incident date or assign a provider-only case to every linked site. Broader historical-term coverage remains an explicit consumer-interface decision.

The standalone verifier checks native normalisation and required current/historical term paths, per-member detail coverage and native detail values, scoped route evidence and keyword composition. A correctly typed empty asset, omitted source path or unrelated normalised value is invalid even when the manifest describes the supplied bytes accurately.

## Source handling and rebuilds

The publisher validates core products in all four UK nations and can use compatible last-good projections for up to 28 calendar days since their last successful check. Optional history coverage and ORD enrichment have separate states. A required-core failure leaves the channel at the last accepted release.

Checked acquisition requires the declared evidence headers as well as identity and row-count checks. A rejected product can use its verified last-good projection. After resolution, per-product observation, postcode/street/date fill, qualified identifier, provider assertion, location, group and association counts are compared with the accepted compatible build. Count changes exceeding 25% with a 40-row floor, or fill-rate losses exceeding 10 percentage points on at least 40 observations, stop preparation for review. These are relative checks against accepted source evidence. The first build and a contract-incompatible baseline explicitly lack this comparison.

Association counts follow the actual relationship, address or explicit observation evidence of every non-self route. ORD metrics remain visible but are excluded from the required-core regression gate; its outages and ageing remain separately reported degradation.

For a legitimate source change, manually dispatch **Refresh healthcare reference**, operation **prepare**, with comma-separated `accept_source_change` product keys and a public `reason`. Review every product of a multi-file acquisition together. The acceptance bypasses only those products' count/fill bands. Required headers, minimum coverage, cache age and structural checks still apply. The source ledger records `band_override` and `override_reason`; the manifest records the full `source_change_acceptance`. Scheduled runs cannot supply acceptance. `force` only requests a rebuild. A preparation with source acceptance always creates reviewable bytes.

Acquisition diagnostics preserve each product's failure type and a safe detail, including expected headers and internal validation rules. HTTP diagnostics include the exception type and status, without response text or URLs. Workflow summaries and a single reference-v2 attention issue signal cached/omitted products, enabled ORD degradation and stale codes. Valid core data can still be promoted with optional degradation, after which the reporting job marks the run failed. A clean stable-channel promotion or verified unchanged-state skip closes the issue. A successful preview or candidate publication does not close it. An unavailable verified ORD daylight artifact is reported even when the release cache still contains usable facts; this qualification participates in unchanged-state skipping. The ORD collector writes outcome totals and a warning for incomplete coverage while retaining a successful artifact for the cross-run reader.

After 14 quiet days, successful source checks force a new build to refresh the accepted success clock. Failed checks never refresh it. The maintained NI hospital list has a 365-day review interval from its oldest `checked_on`; an overdue or missing date is reported as degradation and remains inspectable.

The published cache retains allowlisted product projections, source member hashes and scoped lookup artifacts. Product edition digests exclude physical row locators and acquisition time. The current office-address allowlist covers explicitly identified public bodies. Private-provider office matching needs a separate product-level evidence and redistribution check before that scope can expand. Company and charity numbers retain their original text and issuer qualification. The converter keeps service premises and structured extent clues within the catalogue's coverage. Contact and manager fields and unconstrained conditions text are outside the projection. See [CQC data reuse](https://www.cqc.org.uk/about-us/transparency/using-cqc-data), [CIW data reuse](https://www.careinspectorate.wales/our-data), [ODS coverage](https://digital.nhs.uk/services/organisation-data-service) and [RQIA's open-data register](https://www.opendatani.gov.uk/%40the-regulation-and-quality-improvement-authority/rqia-regulated-services).

Sanitized projection `public-fields-5` retains the corrected NI practice name and address columns and Welsh prescribing-setting roles, and suppresses unqualified `ods/eother` office addresses, alongside `ods/ephp`, in both publication and cache. Names, native codes and source-backed relationships remain available. Older projections cannot restore those offices. Original date precision/format and explicit supplied blanks remain evidence; single-valued operator/commissioner text is retained once as the provider-field claim. PHS AddressLine4 supplies the composite address's fourth component without inventing a native Town field. Name-only RQIA providers retain service-anchored derived identities and supplied names, with no invented native provider code.

The Friday 10:00 UTC ORD cache workflow provides bounded daylight lookups for eligible Welsh sites and directly referenced records. Monday's 04:00 UTC refresh reads a verified artifact or compatible last-good cache. The per-code ledger separates failed, empty and unattempted checks and records the age of the last success. A changed eligible site list retains compatible entries for remaining sites and their direct targets. Skipped requests keep their existing outcomes and clocks. An empty successful response confirms a check, but supplies no organisation evidence: it is reported as degraded enrichment. Expired facts remain inspectable without supporting current associations or organisation-only matching terms. A fresh independent source can still support its own current name/code. The repository maintainer owns the bridge replacement review by 31 August 2027, ahead of the planned September retirement. [ODS ORD catalogue](https://digital.nhs.uk/developer/api-catalogue/organisation-data-service-ord), [ODS retirement update](https://digital.nhs.uk/services/organisation-data-service/news-and-alerts/latest-news).

The Friday writer starts empty on its first successful pass. If a successful prior run exists and none of its artifacts or the older candidates verifies, collection fails before upload. Use the manual **reseed** input only when intentionally starting the ledger over after loss of all compatible artifacts. A verified prior artifact still takes precedence. Monday can continue from its compatible release cache or publish valid core coverage with unknown optional relationships.

ODS trust-site ePACT exclusion tests the exact pipe-delimited role RO31, not the RO317 diagnostic-centre role. Multi-country ETS and independent-sector site files do not supply a default premises country: use supported geography or leave country unresolved. Single-country products retain their documented fallback. NI practice column 2 is the organisation name and columns 5–8 retain the address. Welsh column 26 contains non-primary prescribing-setting roles; column 14 is an allocation subtype. Explicit proposed, dormant or unfamiliar statuses are retained outside current selection. In-scope rows with a valid identity and blank name remain source-anchored fallbacks.

PHS acquisition requires the registered native address and classification headers before conversion. A missing header rejects that product; a blank beneath a real header remains supplied-blank evidence. Version 4 caches cannot restore version 5 mappings, so the first version 5 build needs compatible acquisition of every required product. A failure leaves the accepted channel unchanged.

ODS flat files use their legal dates and native status. CQC location registration and Care Inspectorate service registration apply to the matching observation. ORD uses its operational interval when supplied, with legal timing as the fallback. Original interval lists remain in source attributes and the app's original assertion view. Future openings, unusable applicable dates and conflicts between an explicit active status and an ended applicable period remain inspectable outside the current selection.

The pipeline stages typed facts in DuckDB. The SQL models in `dbt/reference` supply relational candidates to Python identity resolution. The publisher then joins those decisions to exact source evidence, generates the consumer profiles and checks the exported files by reimporting them. The earlier dbt project remains available for comparing the version-one transformation. The old `location_history.parquet` remains associated with its original schema and release.

The publisher also executes the four singular SQL tests in `dbt/reference/tests` against its resolved candidate. The dbt project/profile supports standalone use of the same models. Python remains the identity and policy authority. The ORD reader retains a narrow normalisation for pre-cutover artifacts without `eligible_codes`, including the pinned verification input; the usual digest, projection and timestamp checks still apply.

## Promotion and rollback

| Channel or tag | Role |
|---|---|
| `reference-v2-preview-<build_id>` | Review prerelease |
| `reference-v2-candidate-<build_id>` | Candidate prerelease |
| `reference-v2-<build_id>` | Normal release verified against the prepared bytes |
| `reference-v2-channel` | Branch containing the current channel pointer |
| `data-<build_id>`, `data-latest` | Retained v1 history and reader assets |

The writer stages the exact assets in a draft and checks the remote byte sizes and digests. The tag stays bound to those assets. Then the writer publishes with the generic latest flag disabled and updates the one channel file using the expected Git file SHA. Scheduled and manual promotions and rollbacks use the same concurrency group. A stale expected SHA means the prepared operation needs a new review against the current channel. The build ID includes the producing commit, Actions run and attempt. Local preview IDs work with the local reader.

The Monday workflow runs one publisher. It uses v2 when `REFERENCE_V2_PROMOTION_ENABLED` is `true` and the scheduled branch matches `REFERENCE_V2_PUBLISHER_BRANCH` (defaulting to the repository default branch). Otherwise it runs the v1 refresh. After switching to v2, existing v1 consumers use the retained v1 release until they adopt the Parquet contract. Before cutover, verify repository immutability and branch permissions, the hosted reader's cold and warm paths, and the retained v1 fallback for the transition. Create the dedicated channel branch and use the refresh workflow's manual operation to prepare and promote the reviewed v2 package on the approved publisher branch. The app can adopt the v2 channel after its first successful promotion. `REFERENCE_V2_ORD_ENABLED` independently gates scheduled cache collection and use after hosted handoff verification. [GitHub release limits](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases), [GitHub immutable releases](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases).

While v1 is retained, **Refresh healthcare reference v1** remains directly dispatchable with its `force` and `reset_history` recovery inputs. The scheduled caller continues to use the same reusable workflow.

For a reviewed contract update, update the publisher and intended readers explicitly, prepare a candidate and review its unavailable comparison before forward promotion. The publisher validates the predecessor pointer's structure and pinned manifest independently of contract support. An incompatible predecessor supplies sequencing and provenance only; none of its cache or data tables is reused. The diff is labelled `incompatible_baseline`. Forward promotion keeps the increasing sequence and expected-SHA guard and records `previous_contract_sha256`. Readers continue to reject unsupported contracts. Keep the existing channel file rather than deleting or editing its sequence. Rollback still requires a contract supported by the running publisher and reader.

An outage of a required source during that upgrade stops the new build until acquisition succeeds; the accepted channel remains unchanged. Scheduled publication requires an `adjacent_v2` comparison against the current accepted build. First publications and contract upgrades are saved as preparation artifacts, raise a review-required alert and wait for reviewed manual forward promotion. A degradation warning cannot bypass this stop. After a reviewed build is accepted, later builds can again qualify for automatic publication.

The structural v1 migration baseline is pinned in `release.json` to `data-20261130T150816Z-b4eca6c`. Earlier screening used `data-20261123T150152Z-b4eca6c`; migration deltas and those screening totals describe different snapshots.

A manual rollback uses an existing compatible normal tag, its reviewed manifest SHA, the current pointer Git SHA and a reason. It advances the sequence while selecting the older immutable bytes. The reader rejects a lower sequence or divergent bytes at the same sequence.
