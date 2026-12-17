"""Curator scheduling defaults and supported issue kinds."""

from __future__ import annotations


CURATOR_VERSION = "0.1"
DEFAULT_DOC_LIMIT = 10
COOLDOWN_DAYS = 3
# ADR-0002 §6.4: one run's wall-clock budget. Not a token budget — a run that
# is still making progress is allowed to finish; one that has run this long
# stops gracefully and keeps whatever it already committed.
DEFAULT_WALL_CLOCK_MINUTES = 45

# Issue kinds the deterministic path can act on.
RULE_KINDS = ("short-chunks", "missing-pages")
# Issues with no deterministic strategy: only the agent can judge them
# (they need a page read and an evidence-backed op). Without this the
# curator never even created a job for 6 duplicate-heading groups and the
# unplaced-node group that the quality page already reports.
#
# ``zero-result-queries`` does not run in the per-document loop: it is a
# separate pass driven by the search log (self-evolution §5.4.2), one job per
# (candidate document, missed query). It rides in AGENT_KINDS so the 编修
# settings page keeps one list of agent-enabled kinds.
SEARCH_KINDS = ("zero-result-queries",)
AGENT_KINDS = ("unplaced", "duplicate-heading", *SEARCH_KINDS)
# One run may open at most this many zero-hit jobs; the observation window
# and the proposal page need to keep up with them.
SEARCH_JOB_LIMIT = 5
