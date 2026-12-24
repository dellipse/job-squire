# Copyright (C) 2026 D. Brandmeyer
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
"""Job-search provider adapters.

Each adapter turns a provider's API response into a list of normalized dicts:

    {
      "external_id": str,      # provider's stable id (used for dedup)
      "source": str,           # provider key, e.g. "adzuna"
      "title": str,
      "company": str,
      "location": str,
      "url": str,
      "salary": str,           # display string, may be ""
      "description": str,      # short snippet, may be ""
      "date_posted": str|None, # YYYY-MM-DD if known
    }

Adding a provider: add an entry to PROVIDERS and a `search_*` function, then map it
in `search_provider`.
"""
import html
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone

import requests

from . import watchlist
from .employment import conflicts, employment_type

TIMEOUT = 20
# 503 is intentionally excluded: Adzuna's 503 is a CDN-level outage that lasts
# minutes, not milliseconds. Fast-failing lets search.py put the provider in
# cooldown so the next scheduled run skips it instead of blocking here.
RETRY_CODES = {429, 502, 504}

# Adzuna's API is scoped per-country by URL path segment (e.g. /v1/api/jobs/gb/).
# This is the full set it supports as of this writing — see developer.adzuna.com.
# cfg["country"] outside this set is a valid ISO code for other purposes
# (location-validation strictness, Google Jobs' broader "gl" param) but Adzuna
# itself can't be called with it, so search_provider() checks against this set
# before making a request rather than letting every run fail against Adzuna.
ADZUNA_COUNTRIES = {
    "at", "au", "be", "br", "ca", "ch", "de", "es", "fr", "gb",
    "in", "it", "mx", "nl", "nz", "pl", "sg", "us", "za",
}
RETRIES = 3  # total attempts (was effectively 1 retry; now retries twice)
BACKOFF = 2  # seconds, doubled each attempt (stays well under a minute)
# Pause between consecutive API calls to stay under providers' per-minute limits.
# A small random jitter is added on top. Configurable via env.
THROTTLE_SECONDS = float(os.environ.get("SEARCH_THROTTLE_SECONDS", "60"))


def _request(method, url, **kwargs):
    """HTTP call with retry/backoff (plus jitter) on transient errors.

    503 is not retried here — it signals a provider outage lasting minutes, not
    milliseconds. search.py catches it and puts the provider in cooldown instead.
    """
    last = None
    for attempt in range(RETRIES):
        try:
            r = requests.request(method, url, timeout=TIMEOUT, **kwargs)
        except requests.RequestException:
            # Network-level transient failure (connection reset, timeout): back
            # off and retry, or re-raise on the final attempt.
            if attempt < RETRIES - 1:
                time.sleep(BACKOFF * (2 ** attempt) + random.uniform(0, 1))
                continue
            raise
        if r.status_code not in RETRY_CODES:
            r.raise_for_status()
            return r
        last = r
        if attempt < RETRIES - 1:
            time.sleep(BACKOFF * (2 ** attempt) + random.uniform(0, 1))
    last.raise_for_status()  # exhausted retries; raise the last transient error
    return last


# Boards that return remote-only listings and ignore location/radius entirely.
# Skipped by search runs when SearchConfig.include_remote is off.
REMOTE_ONLY_PROVIDERS = {"jobicy", "himalayas"}

