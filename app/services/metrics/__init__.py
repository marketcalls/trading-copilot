"""Learning dashboard and per-model metrics (Phase 9).

Modules:

- ``buckets``: IST day and week bucketing.
- ``filters``: query parameter validation into ``MetricsFilter``.
- ``records``: the only SQL; loads filtered rows as plain records.
- ``aggregate``: pure functions over records (rates, means, groupings).
- ``dashboard``: the dashboard payload and the filter options.
- ``model_metrics``: the per-model comparison and trends.
"""
