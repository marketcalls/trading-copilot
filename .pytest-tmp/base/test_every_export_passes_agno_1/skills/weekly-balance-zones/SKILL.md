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
    symbols:
    - NIFTY-50
    exchanges: []
    timeframes:
    - W
    task_tags: []
    phrases:
    - weekly box
  steps:
  - Call detect_balance_zones on the weekly timeframe.
  - Keep only zones with three touches on both edges.
  - Propose the zone with draw_annotations.
  tool_params:
    balance_min_bars: 6
    balance_min_touches: 3
  version: 4
---

# Weekly balance zones (v4)

Mark balance zones on the weekly chart only after three touches.

## When to use

- Symbols: NIFTY-50
- Timeframes: W
- Phrases: "weekly box"

## Steps

1. Call detect_balance_zones on the weekly timeframe.
2. Keep only zones with three touches on both edges.
3. Propose the zone with draw_annotations.

## Tool parameters

The analysis tools use these values for this turn while you follow the skill (they override the saved preferences for this turn only):
- balance_min_bars: 6
- balance_min_touches: 3

## Tools

- detect_balance_zones, draw_annotations
