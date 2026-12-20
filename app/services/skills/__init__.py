"""Skills (Phase 8): versioned procedures the Analyst follows once the user approves them.

model.py validates a skill spec, service.py owns the version lifecycle,
markdown.py exports and imports Agno SKILL.md bundles, loader.py hands the
approved versions to Agno, apply.py selects the skills that match a turn and
carries the followed skill's tool parameters through it. replay.py and
builder_runs.py (the replay engine and the Skill-builder runs) live beside
them.
"""
