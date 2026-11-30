"""LinkedIn jobs via an Apify actor.

GitHub's servers are blocked by LinkedIn (HTTP 429 every day), so LinkedIn
is fetched through Apify instead. One call per (title, location). A failed
call is logged and skipped; it never stops the run."""
from __future__ import annotations

import logging
import re
import time

from ..models import Job

log = logging.getLogger(__name__)

API = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"


def _job_id(url: str) -> str:
    m = re.search(r"(\d{8,})(?:[/?#]|$)", url or "")
    return m.group(1) if m else ""


def _to_job(item: dict) -> Job | None:
    title = str(item.get("title") or "").strip()
    if not title:
        return None
    jid = _job_id(str(item.get("url") or "")) or str(item.get("id") or "")
    url = f"https://www.linkedin.com/jobs/view/{jid}" if jid else str(item.get("url") or "")
    apply_url = str(item.get("applyUrl") or "").strip()
    work = str(item.get("workType") or "").lower()
    loc = str(item.get("location") or "")
    return Job(
        source="linkedin",
        company=str(item.get("companyName") or "").strip(),
        title=title, location=loc, url=url,
        apply_url=apply_url if apply_url and apply_url != url else "",
        description=str(item.get("description") or "").strip(),
        posted=str(item.get("postedDate") or item.get("postedTimeAgo") or ""),
        remote="remote" in work or "remote" in loc.lower(),
    )


def search(session, token: str, queries, locations, *, actor="valig~linkedin-jobs-scraper",
           limit=25, pause=1.0, timeout=150, errors=None, stats=None) -> list[Job]:
    """datePosted r86400 = last 24 hours."""
    jobs: list[Job] = []
    ok = failed = found = 0
    for q in queries:
        for loc in locations:
            body = {"keywords": q, "location": loc, "datePosted": "r86400", "limit": limit}
            try:
                r = session.post(API.format(actor=actor), params={"token": token},
                                 json=body, timeout=timeout)
                if r.status_code not in (200, 201):
                    raise RuntimeError(f"HTTP {r.status_code}")
                items = r.json()
                if not isinstance(items, list):
                    raise RuntimeError("unexpected response")
            except Exception as e:
                failed += 1
                msg = f"apify linkedin '{q}' @ {loc}: {type(e).__name__}: {str(e)[:100]}"
                log.warning(msg)
                if errors is not None:
                    errors.append(msg)
                time.sleep(pause)
                continue
            ok += 1
            for it in items:
                j = _to_job(it)
                if j:
                    jobs.append(j)
            found += len(items)
            time.sleep(pause)
    log.info("apify linkedin: %d ok, %d failed, %d jobs", ok, failed, found)
    if stats is not None:
        stats["linkedin"] = {"ok": ok, "blocked": 0, "failed": failed, "jobs": found, "via": "apify"}
    return jobs
