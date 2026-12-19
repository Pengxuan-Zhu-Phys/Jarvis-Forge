"""Separate declared cases from cases a native discoverer would report.

No pytest, CTest, or performance discoverer is registered in this batch.
The boundary stays empty until one is added to ``DISCOVERERS``.
"""

from __future__ import annotations


DISCOVERERS: dict = {}


def discover(draft: dict) -> dict:
    """Return declared case ids. Discovered cases stay empty until a discoverer is registered."""
    declared = []
    if draft.get("schema") == "jforge.verification.playlist-draft/1":
        for member in draft.get("members") or []:
            plan = member.get("plan")
            if isinstance(plan, dict):
                declared.extend(plan.get("selection", {}).get("cases") or [])
    else:
        declared = list((draft.get("selection") or {}).get("cases") or [])
    discovered = []
    for name, finder in DISCOVERERS.items():
        discovered.extend(finder(draft, name))
    return {
        "declared": declared,
        "discovered": discovered,
        "status": "unavailable" if not DISCOVERERS else "recorded",
        "code": "" if DISCOVERERS else "discover.unavailable",
    }
