# Offline execution trace

The diagnostic tool under `tools/phase7/` reads the recorded evidence of one
execution and writes Chrome Trace Event JSON for inspection in Perfetto. It
needs Python 3.10 or later and the source tree. No database connection or
additional Python package is required.

From the repository root, render the synthetic example:

```sh
python3 -m tools.phase7.execution_trace \
    tools/phase7/examples/execution-trace-synthetic.json execution-trace.json
```

Open the resulting JSON in [Perfetto](https://ui.perfetto.dev/). The output
file must be new. Use `-` as the output argument for stdout. Exit status
`0` means the recorded evidence is complete, `1` means the tool wrote an
incomplete trace, and `2` means a usage or I/O error.

## Input contract

Provide a JSON object with integer `schema_version: 1` and a `records`
object. There is one record per source:

| Record | Content |
|---|---|
| `stage_timings` | `value` containing the PQ-84 `pg_qi.select_stage_timings` version 1 string, and its independently recorded `identity`. |
| `qualified_evidence` | Integer `version: 1` from `pg_qi.qualified_evidence_version`, the V1 `pg_qi.qualified_evidence` string as `value`, and its independently recorded `identity`. |
| `decision_snapshot` | `value` containing a V3 `pg_qi.decision_snapshot` string. Its complete event includes the identity. An optional recorded `identity` must match that embedded identity. |

Each identity is an object containing exactly `cid` (32 lowercase
hexadecimal characters identifying the backend incarnation), `g`
(generation) and `e` (event sequence). Both numbers are positive canonical
unsigned 64-bit decimal strings. The recorder must establish these labels
for the individual records at capture time. The tool compares the three
identities and checks the internal evidence formats and run/receipt
consistency. The timing record's local run number and receipt sequence alone
cannot identify a V3 event. A matching receipt sequence and SQLSTATE serve as
consistency checks after the identity is established.

The existing V1 timing and receipt strings contain no `cid/g/e` tuple.
The current qualified planner does not publish a fresh V3 shadow event
for each qualified execution. A raw reading of the three settings, even
on the same physical connection, therefore cannot establish a full
correlation in general. Do not copy the identity of the last visible
snapshot onto the other records. A capture without independently established
identities, a stale snapshot with a different identity, or a missing,
invalid or contradictory record yields an incomplete trace. The exporter
does not record a new database event or establish the provenance of a
recorder's labels.

The example is synthetic, including the identity labels and the combination
of a committed qualified receipt with a shadow observation. It exercises
the complete export format. It supplies no evidence that the current
qualified path makes such a capture available.

## Reading the trace

The status track and `otherData.status` identify the trace as `complete`
or `incomplete`. Complete means the supplied records agree on the
identity and pass the consistency checks. `otherData.outcome` reports the
execution outcome from the V1 receipt. In an incomplete trace, valid
individual records are displayed in separately named uncorrelated groups.
The status includes reason codes in `otherData.issues`, and a joined
identity and outcome are omitted.

The timing group displays a complete span for each observed stage, with
the exact integer nanoseconds in `args.duration_ns` (a decimal string).
Chrome Trace Event timestamps and durations use microseconds. The
`run_ns` and `first_row_ns` spans share the known relative ExecutorRun
origin. The remaining spans use an illustrative zero origin on separate
tracks because the timing record carries accumulated durations. Their
`placement` is `duration_only`. A stage recorded as `na` has an instant
marker with `observed: false`. There is no measured duration for that stage.
Materialisation is part of provider time, transport can overlap other
stages, and planning can precede the run. The track positions and sums
cannot establish chronological event times or total residual time.

The V1 lane displays the reported execution outcome, each available gate
decision and its reason. A committed provider delivery with reason
`selected` is a selected delegation. Native refusals retain their reason
codes, including `capacity`, `provider` and `profile_unknown`. The
`not_observed` provider refusal has no recorded gate decisions. Fallback
retains provider-stage timing when recorded and reports the native delivery.
A failure with SQLSTATE `57014` is cancelled, even if its reason was
`selected` before the error. A failed or unobserved receipt supplies no
invented gate values.

The V3 tracks report the observed activation barrier, shadow policy,
P0 and SELECT lane states, available gates and reason codes. An observer
recommendation or observation cannot establish an actual qualified
delegation. The instant events are drawn at the illustrative origin because
the records do not supply individual gate timestamps.

Only allowlisted diagnostic fields are exported. SQL text, input values,
result rows, arbitrary provider identifiers, profile names, plan
fingerprints and workload values are excluded. Malformed input is reported
with fixed diagnostic codes. The capture is bounded to 16 KiB, and the
individual records to their supported producer lengths.

Trace generation is opt-in and offline. It leaves the receipt and snapshot
readers, routing, activation boundary and authoritative uninstrumented
measurement path unchanged. The traces are diagnostics. Qualification,
performance comparisons and timing claims require the separately accepted,
uninstrumented evidence.
