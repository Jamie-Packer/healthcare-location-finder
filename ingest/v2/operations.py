"""Source degradation signals shared by diagnostics, workflow summaries and promotion."""

from datetime import date
import os
from pathlib import Path


def enrichment_state(ledger):
    usable = lambda row: row["source_edition_id"] and row["freshness_state"] in ("fresh", "cached_usable")
    return "complete" if ledger["requests"] and all(map(usable, ledger["requests"])) else "degraded"


def degradation(manifest, ledger, *, bridge_enabled=True):
    reasons = [f"{row['product']}: {row['state']}" for row in manifest["sources"]
               if row["state"] in ("cached", "omitted")]
    if bridge_enabled and manifest["enrichment_state"] != "complete":
        reasons.append("ORD enrichment: degraded")
    stale = sum(row["freshness_state"] == "stale" for row in ledger["requests"])
    if bridge_enabled and stale:
        reasons.append(f"ORD stale codes: {stale}")
    if bridge_enabled:
        for outcome in ("failed", "success_empty", "not_attempted"):
            count = sum(r["lookup_outcome"] == outcome for r in ledger["requests"])
            if count:
                reasons.append(f"ORD checks {outcome}: {count}")
    maintained = manifest.get("maintained_review", {})
    if maintained.get("state") != "current":
        reasons.append("Maintained NI hospital list: review overdue or date missing")
    return reasons


def maintained_review(db, today):
    values = [value for value, in db.execute("""select value_text from source_attribute
        where attribute_key='checked_on'""").fetchall()]
    try:
        dates = [date.fromisoformat(value) for value in values]
    except (TypeError, ValueError):
        dates = []
    oldest = min(dates, default=None)
    current = bool(oldest and all(0 <= (today - value).days <= 365 for value in dates))
    return {"maximum_review_age_days": 365, "oldest_checked_on": oldest.isoformat() if oldest else None,
            "state": "current" if current else "review_overdue"}


def workflow_status(**fields):
    if path := os.getenv("GITHUB_OUTPUT"):
        with Path(path).open("a", encoding="utf-8") as dest:
            for name, value in fields.items():
                if "\n" in str(value) or "\r" in str(value):
                    raise ValueError("Unexpected workflow output value")
                dest.write(f"{name}={value}\n")


def summary(title, lines):
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as dest:
            dest.write(f"## {title}\n\n" + "\n".join(f"- {line}" for line in lines) + "\n\n")
