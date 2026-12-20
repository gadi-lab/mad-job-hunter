"""One-off: re-apply the current relevance rule to archived jobs (2026-12).

The rule changed twice in 2026-12 (REVIEW tier, then GA4 no longer required
and generic "BI tools" counting as a data tool), but jobs graded earlier keep
the verdict of the old rule. This re-runs relevance.classify() on the data
already stored in the DB (no LLM calls, no cost) and moves an ARCHIVED job
only when ALL of these hold:
  - classify() now says PASS (-> NEW) or REVIEW (-> REVIEW)
  - the job is within MAX_JOB_AGE_DAYS (by created_at)
  - its link is not dead (HTTP 404/410), same check as link_check.py

    python reclassify_review.py            # dry run: prints what would change
    python reclassify_review.py --apply    # writes the status changes
"""
import json
import sys
from datetime import datetime, timedelta, timezone

import db
import link_check
import relevance
from config import MAX_JOB_AGE_DAYS

TARGET_STATUS = {relevance.PASS: "NEW", relevance.REVIEW: "REVIEW"}


def _is_recent(created_at: str) -> bool:
    try:
        ts = datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts >= datetime.now(timezone.utc) - timedelta(days=MAX_JOB_AGE_DAYS)


def main(apply: bool) -> dict:
    stats = {"archived_checked": 0, "candidates": 0, "too_old": 0, "dead_link": 0, "to_NEW": 0, "to_REVIEW": 0}
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, job_title, job_url, source, raw_description, required_tech_stack, fit_score, created_at "
            "FROM jobs WHERE status = 'ARCHIVED'"
        ).fetchall()
        stats["archived_checked"] = len(rows)
        for row in rows:
            stack = json.loads(row["required_tech_stack"] or "[]")
            verdict = relevance.classify(row["job_title"], stack, row["raw_description"] or "", row["fit_score"])
            target = TARGET_STATUS.get(verdict)
            if not target:
                continue
            stats["candidates"] += 1
            if not _is_recent(row["created_at"]):
                stats["too_old"] += 1
                continue
            if link_check.is_link_dead(row["job_url"]):
                stats["dead_link"] += 1
                continue
            stats[f"to_{target}"] += 1
            print(f"{'MOVE' if apply else 'would move'} job {row['id']} [{row['source']}] -> {target} "
                  f"fit={row['fit_score']}: {row['job_title'][:60]}")
            if apply:
                db.set_job_status(conn, row["id"], target)
                conn.commit()
    print(("APPLIED: " if apply else "DRY RUN (nothing written): ") + json.dumps(stats))
    return stats


if __name__ == "__main__":
    main(apply="--apply" in sys.argv[1:])
