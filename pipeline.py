"""Orchestrator: scrape every enabled source -> skip already-seen URLs ->
drop postings older than the 90-day window -> LLM parse & score -> best-
effort contact enrichment -> persist.

Safe to re-run on a schedule (daily cron / Task Scheduler): dedup is by
job_url, so a repeat run only ever adds genuinely new postings -- which is
exactly the "keep appending new jobs to the app" behavior that was asked
for. Run directly:

    python pipeline.py
"""
import json
import os
import sys
import time

import db
import enrichment
import link_check
import parser as llm_parser
import relevance
from config import (
    ALL_SEARCH_KEYWORDS, GA4_SEARCH_KEYWORDS, SOURCES, GREENHOUSE_BOARD_TOKENS, COMEET_COMPANY_UIDS,
    RSS_FEED_URLS, BASE_DIR,
)
from scrapers.base import RawJob, within_recency_window

SCRAPE_CACHE_PATH = BASE_DIR / "data" / "scrape_cache.json"

# Below this length a scraped snippet almost never contains the requirements
# section, so it's worth fetching the detail page (where that's cheap).
MIN_DESCRIPTION_CHARS = 300

# All enabled sources, in the order run_scrapers() walks them -- used only
# to report "step i/N" progress, not to change scraping behavior.
_ALL_SOURCE_KEYS = ["alljobs", "drushim", "jobmaster", "jobnet", "gotfriends",
                    "sqlink", "dialog", "secrethunter", "greenhouse", "comeet", "rss"]


def _log(msg: str):
    print(msg, flush=True)


def _detect_run_source() -> str:
    if os.getenv("GITHUB_ACTIONS"):
        return "github_actions"
    return "local"


def run_scrapers(progress_cb=None) -> list[RawJob]:
    """progress_cb(stage: str, current: int, total: int), called once per
    source as it starts, purely for UI/ETA reporting -- optional."""
    raw_jobs: list[RawJob] = []
    enabled_sources = [k for k in _ALL_SOURCE_KEYS if SOURCES.get(k, {}).get("enabled")]
    total = len(enabled_sources)
    done = 0

    def _tick(name: str):
        nonlocal done
        if progress_cb:
            progress_cb(f"סורק {name}...", done, total)
        done += 1

    if SOURCES["alljobs"]["enabled"]:
        from scrapers import alljobs
        _tick("alljobs")
        _log("[scrape] alljobs starting...")
        t0 = time.time()
        found = alljobs.scrape(ALL_SEARCH_KEYWORDS, tool_keywords=GA4_SEARCH_KEYWORDS)
        raw_jobs += found
        _log(f"[scrape] alljobs done: {len(found)} in {time.time()-t0:.1f}s")

    if SOURCES["drushim"]["enabled"]:
        from scrapers import drushim
        _tick("drushim")
        _log("[scrape] drushim starting...")
        t0 = time.time()
        found = drushim.scrape(ALL_SEARCH_KEYWORDS)
        raw_jobs += found
        _log(f"[scrape] drushim done: {len(found)} in {time.time()-t0:.1f}s")

    generic_sites = [k for k in ("jobmaster", "jobnet", "gotfriends", "sqlink", "dialog", "secrethunter")
                      if SOURCES.get(k, {}).get("enabled")]
    if generic_sites:
        from scrapers import generic_playwright
        for site in generic_sites:
            _tick(site)
            _log(f"[scrape] {site} starting...")
            t0 = time.time()
            found = generic_playwright.scrape_site(site)
            raw_jobs += found
            _log(f"[scrape] {site} done: {len(found)} in {time.time()-t0:.1f}s")

    if SOURCES["greenhouse"]["enabled"]:
        from scrapers import greenhouse
        _tick("greenhouse")
        _log("[scrape] greenhouse...")
        raw_jobs += greenhouse.scrape(GREENHOUSE_BOARD_TOKENS)

    if SOURCES["comeet"]["enabled"]:
        from scrapers import comeet
        _tick("comeet")
        _log("[scrape] comeet...")
        raw_jobs += comeet.scrape(COMEET_COMPANY_UIDS)

    if SOURCES["rss"]["enabled"]:
        from scrapers import rss_boards
        _tick("rss")
        _log("[scrape] rss...")
        raw_jobs += rss_boards.scrape(RSS_FEED_URLS)

    if progress_cb:
        progress_cb("סריקה הושלמה", total, total)
    return raw_jobs


