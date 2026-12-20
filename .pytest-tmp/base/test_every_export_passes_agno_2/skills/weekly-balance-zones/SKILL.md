---
name: weekly-balance-zones
description: Mark balance zones on the weekly chart only after three touches.
allowed-tools:
- compute_indicator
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
  - Call detect_balance_zones on the weekly timeframe.
  - Keep only zones with three touches on both edges.
  - Propose the zone with draw_annotations.
  tool_params:
    preferred_indicators:
    - name: ema
      params:
        period: 21
        source: close
    - name: rsi
      params:
        period: 14
  version: 4
---

# Weekly balance zones (v4)

Mark balance zones on the weekly chart only after three touches.

## When to use

- Timeframes: W
- Task tags: balance_zone

## Steps

1. Call detect_balance_zones on the weekly timeframe.
2. Keep only zones with three touches on both edges.
3. Propose the zone with draw_annotations.

## Tool parameters

The analysis tools use these values for this turn while you follow the skill (they override the saved preferences for this turn only):
- preferred_indicators: ema(period=21, source=close), rsi(period=14)

## Tools

- compute_indicator
