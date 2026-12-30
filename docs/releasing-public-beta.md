# Qualify a public beta prerelease

Select one full commit SHA. Use the source archive from its measured
Qualified beta run for the patched sanitiser runs, operator review and
release attachment. Retain the archive alongside the evidence. Treat tags
and archives from published releases as immutable. For the candidate's
licence, verify its own root licence, path map, notices and corresponding
source obligations; never substitute a new licence into an old tag or
archive. [Licence boundaries](../LICENSING.md)
· [Source distribution](public-beta-distribution.md)
[Build and operate the beta](public-beta.md) · [Published evidence index](public-beta-evidence.md)

## Qualify the archive

Use the Qualified beta run from a push to `main` or dispatch the workflow
for a ref that points to the exact candidate. Check the run's source SHA
and download its `qualified-beta-<SHA>-<attempt>` artefact. The workflow
builds an unpacked copy of `beta-source.tar.gz`. Pull requests also run the
functional, measured and fitted-site differential checks on the generated
merge commit. The required-check policy and evidence scopes are described in
[Production compatibility CI](production-compatibility-ci.md#required-qualification-checks).
[Qualified beta workflow](../.github/workflows/qualified-beta.yml)

The archive can be reproduced from the recorded commit with the same Git
archive and gzip format. Compare both digests before using a reproduced
copy. Retain the compression tool version with the candidate record.

```bash
revision=${PG_QI_BETA_REVISION:?Set the candidate commit SHA}
bash scripts/beta/archive.sh "$revision" /path/to/candidate.tar.gz
sha256sum /path/to/candidate.tar.gz
gzip -dc /path/to/candidate.tar.gz | sha256sum
```

In the pinned Linux x86_64 build environment, repeat the qualification
with patched ASan and UBSan. Use a fresh directory per build and run.

```bash
revision=${PG_QI_BETA_REVISION:?Set the candidate commit SHA}
archive=${PG_QI_BETA_ARCHIVE:?Set the path to the exact candidate archive}
archive=$(realpath "$archive")
work=$(mktemp -d)
for mode in address undefined; do
    mkdir "$work/$mode" "$work/$mode/source"
    tar -xzf "$archive" -C "$work/$mode/source"
    (
        cd "$work/$mode/source"
        if BETA_SANITIZER="$mode" bash scripts/beta/build.sh "$work/$mode/build" "$revision"; then
            BETA_MEASURE=0 bash scripts/beta/qualify.sh "$work/$mode/build" "$work/$mode/qualification" "$revision" ||
                printf '%s qualification failed\n' "$mode" >&2
        fi
        python3 scripts/beta/evidence.py collect --revision "$revision" --archive "$archive" \
            --origin azure --sanitizer "$mode" --build "$work/$mode/build" \
            --qualification "$work/$mode/qualification" "$work/$mode/evidence"
    )
done
```

The private run directory contains the runtime sanitiser options and raw
logs. Use the recorded instrumentation to state which components were
covered. Keep stock and patched runs as separate evidence. The checked
collection keeps component identities and hashes, the measured site
binary identities, calibration windows and reports, and the suite states.
It records a skipped gate as `NOT_RUN`, a failed gate as `FAIL` and a
completed gate as `PASS`. The uninstrumented measurement and both patched
functional qualifications must pass for release.

```bash
python3 scripts/beta/evidence.py check-release --revision "$revision" --archive "$archive" \
    /path/to/hosted/beta-evidence/evidence.json \
    "$work/address/evidence/evidence.json" "$work/undefined/evidence/evidence.json"
```

Keep the checked collection and archive in the release evidence store
before the workflow artefacts expire. Add a dated entry to the public
evidence index with the full SHA, both archive hashes, public run links,
gate outcomes and coverage limits. A public entry can record review
completion and the release decision. Keep private logs, identities and
reporting access details with the internal release record.

## Review the operator path

- Record the owner and deputy, SHA, proposed tag, archive hashes, checked
  evidence and distribution scope in the private release record.
- Have a second human install the archive, observe native and delegated
  controls, run STOP and restore, and verify private reporting as a tester
  and maintainer. Record the date in UTC, exact SHA, observations, open
  findings, recommendation and signature. Keep the sanitised STOP and
  restore results with the exact stack and calibration identities.
- Record any missing test or approval explicitly. Have the maintainer
  review the exact final release text and attachment and record GO or
  NO-GO. Provide the verified evidence to the Jira reviewer.

[STOP and restore](public-beta-rollback.md) · [Release support and review](public-beta-support.md)
