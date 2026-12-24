"""Where a job's "view" link should point."""
from urllib.parse import urlencode

# Sources whose links Cloudflare often blocks when opened directly.
_BLOCKED_SOURCES = {"jooble"}


def search_url(job):
    """A web search for the posting, or "" when the job's own link is fine."""
    if (job.source or "").lower() not in _BLOCKED_SOURCES:
        return ""
    company = (job.company or "").replace('"', "").strip()
    terms = [f'"{company}"' if company else "", job.title or "", job.location or ""]
    return "https://www.google.com/search?" + urlencode({"q": " ".join(t for t in terms if t)})
