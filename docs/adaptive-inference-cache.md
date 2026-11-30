# Adaptive inference cache (opt-in)

A single owner controls each managed cache directory. Use a dedicated directory, not a shared multi-project cache. A full successfully validated scan advances one generation, regardless of findings count. The default is three initial lives, ten maximum, two lives awarded once per reused generation (net +1), and a soft 512 MiB estimated logical budget. Existing legacy rows migrate without score changes. New scores start at three; unused scores lose one per completed generation. Raw NLI and legacy window scores are tracked separately. Embedding files are not affected. Cancelled or failed scans never call finish; starting a new scan discards previous uncommitted sightings while preserving computed scores. Use a unique scan/attempt identity and export only after finish.

```sh
python scripts/inference_cache_retention.py begin --cache-dir ./managed-cache --scan-id 123:1
# Set CODE_GUARDS_CACHE_SCAN_ID=123:1 for all inference workers, and point the detector at ./managed-cache.
# After the full scan, report validation and worker exit:
python scripts/inference_cache_retention.py finish --cache-dir ./managed-cache --scan-id 123:1
python scripts/inference_cache_retention.py export --cache-dir ./managed-cache --snapshot-dir ./snapshot
python scripts/inference_cache_retention.py restore --cache-dir ./restored-cache --snapshot-dir ./snapshot
```

Use the same --initial, --maximum, --reward and --budget-bytes arguments for begin and finish. Budget zero disables pressure eviction; current-generation hits are protected even when their working set exceeds the budget. Finish reports logical estimates and physical SQLite allocated/free pages. Deletion makes pages reusable, but does not automatically shrink the file. An explicit idle compact command runs VACUUM; ensure free disk space first.

Managed snapshots include score shards, expiration metadata, a lineage and completed scan history. Validate checksums before replacement; older snapshots cannot resurrect expired keys. Reject divergent writers. Store snapshots on an authoritative private branch with non-force updates, not the legacy merge-only public/private cache path. Do not restore legacy score shards into a managed cache. Bootstrap once from a verified legacy cache before beginning the first generation. Do not merge independently aged databases. Snapshot files contain hashes and numeric scores, not source text. Git history retains older snapshots; pruning current cache does not rewrite history.

Tests: `python -m unittest discover -s test -p 'test_inference_cache_retention.py'`.
