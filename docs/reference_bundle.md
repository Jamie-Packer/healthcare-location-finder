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

`reference-term-1` carries exact native or derived term attribution. Historical terms require explicit opt-in. `group-export-1` has one summary per qualifying group. `group-member-detail-1` preserves its member, claim and witness paths. Join summary to detail on `reference_build_id` and `location_group_id`. Member filters use OR within a facet and AND across facets on the same member and compatible address route. The export's broad keyword string combines member names, current organisation names, compact postcodes and qualified native identifiers. The postcode discovery route uses source address syntax and retains the lookup outcome in member detail. Only current lookup results support current postcode-derived geography.

The app initially loads the search entity, organisation, member filter and location summary assets. Select a result row to inspect its source records. The Full guide provides opt-in lookups for older records, other recorded names and status/date conflicts. Historical terms include inactive observations and strictly older comparable observations of a selected location member from the same product. Names repeated in that member's selected observation stay current, and the original claims remain in the evidence tables. Conflicts are read directly from the retained facts without a current location assignment. Other names from unselected active observations retain their source claim and product and have separate inspection paths. Each asset uses the accepted manifest checksum. Exports include selection JSON or an Excel worksheet with the build ID and filter parameters. The Excel workbook supports up to 200,000 total data rows and member CSV supports up to 200,000 member rows.

## Source handling and rebuilds

The publisher validates core products in all four UK nations and can use compatible last-good projections for up to 28 calendar days since their last successful check. Optional history coverage and ORD enrichment have separate states. A required-core failure leaves the channel at the last accepted release.

The published cache retains allowlisted product projections, source member hashes and scoped lookup artifacts. Product edition digests exclude physical row locators and acquisition time. The current office-address allowlist covers explicitly identified public bodies. Private-provider office matching needs a separate product-level evidence and redistribution check before that scope can expand. Company and charity numbers retain their original text and issuer qualification. The converter keeps service premises and structured extent clues within the catalogue's coverage. Contact and manager fields and unconstrained conditions text are outside the projection. See [CQC data reuse](https://www.cqc.org.uk/about-us/transparency/using-cqc-data), [CIW data reuse](https://www.careinspectorate.wales/our-data), [ODS coverage](https://digital.nhs.uk/services/organisation-data-service) and [RQIA's open-data register](https://www.opendatani.gov.uk/%40the-regulation-and-quality-improvement-authority/rqia-regulated-services).

The Friday 10:00 UTC ORD cache workflow provides bounded daylight lookups for eligible Welsh sites and directly referenced records. Monday's 04:00 UTC refresh reads a verified artifact or compatible last-good cache. The per-code ledger separates failed, empty and unattempted checks and records the age of the last success. A changed eligible site list retains compatible entries for remaining sites and their direct targets. Skipped requests keep their existing outcomes and clocks. Expired facts can remain inspectable without supporting current associations. The repository maintainer owns the bridge replacement review by 31 August 2027, ahead of the planned September retirement. [ODS ORD catalogue](https://digital.nhs.uk/developer/api-catalogue/organisation-data-service-ord), [ODS retirement update](https://digital.nhs.uk/services/organisation-data-service/news-and-alerts/latest-news).

The Friday writer starts empty on its first successful pass. If a successful prior run exists and none of its artifacts or the older candidates verifies, collection fails before upload. Use the manual **reseed** input only when intentionally starting the ledger over after loss of all compatible artifacts. A verified prior artifact still takes precedence. Monday can continue from its compatible release cache or publish valid core coverage with unknown optional relationships.

ODS flat files use their legal dates and native status. CQC location registration and Care Inspectorate service registration apply to the matching observation. ORD uses its operational interval when supplied, with legal timing as the fallback. Original interval lists remain in source attributes and the app's original assertion view. Future openings, unusable applicable dates and conflicts between an explicit active status and an ended applicable period remain inspectable outside the current selection.

The pipeline stages typed facts in DuckDB. The SQL models in `dbt/reference` supply relational candidates to Python identity resolution. The publisher then joins those decisions to exact source evidence, generates the consumer profiles and checks the exported files by reimporting them. The earlier dbt project remains available for comparing the version-one transformation. The old `location_history.parquet` remains associated with its original schema and release.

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

A manual rollback uses an existing compatible normal tag, its reviewed manifest SHA, the current pointer Git SHA and a reason. It advances the sequence while selecting the older immutable bytes. The reader rejects a lower sequence or divergent bytes at the same sequence.
