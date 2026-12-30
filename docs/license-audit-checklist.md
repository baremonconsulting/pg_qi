# Licence-transition review checklist

**DO NOT MERGE. LICENCE UNCHANGED.** This document prepares a conditional review only. The existing Apache License 2.0 remains in effect, together with all applicable file-level and third-party terms. This document grants no new rights and revokes none. It does not change licence, notices, package metadata, source code, CI or historical releases. Any eventual transition requires approved evidence and a separate, explicitly authorised implementation pull request.

## Review gates (all pending)

- [ ] Verify rights and contributor provenance for each file proposed to be in scope.
- [ ] Record all applicable third-party obligations, component boundaries and distribution requirements; resolve any incompatibility before proceeding.
- [ ] Approve the exact future scope and licence text, and verify attribution, artefacts and metadata in a separate implementation review.

## Repository-specific checks

- [ ] Inventory the core files and their provenance before considering any scope change; preserve upstream and third-party rights.
- [ ] Keep `providers/pg_duckdb/LICENSE` (MIT), provider patch notices, and `providers/pg_duckdb/notices/` intact. Check the original Apache-2.0 notices on shared `qi_loaded_build_id.h` and `qi_select_provider.h` and the shared-header checks in `scripts/beta/check-provider-headers.sh`.
- [ ] Check `LICENSE`, `NOTICE`, README, extension metadata, file-level notices, provider manifests, and reproducible archives for consistency. Do not edit them in this review.
- [ ] Keep `v0.1.0-beta.1`, its release assets and existing archive contents unchanged.
