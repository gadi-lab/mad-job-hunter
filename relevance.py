"""Hard post-parse relevance gate (see config.py for the why). Applied
after LLM extraction, using the LLM's cleaned-up required_tech_stack so it
works the same whether the source posting was Hebrew, English, or mixed --
unlike a raw-text keyword search, the LLM has already normalized tool names
like 'BQ' -> 'BigQuery', 'GA' -> 'GA4', etc.

Rule (revised 2026-07, per explicit user correction): title alone is never
sufficient. GA4(-family) must actually be required, AND at least one of
BigQuery/Looker Studio/SQL must also be required. GA4+BigQuery is the ideal
match (see parser.py's fit_score), but GA4+Looker or GA4+SQL also pass.

Near-miss tier (2026-12): a job that fails only the GA4 half of the rule,
but has the secondary stack and fit_score >= REVIEW_MIN_FIT_SCORE, is
classified 'review' instead of 'reject' -- see config.py."""
from config import GA4_FAMILY_TERMS, REVIEW_MIN_FIT_SCORE, SECONDARY_STACK_TERMS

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
    has_ga4, has_secondary = _stack_flags(required_tech_stack, raw_description)
    return has_ga4 and has_secondary


def classify(job_title: str, required_tech_stack: list[str], raw_description: str = "",
             fit_score: int | None = None) -> str:
    """Returns PASS (main list), REVIEW (near miss: no GA4, but secondary
    stack + decent fit) or REJECT (archived)."""
    has_ga4, has_secondary = _stack_flags(required_tech_stack, raw_description)
    if has_ga4 and has_secondary:
        return PASS
    if has_secondary and (fit_score or 0) >= REVIEW_MIN_FIT_SCORE:
        return REVIEW
    return REJECT
