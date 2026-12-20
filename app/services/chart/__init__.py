"""Chart services: annotations (agent drawings), chart state and pinned indicators.

- semantics: what each tool may mean, style roles and the light/dark palette;
- geometry: bar-time validation, tick snapping and price tolerances;
- adapter: normalized annotations to openalgo-charts drawings and back;
- annotation_service: propose, demo proposals, accept, reject, edit, delete,
  clear, list and the agent-facing chart state;
- chart_state_service and chart_indicator_service.
"""
