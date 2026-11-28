---
id: duplicate-records
title: Duplicate records
version: 2
applies_to: rule:unique
---
## Signals
- The `unique` rule fails: the same key appears more than once in the batch.

## Investigate
1. `get_quality_findings`: how many rows repeat a key, and their positions in the batch.
2. `get_run_logs` for ingestion: were records read more than once?

## Likely causes
- Exact duplicates: the source re-sent records or a read was retried.
- Same key, different content: two real records share a key; this is a source defect.

## Possible remediation
- Few duplicated rows, within the pipeline's quarantine limit: `quarantine_failed_records`
  holds exact duplicate copies back for review and delivers the rest after every rule runs again.
- Otherwise (needs people): propose keeping the first occurrence of each key.
- Conflicting duplicates: do not choose one; the action is denied and the source owner must review.

The quarantine limit counts distinct affected rows across all failed row-level rules. For example,
an exact duplicate and one invalid row may both be excluded when their combined count is below the
pipeline's 5% limit. Quarantined rows are retained for review; they are not permanently deleted.

## Recovered when
- A revalidation passes the `unique` rule and the delivery is verified.
