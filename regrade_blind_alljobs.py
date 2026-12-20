"""One-off (2026-12): re-grade AllJobs jobs that were graded "blind".

Until 2026-12 AllJobs postings were graded on an EMPTY description (the
search card carries none), so real analyst roles got fit ~35 and a thin
stack, and were archived. This re-grades those jobs once, now with the full
description, under the current relevance rule.

Picks jobs that are: source alljobs, ARCHIVED, stored description < 300
chars, first seen within MAX_JOB_AGE_DAYS, link not dead (404/410).

    python regrade_blind_alljobs.py            # dry run: lists jobs, no LLM call, no writes
    python regrade_blind_alljobs.py --apply    # one Haiku call per job, updates the DB
"""
import sys
from datetime import datetime, timedelta, timezone

import db
import link_check
import pipeline
from config import MAX_JOB_AGE_DAYS
from scrapers import alljobs

MIN_CHARS = pipeline.MIN_DESCRIPTION_CHARS


def main(apply: bool) -> dict:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=MAX_JOB_AGE_DAYS)).isoformat()
    stats: dict[str, int] = {"candidates": 0, "dead_link": 0, "no_description": 0}
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, company_id, job_title, job_url, raw_description FROM jobs "
            "WHERE source = 'alljobs' AND status = 'ARCHIVED' AND created_at >= ?",
            (cutoff,),
        ).fetchall()
        rows = [r for r in rows if len(r["raw_description"] or "") < MIN_CHARS]
        stats["candidates"] = len(rows)
        for row in rows:
            if link_check.is_link_dead(row["job_url"]):
                stats["dead_link"] += 1
                continue
            description = alljobs.fetch_full_description(row["job_url"])
            if len(description) < MIN_CHARS:
                stats["no_description"] += 1
                continue
            if not apply:
                print(f"would re-grade job {row['id']}: {row['job_title'][:60]}")
                stats["would_regrade"] = stats.get("would_regrade", 0) + 1
                continue
            db.update_raw_description(conn, row["id"], description)
            # _parse_gate_and_enrich only sets a status for REVIEW/ARCHIVED and
            # leaves a PASS job's existing status, so reset to NEW first.
            db.set_job_status(conn, row["id"], "NEW")
            result = pipeline._parse_gate_and_enrich(
                conn, job_id=row["id"], company_id=row["company_id"],
                job_title=row["job_title"], source="alljobs", description=description,
            )
            conn.commit()
            stats[result] = stats.get(result, 0) + 1
            print(f"job {row['id']}: {result} -- {row['job_title'][:60]}")
    print(("APPLIED: " if apply else "DRY RUN (no LLM calls, nothing written): ") + str(stats))
    return stats


if __name__ == "__main__":
    main(apply="--apply" in sys.argv[1:])