def _save_scrape_cache(raw_jobs: list[RawJob]):
    data = [
        {"company_name": r.company_name, "job_title": r.job_title, "job_url": r.job_url,
         "source": r.source, "raw_description": r.raw_description, "posted_date": r.posted_date}
        for r in raw_jobs
    ]
    SCRAPE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    SCRAPE_CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _load_scrape_cache() -> list[RawJob]:
    data = json.loads(SCRAPE_CACHE_PATH.read_text(encoding="utf-8"))
    return [RawJob(**d) for d in data]


def _parse_gate_and_enrich(conn, *, job_id: int, company_id: int, job_title: str, source: str, description: str):
    """Shared by both 'brand new posting' and 'reprocess a pending backlog
    row' paths: LLM parse -> hard relevance gate -> enrichment. Returns one
    of 'parsed' | 'review' | 'parse_failed' | 'filtered_out' ('review' =
    near miss, stored with status REVIEW -- see relevance.classify).

    IMPORTANT (cost bug fixed 2026-07): a job that fails the relevance gate
    is a genuine, deterministic verdict on that job's actual content -- re-
    scoring it later would just spend another LLM call to reach the exact
    same answer. It's archived (hidden from the dashboard by the default
    status filter, per the "don't show it at all" requirement) rather than
    deleted, so job_exists() recognizes it next run and never re-pays for
    it. parse_failed is different -- that's a transient API/network error,
    not a verdict on the job, so it stays deleted to allow a real retry."""
    parsed = llm_parser.parse_job_safe(job_title, description, source)
    if not parsed:
        db.delete_job(conn, job_id)
        return "parse_failed"

    tech_stack = parsed.get("required_tech_stack", [])
    final_title = parsed.get("job_title") or job_title
    verdict = relevance.classify(final_title, tech_stack, description, parsed.get("fit_score", 0))
    if verdict == relevance.REJECT:
        db.update_job_enrichment(
            conn, job_id, required_tech_stack=tech_stack,
            seniority_level=parsed.get("seniority_level"), contact_email=None,
            contact_name=None, fit_score=parsed.get("fit_score", 0), language=parsed.get("language"),
        )
        db.set_job_status(conn, job_id, "ARCHIVED")
        return "filtered_out"

    db.finalize_job_core_fields(conn, job_id, company_name=parsed.get("company_name"), job_title=parsed.get("job_title"))
    email, confidence = enrichment.enrich_contact(description)
    if parsed.get("contact_email"):
        email, confidence = parsed["contact_email"], "confirmed"
    db.update_job_enrichment(
        conn, job_id,
        required_tech_stack=tech_stack,
        seniority_level=parsed.get("seniority_level"),
        contact_email=email,
        contact_name=parsed.get("contact_name"),
        fit_score=parsed.get("fit_score", 0),
        language=parsed.get("language"),
    )
    if email:
        db.update_company_contact(conn, company_id, email, confidence)
    if verdict == relevance.REVIEW:
        db.set_job_status(conn, job_id, "REVIEW")
        return "review"
    return "parsed"


def process_new_job(conn, raw: RawJob):
    if not within_recency_window(raw.posted_date):
        return "skipped_too_old"

    company_id = db.get_or_create_company(conn, raw.company_name)
    job_id = db.insert_job(
        conn,
        company_id=company_id,
        job_title=raw.job_title,
        job_url=raw.job_url,
        source=raw.source,
        raw_description=raw.raw_description,
        posted_date=raw.posted_date,
    )

    # Browser-based detail fetches (drushim etc.) stay lazy -- a fresh
    # headless-browser launch per job is slow and can hang an unattended
    # batch run (see description_fetch.py). AllJobs is the exception: its
    # search cards carry NO description at all (raw_description is empty),
    # so the gate had nothing to judge, and its detail page is a plain
    # requests fetch (~1s, no browser), confirmed 2026-12 to return the
    # requirements text.
    description = raw.raw_description or ""
    if raw.source == "alljobs" and len(description) < MIN_DESCRIPTION_CHARS:
        from scrapers import alljobs
        fuller = alljobs.fetch_full_description(raw.job_url)
        if len(fuller) > len(description):
            description = fuller
            db.update_raw_description(conn, job_id, description)

    return _parse_gate_and_enrich(
        conn, job_id=job_id, company_id=company_id,
        job_title=raw.job_title, source=raw.source, description=description,
    )


def sweep_expired_links() -> int:
    """Re-checks every job currently shown on the dashboard against its
    source URL and archives any that the source site has since taken down
    (filled/expired) -- see link_check.py for why this is needed."""
    with db.get_conn() as conn:
        dead_ids = link_check.find_dead_job_ids(conn)
        for job_id in dead_ids:
            db.set_job_status(conn, job_id, "ARCHIVED")
            conn.commit()
    if dead_ids:
        _log(f"[pipeline] archived {len(dead_ids)} expired job link(s): {dead_ids}")
    return len(dead_ids)


