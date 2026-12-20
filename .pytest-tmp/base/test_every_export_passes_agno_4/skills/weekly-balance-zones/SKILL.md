---
name: weekly-balance-zones
description: Mark balance zones on the weekly chart only after three touches.
allowed-tools:
- detect_balance_zones
- draw_annotations
metadata:
  format: trading-copilot-skill/1
  title: Weekly balance zones
  triggers:
    symbols: []
    exchanges: []
    timeframes:
    - W
    task_tags:
    - balance_zone
    phrases: []
  steps:
  - Load weekly bars
  - Find zones with 3 touches
  - 'Draw: high, low'
  tool_params:
    balance_min_bars: 6
    balance_min_touches: 3
  version: 4
---

# Weekly balance zones (v4)

Mark balance zones on the weekly chart only after three touches.

## When to use

- Timeframes: W
- Task tags: balance_zone

## Steps

1. Load weekly bars
2. Find zones with 3 touches
3. Draw: high, low

## Tool parameters

The analysis tools use these values for this turn while you follow the skill (they override the saved preferences for this turn only):
- balance_min_bars: 6
- balance_min_touches: 3

## Tools

- detect_balance_zones, draw_annotations
