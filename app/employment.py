"""Full-time / part-time: the job's employment type and the candidate's preference."""
import re

EMPLOYMENT_TYPES = ["Unknown", "Full-time", "Part-time", "Contract", "Temporary"]
PREFERENCES = {"any": "Full-time or part-time", "full": "Full-time only", "part": "Part-time only"}

_WORDS = {
    "fulltime": "Full-time", "parttime": "Part-time",
    "contract": "Contract", "contractor": "Contract",
    "temporary": "Temporary", "temp": "Temporary", "seasonal": "Temporary",
}


def _from_title(title):
    found = {f"{m.lower()}-time".capitalize()
             for m in re.findall(r"\b(full|part)[\s_-]?time\b", title or "", re.IGNORECASE)}
    return found.pop() if len(found) == 1 else "Unknown"


def employment_type(raw, title=""):
    """Normalise what a job board reports, falling back to the title.

    `raw` may be a string or a list. A posting offering both full-time and
    part-time is "Unknown", so neither preference hides it.
    """
    values = raw if isinstance(raw, (list, tuple)) else [raw]
    found = {_WORDS.get(re.sub(r"[^a-z]", "", str(v or "").lower())) for v in values} - {None}
    if {"Full-time", "Part-time"} <= found:
        return "Unknown"
    for kind in ("Part-time", "Full-time", "Contract", "Temporary"):
        if kind in found:
            return kind
    return _from_title(title)


def conflicts(preference, kind):
    """True only when the posting states the schedule the candidate ruled out."""
    return (preference, kind) in {("part", "Full-time"), ("full", "Part-time")}


def preference_text(cfg):
    """The candidate's schedule preferences as a prompt block, or "" if none are set."""
    if cfg is None:
        return ""
    preference = cfg.employment_preference or "any"
    lines = []
    if preference != "any":
        lines.append(f"- Schedule wanted: {PREFERENCES[preference]}")
    if cfg.weekly_hours:
        lines.append(f"- Weekly hours wanted: {cfg.weekly_hours}")
    if cfg.availability:
        lines.append(f"- Availability: {cfg.availability}")
    if cfg.min_hourly:
        lines.append(f"- Minimum hourly pay: {cfg.min_hourly:g}")
    if not lines:
        return ""
    return "\n".join([
        "JOB PREFERENCES (these override schedule or salary targets in the profile):",
        *lines,
        "When scoring: a posting that clearly conflicts with the schedule wanted scores 4 or "
        "lower. A posting that does not state its schedule is not a conflict. Compare hourly "
        "or part-time pay by hourly rate, not by yearly total.",
        "When writing documents: state availability in the cover letter where it helps, "
        "without inventing reasons for wanting these hours.",
    ])
