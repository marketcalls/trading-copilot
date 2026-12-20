---
name: weekly-balance-zones
description: 'Mark weekly balance zones the way the user does: a range whose high and low are each touched several times.'
allowed-tools:
- detect_balance_zones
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
    phrases:
    - balance zone
  steps:
  - Call detect_balance_zones on the weekly chart
  - Keep only zones whose high and low are each touched enough times
  - Draw the newest such zone with its high and low as the edges
  tool_params:
    balance_min_touches: 3
  version: 2
---

# Weekly balance zones (v2)

Mark weekly balance zones the way the user does: a range whose high and low are each touched several times.

## When to use

- Timeframes: W
- Task tags: balance_zone
- Phrases: "balance zone"

## Steps

1. Call detect_balance_zones on the weekly chart
2. Keep only zones whose high and low are each touched enough times
3. Draw the newest such zone with its high and low as the edges

## Tool parameters

The analysis tools use these values for this turn while you follow the skill (they override the saved preferences for this turn only):
- balance_min_touches: 3

## Tools

- detect_balance_zones

## Examples

- See references/examples.md.
