"""Company watchlist: openings read from specific employers' own careers systems.

Each catalog entry either names a public listing endpoint ("adapter") or is
link-only: its careers site blocks or disallows automated access, or offers
nothing machine-readable. Link-only employers are never fetched here; they are
passed to Claude's connector searches instead. Endpoints checked 2026-12-21.
"""
import html
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

TIMEOUT = 25
PAUSE_SECONDS = 2.0      # between requests, to stay polite
MAX_NEW_PER_COMPANY = 25  # per run; the rest arrive on later runs
_HEADERS = {"User-Agent": "job-squire (personal job tracker)"}


def _c(key, name, group, careers_url, adapter=None, us_only=False, note="", **params):
    return {"key": key, "name": name, "group": group, "careers_url": careers_url,
            "adapter": adapter, "us_only": us_only, "note": note, "params": params}


_AIR, _REG, _AVI = "Airlines", "Regional airlines", "Cargo, private aviation and aerospace"

CATALOG = (
    _c("southwest", "Southwest Airlines", _AIR, "https://careers.southwestair.com/us/en",
       "phenom", host="careers.southwestair.com", ref="SOUTUS",
       note="southwest.com's general terms prohibit robots; check you are comfortable."),
    _c("allegiant", "Allegiant Air", _AIR, "https://jobs.lever.co/allegiantair",
       "lever", slug="allegiantair"),
    _c("united", "United Airlines", _AIR, "https://careers.united.com/us/en",
       "phenom", host="careers.united.com", ref="UAIUADUS"),
    _c("jetblue", "JetBlue", _AIR, "https://careers.jetblue.com",
       "successfactors", host="careers.jetblue.com"),
    _c("breeze", "Breeze Airways", _AIR,
       "https://flybreeze.wd503.myworkdayjobs.com/Breeze_Airways",
       "workday", tenant="flybreeze", dc="wd503", site="Breeze_Airways"),
    _c("delta", "Delta Air Lines", _AIR, "https://delta.avature.net/en_US/careers"),
    _c("american", "American Airlines", _AIR, "https://jobs.aa.com"),
    _c("alaska", "Alaska, Hawaiian and Horizon", _AIR, "https://careers.alaskaair.com"),
    _c("frontier", "Frontier Airlines", _AIR,
       "https://recruiting2.ultipro.com/FRO1003FTAIR/JobBoard/1efcf859-1b48-4a31-b014-ef62bdcab988/"),
    _c("suncountry", "Sun Country", _AIR,
       "https://recruiting2.ultipro.com/SUN1000SUNCO/JobBoard/5882c1c5-18e3-8740-5e61-37d8f7574d64/"),
    _c("avelo", "Avelo Airlines", _AIR,
       "https://recruiting.paylocity.com/recruiting/jobs/All/3d150f3c-07b0-41cd-8577-9a90b874401e/TEM-Enterprises"),
    _c("piedmont", "Piedmont Airlines", _REG, "https://piedmont-airlines.com",
       "workday", tenant="aaregional", dc="wd503", site="search"),
    _c("skywest", "SkyWest Airlines", _REG, "https://www.skywest.com/careers"),
    _c("envoy", "Envoy Air", _REG, "https://www.envoyair.com/careers/"),
    _c("psa", "PSA Airlines", _REG, "https://www.psaairlines.com/careers/"),
    _c("endeavor", "Endeavor Air", _REG, "https://www.endeavorair.com"),
    _c("republic", "Republic and Mesa", _REG, "https://careers.rjet.com/jobs"),
    _c("gojet", "GoJet Airlines", _REG, "https://www.gojetairlines.com"),
    _c("commuteair", "CommuteAir", _REG,
       "https://jobs.dayforcehcm.com/en-US/commuteair/CANDIDATEPORTAL"),
    _c("airwisconsin", "Air Wisconsin", _REG, "https://www.airwis.com/Careers/Team"),
    _c("netjets", "NetJets", _AVI, "https://netjets.jobs.hr.cloud.sap",
       "successfactors", host="netjets.jobs.hr.cloud.sap"),
    _c("flexjet", "Flexjet", _AVI, "https://careers.flexjet.com/us/en",
       "phenom", host="careers.flexjet.com", ref="OJAOJCUS"),
    _c("atlas", "Atlas Air", _AVI, "https://www.atlasairworldwide.com/careers/job-board",
       "greenhouse", slug="atlasair"),
    _c("ups", "UPS (includes UPS Airlines)", _AVI, "https://www.jobs-ups.com/us/en",
       "phenom", us_only=True, host="www.jobs-ups.com", ref="UPBUPSGLOBAL"),
    _c("geaerospace", "GE Aerospace", _AVI, "https://careers.geaerospace.com/global/en",
       "phenom", us_only=True, host="careers.geaerospace.com", ref="GAOGAYGLOBAL"),
    _c("rtx", "RTX (Collins Aerospace)", _AVI, "https://careers.rtx.com/global/en",
       "phenom", us_only=True, host="careers.rtx.com", ref="RAYTGLOBAL"),
    _c("fedex", "FedEx Express", _AVI, "https://careers.fedex.com/jobs"),
    _c("boeing", "Boeing", _AVI, "https://jobs.boeing.com"),
    _c("airbus", "Airbus (US)", _AVI, "https://ag.wd3.myworkdayjobs.com/Airbus"),
    _c("lockheed", "Lockheed Martin", _AVI,
       "https://www.lockheedmartin.com/en-us/careers.html"),
)
_BY_KEY = {c["key"]: c for c in CATALOG}

