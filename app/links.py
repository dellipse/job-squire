"""Where a job's "view" link should point."""
from urllib.parse import urlencode

# Sources whose links Cloudflare often blocks when opened directly.
_BLOCKED_SOURCES = {"jooble"}


def search_url(job):
    """A Jooble search that finds the posting, or "" when the job's own link is fine."""
    if (job.source or "").lower() not in _BLOCKED_SOURCES:
        return ""
    words = " ".join(w for w in (job.title, job.company) if w)
    params = {"ukw": words, "rgns": job.location or ""}
    return "https://jooble.org/SearchResult?" + urlencode({k: v for k, v in params.items() if v})
