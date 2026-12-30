# Completed-run feedback experiment (PQ-107)

First complete an unmonitored qualification of the exact candidate using
`scripts/beta/build.sh` and `BETA_MEASURE=1 scripts/beta/qualify.sh`. The
qualification's `measurement-directory.txt` identifies the independently
confirmed reference site. Run the following in a disposable local lab with
that same patched provider and installed PostgreSQL stack:

```sh
bash tools/phase7/select_site/slow_success/run.sh \
  "$(cat /path/to/qualification/measurement-directory.txt)" \
  /path/to/new/feedback-evidence
```

The experiment checks the exact source, installed and fitted module hashes,
confirmation and data seal. It copies the stopped synthetic cluster into the
new attempt and loads a separate test-only ExecutorRun hook after adoption.
The delay is derived from the previously fitted native and delegated upper
bounds before the perturbation sequence starts. Each lane uses a single
backend with the same CPU affinity. Both literal and custom Bind experiments
include complete request timing, result metadata (including the Bind portal
Describe), protocol parity, normal and deliberately slow reads, suppression,
unrelated form and catalog lookups, and cooldown-separated recovery trials.

Raw receipts, stage timings, client latencies, protocol messages, plan and
artifact identities and any failures are retained. The test hook perturbs the
otherwise identical unmonitored reference stack. Its samples exercise the
completion-feedback contract and are excluded from fitting and qualification
claims. The ordinary candidate qualification remains a separate required gate.