# UI metadata: what each provider needs and where to sign up.
# The Muse and Jobicy are listed first since neither requires an API key —
# they're the two sources a new install can search with immediately.
PROVIDERS = {
    "themuse": {
        "label": "The Muse",
        "signup_url": "https://www.themuse.com/developers/api/v2",
        "note": "Currently blocked: The Muse's bot protection rejects automated requests, "
                "so this source may return nothing. Filters by location; titles matched on this end.",
        "fields": [
            {"name": "api_key", "label": "API Key", "secret": True, "required": False},
        ],
    },
    "jobicy": {
        "label": "Jobicy",
        "signup_url": "https://jobicy.com/",
        "note": "No API key required. Free public JSON API. "
                "Limitation: remote jobs only — location and radius settings are ignored. "
                "Best as a supplement for candidates open to remote work. New postings appear "
                "a few hours late.",
        "fields": [],
    },
    "himalayas": {
        "label": "Himalayas",
        "signup_url": "https://himalayas.app/api",
        "note": "No API key required; a free key raises the rate limit. Remote jobs only, "
                "in many professions — location and radius settings are ignored.",
        "fields": [
            {"name": "api_key", "label": "API Key", "secret": True, "required": False},
        ],
    },
    "jsearch": {
        "label": "JSearch (OpenWeb Ninja)",
        "signup_url": "https://app.openwebninja.com/signup",
        "note": "Free tier: 200 requests/month, hard limit, no card. Keyword and location search "
                "across many boards. One request per title per run, so 3 titles once each "
                "weekday is about 66 a month.",
        # Applied when "Max runs/day" is blank, to protect the monthly quota.
        "default_max_runs": 1,
        "fields": [
            {"name": "api_key", "label": "API Key", "secret": True, "required": True},
            {"name": "max_runs_per_day", "label": "Max runs/day",
             "secret": False, "required": False, "input_type": "number", "placeholder": "1"},
            {"name": "max_titles_per_run", "label": "Max titles/run",
             "secret": False, "required": False, "input_type": "number", "placeholder": ""},
        ],
    },
    "watchlist": {
        "label": "Company watchlist",
        "signup_url": "",
        "note": "Openings from the employers ticked under Company watchlist below, read from "
                "their own careers systems.",
        "fields": [],
    },
    "googlejobs": {
        "label": "Google Jobs (SerpApi)",
        "signup_url": "https://serpapi.com/users/sign_up",
        "note": "Free tier: 250 searches/month. Register at serpapi.com. "
                "Aggregates listings from Indeed, LinkedIn, Workday, and hundreds "
                "of other boards — broadest cross-board coverage available. "
                "Each page of 10 results costs 1 credit (~3 credits per title per run). "
                "Use the limits below to stay within your monthly quota.",
        "fields": [
            {"name": "api_key", "label": "API Key", "secret": True, "required": True},
            {"name": "max_runs_per_day", "label": "Max runs/day",
             "secret": False, "required": False, "input_type": "number", "placeholder": "1"},
            {"name": "max_titles_per_run", "label": "Max titles/run",
             "secret": False, "required": False, "input_type": "number", "placeholder": ""},
        ],
    },
    "adzuna": {
        "label": "Adzuna",
        "signup_url": "https://developer.adzuna.com/",
        "note": "May be paid: personal use quoted at £8/month (Dec 2026); check your plan. "
                "Broad aggregator, keyword + radius search.",
        "fields": [
            {"name": "app_id", "label": "App ID", "secret": False, "required": True},
            {"name": "app_key", "label": "App Key", "secret": True, "required": True},
        ],
    },
    "jooble": {
        "label": "Jooble",
        "signup_url": "https://jooble.org/api/about",
        "note": "Free API key by email, limited to 100 requests a day. US listings only with "
                "a jooble.org key. Keyword + location.",
        "fields": [
            {"name": "key", "label": "API Key", "secret": True, "required": True},
        ],
    },
    "usajobs": {
        "label": "USAJOBS (federal)",
        "signup_url": "https://developer.usajobs.gov/APIRequest/",
        "note": "Free. Federal jobs only. Useful for government-adjacent roles nationwide.",
        "fields": [
            {"name": "email", "label": "Registered email", "secret": False, "required": True},
            {"name": "api_key", "label": "Authorization Key", "secret": True, "required": True},
        ],
    },
}


def _clean(text, limit=5000):
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _fmt_money(lo, hi):
    def f(v):
        try:
            n = float(v)
            if n < 1000 and n != int(n):  # hourly rates keep their cents
                return f"${n:,.2f}"
            return f"${int(n):,}"
        except (TypeError, ValueError):
            return None
    a, b = f(lo), f(hi)
    if a and b and a != b:
        return f"{a} - {b}"
    return a or b or ""


