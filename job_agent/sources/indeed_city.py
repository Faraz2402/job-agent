"""Get the city for Indeed jobs.

For India, Indeed often leaves `location.city` blank but still sends a display
address ("Bengaluru, Karnataka"). JobSpy does not ask for that address, so this
adds it to JobSpy's query and fills the city from it.

It changes JobSpy internals. If they move, or Indeed rejects the extra field,
searching carries on exactly as before."""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)

MAX_PROBES = 3  # empty searches re-tried without the extra field, per run
_original: tuple | None = None


def city_from(formatted: str) -> str:
    """The part before the state: "Area, City, State" -> "City". "" if unsure."""
    parts = [p.strip() for p in (formatted or "").split(",") if p.strip()]
    if parts and parts[-1].lower() == "india":
        parts.pop()
    if len(parts) < 2:
        return ""
    return parts[-2].split(" in ")[-1]


def apply() -> None:
    global _original
    if _original:
        return
    try:
        import jobspy.indeed as indeed

        query = indeed.job_search_query
        scrape, process = indeed.Indeed.scrape, indeed.Indeed._process_job
        patched = query.replace("city\n", "city\n formatted {{ long }}\n", 1)
        if patched == query:
            raise ValueError("location block not found in the query")
    except Exception as e:  # JobSpy changed: keep its normal behaviour
        log.warning("Indeed city fix not applied: %s", e)
        return
    state = {"probes": 0, "confirmed": False}

    def scrape_with_fallback(self, scraper_input):
        jobs = scrape(self, scraper_input)
        if jobs:
            state["confirmed"] = state["confirmed"] or indeed.job_search_query == patched
        elif (indeed.job_search_query == patched and not state["confirmed"]
              and state["probes"] < MAX_PROBES):
            state["probes"] += 1
            indeed.job_search_query = query
            jobs = scrape(self, scraper_input)
            if jobs:
                log.warning("Indeed rejected the city field; continuing without it")
            else:  # the search was simply empty
                indeed.job_search_query = patched
        return jobs

    def process_with_city(self, raw):
        try:
            loc = raw.get("location") or {}
            city = city_from((loc.get("formatted") or {}).get("long", ""))
            if city and not loc.get("city"):
                raw = {**raw, "location": {**loc, "city": city}}
        except Exception as e:  # never lose a job over its city
            log.warning("could not read the Indeed city: %s", e)
        return process(self, raw)

    indeed.job_search_query = patched
    indeed.Indeed.scrape = scrape_with_fallback
    indeed.Indeed._process_job = process_with_city
    _original = (indeed, query, scrape, process)


def remove() -> None:
    global _original
    if _original:
        indeed, query, scrape, process = _original
        indeed.job_search_query = query
        indeed.Indeed.scrape = scrape
        indeed.Indeed._process_job = process
        _original = None
