"""Conservative, source-attributed selection and labeling of creator lessons."""

import re

TOPIC_WORDS = {
    "economy": r"\b(?:econ|economy|gold|interest)\b",
    "leveling": r"\b(?:level|leveling|fast [789])\b",
    "rolldowns": r"\b(?:rolldown|roll down|reroll)\b",
    "strongest_board": r"\b(?:strongest board|opener|board strength)\b",
    "itemization": r"\b(?:item|itemization|best in slot|bis)\b",
    "tempo": r"\btempo\b",
    "positioning": r"\bposition(?:ing)?\b",
    "scouting": r"\bscout(?:ing)?\b",
    "comp_selection": r"\b(?:comp selection|composition|data explorer)\b",
}
TEACHING_INTENT = re.compile(r"\b(?:guide|masterclass|fundamentals|how to|why you suck|learn|explained|tips)\b", re.I)
TFT_CONTEXT = re.compile(r"\b(?:tft|teamfight|comp|board|item|econ|tempo|opener|rolldown|leveling)\b", re.I)
EXCLUDE = re.compile(r"\b(?:shorts?|drama|reacts?|expos(?:e|ing)|fraud|reddit problem|tier 1 pros|content creator)\b", re.I)
PATCH = re.compile(r"\b(?:patch\s*)?(\d{1,2}\.\d{1,2})\b", re.I)
SET = re.compile(r"\bset\s+(\d{1,2})\b", re.I)


def teaching_topics(text: str) -> list[str]:
    return [name for name, pattern in TOPIC_WORDS.items() if re.search(pattern, text, re.I)]


def educational_upload(title: str, duration: int | None = None) -> bool:
    """Fail closed on unclear uploads; a curator can add exceptions to backfill."""
    return bool(
        (duration is None or duration >= 180)
        and TEACHING_INTENT.search(title)
        and TFT_CONTEXT.search(title)
        and not EXCLUDE.search(title)
    )


def temporal_scope(title: str, *, explicit_patch: str | None = None,
                   explicit_set: str | None = None,
                   verified_evergreen: bool = False) -> dict:
    patch = explicit_patch or (match.group(1) if (match := PATCH.search(title)) else None)
    set_number = explicit_set or (match.group(1) if (match := SET.search(title)) else None)
    if patch:
        return {"teaching_scope": "patch_specific", "patch": patch,
                "set": set_number, "scope_basis": "title_or_curated_metadata"}
    if set_number:
        return {"teaching_scope": "set_specific_patch_unknown", "patch": None,
                "set": set_number, "scope_basis": "title_or_curated_metadata"}
    if verified_evergreen:
        return {"teaching_scope": "evergreen", "patch": None,
                "set": None, "scope_basis": "human_reviewed_curator_override"}
    return {"teaching_scope": "patch_uncertain", "patch": None,
            "set": None, "scope_basis": "no_verified_patch_or_set"}
