# Deployment ledger

`<project>.jsonl` holds one JSON object per change that `eval-propagator apply` made to that Langfuse project,
including the catalog version it deployed. CI appends new entries after every deploy and commits them back to
`main`. Do not edit these files by hand. See docs/VERSIONING.md §4.