_SLUG = r"([A-Za-z0-9_-]+)"


def company_from_url(name, url):
    """A custom watchlist entry. Only known public listing hosts are ever fetched."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host, path = parts.hostname.lower(), parts.path
    entry = _c("custom:" + name.lower(), name, "Added by you", url.strip())
    for hosts, adapter in (
        (("boards.greenhouse.io", "job-boards.greenhouse.io"), "greenhouse"),
        (("jobs.lever.co",), "lever"),
        (("jobs.ashbyhq.com",), "ashby"),
    ):
        m = re.match(rf"/{_SLUG}(/|$)", path)
        if host in hosts and m:
            return {**entry, "adapter": adapter, "params": {"slug": m.group(1)}}
    # tenant.wdN.myworkdayjobs.com, split rather than matched as one pattern.
    labels = host.split(".")
    workday = (len(labels) == 4 and labels[2:] == ["myworkdayjobs", "com"]
               and re.fullmatch(_SLUG, labels[0]) and re.fullmatch(r"wd\d+", labels[1]))
    s = re.match(rf"/(?:[a-z]{{2}}-[A-Z]{{2}}/)?{_SLUG}(/|$)", path)
    if workday and s:
        return {**entry, "adapter": "workday",
                "params": {"tenant": labels[0], "dc": labels[1], "site": s.group(1)}}
    return entry


def load_settings(raw):
    """Parse SearchConfig.watchlist, tolerating blank or damaged values."""
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {"selected": [k for k in data.get("selected", []) if k in _BY_KEY],
            "custom": [c for c in data.get("custom", [])
                       if isinstance(c, dict) and c.get("name") and c.get("url")],
            "keywords": str(data.get("keywords", "")),
            "locations": str(data.get("locations", ""))}


def companies(settings):
    chosen = [_BY_KEY[k] for k in settings["selected"]]
    custom = (company_from_url(c["name"], c["url"]) for c in settings["custom"])
    return chosen + [c for c in custom if c]


def lines(text):
    return [x.strip() for x in (text or "").splitlines() if x.strip()]


# --------------------------------------------------------------------------
# Filtering
# --------------------------------------------------------------------------
_STATES = dict(pair.split(":") for pair in (
    "AL:Alabama,AK:Alaska,AZ:Arizona,AR:Arkansas,CA:California,CO:Colorado,CT:Connecticut,"
    "DE:Delaware,DC:District of Columbia,FL:Florida,GA:Georgia,HI:Hawaii,ID:Idaho,IL:Illinois,"
    "IN:Indiana,IA:Iowa,KS:Kansas,KY:Kentucky,LA:Louisiana,ME:Maine,MD:Maryland,"
    "MA:Massachusetts,MI:Michigan,MN:Minnesota,MS:Mississippi,MO:Missouri,MT:Montana,"
    "NE:Nebraska,NV:Nevada,NH:New Hampshire,NJ:New Jersey,NM:New Mexico,NY:New York,"
    "NC:North Carolina,ND:North Dakota,OH:Ohio,OK:Oklahoma,OR:Oregon,PA:Pennsylvania,"
    "RI:Rhode Island,SC:South Carolina,SD:South Dakota,TN:Tennessee,TX:Texas,UT:Utah,"
    "VT:Vermont,VA:Virginia,WA:Washington,WV:West Virginia,WI:Wisconsin,WY:Wyoming"
).split(","))


def title_matches(title, keywords):
    """True when every word of any keyword appears as a word in the title."""
    words = set(re.findall(r"[a-z0-9]+", title.lower()))
    return any(set(re.findall(r"[a-z0-9]+", k.lower())) <= words for k in keywords)


def location_matches(location, wanted):
    """Blank `wanted` means anywhere. A state matches by code or by full name."""
    if not wanted or re.match(r"\d+ Locations", location or ""):
        return True  # "3 Locations" can't be judged, so keep it
    for want in wanted:
        forms = {want}
        code = want.upper()
        if code in _STATES:
            forms = {code, _STATES[code]}
        else:
            forms |= {c for c, n in _STATES.items() if n.lower() == want.lower()}
        for f in forms:
            # State codes are case-sensitive so "IN" doesn't match the word "in".
            flags = 0 if f in _STATES else re.IGNORECASE
            if re.search(rf"(?<![A-Za-z]){re.escape(f)}(?![A-Za-z])", location or "", flags):
                return True
    return False


# --------------------------------------------------------------------------
# Adapters. Each returns dicts with id, title, location, url and, when the list
# response carries them, description and date.
# --------------------------------------------------------------------------
def _fetch(method, url, **kwargs):
    time.sleep(PAUSE_SECONDS)
    # No retries: a 429 or 403 here is the site saying no.
    r = requests.request(method, url, timeout=TIMEOUT, headers=_HEADERS, **kwargs)
    r.raise_for_status()
    return r


def _phenom(p, keywords):
    for keyword in keywords:
        r = _fetch("POST", f"https://{p['host']}/widgets", json={
            "lang": "en_us", "deviceType": "desktop", "country": "us",
            "pageName": "search-results", "ddoKey": "refineSearch", "from": 0, "size": 50,
            "jobs": True, "counts": True, "refNum": p["ref"], "keywords": keyword})
        for j in r.json()["refineSearch"]["data"]["jobs"]:
            yield {"id": j.get("jobId"), "title": j.get("title", ""),
                   "location": j.get("location") or j.get("cityStateCountry") or "",
                   "url": re.sub(r"/apply/?$", "", j.get("applyUrl") or ""),
                   "description": j.get("descriptionTeaser", ""),
                   "date": j.get("postedDate")}


def _workday_base(p):
    host = f"https://{p['tenant']}.{p['dc']}.myworkdayjobs.com"
    return host, f"{host}/wday/cxs/{p['tenant']}/{p['site']}"


def _workday(p, keywords):
    host, api = _workday_base(p)
    for keyword in keywords:
        r = _fetch("POST", f"{api}/jobs", json={
            "appliedFacets": {}, "limit": 20, "offset": 0, "searchText": keyword})
        for j in r.json()["jobPostings"]:
            path = j.get("externalPath", "")
            yield {"id": (j.get("bulletFields") or [path])[0], "title": j.get("title", ""),
                   "location": j.get("locationsText", ""),
                   "url": f"{host}/{p['site']}{path}", "detail": f"{api}{path}",
                   "employment_type": j.get("timeType")}


def _successfactors(p, keywords):
    root = ET.fromstring(_fetch("GET", f"https://{p['host']}/sitemal.xml").content)
    for item in root.iter("item"):
        fields = {child.tag.rsplit("}", 1)[-1]: (child.text or "") for child in item}
        title = fields.get("title", "")
        # Titles end with "(City, ST, US, 11101)".
        m = re.fullmatch(r"(.*?)\s*\(([^()]*)\)", title)
        yield {"id": fields.get("id") or fields.get("link"),
               "title": m.group(1) if m else title,
               "location": fields.get("location") or (m.group(2) if m else ""),
               "url": fields.get("link", ""), "description": fields.get("description", "")}


def _greenhouse(p, keywords):
    r = _fetch("GET", f"https://boards-api.greenhouse.io/v1/boards/{p['slug']}/jobs",
               params={"content": "true"})
    for j in r.json()["jobs"]:
        yield {"id": j.get("id"), "title": j.get("title", ""),
               "location": (j.get("location") or {}).get("name", ""),
               "url": j.get("absolute_url", ""),
               "description": html.unescape(j.get("content", "")),
               "date": j.get("first_published")}


def _lever(p, keywords):
    r = _fetch("GET", f"https://api.lever.co/v0/postings/{p['slug']}", params={"mode": "json"})
    for j in r.json():
        yield {"id": j.get("id"), "title": j.get("text", ""),
               "location": (j.get("categories") or {}).get("location", ""),
               "url": j.get("hostedUrl", ""), "description": j.get("descriptionPlain", ""),
               "employment_type": (j.get("categories") or {}).get("commitment")}


def _ashby(p, keywords):
    r = _fetch("GET", f"https://api.ashbyhq.com/posting-api/job-board/{p['slug']}")
    for j in r.json()["jobs"]:
        yield {"id": j.get("id"), "title": j.get("title", ""), "location": j.get("location", ""),
               "url": j.get("jobUrl", ""), "description": j.get("descriptionPlain", ""),
               "employment_type": j.get("employmentType"),
               "date": j.get("publishedAt")}


_ADAPTERS = {"phenom": _phenom, "workday": _workday, "successfactors": _successfactors,
             "greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby}


def _already_saved(company, title, external_id, location=""):
    """Mirror ingest_jobs' duplicate test, so saved jobs don't use up the cap."""
    from .models import Job
    from .search import find_by_company_title
    return (
        Job.query.filter_by(source="watchlist", external_id=external_id).first() is not None
        or find_by_company_title(company, title, location) is not None
    )


def search_company(company, keywords, locations, seen=_already_saved):
    """New, matching openings at one employer."""
    out, keys = [], set()
    for job in _ADAPTERS[company["adapter"]](company["params"], keywords):
        title, where = (job["title"] or "").strip(), job.get("location") or ""
        external_id = f"{company['key']}:{job['id']}"
        key = (title.lower(), where.lower())
        if (not job["id"] or key in keys or not title_matches(title, keywords)
                or not location_matches(where, locations)
                or (company["us_only"] and "United States" not in where)
                or seen(company["name"], title, external_id, where)):
            continue
        keys.add(key)
        description = job.get("description") or ""
        schedule = job.get("employment_type")
        if job.get("detail"):
            try:
                info = _fetch("GET", job["detail"]).json().get("jobPostingInfo", {})
                description = info.get("jobDescription", "")
                where = info.get("location") or where
                schedule = info.get("timeType") or schedule
            except (requests.RequestException, ValueError) as e:
                log.info("watchlist: no description for %s (%s)", external_id,
                         e.__class__.__name__)
        out.append({"external_id": external_id, "source": "watchlist", "title": title,
                    "company": company["name"], "location": where, "url": job.get("url", ""),
                    "salary": "", "description": description, "employment_type": schedule,
                    "date_posted": (job.get("date") or "")[:10] or None})
        if len(out) >= MAX_NEW_PER_COMPANY:
            break
    return out


def search(titles, settings):
    """All searchable watched employers. Returns (results, error_or_None)."""
    targets = [c for c in companies(settings) if c["adapter"]]
    if not targets:
        return [], "watchlist: no searchable company is selected (Settings → Sources)."
    keywords = lines(settings["keywords"]) or titles
    if not keywords:
        return [], "watchlist: add watchlist keywords or search titles first."
    locations = lines(settings["locations"])
    results, errors = [], []
    for company in targets:
        try:
            results.extend(search_company(company, keywords, locations))
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            # Keep the raw 503 out of the message: search.py would read it as an
            # outage of the whole watchlist and pause every employer.
            why = "server error" if code >= 500 else f"HTTP {code}"
            errors.append(f"{company['name']} ({why})")
        except Exception as e:  # noqa: BLE001 - one employer must not stop the rest
            errors.append(f"{company['name']} ({e.__class__.__name__})")
    return results, ("watchlist: could not read " + ", ".join(errors)) if errors else None
