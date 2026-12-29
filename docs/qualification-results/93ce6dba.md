# PQ-102 monitored qualification result

Measured source `93ce6dba1337b62b54df47e0b013fbcd1d19b13f` (tree `82020eb4effc1ac6ed641c269797cb2dc35dbb79`).
Frozen plan SHA-256 `5dfb97d2627dd0b6958a41c887fd3b8955fd191327b9885d4035bdc0692e79e7` and evidence manifest SHA-256 `f59300f6ed35367bcf48e18ab063335292badba375648172247e30e7354bf952`.

PostgreSQL 18.7 assertion build, provider source `b4ef0b46f024fddbf537d744bff7ebc73a497047` with patch tree `fc92310d38b2a60d44cc802d05fb1e5e2750c31e`, DuckDB source `8d78114e90a53823803660bf821f6073ac87da8c`. Hardware context: x86_64, AMD EPYC 9V74 80-Core Processor, 4 available backend CPUs.

Functional prerequisite: **PASS**. Overall four-profile qualification: **PASS**.

Each profile has one planned attempt. Only a complete, verified passing attempt supports a qualified profile in this exact bounded reference context.

| Profile | Attempts | Terminal status | Fit/validation/confirmation pairs | Confirmation interval hits | Worst upper median ratio | Point-read gate | Seal controls |
|---|---:|---|---|---:|---:|---|---|
| `top-off` | 1 | PASS | 72/108/72 | 72 | 0.296608 | PASS | PASS |
| `top-on` | 1 | PASS | 72/108/72 | 72 | 0.300448 | PASS | PASS |
| `all-off` | 1 | PASS | 72/108/72 | 72 | 0.299156 | PASS | PASS |
| `all-on` | 1 | PASS | 72/108/72 | 72 | 0.295796 | PASS | PASS |

Failed or incomplete profiles remain unqualified. The raw failure evidence and every original attempt are kept with the candidate. A new performance attempt cannot replace a valid failure in this plan.

- Four-session fitted windows are excluded by the existing spare-CPU rule; the runtime capacity gate remains required.

The unmonitored configuration, QIB-06 and TAOBench are outside this run's measured claim. Previously accepted evidence remains specific to its original revision and configuration. No general workload, total stock PostgreSQL overhead, release or production-readiness claim follows from this protocol.

## Run accounting

All four planned attempts ran exactly once and reached a complete PASS. The
plan recorded zero performance failures, witnessed correctness failures,
infrastructure-invalid attempts, unqualified errors or unexecuted profiles.
The full retained evidence contains 288 training pairs,
432 independent validation pairs and 288
untouched confirmation pairs across 24 calibrated groups. All 288
confirmation pairs met their fitted intervals. All four point-read gates
passed from 1,036,800 raw reads with zero provider delegations.

The ordinary uninstrumented functional prerequisite passed, including the
statistics-confidence and PGSS fixtures. The measured positive and negative
seal controls passed in each profile. The numeric checks were independently
recomputed from the retained samples with the prospectively frozen limits.
No new time samples were taken during verification. The earlier qualification
observations retain their original revision identities and terminal outcomes.

This record documents the measured source named above. Its subsequent
documentation-only commit does not establish a new measured source identity.
