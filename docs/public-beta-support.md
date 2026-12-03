# Public beta support and review

The technical beta supports isolated evaluation on its declared stack.
Report a repeatable defect using **Bug report**, a configuration or
workload difference using **Compatibility issue**, and a requested
improvement using **Feature request**.
[Issue forms](https://github.com/baremonconsulting/pg_qi/issues/new/choose)

For private reports, use the channel in the security policy. A useful
diagnostic records the PostgreSQL version, pg_qi tag or commit SHA,
provider version and variant, routing mode, preload order, and sanitised
engine, reason and scan count. Share matching results or SQLSTATEs from
test data. Remove credentials, SQL text, parameter values and customer
data from logs or attachments.
[Security policy](../SECURITY.md)

## Release review

The release owner records the exact candidate SHA, proposed tag,
distribution scope, evidence and GO or NO-GO decision. The deputy
maintains the support route and reviews incoming beta reports with the
release owner.

A second human follows the installation and STOP procedure for the same
candidate and signs the review with their name, date, SHA, observations
and any outstanding findings. Check the private reporting route from a
tester's perspective and confirm that the intended maintainers can receive
and review it. Review the final text and attachments before any public
disclosure.
[STOP and restore](public-beta-rollback.md) · [Distribution](public-beta-distribution.md) · [Qualification checklist](releasing-public-beta.md#review-the-operator-path)
