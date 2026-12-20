"""Post-parse relevance gate (see config.py for the why and the history).
Applied after LLM extraction, using the LLM's cleaned-up required_tech_stack
plus the description, so it works the same whether the source posting was
Hebrew, English, or mixed.

Rule (revised 2026-12, per Gadi): GA4 is no longer required. A job needs
the data stack (SQL/BigQuery/Looker/Tableau/Power BI/Python) -- title alone
is never enough -- and then:
  PASS   (main list): GA4 also present, or fit_score >= MAIN_MIN_FIT_SCORE
  REVIEW (hidden):    fit_score >= REVIEW_MIN_FIT_SCORE
  REJECT (archived):  otherwise"""
from config import GA4_FAMILY_TERMS, MAIN_MIN_FIT_SCORE, REVIEW_MIN_FIT_SCORE, SECONDARY_STACK_TERMS

PASS = "pass"
REVIEW = "review"
REJECT = "reject"


def _contains_any(haystack: str, terms: list[str]) -> bool:
    haystack = haystack.lower()
    return any(term in haystack for term in terms)


def _stack_flags(required_tech_stack: list[str], raw_description: str) -> tuple[bool, bool]:
    stack_text = " ".join(required_tech_stack or []).lower()
    combined = f"{stack_text} {raw_description or ''}".lower()
    return _contains_any(combined, GA4_FAMILY_TERMS), _contains_any(combined, SECONDARY_STACK_TERMS)


def passes_hard_filter(job_title: str, required_tech_stack: list[str], raw_description: str = "") -> bool:
    """The strict GA4 + data-stack match (the ideal profile). Kept for
    callers that want the original definition; classify() is the gate."""
    has_ga4, has_secondary = _stack_flags(required_tech_stack, raw_description)
    return has_ga4 and has_secondary


def classify(job_title: str, required_tech_stack: list[str], raw_description: str = "",
             fit_score: int | None = None) -> str:
    has_ga4, has_secondary = _stack_flags(required_tech_stack, raw_description)
    if not has_secondary:
        return REJECT
    fit = fit_score or 0
    if has_ga4 or fit >= MAIN_MIN_FIT_SCORE:
        return PASS
    if fit >= REVIEW_MIN_FIT_SCORE:
        return REVIEW
    return REJECT