def reprocess_pending(conn) -> dict:
    """One-time-per-backlog catch-up: score/gate any jobs that were
    inserted before an API key was available (fit_score IS NULL), so a
    demo seed done without a key gets properly filtered once a key exists."""
    pending = conn.execute(
        "SELECT id, company_id, job_title, job_url, source, raw_description FROM jobs WHERE fit_score IS NULL"
    ).fetchall()
    stats = {}
    for row in pending:
        result = _parse_gate_and_enrich(
            conn, job_id=row["id"], company_id=row["company_id"],
            job_title=row["job_title"], source=row["source"], description=row["raw_description"] or "",
        )
        stats[result] = stats.get(result, 0) + 1
        # Commit per-job, not once at the end -- this run can take many
        # minutes (each Playwright description fetch + LLM call adds up),
        # and a single multi-minute transaction would both lose all
        # progress on a crash/interrupt and lock out the dashboard/other
        # writers for the entire duration.
        conn.commit()
        print(f"[reprocess] job {row['id']}: {result} ({sum(stats.values())}/{len(pending)})")
        time.sleep(0.2)
    return stats


def parse_new_jobs(raw_jobs: list[RawJob], progress_cb=None) -> dict:
    """progress_cb(stage: str, current: int, total: int) -- optional, called
    once per new (non-duplicate) job for UI/ETA reporting. `total` is an
    estimate (len(raw_jobs)) since duplicates are only known once checked."""
    stats = {"new": 0, "duplicate": 0, "skipped_too_old": 0, "parsed": 0, "review": 0, "parse_failed": 0, "filtered_out": 0}
    total = len(raw_jobs)
    with db.get_conn() as conn:
        for i, raw in enumerate(raw_jobs):
            if progress_cb:
                progress_cb(f"מדרג: {raw.company_name}", i, total)
            if not raw.job_url:
                continue
            if db.job_exists(conn, raw.job_url):
                stats["duplicate"] += 1
                continue
            stats["new"] += 1
            result = process_new_job(conn, raw)
            stats[result] = stats.get(result, 0) + 1
            conn.commit()  # per-job commit -- see reprocess_pending for why
            _log(f"[pipeline] {raw.company_name} / {raw.job_title[:50]}: {result}")
            time.sleep(0.2)  # gentle pacing against the LLM API
    if progress_cb:
        progress_cb("דירוג הושלם", total, total)
    return stats


def main(progress_cb=None, source: str | None = None):
    """Modes (useful for debugging a slow/stuck phase in isolation):
      python pipeline.py                 -- full run (scrape + parse)
      python pipeline.py --scrape-only    -- scrape all sources, cache to disk, exit
      python pipeline.py --parse-only     -- parse/gate/store from the cached scrape

    progress_cb(stage, current, total) is optional -- passed through to the
    scrape and parse phases so a caller (e.g. the dashboard's "run now"
    button) can show a live progress bar / ETA. source identifies who
    triggered this run ('local' | 'github_actions' | 'button') for the
    shared pipeline_runs history; auto-detected from the environment if
    not given explicitly.
    """
    db.init_db()
    args = sys.argv[1:]
    run_source = source or _detect_run_source()

    with db.get_conn() as conn:
        run_id = db.start_pipeline_run(conn, run_source)

    archived_count = sweep_expired_links()
    if archived_count:
        _log(f"[pipeline] {archived_count} previously-shown job(s) were removed from the source site and archived")

    if "--parse-only" not in args:
        with db.get_conn() as conn:
            backlog_stats = reprocess_pending(conn)
        if backlog_stats:
            _log(f"[pipeline] reprocessed pending backlog: {backlog_stats}")

    if "--parse-only" in args:
        raw_jobs = _load_scrape_cache()
        _log(f"[pipeline] loaded {len(raw_jobs)} cached raw postings")
    else:
        raw_jobs = run_scrapers(progress_cb=progress_cb)
        _log(f"[pipeline] {len(raw_jobs)} raw postings discovered across all sources")
        _save_scrape_cache(raw_jobs)
        if "--scrape-only" in args:
            _log(f"[pipeline] scrape-only mode: cached to {SCRAPE_CACHE_PATH}, exiting")
            with db.get_conn() as conn:
                db.finish_pipeline_run(conn, run_id, {"mode": "scrape-only", "raw_count": len(raw_jobs)})
            return

    stats = parse_new_jobs(raw_jobs, progress_cb=progress_cb)
    with db.get_conn() as conn:
        db.finish_pipeline_run(conn, run_id, stats)
    _log(f"[pipeline] done: {stats}")
    return stats


if __name__ == "__main__":
    main()
    sys.exit(0)
