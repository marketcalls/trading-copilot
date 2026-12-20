"""The learning loop's knowledge layer (Phase 7).

proposals (the approval queue), memory_store (Agno memories through
MemoryManager), best_practices (versioned, scoped rule sets), preferences
(approved patches to analysis_prefs), retrieval (what a turn applies),
metrics (review counters per turn), markdown (best practice export) and
knowledge (the snapshot the Reflection agent reads). Nothing here takes
effect without the user's approval of a proposal.
"""