def _salary_text(lo, hi, currency=None, period=None):
    """Format a pay range, keeping non-USD and non-yearly pay honest."""
    text = _fmt_money(lo, hi)
    if not text:
        return ""
    currency = (currency or "USD").upper()
    if currency != "USD":
        text = f"{currency} {text.replace('$', '')}"
    period = (period or "yearly").lower()
    if period not in ("yearly", "annual", "year"):
        text = f"{text} ({period})"
    return text


def _from_unix(value):
    try:
        return datetime.fromtimestamp(float(value), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _iso_date(value):
    """Parse any ISO-8601-ish date string and return 'YYYY-MM-DD', or None."""
    if not value:
        return None
    value = str(value).strip()
    # Fast path: already just a date.
    if len(value) == 10 and value[4:5] == "-" and value[7:8] == "-":
        return value
    # Try common datetime formats in descending specificity.
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(value[:len(fmt)], fmt).strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            continue
    # Last resort: first 10 chars if they look date-shaped.
    if len(value) >= 10 and value[4:5] == "-" and value[7:8] == "-":
        return value[:10]
    return None


# --------------------------------------------------------------------------
def _km(miles):
    return round(float(miles) * 1.60934)


# Jooble takes kilometres, and only these values.
_JOOBLE_RADII_KM = (0, 4, 8, 16, 26, 40, 80)


def _jooble_radius(miles):
    """Smallest allowed radius covering `miles`, capped at the largest."""
    # round() so 5 miles (8.05 km) maps to 8, not 16.
    km = _km(miles)
    return str(next((r for r in _JOOBLE_RADII_KM if r >= km), _JOOBLE_RADII_KM[-1]))


def _with_schedule(title, cfg):
    """Add "part time" to a text query, for boards with no schedule filter."""
    if cfg.get("employment_preference") != "part" or re.search(r"part[\s-]?time", title, re.I):
        return title
    return f"{title} part time"


def search_adzuna(creds, title, cfg):
    country = (cfg.get("country") or "us").lower()
    params = {
        "app_id": creds.get("app_id", ""),
        "app_key": creds.get("app_key", ""),
        "what": title,
        "where": cfg["location"],
        "distance": _km(cfg["radius_miles"]),  # Adzuna takes kilometres
        "results_per_page": cfg["results_per_query"],
        "max_days_old": cfg["max_age_days"],
        "content-type": "application/json",
    }
    preference = cfg.get("employment_preference") or "any"
    if preference != "any":
        params[f"{preference}_time"] = 1
    # salary_min is a yearly figure, which would hide most part-time work.
    if cfg.get("min_salary") and preference != "part":
        params["salary_min"] = cfg["min_salary"]
    r = _request("GET", f"https://api.adzuna.com/v1/api/jobs/{country}/search/1",
                 params=params)
    out = []
    for j in r.json().get("results", []):
        out.append({
            "external_id": str(j.get("id", "")),
            "source": "adzuna",
            "title": j.get("title", ""),
            "company": (j.get("company") or {}).get("display_name", ""),
            "location": (j.get("location") or {}).get("display_name", ""),
            "url": j.get("redirect_url", ""),
            "salary": _fmt_money(j.get("salary_min"), j.get("salary_max")),
            "employment_type": j.get("contract_time") or j.get("contract_type"),
            "description": _clean(j.get("description")),
            "date_posted": _iso_date(j.get("created")),
        })
    return out


def search_jooble(creds, title, cfg):
    url = f"https://jooble.org/api/{creds.get('key', '')}"
    payload = {"keywords": _with_schedule(title, cfg), "location": cfg["location"],
               "radius": _jooble_radius(cfg["radius_miles"])}
    r = _request("POST", url, json=payload)
    out = []
    for j in r.json().get("jobs", []):
        out.append({
            "external_id": str(j.get("id", "")) or j.get("link", ""),
            "source": "jooble",
            "title": j.get("title", ""),
            "company": j.get("company", ""),
            "location": j.get("location", ""),
            "url": j.get("link", ""),
            "salary": j.get("salary", "") or "",
            "employment_type": j.get("type"),
            "description": _clean(j.get("snippet")),
            "date_posted": _iso_date(j.get("updated")),
        })
    return out


_USAJOBS_PERIODS = {
    "pa": "yearly", "per year": "yearly", "ph": "per hour", "pd": "per day",
    "pm": "per month", "bw": "biweekly", "wc": "without compensation",
}


def _usajobs_period(rem):
    raw = (rem.get("Description") or rem.get("RateIntervalCode") or "").strip()
    return _USAJOBS_PERIODS.get(raw.lower(), raw.lower())


def search_usajobs(creds, title, cfg):
    headers = {
        "Host": "data.usajobs.gov",
        # USAJOBS requires the User-Agent to be the email registered with the key.
        "User-Agent": creds.get("email", ""),
        "Authorization-Key": creds.get("api_key", ""),
    }
    params = {
        "Keyword": title,
        "LocationName": cfg["location"],
        "Radius": cfg["radius_miles"],
        "ResultsPerPage": cfg["results_per_query"],
    }
    schedule = {"full": 1, "part": 2}.get(cfg.get("employment_preference"))
    if schedule:
        params["PositionScheduleTypeCode"] = schedule
    r = _request("GET", "https://data.usajobs.gov/api/search",
                 headers=headers, params=params)
    items = r.json().get("SearchResult", {}).get("SearchResultItems", [])
    out = []
    for it in items:
        d = it.get("MatchedObjectDescriptor", {})
        rem = (d.get("PositionRemuneration") or [{}])[0]
        out.append({
            "external_id": str(d.get("PositionID", "")),
            "source": "usajobs",
            "title": d.get("PositionTitle", ""),
            "company": d.get("OrganizationName", ""),
            "location": d.get("PositionLocationDisplay", ""),
            "url": d.get("PositionURI", ""),
            "salary": _salary_text(rem.get("MinimumRange"), rem.get("MaximumRange"),
                                   period=_usajobs_period(rem)),
            "employment_type": [x.get("Name") for x in d.get("PositionSchedule") or []],
            "description": _clean(d.get("QualificationSummary") or d.get("UserArea", {})
                                  .get("Details", {}).get("JobSummary")),
            "date_posted": _iso_date(d.get("PublicationStartDate")),
        })
    return out


def search_themuse(creds, titles, cfg):
    """The Muse has no keyword param, so fetch by location and filter titles here."""
    out = []
    needles = [t.lower() for t in titles]
    for page in range(1, 3):  # two pages is plenty for one metro
        params = {"location": cfg["location"], "page": page}
        if creds.get("api_key"):
            params["api_key"] = creds["api_key"]
        r = _request("GET", "https://www.themuse.com/api/public/jobs",
                     params=params)
        body = r.json()
        for j in body.get("results", []):
            name = (j.get("name") or "")
            if needles and not any(n in name.lower() for n in needles):
                continue
            locs = ", ".join(loc.get("name", "") for loc in j.get("locations", []))
            out.append({
                "external_id": str(j.get("id", "")),
                "source": "themuse",
                "title": name,
                "company": (j.get("company") or {}).get("name", ""),
                "location": locs,
                "url": (j.get("refs") or {}).get("landing_page", ""),
                "salary": "",
                "description": _clean(j.get("contents")),
                "date_posted": _iso_date(j.get("publication_date")),
            })
        if page >= body.get("page_count", 1):
            break
    return out


def _parse_relative_date(posted_at):
    """Convert SerpApi's relative 'posted_at' string to 'YYYY-MM-DD', or None.

    Google Jobs returns strings like '3 days ago', '22 hours ago', 'yesterday',
    'Today', '2 weeks ago' rather than structured dates.
    """
    if not posted_at:
        return None
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    now = _dt.now(_tz.utc)
    s = posted_at.lower().strip()
    if any(w in s for w in ("today", "just now", "hour", "minute")):
        return now.strftime("%Y-%m-%d")
    if "yesterday" in s:
        return (now - _td(days=1)).strftime("%Y-%m-%d")
    m = re.search(r"(\d+)\s+day", s)
    if m:
        return (now - _td(days=int(m.group(1)))).strftime("%Y-%m-%d")
    m = re.search(r"(\d+)\s+week", s)
    if m:
        return (now - _td(weeks=int(m.group(1)))).strftime("%Y-%m-%d")
    m = re.search(r"(\d+)\s+month", s)
    if m:
        return (now - _td(days=int(m.group(1)) * 30)).strftime("%Y-%m-%d")
    return None


def search_googlejobs(creds, title, cfg):
    """Search Google Jobs via SerpApi (API key required).

    SerpApi returns 10 results per page; we paginate with next_page_token until
    we have enough results or run out of pages.  Each page costs 1 SerpApi credit,
    so we cap at ceil(results_per_query / 10) pages.

    Date filtering: Google Jobs does not expose a structured date parameter.  We
    append a natural-language date phrase to the query based on max_age_days, which
    Google's Jobs index honours as a recency filter.
    """
    api_key = creds.get("api_key", "")
    location = cfg["location"]
    # SerpApi's lrad is in kilometres; convert from miles (hint only, not strict).
    radius_km = round(cfg.get("radius_miles", 25) * 1.60934)
    max_age = cfg.get("max_age_days", 14)
    limit = min(cfg.get("results_per_query", 25), 100)
    max_pages = max(1, -(-limit // 10))  # ceil division

    # Append a recency phrase so Google filters results server-side.
    if max_age <= 1:
        date_phrase = " since yesterday"
    elif max_age <= 3:
        date_phrase = " in the last 3 days"
    elif max_age <= 7:
        date_phrase = " in the last week"
    else:
        date_phrase = ""

    params = {
        "engine": "google_jobs",
        "q": f"{_with_schedule(title, cfg)}{date_phrase}",
        "location": location,
        "gl": (cfg.get("country") or "us").lower(),
        "hl": "en",
        "lrad": radius_km,
        "api_key": api_key,
    }

    out = []
    for page in range(max_pages):
        r = _request("GET", "https://serpapi.com/search", params=params)
        data = r.json()
        for job in data.get("jobs_results", []):
            ext = job.get("detected_extensions") or {}
            apply_opts = job.get("apply_options") or []
            # Prefer the first direct apply link; fall back to the Google share URL.
            url = apply_opts[0].get("link", "") if apply_opts else job.get("share_link", "")
            out.append({
                "external_id": job.get("job_id", ""),
                "source": "googlejobs",
                "title": job.get("title", ""),
                "company": job.get("company_name", "") or "(see posting)",
                "location": job.get("location", location),
                "url": url,
                "salary": "",
                "employment_type": ext.get("schedule_type"),
                "description": _clean(job.get("description", "")),
                "date_posted": _parse_relative_date(ext.get("posted_at", "")),
            })
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
        token = (data.get("serpapi_pagination") or {}).get("next_page_token")
        if not token or not data.get("jobs_results"):
            break
        params["next_page_token"] = token
    return out


def _jobicy_salary(job):
    return _salary_text(job.get("salaryMin"), job.get("salaryMax"),
                        job.get("salaryCurrency"), job.get("salaryPeriod"))


def search_jobicy(creds, title, cfg):
    """Search Jobicy via the free public JSON API (no API key required).

    Jobicy is remote-only: location and radius from cfg are not used.
    Results are capped at 100 per call; the API delays new postings by a few
    hours (intentional — Jobicy wants to remain the original source).
    """
    params = {
        "count": min(cfg.get("results_per_query", 50), 100),
        "geo": "usa",
        "tag": title,
    }
    r = _request("GET", "https://jobicy.com/api/jobs", params=params)
    out = []
    for j in r.json().get("jobs", []):
        out.append({
            "external_id": str(j.get("id", "")),
            "source": "jobicy",
            "title": j.get("jobTitle", ""),
            "company": j.get("companyName", "") or "(see posting)",
            "location": "Remote",
            "url": j.get("url", ""),
            "salary": _jobicy_salary(j),
            "employment_type": j.get("jobType"),
            "description": _clean(j.get("jobExcerpt", "")),
            "date_posted": _iso_date(j.get("pubDate", "")),
        })
    return out


def search_himalayas(creds, title, cfg):
    """Himalayas' remote-job search API. Keyless; a key only raises rate limits.

    Its terms require linking to the unchanged applicationLink, crediting
    Himalayas, and not passing listings on to other job boards.
    """
    params = {"q": title, "sort": "recent", "page": 1,
              "country": (cfg.get("country") or "us").upper()}
    schedule = {"full": "Full Time", "part": "Part Time"}.get(cfg.get("employment_preference"))
    if schedule:
        params["employment_type"] = schedule
    headers = {}
    if creds.get("api_key"):
        headers["Authorization"] = f"Bearer {creds['api_key']}"
    r = _request("GET", "https://himalayas.app/jobs/api/search",
                 params=params, headers=headers)
    now = datetime.now(timezone.utc)
    max_age = timedelta(days=cfg.get("max_age_days") or 14)
    out = []
    for j in r.json().get("jobs", []):
        posted = _from_unix(j.get("pubDate"))
        expires = _from_unix(j.get("expiryDate"))
        if (posted and now - posted > max_age) or (expires and expires < now):
            continue
        where = ", ".join(str(x) for x in (j.get("locationRestrictions") or []))
        out.append({
            "external_id": str(j.get("guid") or j.get("applicationLink") or ""),
            "source": "himalayas",
            "title": j.get("title", ""),
            "company": j.get("companyName", "") or "(see posting)",
            "location": f"Remote ({where})"[:160] if where else "Remote",
            "url": j.get("applicationLink", ""),
            "salary": _salary_text(j.get("minSalary"), j.get("maxSalary"),
                                   j.get("currency"), j.get("salaryPeriod")),
            "employment_type": j.get("employmentType"),
            "description": _clean(j.get("description") or j.get("excerpt")),
            "date_posted": posted.strftime("%Y-%m-%d") if posted else None,
        })
    return out[:cfg.get("results_per_query", 25)]


def search_jsearch(creds, title, cfg):
    """OpenWeb Ninja's JSearch. Each page of up to 10 results costs one request."""
    location = cfg.get("location") or ""
    age = cfg.get("max_age_days") or 14
    params = {
        "query": f"{title} jobs in {location}" if location else f"{title} jobs",
        "num_pages": 1,
        "country": (cfg.get("country") or "us").lower(),
        "date_posted": ("today" if age <= 1 else "3days" if age <= 3 else
                        "week" if age <= 7 else "month" if age <= 31 else "all"),
    }
    if location:
        params["radius"] = _km(cfg.get("radius_miles") or 40)
    schedule = {"full": "FULLTIME", "part": "PARTTIME"}.get(cfg.get("employment_preference"))
    if schedule:
        params["employment_types"] = schedule
    r = _request("GET", "https://api.openwebninja.com/jsearch/search-v2",
                 params=params, headers={"x-api-key": creds.get("api_key", "")})
    data = r.json().get("data") or []
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    out = []
    for j in jobs:
        where = j.get("job_location") or ", ".join(
            x for x in (j.get("job_city"), j.get("job_state")) if x)
        out.append({
            "external_id": str(j.get("job_id", "")),
            "source": "jsearch",
            "title": j.get("job_title", ""),
            "company": j.get("employer_name", "") or "(see posting)",
            "location": where or ("Remote" if j.get("job_is_remote") else ""),
            "url": j.get("job_apply_link") or j.get("job_google_link") or "",
            "salary": _salary_text(j.get("job_min_salary"), j.get("job_max_salary"),
                                   None, j.get("job_salary_period"))
                      or (j.get("job_salary_string") or ""),
            "employment_type": j.get("job_employment_types") or j.get("job_employment_type"),
            "description": _clean(j.get("job_description")),
            "date_posted": _iso_date(j.get("job_posted_at_datetime_utc")),
        })
    return out


def _watchlist_settings():
    from .extensions import db
    from .models import SearchConfig

    row = db.session.get(SearchConfig, 1)
    return watchlist.load_settings(row.watchlist if row else "")


def _missing_required(provider, creds):
    """Return a list of required credential field labels that are blank.

    A common silent failure: SECRET_KEY changed since the keys were saved, so
    decrypt() returns "" and every field is blank. That surfaces downstream as a
    confusing 401/403/503. Catching it here gives an actionable message instead.
    """
    missing = []
    for f in PROVIDERS.get(provider, {}).get("fields", []):
        if f.get("required") and not (creds.get(f["name"]) or "").strip():
            missing.append(f["label"])
    return missing


def search_provider(provider, creds, titles, cfg):
    """Run one provider across all titles. Returns (results, error_or_None).

    Each result gets an employment_type, and postings that state the schedule
    the candidate ruled out are dropped.
    """
    results, error = _search_provider(provider, creds, titles, cfg)
    preference = cfg.get("employment_preference") or "any"
    kept = []
    for job in results:
        kind = employment_type(job.get("employment_type"), job.get("title"))
        if not conflicts(preference, kind):
            kept.append({**job, "employment_type": kind})
    return kept, error


def _search_provider(provider, creds, titles, cfg):
    try:
        missing = _missing_required(provider, creds)
        if missing:
            return [], (f"{provider}: missing credential(s): {', '.join(missing)}. "
                        "Re-enter on the Connections page (if they were saved before, "
                        "SECRET_KEY may have changed, which clears saved keys).")
        if provider == "adzuna":
            country = (cfg.get("country") or "us").lower()
            if country not in ADZUNA_COUNTRIES:
                supported = ", ".join(sorted(c.upper() for c in ADZUNA_COUNTRIES))
                return [], (f"adzuna: country '{country.upper()}' is not one of the "
                            f"countries Adzuna's API supports ({supported}). Disable "
                            "Adzuna or change the Country in Search Settings.")
        if provider == "watchlist":
            return watchlist.search(titles, _watchlist_settings())
        if provider == "themuse":
            return search_themuse(creds, titles, cfg), None
        fn = {
            "adzuna": search_adzuna,
            "jooble": search_jooble,
            "usajobs": search_usajobs,
            "googlejobs": search_googlejobs,
            "jobicy": search_jobicy,
            "himalayas": search_himalayas,
            "jsearch": search_jsearch,
        }.get(provider)
        if not fn:
            return [], f"unknown provider {provider}"
        results = []
        for i, title in enumerate(titles):
            if i and THROTTLE_SECONDS:
                time.sleep(THROTTLE_SECONDS + random.uniform(0, THROTTLE_SECONDS))
            results.extend(fn(creds, title, cfg))
        return results, None
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        body = ""
        if e.response is not None:
            body = re.sub(r"\s+", " ", (e.response.text or ""))[:200].strip()
        hint = ""
        if code == 401:
            hint = " (auth rejected: check the API key and, for USAJOBS, that the registered email is set)"
        elif code in (403,):
            keyless = not any(creds.get(f["name"]) for f in
                              PROVIDERS.get(provider, {}).get("fields", []) if f.get("secret"))
            if keyless:
                hint = " (forbidden: provider is blocking automated requests — bot protection or rate limit)"
            else:
                hint = " (forbidden: check that the API key and any other credentials are correct)"
        elif code == 429:
            hint = " (rate limited: too many calls, will retry next run)"
        elif code == 503:
            hint = " (service unavailable after retries: provider outage or rate limit)"
        return [], f"HTTP {code} from {provider}{hint}{': ' + body if body else ''}"
    except requests.RequestException as e:
        return [], f"{provider} request failed: {e.__class__.__name__}"
    except Exception as e:  # noqa: BLE001 - never let one provider kill the run
        return [], f"{provider} error: {e.__class__.__name__}"
