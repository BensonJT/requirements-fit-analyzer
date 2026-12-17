"""One `list_jobs(row)` and (where the list call is thin) one `fetch_detail(row, posting)`
per ATS platform. Every adapter returns dicts in the shape of normalize.NORMALIZED_FIELDS.

Design (see DESIGN_ats_registry.md §6a / §14):
- The list call pulls the WHOLE board. There is no job cap: a cap makes the
  close-pass wrong (anything outside the window looks "taken down"). Runtime is
  handled by running boards concurrently in sweep.py, not by truncating them.
  `max_pages` exists only as an explicit safety valve; when it trips, the result is
  marked truncated and the caller skips the close-pass for that board.
- Workday and Oracle ORC list endpoints do not carry the full description (and
  Workday collapses multi-site reqs to "7 Locations"), so they get a `fetch_detail`
  that fills description_text, locations, dates and pay. Detail is fetched once per
  posting, never re-fetched — see sweep.py's detail stage.
- A detail call that 404s means the posting is gone; the caller closes it.
"""
import inspect
import json
import os
import re
import threading
import time
from datetime import datetime
from urllib.parse import quote, urljoin

import httpx

from backend import profile as P

from . import normalize as N

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
TIMEOUT = 30.0
PAGE_DELAY = 0.15       # seconds between pages of one board (same host)
RETRIES = 3


class Gone(Exception):
    """The posting no longer exists on the board (HTTP 404 / 410 on detail)."""


class Truncated(list):
    """A list of postings that stopped early (max_pages hit). Not safe to close-pass on."""
    truncated = True


class PlacesPulled(list):
    """Result of a `places`-strategy pull (sprint plan §31.3): postings from a UNION of
    place-scoped queries, each tagged on `_bridge_places` with the place name(s) that matched it.
    `place_status` ({place: bool}) says which places came back clean (no error, no page-cap
    truncation) -- the caller's close pass (store.record_bridge_board) closes a posting only when
    every place it is tagged with is both attempted and True here. Never safe to close-pass with
    the ORDINARY whole-board absence test (`truncated = True` is a defensive belt-and-suspenders
    in case this ever reaches sweep.py's generic fit-track path by accident -- the bridge sweep
    uses record_bridge_board, never record_board, for a PlacesPulled result)."""
    truncated = True

    def __init__(self, postings, place_status):
        super().__init__(postings)
        self.place_status = dict(place_status)


def client():
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": UA}, follow_redirects=True)


RETRIES_429 = 8          # a 429 gets its own, longer budget (see _request)
BACKOFF_429_CAP = 20.0   # seconds; the longest single wait after a 429


def _retry_after(resp):
    """Seconds from a numeric Retry-After header, or None."""
    try:
        return float(resp.headers.get("retry-after"))
    except (TypeError, ValueError):
        return None


def _request(c, method, url, **kw):
    """One request with retries on transient failures (DNS blips, 429, 5xx, timeouts).

    A 429 gets a longer budget than other errors (2026-10-22): Accenture's Workday tenant began
    answering ~30-50% of CXS calls with 429 in bursts of up to five, even at one call a second, and
    three tries at 2s/4s/6s lost one page in ~40 almost every night (three runs failed in a row). It
    now backs off exponentially (2, 4, 8, 16, then 20s each, or Retry-After when the server sends
    one) for up to RETRIES_429 tries. Other errors keep the old three tries."""
    tries_429 = tries_other = 0
    while True:
        try:
            resp = c.request(method, url, **kw)
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError):
            tries_other += 1
            if tries_other >= RETRIES:
                raise
            time.sleep(2 * tries_other)
            continue
        if resp.status_code == 429:
            tries_429 += 1
            if tries_429 >= RETRIES_429:
                raise httpx.HTTPStatusError(f"429 on {url} (after {tries_429} tries)", request=resp.request,
                                            response=resp)
            wait = _retry_after(resp)
            time.sleep(min(wait if wait is not None else 2.0 * 2 ** (tries_429 - 1), BACKOFF_429_CAP))
            continue
        if resp.status_code in (500, 502, 503, 504):
            tries_other += 1
            if tries_other >= RETRIES:
                raise httpx.HTTPStatusError(f"{resp.status_code} on {url}", request=resp.request, response=resp)
            time.sleep(2 * tries_other)
            continue
        if resp.status_code in (404, 410):
            raise Gone(f"{resp.status_code} {url}")
        resp.raise_for_status()
        return resp


# ================================================================ Workday
def _workday_host(tenant, wd):
    # A tenant with an underscore (osv_cfainstitute) is not a valid hostname label,
    # so it can't be reached at <tenant>.wdN.myworkdayjobs.com — but Workday serves
    # every tenant from the generic wdN.myworkdaysite.com host too.
    if "_" in tenant:
        return f"https://{wd}.myworkdaysite.com"
    return f"https://{tenant}.{wd}.myworkdayjobs.com"


WORKDAY_USA = "bc33aa3152ec42d4995f4791a106ed09"   # Workday's global location id for the United States


WORKDAY_CEILING = 2000          # the clamp value observed on every affected tenant so far


def _workday_total_is_clamped(data) -> bool:
    """True when CXS's `total` is a ceiling rather than the real count.

    Facet counts are not clamped, so a facet summing past `total` exposes the clamp -- but only a
    SINGLE-VALUED facet may be used. A posting in three cities is counted three times in the location
    facet, and `workerSubType` is multi-valued too (Accenture: 86,767 against 44,187 postings), so the
    widest-facet test called Autodesk (405) and Guidehouse (757) clamped when they are not.
    `timeType` (Full time / Part time) is one value per posting, so its sum is the true count:
    Accenture 44,216 vs total 2000, Booz Allen 2,386, Leidos 2,192 -- against Henry Schein, Autodesk,
    Guidehouse and GE Vernova all at ratio 1.00.

    Probing past the ceiling does not work as a test: Workday answers any out-of-range offset with
    page 1 rather than an empty page, so even a genuine board looks like it has more.
    """
    total = data.get("total") or 0
    if not total:
        return False
    real = workday_true_total(data)
    if real:
        return real > total * 1.05
    return total == WORKDAY_CEILING     # no single-valued facet to check: trust the known ceiling


def workday_true_total(data):
    """The board's real posting count from `timeType`, or None when the board does not publish it.

    `timeType` (Full time / Part time) is one value per posting, so its facet counts sum to the true count
    even while `total` is pinned at the ceiling. Every multi-valued facet over-counts -- a posting in three
    cities appears three times in the location facet -- so no other facet may be used for this.
    """
    for f in (data.get("facets") or []):
        if f.get("facetParameter") == "timeType":
            real = sum(v.get("count") or 0 for v in (f.get("values") or []))
            if real:
                return real
    return None


def _workday_scope(c, url):
    """(appliedFacets, clamped) for one board.

    A clamped board is re-scoped to the US, which is what the rules keep anyway and is usually
    far under the ceiling (Accenture 44,187 -> 710). The US facet is NOT universally supported:
    some tenants reject it with HTTP 400 (Booz Allen, Sentara) and some accept it and silently
    ignore it (GE Vernova returned an unchanged total and French locations), so the filter is
    used only when the total actually moves. `clamped` stays True either way -- a board we could
    not fully enumerate must never be close-passed, or every row outside the window looks taken
    down. Dead reqs on such a board are still closed individually by the detail stage's 404.
    """
    probe = _request(c, "POST", url, json={"appliedFacets": {}, "limit": 20, "offset": 0}).json()
    if not _workday_total_is_clamped(probe):
        return {}, False
    facets = {"locationCountry": [WORKDAY_USA]}
    try:
        scoped = _request(c, "POST", url, json={"appliedFacets": facets, "limit": 20, "offset": 0}).json()
    except Exception:
        return {}, True                                  # rejected outright: pull what we can, no close-pass
    total = scoped.get("total")
    if not total or total >= (probe.get("total") or 0):  # accepted but ignored, not applied
        return {}, True
    return facets, True


def _workday_plan(scope):
    """([(label, appliedFacets)], clamped) -- the pulls that together cover one board.

    Every strategy is the same execution path with a different plan, so `partition` is a plan builder
    rather than a second pull mechanism: `plain` is one unfiltered pull, `country` one US-filtered pull,
    `partition` one pull per facet value, unioned.
    """
    if not scope:
        return None, False                                   # caller probes live
    strategy = scope.get("strategy")
    param = scope.get("facet_parameter")
    ids = json.loads(scope.get("value_ids") or "null") or []
    if strategy == "country" and param and ids:
        return [("us", {param: ids})], False
    if strategy == "partition" and param and ids:
        return [(v, {param: [v]}) for v in ids], False
    return [("all", {})], strategy == "truncate"


def _workday_page_ids(postings):
    """The req/path keys of one CXS page, used to detect Workday repeating page 1."""
    ids = []
    for p in postings:
        bullets = p.get("bulletFields") or []
        ids.append(bullets[0] if bullets else p.get("externalPath"))
    return ids


def _workday_pull(c, url, public, applied, max_pages, search_text=""):
    """(postings, truncated) for one filtered pull, paginating CXS to the end. `search_text`
    (sprint plan §31.3) is the bridge track's per-place free-text query; every whole-board pull
    leaves it "" (unfiltered), exactly as before."""
    out, offset, limit, total, pages = [], 0, 20, None, 0     # CXS rejects limit > 20
    clamped, first_page_ids = False, None
    while True:
        body = {"appliedFacets": applied, "limit": limit, "offset": offset, "searchText": search_text}
        data = _request(c, "POST", url, json=body).json()
        postings = data.get("jobPostings") or []
        if total is None:
            # Only the first page reports a trustworthy total; Wells Fargo's tenant returns
            # total=0 on every later page (found 2026-09-14), so never re-read it.
            total = data.get("total") or 0
            # A board previously discovered as unclamped (or one with a stored `plain`/`country`
            # scope) can grow past the ceiling between runs -- check every pull's first page live
            # rather than trusting board_scope, or the close-pass silently closes real reqs.
            # A filtered pull is judged by the ceiling alone: a facet never filters its OWN counts, so a
            # `timeType` partition still reports the whole board's timeType sum and every slice looked
            # clamped (T-Mobile, Sentara: union 2,461 of 2,461, yet never close-passed -- found 2026-10-24).
            if (total >= WORKDAY_CEILING) if applied else _workday_total_is_clamped(data):
                clamped = True
            first_page_ids = _workday_page_ids(postings)
        elif offset > 0 and total == 0 and _workday_page_ids(postings) == first_page_ids:
            # Workday answers an out-of-range offset with page 1 rather than an empty page, so a
            # board with no trustworthy `total` (0 or missing) needs its own stop condition:
            # once a later page repeats page 1's ids, the board has been fully seen -- and since
            # we can't confirm that from `total`, the pull is never safe to close-pass on.
            return out, True
        for p in postings:
            bullets = p.get("bulletFields") or []
            req_id = bullets[0] if bullets else p.get("externalPath")
            loc_text = p.get("locationsText") or p.get("locationText")
            out.append(N.base(
                req_id=req_id,
                title=p.get("title"),
                url=f"{public}{p.get('externalPath', '')}",
                location_primary=N.primary_location(loc_text),
                # The list feed carries `remoteType` too (AT&T "Office Worker (NOT Remote)", GM "Hybrid"); ignoring
                # it here left list-only rows NULL and let a location sniff overwrite the detail's flag (DEFECT
                # 2026-09-28).
                workplace_type=N.workplace_type(p.get("remoteType"), loc_text),
                posted_at=N.parse_date(p.get("postedOn")),
                raw_json=N.raw(p),
                _external_path=p.get("externalPath"),
            ))
        pages += 1
        offset += limit
        if len(postings) < limit or (total and offset >= total):
            return out, clamped
        if max_pages and pages >= max_pages:
            return out, True
        time.sleep(PAGE_DELAY)


def _workday_probe_total(c, url):
    """The board's true posting count right now, from one cheap unfiltered page-0 call."""
    return workday_true_total(_request(c, "POST", url, json={"appliedFacets": {}, "limit": 1, "offset": 0}).json())


def _workday_places_jobs(row, places, max_pages=None, log=print):
    """PlacesPulled -- one CXS searchText query per place (sprint plan §31.3), unioned on req id
    and location-checked in code (backend.ats.bridge.location_matches). `places` is
    registry.load_bridge_places()'s list of {place, ring, search_text, state} dicts. Never a
    whole-board pull: a board with no places configured is the CALLER's problem (sweep.py skips
    it loudly), not this function's -- it simply pulls whatever `places` it is given."""
    from . import bridge as B

    tenant, wd, site = row["identifier_1"], row["identifier_2"], row["identifier_3"]
    if not site:
        raise ValueError(f"{row['employer']}: Workday row has no site slug (identifier_3)")
    url = f"{_workday_host(tenant, wd)}/wday/cxs/{tenant}/{site}/jobs"
    public = f"https://{tenant}.{wd}.myworkdayjobs.com/{site}"
    page_cap = max_pages or B.PLACE_PAGE_CAP
    seen, place_status = {}, {}
    with client() as c:
        for place in places:
            search_text = place.get("search_text") or place["place"]
            # Seam for a later facet-based lookup (sprint plan §31.3): a place row MAY carry an
            # explicit facet key + ids once one is known for a given board; none of the boards
            # probed so far needed one -- searchText alone was enough (§31.1).
            applied = place.get("facet_applied") or {}
            try:
                got, truncated = _workday_pull(c, url, public, applied, page_cap, search_text=search_text)
            except Exception as e:  # noqa: BLE001 — one bad place must not stop the others
                log(f"    place {place['place']!r}: FAILED — {type(e).__name__}: {str(e)[:90]}")
                place_status[place["place"]] = False
                continue
            if truncated:
                log(f"    place {place['place']!r}: hit the {page_cap}-page cap -- not closing on this place")
            place_status[place["place"]] = not truncated
            city, parsed_state = B.parse_place(place["place"])
            state = place.get("state") or parsed_state
            allow_no_state = bool(place.get("allow_no_state"))
            dropped = multi_site = 0
            for p in got:
                loc = p.get("location_primary") or ""
                if B.is_multi_site_text(loc):
                    multi_site += 1
                    continue
                if not B.location_matches(loc, city, state, allow_no_state=allow_no_state):
                    dropped += 1
                    continue
                key = p.get("req_id") or p.get("url")
                entry = seen.get(key)
                if entry is None:
                    entry = p
                    entry["_bridge_places"] = []
                    seen[key] = entry
                if place["place"] not in entry["_bridge_places"]:
                    entry["_bridge_places"].append(place["place"])
            if dropped or multi_site:
                log(f"    place {place['place']!r}: dropped {dropped} result(s) whose location text "
                    f"did not actually name this place, {multi_site} multi-site result(s) skipped")
    return PlacesPulled(list(seen.values()), place_status)


def workday_jobs(row, max_pages=None, scope=None):
    """One board, pulled according to its stored `board_scope` plan (or a live probe when it has none).
    A `places` scope (sprint plan §31.3, the bridge track) is a different pull shape entirely --
    per-place searchText queries, never a live-discovered whole-board plan -- so it is handled by
    _workday_places_jobs and returned immediately."""
    if scope and scope.get("strategy") == "places":
        return _workday_places_jobs(row, scope.get("places") or [], max_pages=max_pages)
    tenant, wd, site = row["identifier_1"], row["identifier_2"], row["identifier_3"]
    if not site:
        raise ValueError(f"{row['employer']}: Workday row has no site slug (identifier_3)")
    url = f"{_workday_host(tenant, wd)}/wday/cxs/{tenant}/{site}/jobs"
    public = f"https://{tenant}.{wd}.myworkdayjobs.com/{site}"
    plan, clamped = _workday_plan(scope)
    out, seen = [], set()
    with client() as c:
        if plan is None:                                     # never discovered: fall back to probing
            applied, clamped = _workday_scope(c, url)
            plan = [("all", applied)]
        # A partition claims to enumerate a board whose `total` lies, so it has to prove it: probe the true
        # count before and after, and check the union against it. A facet that leaves postings out (a req
        # with no job family, say) would otherwise close-pass every one of them as taken down.
        partitioned = len(plan) > 1
        before = _workday_probe_total(c, url) if partitioned else None
        for _label, applied in plan:
            got, truncated = _workday_pull(c, url, public, applied, max_pages)
            clamped = clamped or truncated
            for p in got:                                    # partitions overlap; union on the req key
                key = p.get("req_id") or p.get("url")
                if key not in seen:
                    seen.add(key)
                    out.append(p)
        if before:
            # A partition takes minutes, and reqs open and close inside that window: Booz Allen moved
            # 2,394 -> 2,396 during a 100-second pull, leaving the union two short of a facet that covers
            # the board exactly. So a shortfall is forgiven only up to the churn we actually measured --
            # drift explains a gap of two, never a gap of forty.
            after = _workday_probe_total(c, url) or before
            if len(out) + abs(after - before) < before:
                clamped = True                               # incomplete enumeration: pull it, never close-pass
    return Truncated(out) if clamped else out


def workday_detail(row, posting):
    tenant, wd, site = row["identifier_1"], row["identifier_2"], row["identifier_3"]
    path = posting.get("_external_path") or _path_from_url(posting.get("url"), site)
    url = f"{_workday_host(tenant, wd)}/wday/cxs/{tenant}/{site}{path}"
    with client() as c:
        info = _request(c, "GET", url).json().get("jobPostingInfo") or {}
    if info.get("posted") is False:
        raise Gone(f"unposted {url}")
    locs = [info.get("location")] + list(info.get("additionalLocations") or [])
    text = N.html_to_text(info.get("jobDescription"))
    pay = N.pay_from_text(text)
    country = ((info.get("country") or {}).get("alpha2Code")
               or ((info.get("jobRequisitionLocation") or {}).get("country") or {}).get("alpha2Code"))
    return dict(
        description_text=text,
        location_primary=info.get("location") or posting.get("location_primary"),
        locations=N.locations_json(locs),
        country=country,
        workplace_type=N.workplace_type(info.get("remoteType"), *[l for l in locs if l]),
        employment_type=N.employment_type(info.get("timeType")),
        posted_at=N.parse_date(info.get("startDate")) or posting.get("posted_at"),
        posting_end_at=N.parse_date(info.get("endDate")),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


def _path_from_url(url, site):
    if not url:
        raise ValueError("posting has no url to derive the Workday external path from")
    m = re.search(rf"/{re.escape(site)}(/job/.*)$", url)
    if not m:
        raise ValueError(f"cannot derive external path from {url}")
    return m.group(1)


# ================================================================ Oracle Recruiting Cloud
def _oracle_orc_scopes(spec):
    """[(label, finder_args)] from identifier_3, or [("all", "")] when it is blank.

    identifier_3 narrows a board too big to pull whole (Marriott: 13,425 global reqs, the API stops at
    offset 10,000). It is a `;`-separated list, each entry its own pull, unioned on req id:
    `loc:<location facet Id>` (selectedLocationsFacet, ids from the locationsFacet of a findReqs call
    with facetsList=LOCATIONS) or `kw:<keyword>`. A posting that leaves every scoped pull is closed,
    which is right for what we track: it left the window we care about.
    """
    out = []
    for part in (spec or "").split(";"):
        kind, _, val = part.strip().partition(":")
        if kind == "loc" and val:
            out.append((part.strip(), f"selectedLocationsFacet={val.strip()},"))
        elif kind == "kw" and val:
            out.append((part.strip(), f"keyword={quote(val.strip())},"))
    return out or [("all", "")]


def oracle_orc_jobs(row, max_pages=None):
    host, site = row["identifier_1"].rstrip("/"), row["identifier_2"]
    # An empty site number hits the tenant's default career site (SAIC's row has none
    # confirmed yet, and the default returned 966 postings on 2026-09-14).
    site_arg = f"siteNumber={site}," if site else ""
    out, seen, limit = [], set(), 100
    with client() as c:
        for _label, scope_arg in _oracle_orc_scopes(row.get("identifier_3")):
            offset, pages = 0, 0
            while True:
                url = (f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
                       f"?onlyData=true&expand=requisitionList.secondaryLocations"
                       f"&finder=findReqs;{site_arg}{scope_arg}limit={limit},offset={offset},sortBy=POSTING_DATES_DESC")
                data = _request(c, "GET", url).json()
                items = (data.get("items") or [{}])[0].get("requisitionList") or []
                for j in items:
                    req_id = str(j.get("Id") or j.get("RequisitionNumber"))
                    if req_id in seen:
                        continue
                    seen.add(req_id)
                    locs = [j.get("PrimaryLocation")] + list(j.get("secondaryLocations") or [])
                    out.append(N.base(
                        req_id=req_id,
                        title=j.get("Title"),
                        url=f"{host}/hcmUI/CandidateExperience/en/sites/{site}/requisitions/preview/{j.get('Id')}",
                        location_primary=j.get("PrimaryLocation"),
                        locations=N.locations_json(locs),
                        country=j.get("PrimaryLocationCountry"),
                        workplace_type=N.workplace_type(j.get("WorkplaceTypeCode") or j.get("WorkplaceType"), j.get("PrimaryLocation")),
                        employment_type=N.employment_type(j.get("JobSchedule") or j.get("WorkerType")),
                        job_family=j.get("JobFamily") or j.get("JobFunction"),
                        job_level=j.get("ManagerLevel"),
                        posted_at=N.parse_date(j.get("PostedDate")),
                        posting_end_at=N.parse_date(j.get("PostingEndDate")),
                        description_text=None,  # list only carries a teaser; detail fills it
                        raw_json=N.raw(j),
                    ))
                pages += 1
                offset += limit
                if len(items) < limit:
                    break
                if max_pages and pages >= max_pages:
                    return Truncated(out)
                time.sleep(PAGE_DELAY)
    return out


def oracle_orc_detail(row, posting):
    host, site = row["identifier_1"].rstrip("/"), row["identifier_2"]
    site_arg = f",siteNumber={site}" if site else ""
    url = (f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
           f'?expand=all&onlyData=true&finder=ById;Id="{posting["req_id"]}"{site_arg}')
    with client() as c:
        items = _request(c, "GET", url).json().get("items") or []
    if not items:
        raise Gone(f"no detail items {url}")
    d = items[0]
    parts = [d.get("ExternalDescriptionStr"),
             f"<p>Responsibilities</p>{d['ExternalResponsibilitiesStr']}" if d.get("ExternalResponsibilitiesStr") else None,
             f"<p>Qualifications</p>{d['ExternalQualificationsStr']}" if d.get("ExternalQualificationsStr") else None]
    text = N.html_to_text("\n".join(p for p in parts if p))
    pay = N.pay_from_text(text)
    locs = [d.get("PrimaryLocation")] + list(d.get("secondaryLocations") or [])
    return dict(
        description_text=text,
        locations=N.locations_json(locs) or posting.get("locations"),
        workplace_type=N.workplace_type(d.get("WorkplaceTypeCode") or d.get("WorkplaceType"), *[l if isinstance(l, str) else "" for l in locs]) or posting.get("workplace_type"),
        job_level=d.get("JobLevel") or posting.get("job_level"),
        posted_at=N.parse_date(d.get("ExternalPostedStartDate")) or posting.get("posted_at"),
        posting_end_at=N.parse_date(d.get("ExternalPostedEndDate")) or posting.get("posting_end_at"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


# ================================================================ Greenhouse
# 2026-09-22: Stripe's Greenhouse feed says only "US" for most US roles, which the screen reads as a
# nationwide listing -- flagged, never rejected -- so an office-only role in Chicago surfaced exactly like a
# remote one. Stripe's own careers index carries the real locations for every listing in ONE request: each
# listing's greenhouseId plus indices into a location table whose entries are marked remote or office.
# Stripe's published rule (on every remote listing): "A remote location is defined as being 35 miles
# (56 kilometers) or more from one of our offices"; office-assigned staff spend at least 50% of the month
# in their office -- hence remote vs hybrid below.
_STRIPE_INDEX_URL = "https://stripe.com/jobs/search"
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def _stripe_location_index(c):
    """{greenhouse id: [{"name", "remote", "countryCode"}, ...]} for every listing on stripe.com."""
    html = _request(c, "GET", _STRIPE_INDEX_URL).text
    data = json.loads(_NEXT_DATA_RE.search(html).group(1))["props"]["pageProps"]["jobIndexData"]
    table = data["filters"]["locations"]
    return {str(l["greenhouseId"]): [table[i] for i in (l.get("locationIndices") or []) if 0 <= i < len(table)]
            for l in data["listings"]}


# Greenhouse board token -> a function returning a per-job location index from the employer's own site.
_GREENHOUSE_LOCATION_INDEX = {"stripe": _stripe_location_index}


def _indexed_location(entries):
    """(location_primary, [locations], workplace_type) from an employer-index entry list, or None."""
    names = [e.get("name") for e in entries if e.get("name")]
    if not names:
        return None
    if any(e.get("remote") and e.get("countryCode") == "US" for e in entries):
        workplace = "remote"
    elif any(not e.get("remote") for e in entries):
        workplace = "hybrid"
    else:
        workplace = None   # remote only outside the US -- leave it to the country rules
    return names[0], names, workplace


def greenhouse_jobs(row, max_pages=None):
    token = quote(row["identifier_1"], safe="")
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
    with client() as c:
        data = _request(c, "GET", url).json()
        index = None
        indexer = _GREENHOUSE_LOCATION_INDEX.get(row["identifier_1"])
        if indexer is not None:
            try:
                index = indexer(c)
            except Exception:  # noqa: BLE001 -- the feed's own location is still a valid (if thin) fallback
                index = None
    out = []
    for j in data.get("jobs") or []:
        loc = (j.get("location") or {}).get("name")
        offices = [o.get("name") for o in (j.get("offices") or [])]
        text = N.html_to_text(j.get("content"))
        pay = N.pay_from_text(text)
        real = _indexed_location((index or {}).get(str(j.get("id"))) or [])
        if real:
            loc_primary, loc_list, workplace = real
        else:
            loc_primary, loc_list = loc, [loc] + offices
            workplace = N.workplace_type(None, loc, *offices)
        out.append(N.base(
            req_id=str(j.get("id")),
            title=j.get("title"),
            url=j.get("absolute_url"),
            location_primary=loc_primary,
            locations=N.locations_json(loc_list),
            workplace_type=workplace,
            job_family=", ".join(d.get("name") for d in (j.get("departments") or []) if d.get("name")) or None,
            posted_at=N.parse_date(j.get("first_published") or j.get("updated_at")),
            posting_end_at=N.parse_date(j.get("application_deadline")),
            pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
            pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
            description_text=text,
            raw_json=N.raw({k: v for k, v in j.items() if k != "content"}),
        ))
    return out


# ================================================================ Lever
def lever_text(j: dict) -> str:
    """Opening + every `lists` section (with its heading) + closing, as plain text."""
    parts = [j.get("descriptionPlain") or N.html_to_text(j.get("description"))]
    for section in j.get("lists") or []:
        body = N.html_to_text(section.get("content"))
        heading = (section.get("text") or "").strip()
        if body:
            parts.append(f"{heading}\n{body}" if heading else body)
    parts.append(j.get("additionalPlain") or N.html_to_text(j.get("additional")))
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def lever_jobs(row, max_pages=None):
    company = quote(row["identifier_1"], safe="")
    url = f"https://api.lever.co/v0/postings/{company}?mode=json"
    with client() as c:
        data = _request(c, "GET", url).json()
    out = []
    for j in data or []:
        cats = j.get("categories") or {}
        sal = j.get("salaryRange") or {}
        loc = cats.get("location")
        all_locs = [loc] + list(cats.get("allLocations") or [])
        # Lever splits a posting into three parts: `description` is the opening blurb, `lists` holds every
        # duties / requirements / skills section, and `additional` is the closing (EEO, benefits). Reading only
        # the first and last captured the wrapper and dropped the job itself.
        text = lever_text(j)
        pay = None if sal.get("min") else N.pay_from_text(text)
        out.append(N.base(
            req_id=j.get("id"),
            title=j.get("text"),
            url=j.get("hostedUrl"),
            location_primary=loc,
            locations=N.locations_json(all_locs),
            country=j.get("country"),
            workplace_type=N.workplace_type(j.get("workplaceType"), *[l for l in all_locs if l]),
            employment_type=N.employment_type(cats.get("commitment")),
            job_family=cats.get("team") or cats.get("department"),
            pay_min=sal.get("min") or (pay[0] if pay else None),
            pay_max=sal.get("max") or (pay[1] if pay else None),
            pay_currency=sal.get("currency"),
            pay_interval=("year" if "year" in str(sal.get("interval", "")) else "hour" if "hour" in str(sal.get("interval", "")) else None) if sal.get("min") else (pay[2] if pay else None),
            pay_source="ats" if sal.get("min") else ("text" if pay else None),
            posted_at=N.parse_date(j.get("createdAt")),
            description_text=text,
            raw_json=N.raw({k: v for k, v in j.items() if k not in ("description", "descriptionPlain", "descriptionBody", "descriptionBodyPlain", "additional", "additionalPlain", "lists", "opening", "openingPlain")}),
        ))
    return out


# ================================================================ Ashby
# The public posting API (api.ashbyhq.com/posting-api/job-board/<org>) carries every JD in one call,
# but an org can switch it off: EvenUp (2026-12-16) answers 404 there while jobs.ashbyhq.com/evenup
# lists 45 jobs. The hosted page itself reads the non-user GraphQL endpoint, so a 404 falls back to
# it: the board query lists postings without a JD, and `ashby_detail` fetches each JD (one GraphQL
# call per posting, through the normal budgeted detail stage).
ASHBY_GQL = "https://jobs.ashbyhq.com/api/non-user-graphql"
_ASHBY_BOARD_Q = ("query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) { "
                  "jobBoard: jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) { "
                  "teams { id name } jobPostings { id title teamId locationName workplaceType employmentType "
                  "secondaryLocations { locationName } compensationTierSummary } } }")
_ASHBY_POSTING_Q = ("query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) { "
                    "jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, "
                    "jobPostingId: $jobPostingId) { id title descriptionHtml publishedDate "
                    "compensationTierSummary } }")


def _ashby_gql(c, op, query, variables):
    d = _request(c, "POST", f"{ASHBY_GQL}?op={op}",
                 json={"operationName": op, "variables": variables, "query": query}).json()
    if d.get("errors"):
        raise RuntimeError(f"Ashby GraphQL {op}: {str(d['errors'])[:160]}")
    return d.get("data") or {}


def _ashby_gql_jobs(c, row):
    org = row["identifier_1"]
    board = _ashby_gql(c, "ApiJobBoardWithTeams", _ASHBY_BOARD_Q,
                       {"organizationHostedJobsPageName": org}).get("jobBoard")
    if not board:
        # Never return [] for an unread board: the close pass would take every posting down.
        raise RuntimeError(f"{row['employer']}: Ashby posting API 404 and no GraphQL job board for {org!r}")
    teams = {t.get("id"): t.get("name") for t in board.get("teams") or []}
    out = []
    for j in board.get("jobPostings") or []:
        loc = j.get("locationName")
        secondary = [s.get("locationName") for s in (j.get("secondaryLocations") or []) if isinstance(s, dict)]
        pay = N.pay_from_text(j.get("compensationTierSummary"))
        out.append(N.base(
            req_id=j.get("id"),
            title=j.get("title"),
            url=f"https://jobs.ashbyhq.com/{quote(org, safe='')}/{j.get('id')}",
            location_primary=loc,
            locations=N.locations_json([loc] + secondary),
            workplace_type=N.workplace_type(j.get("workplaceType"), loc, *secondary),
            employment_type=N.employment_type(j.get("employmentType")),
            job_family=teams.get(j.get("teamId")),
            pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
            pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
            raw_json=N.raw({**j, "_source": "graphql"}),
        ))
    return out


def ashby_detail(row, posting):
    """JD for a posting listed through the GraphQL fallback. A null jobPosting means it was taken down."""
    with client() as c:
        p = _ashby_gql(c, "ApiJobPosting", _ASHBY_POSTING_Q,
                       {"organizationHostedJobsPageName": row["identifier_1"],
                        "jobPostingId": posting["req_id"]}).get("jobPosting")
    if not p:
        raise Gone(f"Ashby posting {posting['req_id']} not on {row['identifier_1']}")
    text = N.html_to_text(p.get("descriptionHtml"))
    pay = N.pay_from_text(p.get("compensationTierSummary")) or N.pay_from_text(text)
    return dict(
        description_text=text,
        posted_at=N.parse_date(p.get("publishedDate")),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


def ashby_jobs(row, max_pages=None):
    org = quote(row["identifier_1"], safe="")
    url = f"https://api.ashbyhq.com/posting-api/job-board/{org}"
    with client() as c:
        try:
            data = _request(c, "GET", url).json()
        except Gone:                                    # 404/410: posting API switched off for this org
            return _ashby_gql_jobs(c, row)
    out = []
    for j in data.get("jobs") or []:
        loc = j.get("location")
        secondary = [s.get("location") for s in (j.get("secondaryLocations") or []) if isinstance(s, dict)]
        text = j.get("descriptionPlain") or N.html_to_text(j.get("descriptionHtml"))
        comp = j.get("compensation") or {}
        tiers = comp.get("compensationTiers") or comp.get("compensationTierSummary") or []
        pay = N.pay_from_text(comp.get("compensationTierSummary") if isinstance(comp.get("compensationTierSummary"), str) else None) or N.pay_from_text(text)
        out.append(N.base(
            req_id=j.get("id"),
            title=j.get("title"),
            url=j.get("jobUrl") or j.get("applyUrl"),
            location_primary=loc,
            locations=N.locations_json([loc] + secondary),
            workplace_type=N.workplace_type(j.get("workplaceType") or j.get("isRemote"), loc, *secondary),
            employment_type=N.employment_type(j.get("employmentType")),
            job_family=j.get("department") or j.get("team"),
            pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
            pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
            posted_at=N.parse_date(j.get("publishedAt")),
            description_text=text,
            raw_json=N.raw({k: v for k, v in j.items() if k not in ("descriptionHtml", "descriptionPlain")}),
        ))
    return out


# ================================================================ Workable
def workable_jobs(row, max_pages=None):
    slug = quote(row["identifier_1"], safe="")
    url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
    body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
    out, pages = [], 0
    with client() as c:
        while True:
            data = _request(c, "POST", url, json=body, headers={"Accept": "application/json"}).json()
            for j in data.get("results") or []:
                locs = [_workable_loc(l) for l in (j.get("locations") or [j.get("location")])]
                out.append(N.base(
                    req_id=j.get("shortcode") or str(j.get("id")),
                    title=j.get("title"),
                    url=f"https://apply.workable.com/{row['identifier_1']}/j/{j.get('shortcode')}/",
                    location_primary=_workable_loc(j.get("location")),
                    locations=N.locations_json(locs),
                    country=(j.get("location") or {}).get("countryCode"),
                    workplace_type=N.workplace_type(j.get("workplace") or j.get("remote"), *locs),
                    employment_type=N.employment_type({"full": "full time", "part": "part time"}.get(j.get("type"), j.get("type"))),
                    job_family=", ".join(j.get("department") or []) or None,
                    posted_at=N.parse_date(j.get("published")),
                    raw_json=N.raw(j),
                ))
            pages += 1
            token = data.get("nextPage")
            if not token or not data.get("results"):
                break
            if max_pages and pages >= max_pages:
                return Truncated(out)
            body = dict(body, token=token)
            time.sleep(PAGE_DELAY)
    return out


def _workable_loc(l):
    if not isinstance(l, dict):
        return l
    return ", ".join(x for x in (l.get("city"), l.get("region"), l.get("country")) if x) or None


def workable_detail(row, posting):
    slug = quote(row["identifier_1"], safe="")
    url = f"https://apply.workable.com/api/v2/accounts/{slug}/jobs/{posting['req_id']}"
    with client() as c:
        d = _request(c, "GET", url, headers={"Accept": "application/json"}).json()
    if d.get("state") and d["state"] != "published":
        raise Gone(f"state={d['state']} {url}")
    parts = [d.get("description"), d.get("requirements"), d.get("benefits")]
    text = N.html_to_text("\n".join(p for p in parts if p))
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


# ================================================================ BambooHR
def _bamboo_loc(j):
    al = j.get("atsLocation") or {}
    return ", ".join(x for x in (al.get("city"), al.get("state") or al.get("province"), al.get("country")) if x) or None


def bamboohr_jobs(row, max_pages=None):
    sub = row["identifier_1"]
    with client() as c:
        data = _request(c, "GET", f"https://{sub}.bamboohr.com/careers/list", headers={"Accept": "application/json"}).json()
    out = []
    for j in data.get("result") or []:
        loc = _bamboo_loc(j)
        remote = str(j.get("isRemote") or "").lower() in ("yes", "true", "1") or j.get("locationType") == "2"
        out.append(N.base(
            req_id=str(j.get("id")),
            title=j.get("jobOpeningName"),
            url=f"https://{sub}.bamboohr.com/careers/{j.get('id')}",
            location_primary=loc,
            locations=N.locations_json([loc]),
            country=(j.get("atsLocation") or {}).get("country"),
            workplace_type="remote" if remote else N.workplace_type(None, loc),
            employment_type=N.employment_type(j.get("employmentStatusLabel") or j.get("employmentType")),
            job_family=j.get("departmentLabel"),
            raw_json=N.raw(j),
        ))
    return out


def bamboohr_detail(row, posting):
    sub = row["identifier_1"]
    with client() as c:
        data = _request(c, "GET", f"https://{sub}.bamboohr.com/careers/{posting['req_id']}/detail",
                        headers={"Accept": "application/json"}).json()
    jo = (data.get("result") or {}).get("jobOpening") or {}
    if not jo:
        raise Gone(f"no jobOpening for {posting['req_id']}")
    text = N.html_to_text(jo.get("description"))
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        posted_at=N.parse_date(jo.get("datePosted")) or posting.get("posted_at"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


# ================================================================ SmartRecruiters
def smartrecruiters_jobs(row, max_pages=None):
    company = quote(row["identifier_1"], safe="")  # case-sensitive; a wrong id returns 200 with 0 jobs
    out, offset, limit, pages = [], 0, 100, 0
    with client() as c:
        while True:
            url = f"https://api.smartrecruiters.com/v1/companies/{company}/postings?limit={limit}&offset={offset}"
            data = _request(c, "GET", url, headers={"Accept": "application/json"}).json()
            items = data.get("content") or []
            for j in items:
                lo = j.get("location") or {}
                loc = lo.get("fullLocation") or ", ".join(x for x in (lo.get("city"), lo.get("region"), lo.get("country")) if x) or None
                wt = "remote" if lo.get("remote") else "hybrid" if lo.get("hybrid") else None
                out.append(N.base(
                    req_id=str(j.get("id")),
                    title=j.get("name"),
                    url=f"https://jobs.smartrecruiters.com/{row['identifier_1']}/{j.get('id')}",
                    location_primary=loc,
                    locations=N.locations_json([loc]),
                    country=(lo.get("country") or "").upper() or None,
                    workplace_type=wt or N.workplace_type(None, loc),
                    employment_type=N.employment_type((j.get("typeOfEmployment") or {}).get("label")),
                    job_family=(j.get("function") or {}).get("label") or (j.get("department") or {}).get("label"),
                    job_level=(j.get("experienceLevel") or {}).get("label"),
                    posted_at=N.parse_date(j.get("releasedDate")),
                    raw_json=N.raw(j),
                ))
            pages += 1
            offset += limit
            if len(items) < limit or offset >= (data.get("totalFound") or 0):
                break
            if max_pages and pages >= max_pages:
                return Truncated(out)
            time.sleep(PAGE_DELAY)
    return out


def smartrecruiters_detail(row, posting):
    company = quote(row["identifier_1"], safe="")
    with client() as c:
        d = _request(c, "GET", f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{posting['req_id']}",
                     headers={"Accept": "application/json"}).json()
    if d.get("active") is False:
        raise Gone(f"inactive {posting['req_id']}")
    secs = (d.get("jobAd") or {}).get("sections") or {}
    parts = [(secs.get(k) or {}).get("text") for k in ("jobDescription", "qualifications", "additionalInformation", "companyDescription")]
    text = N.html_to_text("\n".join(p for p in parts if p))
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        url=d.get("postingUrl") or posting.get("url"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


# ================================================================ USAJobs
# Not a whole-board pull like every adapter above: it is a KEYWORD search (the same phrases
# backend/profile.py already holds for sweep.py's older aggregator pass, so nothing is
# duplicated), paged over data.usajobs.gov. Sprint plan §22.1 "Known gap": sweep.py's own
# usajobs() only feeds the rule engine and never reaches DuckDB, so federal postings skipped
# the whole cascade (coverage, models, rank, report). This adapter puts them in it.
#
# The search API returns the full duties/qualifications text inline, so description_text is
# complete from the list call alone -- this platform is deliberately absent from _DETAIL and
# never spends detail budget.
#
# CLOSING: a keyword result set never enumerates the board, so a posting missing from it is
# never evidence it's gone -- the list call always comes back `Truncated`, which already makes
# record_board's absence-based close-pass a no-op for this platform (see backend/ats/store.py's
# CLOSE_BY_DATE_PLATFORMS / close_expired_postings, called from backend/ats/sweep.py). The
# posting's own ApplicationCloseDate (-> posting_end_at) is the only thing that ever closes it.
USAJOBS_HOST = "https://data.usajobs.gov/api/search"
USAJOBS_PAGE = 500   # API's documented ResultsPerPage ceiling

# Values meaning "no clearance required". Anything else becomes one sentence in the OBTAINABLE form
# ("ability to obtain and maintain a Secret security clearance"): a federal agency sponsors the
# investigation as a condition of employment, so the structured field states the position's level,
# not something the applicant must already hold. screen.clearance_call reads that as `sponsored`
# (a flag, never a reject). A posting that truly needs a clearance held on day one says so in its
# Requirements text, which is also in description_text, and the rule rejects on that.
_USAJOBS_NO_CLEARANCE = {"", "none", "not required", "not applicable", "n/a", "none required"}


def _usajobs_creds():
    key, email = os.getenv("USAJOBS_API_KEY"), os.getenv("USAJOBS_EMAIL")
    if not key or not email:
        return None
    return key, email


def _usajobs_clearance_line(value):
    v = (value or "").strip()
    if not v or v.lower() in _USAJOBS_NO_CLEARANCE:
        return None
    return (f"Security clearance: the agency sponsors the investigation; ability to obtain and maintain "
            f"a {v} security clearance is a condition of employment.")


def _usajobs_flag(value):
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return value


def _usajobs_workplace(details, *locs):
    if _usajobs_flag(details.get("RemoteIndicator")):
        return "remote"
    # 2026-09-22: USAJobs states telework eligibility on every posting. Not telework-eligible means full-time
    # in person (and federal return-to-office is full-time on-site) -- read it as `onsite`, not "unknown",
    # or a DC posting screens as "office days not stated". Telework-eligible means some days in office.
    telework = _usajobs_flag(details.get("TeleworkEligible"))
    if telework is False:
        return "onsite"
    if telework is True:
        return "hybrid"
    return N.workplace_type(None, *locs)


def _usajobs_grade(m, details):
    code = (m.get("JobGrade") or [{}])[0].get("Code") or ""
    lo, hi = details.get("LowGrade") or "", details.get("HighGrade") or ""
    if not (code or lo or hi):
        return None
    return f"{code}-{lo}/{hi}".strip("-/")


def _usajobs_position(m, control_number=None):
    """One SearchResultItem's MatchedObjectDescriptor -> normalized posting. `control_number` is the
    item's MatchedObjectId (the USAJobs control number, unique per announcement)."""
    details = (m.get("UserArea") or {}).get("Details") or {}
    locs = [l.get("LocationName") for l in (m.get("PositionLocation") or []) if l.get("LocationName")]
    pay = (m.get("PositionRemuneration") or [{}])[0]
    lo, hi = pay.get("MinimumRange"), pay.get("MaximumRange")
    rate = (pay.get("RateIntervalCode") or "").lower()
    interval = "hour" if "hour" in rate else ("year" if (lo or hi) else None)
    duties = [d for d in (details.get("MajorDuties") or []) if d]
    parts = [
        details.get("JobSummary"),
        m.get("QualificationSummary"),
        ("Duties\n" + "\n".join(f"- {d}" for d in duties)) if duties else None,
        details.get("Education"),
        details.get("Requirements"),
        details.get("Evaluations"),
        _usajobs_clearance_line(details.get("SecurityClearance")),
        details.get("OtherInformation"),
    ]
    text = "\n\n".join(p for p in parts if p) or None
    country = (m.get("PositionLocation") or [{}])[0].get("CountryCode") or "US"
    return N.base(
        req_id=str(control_number or m.get("PositionID") or ""),
        title=m.get("PositionTitle"),
        url=m.get("PositionURI"),
        location_primary=m.get("PositionLocationDisplay") or (locs[0] if locs else None),
        locations=N.locations_json(locs),
        country=country,
        workplace_type=_usajobs_workplace(details, *locs, m.get("PositionLocationDisplay") or ""),
        employment_type=N.employment_type(
            (m.get("PositionSchedule") or [{}])[0].get("Name")
            or (m.get("PositionOfferingType") or [{}])[0].get("Name")),
        # `employer` is fixed for the whole board (see usajobs_jobs); the real hiring agency is
        # kept here so it isn't lost, not in `employer` -- see the registry note in the README.
        job_family=m.get("OrganizationName") or (m.get("JobCategory") or [{}])[0].get("Name"),
        job_level=_usajobs_grade(m, details),
        pay_min=int(float(lo)) if lo else None, pay_max=int(float(hi)) if hi else None,
        pay_currency="USD" if (lo or hi) else None,
        pay_interval=interval, pay_source="ats" if (lo or hi) else None,
        posted_at=N.parse_date(m.get("PublicationStartDate")),
        posting_end_at=N.parse_date(m.get("ApplicationCloseDate")),
        description_text=text,
        raw_json=N.raw(m),
    )


def usajobs_jobs(row, max_pages=None):
    """Pages every phrase in backend/profile.py's FUNCTION_PHRASES + SEPARATE_PASS_PHRASES
    through the USAJobs search API, de-duplicated by control number. Always returns a
    `Truncated` list -- see the module comment above; this is a keyword result set, never a
    full board, so it must never be close-passed on absence."""
    creds = _usajobs_creds()
    if creds is None:
        print("USAJobs: USAJOBS_API_KEY/USAJOBS_EMAIL not set -- skipping "
              "(set both in .env to enable; see .env.template)")
        return Truncated([])
    key, email = creds
    headers = {"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": key}
    phrases = P.FUNCTION_PHRASES + P.SEPARATE_PASS_PHRASES
    seen, out = {}, []
    with client() as c:
        for phrase in phrases:
            page, pages = 1, 0
            while True:
                params = {"Keyword": phrase, "ResultsPerPage": USAJOBS_PAGE, "Page": page}
                data = _request(c, "GET", USAJOBS_HOST, params=params, headers=headers).json()
                result = data.get("SearchResult") or {}
                items = result.get("SearchResultItems") or []
                for item in items:
                    m = item.get("MatchedObjectDescriptor") or {}
                    p = _usajobs_position(m, item.get("MatchedObjectId"))
                    if p["req_id"] and p["req_id"] not in seen:
                        seen[p["req_id"]] = True
                        out.append(p)
                pages += 1
                total = result.get("SearchResultCountAll") or 0
                if len(items) < USAJOBS_PAGE or page * USAJOBS_PAGE >= total:
                    break
                if max_pages and pages >= max_pages:
                    break
                page += 1
                time.sleep(PAGE_DELAY)
    return Truncated(out)


# ================================================================ ADP Workforce Now
# Public, unauthenticated OData-style endpoint. Registry: identifier_1 = cid (a GUID),
# identifier_2 = ccId (e.g. "19000101_000001"), identifier_3 unused. The list call is
# thin -- no description -- so this platform gets a fetch_detail, like Workday. A job's
# real id for both the detail call and the apply URL is its `ExternalJobID` custom field
# (the careers-page id); the itemID also resolves but ExternalJobID is preferred, so
# req_id carries whichever one is available and both the detail call and apply URL reuse it.
ADP_HOST = "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1"
ADP_PAGE = 50


def _adp_external_job_id(item):
    fields = (item.get("customFieldGroup") or {}).get("stringFields") or []
    for f in fields:
        if (f.get("nameCode") or {}).get("codeValue") == "ExternalJobID":
            v = f.get("stringValue")
            if v:
                return v
    return None


def _adp_location_texts(item):
    out = []
    for loc in item.get("requisitionLocations") or []:
        name = ((loc.get("nameCode") or {}).get("shortName") or "").strip()
        if name:
            out.append(name)
    return out


def _adp_country(locs):
    for name in locs:
        if name.upper().endswith("US"):
            return "US"
    return None


def _adp_apply_url(cid, ccid, job_id):
    return (f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
            f"?cid={cid}&ccId={ccid}&type=JS&lang=en_US&jobId={job_id}")


def _adp_position(row, item):
    cid, ccid = row["identifier_1"], row["identifier_2"]
    job_id = _adp_external_job_id(item) or item.get("itemID")
    locs = _adp_location_texts(item)
    return N.base(
        req_id=job_id,
        title=item.get("requisitionTitle"),
        url=_adp_apply_url(cid, ccid, job_id),
        location_primary=locs[0] if locs else None,
        locations=N.locations_json(locs),
        country=_adp_country(locs),
        workplace_type=N.workplace_type(None, *locs),
        employment_type=N.employment_type((item.get("workLevelCode") or {}).get("shortName")),
        posted_at=N.parse_date(item.get("postDate")),
        raw_json=N.raw(item),
    )


def adp_jobs(row, max_pages=None):
    """Whole-board pull. ADP's `$skip` is 1-BASED (verified live 2026-09-28 on a 6-posting board:
    $top=2&$skip=0 returns ONE posting, $skip=1 returns postings 1-2, $skip=3 returns 3-4, and a
    $skip past the end returns a body with no `meta`). The first version started at 0, so its first
    page held $top-1 postings and a board of exactly 50, 100, ... postings stopped one short -- and
    the close-pass would then have closed the missed posting as taken down. So: start at 1, step by
    $top, and decide completeness by counting UNIQUE itemIDs against meta.totalNumber rather than by
    $skip arithmetic. Stop on an empty page or a page that adds nothing new; if the unique count is
    still below the reported total, return Truncated so the caller never close-passes a short read."""
    cid, ccid = row["identifier_1"], row["identifier_2"]
    base = f"{ADP_HOST}/job-requisitions?cid={cid}&ccId={ccid}&lang=en_US"
    out, seen, skip, pages, total = [], set(), 1, 0, None
    with client() as c:
        while True:
            data = _request(c, "GET", f"{base}&$top={ADP_PAGE}&$skip={skip}").json()
            items = data.get("jobRequisitions") or []
            if total is None:
                total = (data.get("meta") or {}).get("totalNumber") or 0
            added = 0
            for item in items:
                key = item.get("itemID") or _adp_external_job_id(item)
                if key in seen:
                    continue
                seen.add(key)
                out.append(_adp_position(row, item))
                added += 1
            pages += 1
            # Step by the page the server actually sent: some tenants cap $top at 20 (Lassonde, 2026-10-24),
            # and stepping by ADP_PAGE skipped 30 of every 50 postings.
            skip += len(items) or ADP_PAGE
            if total and len(seen) >= total:
                return out
            if not items or not added:
                return Truncated(out) if total and len(seen) < total else out
            if max_pages and pages >= max_pages:
                return Truncated(out)
            time.sleep(PAGE_DELAY)


def adp_detail(row, posting):
    cid, ccid = row["identifier_1"], row["identifier_2"]
    job_id = posting["req_id"]
    url = f"{ADP_HOST}/job-requisitions/{job_id}?cid={cid}&ccId={ccid}&lang=en_US"
    with client() as c:
        d = _request(c, "GET", url).json()
    text = N.html_to_text(d.get("requisitionDescription"))
    pay = N.pay_from_text(text)
    locs = _adp_location_texts(d)
    return dict(
        description_text=text,
        location_primary=locs[0] if locs else posting.get("location_primary"),
        locations=N.locations_json(locs) or posting.get("locations"),
        country=_adp_country(locs) or posting.get("country"),
        workplace_type=N.workplace_type(None, *locs) or posting.get("workplace_type"),
        employment_type=N.employment_type((d.get("workLevelCode") or {}).get("shortName")) or posting.get("employment_type"),
        posted_at=N.parse_date(d.get("postDate")) or posting.get("posted_at"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


# ================================================================ dispatch

# ================================================================ Eightfold
# Two public API flavors exist, and a tenant answers one or the other:
#   apply/v2/jobs  — richer list (Liberty Mutual); 403 on some tenants (Microsoft)
#   pcsx/search    — thin list (Microsoft, Omnicell); wraps the payload in {"data": ...}
# Both page 10 at a time no matter what `num` says. The list's job_description is a
# truncated preview on apply/v2 and absent on pcsx, so the detail call
# (apply/v2/jobs/<id>, which works even where the apply/v2 list is refused) always
# supplies the JD. Registry: identifier_1 = host URL, identifier_2 = domain.
#
# Microsoft is the exception on both counts. Its pcsx list sends workLocationOption "onsite"
# for nearly every posting (2,454 of 2,455 active on 2026-10-19), remote and hybrid roles
# included, so the list flag is trusted only when it says remote. Its detail comes from
# pcsx/position_details instead, which carries the same JD text (identical hash) plus the
# work site the careers page shows ("0 days / week in-office – remote", "3 days / week
# in-office", "Fully on-site") and the required travel, as custom fields.
EIGHTFOLD_PAGE = 10
_EIGHTFOLD_PCSX_DETAIL_HOSTS = frozenset({"https://apply.careers.microsoft.com"})
_EIGHTFOLD_WORK_SITE_KEYS = ("efcustomTextWorkSite", "efcustomTextOnsiteremote")
_EIGHTFOLD_TRAVEL_KEYS = ("efcustomTextRequiredTravel",)
_DAYS_IN_OFFICE = re.compile(r"(\d+)\s*days?\s*/\s*week\s*in[- ]?office", re.I)


def _eightfold_base(row):
    host = row["identifier_1"].rstrip("/")
    domain = row["identifier_2"]
    if not host.startswith("http") or not domain:
        raise ValueError(f"{row['employer']}: Eightfold row needs host URL (identifier_1) and domain (identifier_2)")
    return host, domain


def _eightfold_workplace(value, *locs):
    v = (value or "").lower()
    if v.startswith("remote"):
        return "remote"
    return N.workplace_type(v or None, *locs)


def _eightfold_list_flag(host, p):
    """The list record's workplace flag, or None where the tenant's flag is known to be wrong
    unless it says remote (see the section comment). A None leaves the stored value alone on
    upsert, so the detail stage's work site survives every later list pull."""
    v = p.get("work_location_option") or p.get("workLocationOption")
    if host in _EIGHTFOLD_PCSX_DETAIL_HOSTS and not (v or "").lower().startswith("remote"):
        return None
    return v


def _eightfold_custom(d, keys):
    """First non-empty custom field among `keys`; Eightfold wraps each in a one-item list."""
    for k in keys:
        v = d.get(k)
        if isinstance(v, list):
            v = next((x for x in v if isinstance(x, str) and x.strip()), None)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _work_site_type(text):
    """'0 days / week in-office – remote' -> remote; 'N days / week in-office' -> hybrid;
    anything else ('Fully on-site', 'On-site', 'Remote') through the shared mapper."""
    if not text:
        return None
    m = _DAYS_IN_OFFICE.search(text)
    if m:
        return "remote" if int(m.group(1)) == 0 else "hybrid"
    return N.workplace_type(text)


def _eightfold_position(host, p):
    """One list record (either flavor) -> normalized posting. Never sets
    description_text: the list JD is a preview, and the detail stage fills it."""
    ef_id = p.get("id")
    locs = [l for l in (p.get("locations") or []) if l]
    if p.get("location") and p["location"] not in locs:
        locs.insert(0, p["location"])
    url = p.get("canonicalPositionUrl") or (host + p["positionUrl"] if p.get("positionUrl") else f"{host}/careers/job/{ef_id}")
    posted = p.get("postedTs") or p.get("t_update") or p.get("creationTs") or p.get("t_create")
    # Eightfold's own id is the unique key; a display_job_id is reused when one req is
    # posted in several locations (Microsoft: 21 of 2,240 on 2026-09-15). The display id
    # stays in raw_json.
    return N.base(
        req_id=str(ef_id),
        title=p.get("name") or p.get("posting_name"),
        url=url,
        location_primary=locs[0] if locs else None,
        locations=N.locations_json(locs),
        workplace_type=_eightfold_workplace(_eightfold_list_flag(host, p), *locs),
        job_family=p.get("department") or None,
        posted_at=N.parse_date(posted),
        raw_json=N.raw({k: v for k, v in p.items() if k != "job_description"}),
        _ef_id=ef_id,
    )


def _eightfold_pages(c, url, host, max_pages):
    """One ordered pass over a board. Returns (postings, count, truncated)."""
    out, start, total, pages = [], 0, None, 0
    while True:
        data = _request(c, "GET", f"{url}&start={start}&num={EIGHTFOLD_PAGE}").json()
        if "data" in data and "positions" not in data:  # pcsx wrapper
            data = data["data"] or {}
        positions = data.get("positions") or []
        if total is None:
            total = int(data.get("count") or 0)
        out.extend(_eightfold_position(host, p) for p in positions)
        pages += 1
        start += EIGHTFOLD_PAGE
        if not positions:
            # A tenant that omits `count` reports total=0 even with real postings (found on a
            # board that returned a full first page of 10 with no `count` field at all); a
            # non-empty page under total=0 is never a complete board, so it must come back
            # Truncated or the close-pass reads every other posting as taken down.
            return out, total, bool(out) and not total
        if total and start >= total:
            return out, total, False
        if max_pages and pages >= max_pages:
            return out, total, True
        time.sleep(PAGE_DELAY)


def _eightfold_places_jobs(row, places, max_pages=None, log=print):
    """PlacesPulled -- one Eightfold `query=` search per place (sprint plan §31.3), unioned on the
    Eightfold id and location-checked in code, same shape as _workday_places_jobs."""
    from . import bridge as B
    from urllib.parse import quote as _q

    host, domain = _eightfold_base(row)
    page_cap = max_pages or B.PLACE_PAGE_CAP
    seen, place_status = {}, {}
    with client() as c:
        base = None
        for cand in (f"{host}/api/apply/v2/jobs?domain={domain}", f"{host}/api/pcsx/search?domain={domain}"):
            resp = c.get(f"{cand}&start=0&num=1")
            if resp.status_code == 403:
                continue
            resp.raise_for_status()
            base = cand
            break
        if base is None:
            raise RuntimeError(f"{row['employer']}: both Eightfold list endpoints refused (403)")
        for place in places:
            query = place.get("search_text") or place["place"]
            try:
                got, _total, truncated = _eightfold_pages(c, f"{base}&query={_q(query)}", host, page_cap)
            except Exception as e:  # noqa: BLE001 — one bad place must not stop the others
                log(f"    place {place['place']!r}: FAILED — {type(e).__name__}: {str(e)[:90]}")
                place_status[place["place"]] = False
                continue
            if truncated:
                log(f"    place {place['place']!r}: hit the {page_cap}-page cap -- not closing on this place")
            place_status[place["place"]] = not truncated
            city, parsed_state = B.parse_place(place["place"])
            state = place.get("state") or parsed_state
            allow_no_state = bool(place.get("allow_no_state"))
            dropped = multi_site = 0
            for p in got:
                loc = p.get("location_primary") or ""
                if B.is_multi_site_text(loc):
                    multi_site += 1
                    continue
                if not B.location_matches(loc, city, state, allow_no_state=allow_no_state):
                    dropped += 1
                    continue
                key = p.get("req_id") or p.get("url")
                entry = seen.get(key)
                if entry is None:
                    entry = p
                    entry["_bridge_places"] = []
                    seen[key] = entry
                if place["place"] not in entry["_bridge_places"]:
                    entry["_bridge_places"].append(place["place"])
            if dropped or multi_site:
                log(f"    place {place['place']!r}: dropped {dropped} result(s) whose location text "
                    f"did not actually name this place, {multi_site} multi-site result(s) skipped")
    return PlacesPulled(list(seen.values()), place_status)


def eightfold_jobs(row, max_pages=None, scope=None):
    if scope and scope.get("strategy") == "places":
        return _eightfold_places_jobs(row, scope.get("places") or [], max_pages=max_pages)
    host, domain = _eightfold_base(row)
    with client() as c:
        base = None
        for cand in (f"{host}/api/apply/v2/jobs?domain={domain}", f"{host}/api/pcsx/search?domain={domain}"):
            resp = c.get(f"{cand}&start=0&num=1")
            if resp.status_code == 403:
                continue
            resp.raise_for_status()
            base = cand
            break
        if base is None:
            raise RuntimeError(f"{row['employer']}: both Eightfold list endpoints refused (403)")
        # identifier_3 = an optional location filter ("United States"): Lockheed Martin's board is
        # global (6,867) and filters to 6,613 US postings with it (2026-11-27). The count the board
        # reports is then the filtered count, so the completeness check below still holds.
        loc_filter = (row.get("identifier_3") or "").strip()
        if loc_filter:
            base = f"{base}&location={quote(loc_filter)}"

        # Pages shift while a long pull runs: a posting the employer refreshes jumps to
        # the top of the timestamp order and everything under it moves one slot, so a
        # 224-page pull (Microsoft) both repeats and skips postings. A second pass in the
        # other order fills most gaps; if the union is still short of the board's own
        # count, the pull is reported truncated so nothing gets closed on its account.
        seen = {}
        truncated = False
        for order in ("timestamp", "relevance"):
            got, total, cut = _eightfold_pages(c, f"{base}&sort_by={order}", host, max_pages)
            truncated = truncated or cut
            for p in got:
                seen.setdefault(p["req_id"], p)
            if cut or len(seen) >= total:
                break
    # The board's own count also moves during a long pull (Microsoft: 2,240 -> 2,237 in
    # 200 s), so an exact match is rare on a big board. A union within 0.5% (at least 3)
    # of the count is treated as complete; a missed posting that was already in the DB
    # is closed and then reopened on the next run, which is self-healing.
    out = list(seen.values())
    if truncated or len(out) < total - max(3, int(total * 0.005)):
        return Truncated(out)
    return out


def _eightfold_detail_fields(d, posting):
    locs = [l for l in (d.get("locations") or []) if l]
    if d.get("location") and d["location"] not in locs:
        locs.insert(0, d["location"])
    text = N.html_to_text(d.get("job_description"))
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        location_primary=locs[0] if locs else posting.get("location_primary"),
        locations=N.locations_json(locs) if locs else posting.get("locations"),
        workplace_type=_eightfold_workplace(d.get("work_location_option"), *locs) or posting.get("workplace_type"),
        job_family=d.get("department") or posting.get("job_family"),
        posted_at=N.parse_date(d.get("t_update") or d.get("t_create")) or posting.get("posted_at"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


def eightfold_detail(row, posting):
    host, domain = _eightfold_base(row)
    ef_id = posting.get("_ef_id")
    if ef_id is None:
        m = re.search(r"/job/(\d+)", posting.get("url") or "")
        if not m:
            raise ValueError("posting has no Eightfold id to fetch detail with")
        ef_id = m.group(1)
    with client() as c:
        if host in _EIGHTFOLD_PCSX_DETAIL_HOSTS:
            d = (_request(c, "GET", f"{host}/api/pcsx/position_details?position_id={ef_id}"
                                    f"&domain={domain}&hl=en").json().get("data") or {})
            if not d.get("id"):
                raise Gone(f"empty detail for {ef_id}")
            return _eightfold_pcsx_detail_fields(d, posting)
        d = _request(c, "GET", f"{host}/api/apply/v2/jobs/{ef_id}?domain={domain}").json()
    if not d.get("id"):
        raise Gone(f"empty detail for {ef_id}")
    return _eightfold_detail_fields(d, posting)


def _eightfold_pcsx_detail_fields(d, posting):
    """A pcsx/position_details payload -> the same fields as the apply/v2 detail, with
    workplace_type taken from the work-site custom field when the tenant sends one, and the
    work-site and travel text kept as stated."""
    f = _eightfold_detail_fields({"job_description": d.get("jobDescription"), "location": d.get("location"),
                                  "locations": d.get("locations"), "department": d.get("department"),
                                  "t_update": d.get("postedTs"), "t_create": d.get("creationTs")}, posting)
    site = _eightfold_custom(d, _EIGHTFOLD_WORK_SITE_KEYS)
    f["workplace_type"] = _work_site_type(site) or f["workplace_type"]
    f["work_site"] = site
    f["travel"] = _eightfold_custom(d, _EIGHTFOLD_TRAVEL_KEYS)
    return f


# ================================================================ Paylocity
# No public JSON endpoint that works for every company: the documented v2 feed
# (recruiting/v2/api/feed/jobs/<guid>) returns an empty list when the company hasn't
# enabled it. The all-jobs page embeds the full listing, descriptions included, as a
# `window.pageData = {...};` script block, but its Description is a ~110-char teaser,
# so the detail stage reads the job-preview-details block of each job's Details page. Registry: identifier_1 = company GUID (from the jobs/All/<guid>/
# URL a job's Details page links to), identifier_2 = the cosmetic slug after it.
_PAYLOCITY_PAGEDATA = re.compile(r"window\.pageData\s*=\s*(\{.*?\});\s*\n", re.S)


def paylocity_jobs(row, max_pages=None):
    guid, slug = row["identifier_1"], row["identifier_2"] or "jobs"
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", guid or ""):
        raise ValueError(f"{row['employer']}: Paylocity row needs the company GUID in identifier_1")
    url = f"https://recruiting.paylocity.com/recruiting/jobs/All/{guid}/{slug}"
    with client() as c:
        resp = _request(c, "GET", url)
    if "JobNotFound" in str(resp.url):
        raise RuntimeError(f"{row['employer']}: Paylocity company {guid} not found (redirected to JobNotFound)")
    m = _PAYLOCITY_PAGEDATA.search(resp.text)
    if not m:
        raise RuntimeError(f"{row['employer']}: no pageData block on {url}")
    return _paylocity_positions(json.loads(m.group(1)).get("Jobs") or [])


def _paylocity_positions(jobs):
    out = []
    for j in jobs:
        if j.get("IsInternal"):
            continue
        loc = j.get("JobLocation") or {}
        name = j.get("LocationName") or loc.get("Name")
        metro = loc.get("Metro")
        out.append(N.base(
            req_id=str(j.get("JobId")),
            title=j.get("JobTitle"),
            url=f"https://recruiting.paylocity.com/recruiting/jobs/Details/{j.get('JobId')}",
            location_primary=metro or name,
            locations=N.locations_json([name, metro]),
            country=loc.get("Country") or None,
            workplace_type=N.workplace_type(j.get("IsRemote") or None, name, metro),
            job_family=j.get("HiringDepartment") or None,
            posted_at=N.parse_date(j.get("PublishedDate")),
            raw_json=N.raw({k: v for k, v in j.items() if k != "Description"}),
        ))
    return out


def paylocity_detail(row, posting):
    """The all-jobs block carries only a ~110-character teaser; the full description is
    the job-preview-details block on the job's Details page."""
    url = posting.get("url") or f"https://recruiting.paylocity.com/recruiting/jobs/Details/{posting.get('req_id')}"
    with client() as c:
        resp = _request(c, "GET", url)
    if "JobNotFound" in str(resp.url):
        raise Gone(f"JobNotFound {url}")
    return _paylocity_detail_fields(resp.text, posting)


def _paylocity_detail_fields(html, posting):
    from bs4 import BeautifulSoup
    div = BeautifulSoup(html, "lxml").select_one("div.job-preview-details")
    if div is None:
        raise RuntimeError("no job-preview-details block on Paylocity Details page")
    text = div.get_text("\n", strip=True)
    job_type = None
    m = re.search(r"^Job Type\n([^\n]+)", text, re.M)
    if m:
        job_type = m.group(1)
    # Drop the header rows (Apply / Job Type / <type>) and the "Description" label.
    text = re.sub(r"^(?:Apply\n)?(?:Job Type\n[^\n]+\n)?(?:Description\n)?", "", text)
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        employment_type=N.employment_type(job_type) or posting.get("employment_type"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )

# ================================================================ Deel ATS (jobs.deel.com)
# identifier_1 = the career-page slug (jobs.deel.com/<slug>). No public JSON API: the board is a
# Next.js page whose React Server Components payload (self.__next_f.push chunks) already carries
# every posting. Two shapes exist: a tenant career page (`"jobPostings":[...]`, Deel ATS records)
# and Deel's own CMS careers page (`"product.career-job-listing","jobs":[...]`, Ashby-fed
# records). The list payload's description is an RSC text reference, so each posting's full JD
# comes from the schema.org JobPosting JSON-LD on its job-details page (both shapes have it).
_DEEL_FLIGHT = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_DEEL_LDJSON = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
_DEEL_TENANT_LIST = re.compile(r'"jobPostings"\s*:\s*(?=\[)')
_DEEL_CMS_LIST = re.compile(r'"__component"\s*:\s*"product\.career-job-listing"\s*,\s*"jobs"\s*:\s*(?=\[)')


def _deel_flight(html):
    return "".join(json.loads(m) for m in _DEEL_FLIGHT.findall(html))


def _deel_array_after(flight, pattern):
    m = re.search(pattern, flight)
    if not m:
        return None
    arr, _ = json.JSONDecoder().raw_decode(flight, m.end())
    return arr


def _deel_url(slug, posting_id):
    return f"https://jobs.deel.com/{slug}/job-details/{posting_id}/overview"


def _deel_tenant_positions(slug, postings):
    out = []
    for p in postings:
        job = p.get("job") or {}
        locs = [(l.get("location") or {}).get("name") for l in job.get("jobLocations") or []]
        types = [(t.get("employmentType") or {}).get("name") for t in job.get("jobEmploymentTypes") or []]
        teams = [(t.get("team") or {}).get("name") for t in job.get("jobTeams") or []]
        depts = [(d.get("department") or {}).get("name") for d in job.get("jobDepartments") or []]
        pubs = [x.get("currentState") or {} for x in p.get("jobPostingPublications") or []]
        published = min((x.get("createdAt") for x in pubs if x.get("createdAt")), default=None)
        out.append(N.base(
            req_id=p.get("id"),
            title=p.get("title"),
            url=_deel_url(slug, p.get("id")),
            location_primary=next((l for l in locs if l), None),
            locations=N.locations_json(locs),
            workplace_type=N.workplace_type(job.get("workArrangementEnum"), *locs),
            employment_type=N.employment_type(", ".join(t for t in types if t)),
            job_family=", ".join(x for x in depts + teams if x) or None,
            posted_at=N.parse_date(published or p.get("createdAt")),
            raw_json=N.raw({k: v for k, v in p.items() if k != "richtextDescription"}),
        ))
    return out


def _deel_cms_positions(slug, jobs):
    out = []
    for j in jobs:
        a = j.get("attributes") or {}
        if a.get("is_listed") is False:
            continue
        locs = a.get("all_locations") or [a.get("location_name")]
        pay = N.pay_from_text(a.get("compensation_tier_summary"))
        out.append(N.base(
            req_id=a.get("ashby_id"),
            title=a.get("title"),
            url=_deel_url(slug, a.get("ashby_id")),
            location_primary=a.get("location_name"),
            locations=N.locations_json(locs),
            workplace_type=N.workplace_type(None, *locs),
            employment_type=N.employment_type(a.get("employment_type")),
            job_family=a.get("team_name") or a.get("department_name"),
            pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
            pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
            posted_at=N.parse_date(a.get("ashby_published_date")),
            posting_end_at=N.parse_date(a.get("application_deadline")),
            raw_json=N.raw({k: v for k, v in a.items() if k != "full_job_description"}),
        ))
    return out


def deel_jobs(row, max_pages=None):
    slug = row["identifier_1"]
    url = f"https://jobs.deel.com/{quote(slug, safe='')}"
    with client() as c:
        resp = _request(c, "GET", url)
    flight = _deel_flight(resp.text)
    postings = _deel_array_after(flight, _DEEL_TENANT_LIST)
    if postings is not None:
        return _deel_tenant_positions(slug, postings)
    jobs = _deel_array_after(flight, _DEEL_CMS_LIST)
    if jobs is not None:
        return _deel_cms_positions(slug, jobs)
    # Never return [] here: an unread board must raise, or the close pass would close every posting.
    raise RuntimeError(f"{row['employer']}: no job list in the RSC payload of {url}")


def _deel_detail_fields(html, posting):
    ld = None
    for block in _DEEL_LDJSON.findall(html):
        try:
            d = json.loads(block)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting":
            ld = d
            break
    if ld is None:
        raise RuntimeError("no JobPosting JSON-LD on Deel job-details page")
    text = N.html_to_text(ld.get("description"))
    locs = [((p or {}).get("address") or {}).get("addressLocality") for p in ld.get("jobLocation") or []]
    etype = ld.get("employmentType")
    etype = ", ".join(etype) if isinstance(etype, list) else etype
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        locations=N.locations_json(locs) if any(locs) else posting.get("locations"),
        employment_type=N.employment_type(etype) or posting.get("employment_type"),
        posted_at=N.parse_date(ld.get("datePosted")) or posting.get("posted_at"),
        posting_end_at=N.parse_date(ld.get("validThrough")) or posting.get("posting_end_at"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


def deel_detail(row, posting):
    url = posting.get("url") or _deel_url(row["identifier_1"], posting["req_id"])
    with client() as c:
        resp = _request(c, "GET", url)
    return _deel_detail_fields(resp.text, posting)


# ================================================================ Phenom (careers.<employer>.com)
# Registry: identifier_1 = the career-site host (https://careers.conduent.com), identifier_2 = the
# site path the host redirects to (us/en, global/en), identifier_3 = the Phenom refNum (COJCONUS;
# reference only -- the widgets call does not need it). The search page's own XHR,
# `POST /widgets` with ddoKey=refineSearch, pages with from/size and returns `totalHits`, a
# `country` aggregation and job records (title, location, multi_location, jobId, postedDate).
# US scope (like Workday's Country facet): one cheap unfiltered call reads the country aggregation,
# and the pull filters on whichever spelling the tenant uses ("United States" at Conduent,
# "United States of America" at Cisco and MITRE). A board with no US value is pulled whole.
# The JD lives in the job page's embedded `phApp.ddo = {...}` (jobDetail.data.job.description);
# a removed job answers 410, which _request raises as Gone.
PHENOM_PAGE = 100
_US_COUNTRY_NAMES = {"united states of america", "united states", "usa", "u.s.a.", "us", "u.s.",
                     "united states (usa)"}
_PHENOM_DDO = re.compile(r"phApp\.ddo\s*=\s*")


def _phenom_site(row):
    host = row["identifier_1"].rstrip("/")
    if not host.startswith("http"):
        host = "https://" + host
    path = (row["identifier_2"] or "us/en").strip("/")
    country, lang = (path.split("/") + ["en"])[:2]
    return host, path, f"{lang}_{country}", country


def _phenom_body(lang, country, frm, size, us_value=None):
    return {"lang": lang, "deviceType": "desktop", "country": country, "pageName": "search-results",
            "ddoKey": "refineSearch", "from": frm, "size": size, "jobs": True, "counts": True,
            "all_fields": ["country"], "clearAll": False, "jdsource": "facets", "isSliderEnable": False,
            "pageId": "page20", "siteType": "external", "keywords": "", "global": True,
            "selected_fields": {"country": [us_value]} if us_value else {}, "locationData": {}}


def _phenom_search(c, host, body):
    data = _request(c, "POST", f"{host}/widgets", json=body).json().get("refineSearch")
    if not isinstance(data, dict) or "totalHits" not in data:
        raise RuntimeError(f"no refineSearch block from {host}/widgets")
    return data


def _phenom_us_value(search):
    """The tenant's spelling of the United States in the `country` aggregation, or None."""
    for agg in (search.get("data") or {}).get("aggregations") or []:
        if agg.get("field") == "country":
            for value in (agg.get("value") or {}):
                if value.strip().lower() in _US_COUNTRY_NAMES:
                    return value
    return None


def _phenom_slug(title):
    return re.sub(r"[^A-Za-z0-9]+", "-", title or "job").strip("-") or "job"


def _phenom_position(host, path, j):
    locs = list(j.get("multi_location") or []) or [j.get("location")]
    country = j.get("country") or ""
    job_id = str(j.get("jobId") or j.get("reqId"))
    remote = j.get("remote")
    return N.base(
        req_id=job_id,
        title=j.get("title"),
        url=f"{host}/{path}/job/{quote(job_id, safe='')}/{_phenom_slug(j.get('title'))}",
        location_primary=j.get("location") or (locs[0] if locs else None),
        locations=N.locations_json(locs),
        country="US" if country.strip().lower() in _US_COUNTRY_NAMES else None,
        workplace_type=N.workplace_type("remote" if str(remote).lower() in ("yes", "true") else remote,
                                        *[l for l in locs if isinstance(l, str)]),
        employment_type=N.employment_type(j.get("type") or j.get("jobType")),
        job_family=j.get("category") or None,
        posted_at=N.parse_date(j.get("postedDate") or j.get("dateCreated")),
        description_text=None,   # the list carries a teaser; detail fills the JD
        raw_json=N.raw({k: v for k, v in j.items() if k not in ("ml_skills", "ml_job_parser")}),
    )


def phenom_jobs(row, max_pages=None):
    host, path, lang, country = _phenom_site(row)
    out, seen, pages = [], set(), 0
    with client() as c:
        us_value = _phenom_us_value(_phenom_search(c, host, _phenom_body(lang, country, 0, 1)))
        frm, total = 0, None
        while True:
            data = _phenom_search(c, host, _phenom_body(lang, country, frm, PHENOM_PAGE, us_value))
            total = data.get("totalHits") or 0
            jobs = (data.get("data") or {}).get("jobs") or []
            for j in jobs:
                p = _phenom_position(host, path, j)
                if p["req_id"] not in seen:
                    seen.add(p["req_id"])
                    out.append(p)
            pages += 1
            frm += len(jobs)
            if not jobs or frm >= total:
                break
            if max_pages and pages >= max_pages:
                return Truncated(out)
            time.sleep(PAGE_DELAY)
    # A short enumeration (paging that stopped early, or a board that changed mid-pull) is never
    # close-passed: anything missing would be read as taken down.
    return Truncated(out) if len(out) < total else out


def _phenom_detail_fields(html, posting):
    m = _PHENOM_DDO.search(html)
    if not m:
        raise RuntimeError("no phApp.ddo block on Phenom job page")
    ddo, _ = json.JSONDecoder().raw_decode(html, m.end())
    job = ((ddo.get("jobDetail") or {}).get("data") or {}).get("job") or {}
    if not job.get("title") and not job.get("description"):
        # Never Gone: a removed job answers 410 (raised by _request); an empty record on a 200 could
        # be a layout change, and the board close-pass handles removal anyway.
        raise RuntimeError(f"Phenom job page has no job record: {posting.get('url')}")
    desc = job.get("description") or ""
    quals = job.get("qualifications") or ""
    parts = [desc] + ([quals] if quals and quals not in desc else [])
    text = N.html_to_text("\n".join(parts))
    locs = [l.get("location") if isinstance(l, dict) else l for l in job.get("multi_location") or []]
    remote = job.get("remote")
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        locations=N.locations_json(locs) if any(locs) else posting.get("locations"),
        workplace_type=N.workplace_type("remote" if str(remote).lower() in ("yes", "true") else remote,
                                        *[l for l in locs if l]) or posting.get("workplace_type"),
        employment_type=N.employment_type(job.get("type") or job.get("jobType")) or posting.get("employment_type"),
        posted_at=N.parse_date(job.get("postedDate")) or posting.get("posted_at"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


def phenom_detail(row, posting):
    if not posting.get("url"):
        host, path, _, _ = _phenom_site(row)
        posting = dict(posting, url=f"{host}/{path}/job/{quote(str(posting['req_id']), safe='')}/job")
    with client() as c:
        resp = _request(c, "GET", posting["url"])
    return _phenom_detail_fields(resp.text, posting)


# ================================================================ SAP SuccessFactors Career Site Builder (RMK)
# Registry: identifier_1 = the career-site host (https://careers-inc.nttdata.com), identifier_2 = the
# country facet value for US scope (`US`; blank pulls the whole board). The search page
# `/search/?q=&optionsFacetsDD_country=US&startrow=N` is server-rendered HTML in one of two
# templates: a table (`tr.data-row`, 25 per page, "Results 1 – 25 of 344") or tiles
# (`li.job-tile`, 100 per page, "Showing 1 to 100 of 2085 Jobs"). Job links are
# `/job/<slug>/<id>/`. The RSS feed (/services/rss/job/) stops at ~20 items, so it is not used.
# The JD is the job page's schema.org microdata (itemprop=description / datePosted / address*).
# A removed job redirects to /errorpage/; that is read as an error, never Gone -- the board
# close-pass handles removal. It does NOT catch a requisition closed behind a career site that keeps
# listing it (L3Harris 32717, 2026-11-11): Apply says "no longer available" while search and the job
# page still show it. The requisition host's robots.txt disallows all, so there is no liveness check;
# backend/ats/listing_age.py flags old listings on the reports instead.
_RMK_TOTAL = (re.compile(r"Results\s*<b>[^<]*</b>\s*of\s*<b>\s*([\d,]+)\s*</b>"),
              re.compile(r"Showing\s+\d+\s+to\s+\d+\s+of\s+([\d,]+)\s+Jobs"))
_RMK_JOB_ID = re.compile(r"/job/[^/]+/(\d+)/?")
_RMK_DATE_FORMATS = ("%a %b %d %H:%M:%S %Z %Y", "%b %d, %Y", "%d %b %Y", "%m/%d/%Y")


def _rmk_host(row):
    host = row["identifier_1"].rstrip("/")
    return host if host.startswith("http") else "https://" + host


def _rmk_date(value):
    value = (value or "").strip()
    for fmt in _RMK_DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return N.parse_date(value) if value else None


def _rmk_country(location, explicit=None):
    if explicit:
        return explicit.strip().upper()[:2] or None
    parts = [p.strip() for p in (location or "").split(",")]
    for p in parts[2:]:                      # "City, ST, US" / "City, ST, US, 14606"
        if re.fullmatch(r"[A-Z]{2}", p):
            return p
    return None


def _rmk_page(html, host):
    """(total or None, [postings]) from one search-results page, either template."""
    from bs4 import BeautifulSoup
    total = None
    for rx in _RMK_TOTAL:
        m = rx.search(html)
        if m:
            total = int(m.group(1).replace(",", ""))
            break
    soup = BeautifulSoup(html, "lxml")
    rows = []
    for tr in soup.select("tr.data-row"):
        a = tr.select_one("a.jobTitle-link")
        loc = tr.select_one("td.colLocation span.jobLocation") or tr.select_one("span.jobLocation")
        dt = tr.select_one("td.colDate span.jobDate") or tr.select_one("span.jobDate")
        if a is not None:
            rows.append((a.get("href"), a.get_text(" ", strip=True), loc.get_text(" ", strip=True) if loc else None,
                         dt.get_text(" ", strip=True) if dt else None, None))
    for li in soup.select("li.job-tile"):
        a = li.select_one("a.jobTitle-link")

        def field(name):
            el = li.select_one(f'div[id$="-desktop-section-{name}-value"]') or li.select_one(f'div[id$="-section-{name}-value"]')
            return el.get_text(" ", strip=True) if el else None
        if a is not None:
            rows.append((li.get("data-url") or a.get("href"), a.get_text(" ", strip=True), field("location"),
                         field("date"), field("country")))
    out = []
    for href, title, loc, posted, country in rows:
        m = _RMK_JOB_ID.search(href or "")
        if not m:
            continue
        out.append(N.base(
            req_id=m.group(1),
            title=title,
            # urljoin, not host + href: a host with a path (EY: careers.ey.com/ey) gets rooted hrefs
            # (/ey/job/...), and concatenating doubled the path into an error page (2026-12-02).
            url=urljoin(host + "/", href),
            location_primary=loc,
            locations=N.locations_json([loc]),
            country=_rmk_country(loc, country),
            workplace_type=N.workplace_type(None, loc, title),
            posted_at=_rmk_date(posted),
            raw_json=N.raw({"href": href, "title": title, "location": loc, "date": posted, "country": country}),
        ))
    return total, out


def successfactors_rmk_jobs(row, max_pages=None):
    host = _rmk_host(row)
    country = (row.get("identifier_2") or "").strip()
    facet = f"&optionsFacetsDD_country={quote(country, safe='')}" if country else ""
    out, seen, start, pages, total = [], set(), 0, 0, None
    with client() as c:
        while True:
            html = _request(c, "GET", f"{host}/search/?q={facet}&startrow={start}").text
            page_total, got = _rmk_page(html, host)
            if page_total is None and pages == 0:
                # Never return [] for an unread board: the close pass would take every posting down.
                raise RuntimeError(f"{row['employer']}: no result count on {host}/search/")
            total = page_total if page_total is not None else total
            for p in got:
                if p["req_id"] not in seen:
                    seen.add(p["req_id"])
                    out.append(p)
            pages += 1
            start += len(got)
            if not got or start >= (total or 0):
                break
            if max_pages and pages >= max_pages:
                return Truncated(out)
            time.sleep(PAGE_DELAY)
    return Truncated(out) if len(out) < (total or 0) else out


def _rmk_detail_fields(html, posting):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    desc = soup.select_one('[itemprop="description"]') or soup.select_one(".jobdescription")
    if desc is None:
        raise RuntimeError(f"no job description on RMK job page {posting.get('url')}")
    text = N.html_to_text(str(desc))

    def meta(prop):
        el = soup.select_one(f'[itemprop="{prop}"][content]')
        return el.get("content").strip() if el else None
    city, region, ctry = meta("addressLocality"), meta("addressRegion"), meta("addressCountry")
    loc = ", ".join(x for x in (city, region, ctry) if x) or None
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        locations=posting.get("locations") or N.locations_json([loc]),
        workplace_type=N.workplace_type(None, posting.get("location_primary") or "") or posting.get("workplace_type"),
        posted_at=_rmk_date(meta("datePosted")) or posting.get("posted_at"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


def successfactors_rmk_detail(row, posting):
    url = posting.get("url") or f"{_rmk_host(row)}/job/job/{posting['req_id']}/"
    with client() as c:
        resp = _request(c, "GET", url)
    if "/errorpage" in str(resp.url):
        raise RuntimeError(f"RMK job page redirected to an error page: {url}")
    return _rmk_detail_fields(resp.text, posting)


# ================================================================ Avature (portal sites)
# Registry: identifier_1 = the portal host (https://www.metlifecareers.com), identifier_2 = the portal
# path (en_US/ml, en_US/careers). `/SearchJobs/?jobOffset=N` is server-rendered HTML that pages at a
# fixed, tenant-set size (MetLife 6, Deloitte 10; jobRecordsPerPage cannot raise it). The RSS feed
# (/SearchJobs/feed/) stops at 20 items whatever its params, so it is not used. The count is
# `aria-label="403 results"` (MetLife) or `data-total="999+"` on each result (Deloitte, a floor).
# Each result is an `article--result` with a /JobDetail/<slug>/<id> link. The JD comes from the
# job page's JobPosting JSON-LD (Deloitte) or its article__content__view fields (MetLife, whose
# JSON-LD has no description). A removed job 404s (Gone).
# A second, older template (KPMG, 2026-11-27) lists `div.result` cards with a
# /JobDetail?jobId=<id> link and a "<category> - City, ST; City, ST" line, counts as
# "1 - 10 of 768 results", and searches at /SearchResults/ instead of /SearchJobs/:
# identifier_3 names that search page when it is not SearchJobs.
# User agent: Deloitte's nginx answers 406 to the desktop-Linux browser string `client()` sends,
# while a plain, honest client string is served normally, so this adapter identifies itself as
# what it is instead of posing as a browser. No challenge is involved or worked around.
AVATURE_UA = "jobsearch-ats/1.0"
AVATURE_PAGE_DELAY = 0.5
_AVATURE_COUNT = re.compile(r'aria-label="([\d,]+) results?"')
_AVATURE_FLOOR = re.compile(r'data-total="(\d+)\+"')
_AVATURE_EXACT = re.compile(r'data-total="(\d+)"')
_AVATURE_ID = re.compile(r"/JobDetail/(?:[^/?#]+/)?(\d+)(?:[/?#]|$)|/JobDetail/?\?(?:[^#]*&)?jobId=(\d+)")
_AVATURE_OF = re.compile(r"\bof\s*(?:<[^>]+>\s*)*([\d,]+)\s*(?:<[^>]+>\s*)*results?\b")
_AVATURE_LDJSON = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def _avature_client():
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": AVATURE_UA}, follow_redirects=True)


def _avature_base(row):
    host = row["identifier_1"].rstrip("/")
    if not host.startswith("http"):
        host = "https://" + host
    return f"{host}/{(row['identifier_2'] or '').strip('/')}"


def _avature_search(row):
    return (row.get("identifier_3") or "SearchJobs").strip("/") or "SearchJobs"


def _avature_country(*locs, state_codes=False):
    """US when a location ends in a US country name. `state_codes` also takes a bare "City, ST" tail,
    only for the KPMG template, whose board is US-only: elsewhere "IN" would read India as Indiana."""
    from backend.screen import _STATES
    for loc in locs:
        tail = (loc or "").rsplit(",", 1)[-1].strip()
        if tail.lower() in _US_COUNTRY_NAMES or (state_codes and tail in _STATES):
            return "US"
    return None


def _avature_date(value):
    value = re.sub(r"^posted\s*:?\s*", "", (value or "").strip(), flags=re.I)   # Synopsys: "Posted 07-Oct-2026"
    for fmt in ("%d-%b-%Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return N.parse_date(value) if value else None


def _avature_page(html):
    """(total, is_floor, [postings]) from one SearchJobs page. total is None when the page shows none."""
    from bs4 import BeautifulSoup
    total, floor = None, False
    m = _AVATURE_COUNT.search(html)
    if m:
        total = int(m.group(1).replace(",", ""))
    else:
        m = _AVATURE_FLOOR.search(html) or _AVATURE_EXACT.search(html)
        if m:
            total, floor = int(m.group(1)), m.re is _AVATURE_FLOOR
        else:
            m = _AVATURE_OF.search(html)
            if m:
                total = int(m.group(1).replace(",", ""))
    out = []
    for art in BeautifulSoup(html, "lxml").select("article[class*='article--result']"):
        a = art.select_one("h3 a[href*='/JobDetail']") or art.select_one("a[href*='/JobDetail']")
        if a is None:
            continue
        m = _AVATURE_ID.search(a.get("href") or "")
        if not m:
            continue
        loc_el = art.select_one(".list-item-location")
        if loc_el is not None:
            loc = loc_el.get_text(" ", strip=True)
        else:   # Deloitte: "<span>Deloitte US</span> | <span>Business</span> | <span>Location</span>"
            # Synopsys (2026-12-16) puts only metadata there -- list-item-jobId / -hireType / -posted
            # and separators -- and no location at all; the detail page fills it. Skip those spans,
            # or the last one ("Posted 07-Oct-2026") was stored as the location.
            spans = [s for s in art.select(".article__header__text__subtitle span")
                     if not any(c.startswith("list-item-") or c == "separator" for c in (s.get("class") or []))]
            loc = spans[-1].get_text(" ", strip=True) if spans else None
        posted = art.select_one(".list-item-posted")
        title = a.get_text(" ", strip=True)
        out.append(N.base(
            req_id=m.group(1) or m.group(2),
            title=title,
            url=a.get("href"),
            location_primary=loc,
            locations=N.locations_json([loc]),
            country=_avature_country(loc),
            workplace_type=N.workplace_type(None, loc or "", title),
            posted_at=_avature_date(posted.get_text(" ", strip=True)) if posted else None,
            raw_json=N.raw({"href": a.get("href"), "title": title, "location": loc,
                            "posted": posted.get_text(" ", strip=True) if posted else None}),
        ))
    for card in BeautifulSoup(html, "lxml").select("div.result"):   # KPMG template
        a = card.select_one(".resultsData a[href*='JobDetail']")
        m = _AVATURE_ID.search(a.get("href") or "") if a is not None else None
        if not m:
            continue
        span = card.select_one(".resultsData span")
        line = re.sub(r"\s+", " ", span.get_text(" ", strip=True)).strip() if span else ""   # \s covers &nbsp;
        locs = [x.strip() for x in line.rsplit(" - ", 1)[-1].split(";") if x.strip()] if line else []
        title = a.get_text(" ", strip=True)
        out.append(N.base(
            req_id=m.group(1) or m.group(2),
            title=title,
            url=a.get("href"),
            location_primary=locs[0] if len(locs) == 1 else ("; ".join(locs) or None),
            locations=N.locations_json(locs) if locs else None,
            country=_avature_country(*locs, state_codes=True),
            workplace_type=N.workplace_type(None, line, title),
            raw_json=N.raw({"href": a.get("href"), "title": title, "line": line}),
        ))
    return total, floor, out


_AVATURE_ORDERS = ("", "jobSort=postedDate&jobSortDirection=DESC&")


def _avature_pass(c, row, base, order, max_pages):
    """One ordered pass over the board: (postings, total, floor, capped)."""
    out, seen, offset, pages, total, floor = [], set(), 0, 0, None, False
    while True:
        html = _request(c, "GET", f"{base}/{_avature_search(row)}/?{order}jobOffset={offset}").text
        page_total, page_floor, got = _avature_page(html)
        if pages == 0:
            if page_total is None and not got:
                # Never return [] for an unread board: the close pass would take every posting down.
                raise RuntimeError(f"{row['employer']}: no results and no count on {base}/{_avature_search(row)}/")
            total, floor = page_total, page_floor
        fresh = [p for p in got if p["req_id"] not in seen]
        for p in fresh:
            seen.add(p["req_id"])
            out.append(p)
        pages += 1
        offset += len(got)
        if not fresh or (total is not None and not floor and offset >= total):
            return out, total, floor, False
        if max_pages and pages >= max_pages:
            return out, total, floor, True
        time.sleep(AVATURE_PAGE_DELAY)


def avature_jobs(row, max_pages=None):
    """Offset paging over a name-sorted list shifts when a job is added or removed mid-pull, so a
    pass can skip a posting. A second pass in posted-date order is unioned in when the first falls
    short of the site's count, and always when the count is only a floor ("999+", Deloitte), where
    a short pull cannot be detected (the eightfold adapter does the same with two orders)."""
    base = _avature_base(row)
    out, seen = [], set()
    with _avature_client() as c:
        for i, order in enumerate(_AVATURE_ORDERS):
            got, total, floor, capped = _avature_pass(c, row, base, order, max_pages)
            for p in got:
                if p["req_id"] not in seen:
                    seen.add(p["req_id"])
                    out.append(p)
            if capped:
                return Truncated(out)
            if i == 0:
                first_total, first_floor = total, floor
                if total is not None and not floor and len(out) >= total:
                    return out
            time.sleep(AVATURE_PAGE_DELAY)
    # Complete only when the count the site shows is reached (a "999+" floor counts as a minimum).
    if first_total is None or len(out) < first_total:
        return Truncated(out)
    return out


def _avature_detail_fields(html, posting):
    from bs4 import BeautifulSoup
    ld = None
    for block in _AVATURE_LDJSON.findall(html):
        try:
            d = json.loads(block)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting":
            if ld is None or len(d.get("description") or "") > len(ld.get("description") or ""):
                ld = d
    soup = BeautifulSoup(html, "lxml")
    fields = {}
    texts = []
    for fld in soup.select(".article__content__view__field"):
        lab = fld.select_one(".article__content__view__field__label")
        val = fld.select_one(".article__content__view__field__value") or fld
        if lab is not None:
            fields[lab.get_text(" ", strip=True).lower()] = val.get_text(" ", strip=True)
        else:
            texts.append(val.get_text("\n", strip=True))
    if ld and ld.get("description"):
        text = N.html_to_text(ld["description"])
    elif texts:
        text = "\n\n".join(texts)
    else:
        raise RuntimeError(f"no job description on Avature job page {posting.get('url')}")
    locs = [p.get_text(" ", strip=True) for p in soup.select(".article__header--locations p")]
    pay = N.pay_from_text(text)
    ld = ld or {}
    return dict(
        description_text=text,
        locations=N.locations_json(locs) if locs else posting.get("locations"),
        country=_avature_country(*locs) or posting.get("country"),
        workplace_type=N.workplace_type(fields.get("work arrangement"), *locs)
        or posting.get("workplace_type"),
        employment_type=N.employment_type(fields.get("working schedule")) or posting.get("employment_type"),
        posted_at=N.parse_date(ld.get("datePosted")) or _avature_date(fields.get("posted date"))
        or posting.get("posted_at"),
        posting_end_at=N.parse_date(ld.get("validThrough")) or posting.get("posting_end_at"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


def avature_detail(row, posting):
    url = posting.get("url") or f"{_avature_base(row)}/JobDetail/job/{posting['req_id']}"
    with _avature_client() as c:
        resp = _request(c, "GET", url)
    return _avature_detail_fields(resp.text, posting)


# ================================================================ Jibe (iCIMS career sites)
# A Jibe front end (careers.<company>.com) serves its whole board as JSON at /api/jobs, 1-based pages of
# up to 100, with `totalCount` on every page and the full JD (description, responsibilities and
# qualifications as HTML) in the list record, so there is no detail call. The apply button goes to the
# iCIMS tenant; the posting URL kept here is the career-site page. Verified on Cvent 2026-10-25.
# Registry: identifier_1 = the career-site host (careers.cvent.com).
JIBE_PAGE = 100
# Jibe's country_code is unreliable (Cvent's India rows say "RS"), so the country name maps first.
_JIBE_COUNTRY = {"united states": "US", "india": "IN", "canada": "CA", "united kingdom": "GB",
                 "germany": "DE", "singapore": "SG", "australia": "AU", "united arab emirates": "AE"}


def _jibe_text(d):
    """The JD as plain text. Some boards repeat responsibilities and qualifications inside
    `description`; a field is appended only when its text is not already there."""
    text = N.html_to_text(d.get("description")) or ""
    squash = lambda t: re.sub(r"[^a-z0-9]+", "", t.lower())
    for key in ("responsibilities", "qualifications"):
        extra = N.html_to_text(d.get(key))
        if extra and squash(extra)[:200] not in squash(text):
            text = f"{text}\n\n{extra}" if text else extra
    return text or None


def _jibe_position(host, d):
    text = _jibe_text(d)
    loc = d.get("full_location") or d.get("location_name")
    tags = (d.get("tags3") or []) + (d.get("tags4") or [])
    pay_min, pay_max = d.get("salary_min_value") or 0, d.get("salary_max_value") or 0
    pay = (float(pay_min), float(pay_max), "year") if pay_min and pay_max else N.pay_from_text(text)
    source = ("ats" if pay_min and pay_max else "text") if pay else None
    country = _JIBE_COUNTRY.get((d.get("country") or "").strip().lower(), d.get("country_code"))
    lang = d.get("language") or "en-us"
    return N.base(
        req_id=str(d.get("req_id") or d.get("slug")),
        title=d.get("title"),
        url=f"https://{host}/jobs/{quote(str(d.get('slug') or d.get('req_id')), safe='')}?lang={lang}",
        location_primary=loc,
        locations=N.locations_json([loc]),
        country=country,
        workplace_type=N.workplace_type(" ".join(tags) or None, loc),
        employment_type=N.employment_type(d.get("employment_type")),
        job_family=", ".join(c.get("name") for c in d.get("categories") or [] if c.get("name")) or None,
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source=source,
        posted_at=N.parse_date(d.get("posted_date")),
        description_text=text,
        raw_json=N.raw({k: v for k, v in d.items()
                        if k not in ("description", "responsibilities", "qualifications")}),
    )


def jibe_jobs(row, max_pages=None):
    host = row["identifier_1"].strip().removeprefix("https://").strip("/")
    url = f"https://{host}/api/jobs"
    out, page, total = [], 1, None
    with client() as c:
        while True:
            data = _request(c, "GET", url, params={"page": page, "limit": JIBE_PAGE},
                            headers={"Accept": "application/json"}).json()
            if "jobs" not in data:
                # Never return []: an unread board must raise, or the close pass would close everything.
                raise RuntimeError(f"{row['employer']}: no 'jobs' key in {url} page {page}")
            total = data.get("totalCount") if total is None else total
            jobs = [j.get("data") or {} for j in data["jobs"]]
            out.extend(_jibe_position(host, d) for d in jobs)
            if not jobs or (total is not None and len(out) >= total):
                break
            if max_pages and page >= max_pages:
                return Truncated(out)
            page += 1
            time.sleep(PAGE_DELAY)
    if total is not None and len(out) < total:
        return Truncated(out)
    return out


# ================================================================ Cornerstone OnDemand career sites (csod)
# The career site (<corp>.csod.com / .csodfed.com /ux/ats/careersite/<site>/home?c=<corp>) is a JS app. Its page
# sets `csod.context` with the anonymous guest user (-103), a short-lived bearer token the page issues to every
# visitor, and `endpoints.cloud` (the regional API host: us.api.csod.com, us-il2-hs.api.csodfed.com). The page's
# own script POSTs rec-job-search/external/jobs with that token; this adapter makes the same call, identifies
# itself honestly (no browser user agent) and keeps the site's robots.txt Crawl-delay (10 s) between pages. Each
# record carries the full JD as plain text (`externalDescription`), so there is no detail stage. The user ran the
# probe and approved the build 2026-11-27 (FNL: 41 jobs, JDs 2.4-10.8K chars).
# Registry: identifier_1 = career-site host, identifier_2 = career site id (4), identifier_3 = corp code
# (blank = the host's first label).
CSOD_PAGE = 25
CSOD_PAGE_DELAY = 10.0
_CSOD_CONTEXT = re.compile(r"csod\.context=(\{.*?\});", re.S)


def _csod_ids(row):
    host = (row.get("identifier_1") or "").strip().rstrip("/")
    host = host if host.startswith("http") else f"https://{host}"
    site = int(re.sub(r"\D", "", row.get("identifier_2") or "") or 0)
    if not site:
        raise ValueError(f"{row.get('employer')}: csod row needs the career site id in identifier_2")
    corp = (row.get("identifier_3") or "").strip().removeprefix("c=") or host.split("//", 1)[1].split(".", 1)[0]
    return host, site, corp


def _csod_date(value):
    value = (value or "").strip()
    try:
        return datetime.strptime(value, "%m/%d/%Y").date()
    except ValueError:
        return None


def _csod_position(host, site, corp, r):
    locs = r.get("locations") or []
    texts = [", ".join(x for x in (l.get("city"), l.get("state"), l.get("country")) if x) for l in locs]
    texts = [t for t in texts if t]
    countries = {(l.get("country") or "").upper() for l in locs if l.get("country")}
    text = N.html_to_text(r.get("externalDescription") or "") if "<" in (r.get("externalDescription") or "") \
        else (r.get("externalDescription") or "").strip()
    pay = N.pay_from_text(text)
    rid = str(r.get("requisitionId"))
    title = r.get("displayJobTitle")
    return N.base(
        req_id=rid,
        title=title,
        url=f"{host}/ux/ats/careersite/{site}/home/requisition/{rid}?c={corp}",
        location_primary=texts[0] if len(texts) == 1 else ("; ".join(texts) or None),
        locations=N.locations_json(texts) if texts else None,
        country=countries.pop() if len(countries) == 1 else None,
        workplace_type=N.workplace_type(None, *texts, title),
        posted_at=_csod_date(r.get("postingEffectiveDate")),
        posting_end_at=_csod_date(r.get("postingExpirationDate")),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
        description_text=text or None,
        raw_json=N.raw({k: v for k, v in r.items() if k != "externalDescription"}),
    )


def csod_jobs(row, max_pages=None):
    host, site, corp = _csod_ids(row)
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": AVATURE_UA}) as c:
        html = _request(c, "GET", f"{host}/ux/ats/careersite/{site}/home?c={corp}").text
        m = _CSOD_CONTEXT.search(html)
        if not m:
            raise RuntimeError(f"{row['employer']}: no csod.context on the career-site page")
        ctx = json.loads(m.group(1))
        cloud, token = (ctx.get("endpoints") or {}).get("cloud"), ctx.get("token")
        if not cloud or not token:
            raise RuntimeError(f"{row['employer']}: csod.context has no cloud endpoint or guest token")
        body = {"careerSiteId": site, "careerSitePageId": site, "pageNumber": 1, "pageSize": CSOD_PAGE,
                "cultureId": ctx.get("cultureID") or 1, "cultureName": ctx.get("cultureName") or "en-US",
                "searchText": "", "states": [], "countryCodes": [], "cities": [], "placeID": "", "radius": None,
                "postingsWithinDays": None, "customFieldCheckboxKeys": [], "customFieldDropdowns": [],
                "customFieldRadios": []}
        out, seen, total = [], set(), None
        while True:
            data = _request(c, "POST", cloud.rstrip("/") + "/rec-job-search/external/jobs", json=body,
                            headers={"Authorization": f"Bearer {token}"}).json().get("data")
            if not isinstance(data, dict) or "requisitions" not in data:
                # Never return []: an unread board must raise, or the close pass would close everything.
                raise RuntimeError(f"{row['employer']}: no requisitions block, page {body['pageNumber']}")
            total = data.get("totalCount") if total is None else total
            got = data.get("requisitions") or []
            for r in got:
                if r.get("requisitionId") is not None and r["requisitionId"] not in seen:
                    seen.add(r["requisitionId"])
                    out.append(_csod_position(host, site, corp, r))
            if not got or (total is not None and len(out) >= total):
                break
            if max_pages and body["pageNumber"] >= max_pages:
                return Truncated(out)
            body["pageNumber"] += 1
            time.sleep(CSOD_PAGE_DELAY)
    return Truncated(out) if total is not None and len(out) < total else out


# ================================================================ BrassRing (Infinite / Kenexa TalentGateway)
# sjobs.brassring.com serves every client from one host. The home page (?partnerid=&siteid=) sets the session
# cookies and carries three things the JSON calls need: the hidden `CookieValue` (EncryptedSessionValue), the
# anti-forgery token (sent as header RFT), and the `searchResults` config, whose JobFieldsToDisplay /
# LocationCustomSolrFields name the client's own question fields (Deltek's title is formtext4 and its location
# formtext1; Performance Food Group's location is formtext5). MatchedJobs returns page 1 (50 jobs) with
# JobsCount; ProcessSortAndShowMoreJobs returns pageNumber 2..n. The list record has no full JD, so
# JobDetails (POST, same session; it 500s without one) fills it as labelled sections. Verified on Deltek
# (25397/5259, 95 jobs) and Performance Food Group (26350/6930, 1,402) 2026-11-04.
# Registry: identifier_1 = partnerid, identifier_2 = siteid, identifier_3 = optional location field override.
BRASSRING_HOST = "https://sjobs.brassring.com"
BRASSRING_PAGE = 50
# The sort key decides whether paging is safe. "LastUpdated" (the site's default) ties on whole days, and the
# server re-shuffles ties between page calls: PFG's 1,402 jobs came back as 1,223-1,386 distinct ids. "reqid"
# is unique, so pages never overlap (2026-11-04).
BRASSRING_SORT = "reqid"
BRASSRING_SESSION_TTL = 1200.0       # seconds before the detail session is refreshed
_BR_COUNTRY = {"us": "US", "usa": "US", "united states": "US", "uk": "GB", "united kingdom": "GB",
               "india": "IN", "philippines": "PH", "canada": "CA", "australia": "AU", "germany": "DE",
               "mexico": "MX", "ireland": "IE", "netherlands": "NL", "france": "FR", "singapore": "SG",
               "poland": "PL", "romania": "RO", "brazil": "BR", "japan": "JP", "china": "CN"}
_BR_COUNTRY_LEAD = re.compile(r"^\s*(" + "|".join(sorted(map(re.escape, _BR_COUNTRY), key=len, reverse=True))
                              + r")\b(?=\s*(?:-|\(|$))", re.I)
_BR_SPLIT = re.compile(r",\s*(?=(?:" + "|".join(sorted(map(re.escape, _BR_COUNTRY), key=len, reverse=True))
                       + r")\b\s*(?:-|\(|,|$))", re.I)
_BR_US_STATE = re.compile(r"\(([A-Z]{2})\)\s*$|,\s*[A-Z]{2}\s*$")
# Sections that are never qualifications: dropped from the JD text (the splitter's footer rules are the backstop).
_BR_SKIP_LABEL = re.compile(r"\b(eeo|e-verify|privacy|equal opportunity|accommodation)\b", re.I)
_BR_HIDDEN = {name: re.compile(rf'id="{name}" type="hidden" value="([^"]*)"') for name in ("CookieValue",)}
_BR_RFT = re.compile(r'name="__RequestVerificationToken" type="hidden" value="([^"]*)"')
_BR_RESULTS = re.compile(r'id="searchResults" type="hidden" value="([^"]*)"')
_BR_JOBID = re.compile(r"[?&]jobid=(\d+)", re.I)
_br_sessions = {}
_br_lock = threading.Lock()


def _br_ids(row):
    pid, sid = (row.get("identifier_1") or "").strip(), (row.get("identifier_2") or "").strip()
    if not (pid.isdigit() and sid.isdigit()):
        raise ValueError(f"{row.get('employer')}: brassring needs identifier_1=partnerid, identifier_2=siteid")
    return pid, sid


def _br_open(c, pid, sid):
    """GET the home page on client `c`; returns (rft, cookie_value, config dict)."""
    import html as _html
    t = _request(c, "GET", f"{BRASSRING_HOST}/TGnewUI/Search/Home/Home",
                 params={"partnerid": pid, "siteid": sid}).text
    cookie, rft = _BR_HIDDEN["CookieValue"].search(t), _BR_RFT.search(t)
    if not cookie or not rft:
        raise RuntimeError(f"brassring {pid}/{sid}: no session token on the home page")
    cfg = {}
    m = _BR_RESULTS.search(t)
    if m:
        try:
            cfg = json.loads(_html.unescape(m.group(1)))
        except ValueError:
            cfg = {}
    return rft.group(1), cookie.group(1), cfg


def _br_fields(row, cfg):
    """(title field, [location fields]) for this client."""
    show = cfg.get("JobFieldsToDisplay") or {}
    title = (show.get("JobTitle") or "jobtitle").lower()
    override = (row.get("identifier_3") or "").strip().lower()
    if override:
        return title, [override]
    pos3 = show.get("Position3")
    pos3 = [pos3] if isinstance(pos3, str) else list(pos3 or [])
    solr = [f.strip().lower() for f in (cfg.get("LocationCustomSolrFields") or "").split(",") if f.strip()]
    # A client's "location" field can be a facility name (PFG: "Performance TPC Logistics (0754)"), so the
    # formtext fields it lists for location search come first, then the displayed ones, then "location".
    locs = [f for f in solr if f != "location"] + [f.lower() for f in pos3 if f.lower().startswith("formtext")]
    return title, list(dict.fromkeys(locs + ["location"]))


def _br_split_locations(text):
    return [p.strip() for p in _BR_SPLIT.split(text or "") if p.strip()]


def _br_country(locs):
    codes = []
    for loc in locs:
        m = _BR_COUNTRY_LEAD.match(loc)
        if m:
            codes.append(_BR_COUNTRY[m.group(1).lower()])
        elif _BR_US_STATE.search(loc):
            codes.append("US")
    return "US" if "US" in codes else (codes[0] if codes else None)


def _br_position(pid, sid, job, title_f, loc_fs):
    q = {x.get("QuestionName", "").lower(): x.get("Value") for x in job.get("Questions") or []}
    reqid = str(q.get("reqid") or "").strip()
    if not reqid:
        raise RuntimeError(f"brassring {pid}/{sid}: a job with no reqid")
    loc_text = next((str(q[f]).strip() for f in loc_fs if q.get(f) and str(q[f]).strip()), None)
    locs = _br_split_locations(loc_text)
    title = (q.get(title_f) or q.get("jobtitle") or "").strip() or None
    url = job.get("Link") or (f"{BRASSRING_HOST}/TGnewUI/Search/home/HomeWithPreLoad?partnerid={pid}"
                              f"&siteid={sid}&PageType=JobDetails&jobid={reqid}")
    return N.base(
        # autoreq ("11202BR") is the number the posting shows a candidate; reqid is the jobid in the URL.
        req_id=str(q.get("autoreq") or reqid).strip(),
        title=title,
        url=url,
        location_primary=locs[0] if locs else None,
        locations=N.locations_json(locs),
        country=_br_country(locs),
        workplace_type=N.workplace_type(None, *locs),
        posted_at=_avature_date(q.get("lastupdated")),
        raw_json=N.raw({k: v for k, v in q.items() if not str(k).startswith("formtext") or k in loc_fs
                        or k == title_f}),
    )


def brassring_jobs(row, max_pages=None):
    pid, sid = _br_ids(row)
    out, seen = [], set()
    with client() as c:
        rft, cookie, cfg = _br_open(c, pid, sid)
        title_f, loc_fs = _br_fields(row, cfg)
        base = {"Keyword": "", "Location": "", "KeywordCustomSolrFields": "", "LocationCustomSolrFields": "",
                "Latitude": 0, "Longitude": 0, "SortType": BRASSRING_SORT, "LinkID": "", "TurnOffHttps": False}
        data = _request(c, "POST", f"{BRASSRING_HOST}/TgNewUI/Search/Ajax/MatchedJobs", headers={"RFT": rft},
                        json={**base, "PartnerId": pid, "SiteId": sid, "EncryptedSessionValue": cookie,
                              "FacetFilterFields": {"Facet": []},
                              "PowerSearchOptions": {"PowerSearchOption": []}}).json()
        if not isinstance(data, dict) or "JobsCount" not in data:
            # Never return []: an unread board must raise, or the close pass would close everything.
            raise RuntimeError(f"{row['employer']}: brassring MatchedJobs gave no JobsCount")
        total, page = int(data.get("JobsCount") or 0), 1
        jobs = (data.get("Jobs") or {}).get("Job") or []
        while True:
            for j in jobs:
                p = _br_position(pid, sid, j, title_f, loc_fs)
                if p["req_id"] not in seen:
                    seen.add(p["req_id"])
                    out.append(p)
            if not jobs or len(out) >= total:
                break
            if max_pages and page >= max_pages:
                return Truncated(out)
            page += 1
            time.sleep(PAGE_DELAY)
            more = _request(c, "POST", f"{BRASSRING_HOST}/TgNewUI/Search/Ajax/ProcessSortAndShowMoreJobs",
                            headers={"RFT": rft},
                            json={"partnerId": pid, "siteId": sid, "keyword": "", "location": "",
                                  "keywordCustomSolrFields": "", "locationCustomSolrFields": "", "linkId": "",
                                  "Latitude": 0, "Longitude": 0, "facetfilterfields": {"Facet": []},
                                  "powersearchoptions": {"PowerSearchOption": []}, "SortType": BRASSRING_SORT,
                                  "pageNumber": page, "encryptedSessionValue": cookie}).json()
            jobs = ((more or {}).get("Jobs") or {}).get("Job") or []
    if len(out) < total:
        return Truncated(out)
    return out


def _br_session(pid, sid, fresh=False):
    with _br_lock:
        s = _br_sessions.get((pid, sid))
        if s and not fresh and time.monotonic() - s["at"] < BRASSRING_SESSION_TTL:
            return s
        if s:
            s["client"].close()
        c = client()
        rft, cookie, cfg = _br_open(c, pid, sid)
        s = _br_sessions[(pid, sid)] = {"client": c, "rft": rft, "cfg": cfg, "at": time.monotonic()}
        return s


_BR_EMPLOYMENT = re.compile(r"^(?:ft|pt|full[- ]?time|part[- ]?time|regular full time|contract(?:or)?|temporary|"
                            r"intern(?:ship)?)\b", re.I)


def _br_employment(qs):
    """Employment type from whichever field says it (Deltek "Position Type: FT", PFG an unlabelled "Full Time")."""
    for x in qs:
        v = N.html_to_text(str(x.get("AnswerValue") or "")).strip() if x.get("AnswerValue") else ""
        label = (x.get("QuestionName") or "").lower()
        if v and len(v) <= 30 and (("type" in label or "status" in label or not label) and _BR_EMPLOYMENT.match(v)):
            return {"ft": "full_time", "pt": "part_time"}.get(v.lower()) or N.employment_type(v)
    return None


def _br_detail_fields(row, jd, posting):
    """Fields from one JobDetails ServiceResponse.Jobdetails record."""
    qs = jd.get("JobDetailQuestions") or []
    by_zone = {(x.get("VerityZone") or "").lower(): x.get("AnswerValue") for x in qs}
    facts, sections = [], []
    for x in qs:
        label, val = (x.get("QuestionName") or "").strip(), x.get("AnswerValue")
        if not label or not val or _BR_SKIP_LABEL.search(label):
            continue
        text = N.html_to_text(str(val)) or ""
        if not text.strip():
            continue
        if len(text) <= 80 and "\n" not in text.strip():
            facts.append(f"{label}: {text.strip()}")
        else:
            sections.append(f"{label}\n{text.strip()}")
    if not sections:
        raise RuntimeError(f"no job description in BrassRing JobDetails for {posting.get('url')}")
    text = "\n\n".join((["\n".join(facts)] if facts else []) + sections)
    pay = N.pay_from_text(text)
    return dict(
        description_text=text,
        posted_at=_avature_date(by_zone.get("lastupdated")) or posting.get("posted_at"),
        posting_end_at=_avature_date(by_zone.get("dateclosed")) or posting.get("posting_end_at"),
        workplace_type=posting.get("workplace_type") or N.workplace_type(None, text[:400]),
        employment_type=_br_employment(qs) or posting.get("employment_type"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_interval=pay[2] if pay else None, pay_source="text" if pay else None,
    )


def brassring_detail(row, posting):
    pid, sid = _br_ids(row)
    m = _BR_JOBID.search(posting.get("url") or "")
    if not m:
        raise RuntimeError(f"brassring: no jobid in {posting.get('url')}")
    body = {"partnerId": pid, "siteId": sid, "jobid": m.group(1), "configMode": "", "jobSiteId": sid,
            "turnOffHttps": False}
    for attempt in (0, 1):
        s = _br_session(pid, sid, fresh=attempt == 1)
        try:
            data = _request(s["client"], "POST", f"{BRASSRING_HOST}/TgNewUI/Search/Ajax/JobDetails",
                            headers={"RFT": s["rft"]}, json=body).json()
        except (httpx.HTTPStatusError, ValueError):
            if attempt == 0:
                continue      # an expired session also answers 500: retry once on a fresh one
            raise
        jd = ((data or {}).get("ServiceResponse") or {}).get("Jobdetails")
        if not jd or not jd.get("JobDetailQuestions"):
            raise Gone(f"brassring job {m.group(1)} has no details (taken down)")
        return _br_detail_fields(row, jd, posting)


# ================================================================ Amazon (amazon.jobs)
# Keyword search, NOT a whole-board pull (2026-11-09). Amazon's US board alone is past the search API's
# 10,000-result window, so the adapter pages each backend/profile.py title phrase through the public
# `search.json` endpoint (country-filtered server-side) and unions the results by job id, like USAJobs.
# The list always comes back `Truncated`, so record_board never closes on absence. Amazon postings carry
# no close date, so the only thing that closes one is its own page answering 404 (amazon_alive, run by
# sweep.recheck_unseen for postings a search has not returned for RECHECK_AFTER_DAYS).
# Registry: identifier_1 = host (default www.amazon.jobs), identifier_2 = country code (default USA).
AMAZON_PAGE = 100            # the endpoint's largest result_limit
AMAZON_WINDOW = 10_000       # "Cannot return more than 10000 results at once"
AMAZON_PAGE_DELAY = 1.0
# Each location's own `type`. Never a substring test (AT&T 2026-09-28): an unknown value maps to None.
_AMAZON_WORKPLACE = {"ONSITE": "onsite", "VIRTUAL": "remote", "REMOTE": "remote", "HYBRID": "hybrid"}
_AMAZON_PAY = re.compile(r"(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*-\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*USD\s*"
                         r"(annual\w*|yearly|hourly|per hour)", re.I)


def _amazon_base(row):
    host = (row.get("identifier_1") or "www.amazon.jobs").strip().rstrip("/")
    return host if host.startswith("http") else f"https://{host}"


def _amazon_pay(text):
    """(min, max, interval) across the posting's per-location pay lines ("USA, CA, San Diego -
    120,900.00 - 163,200.00 USD annually"), lowest low to highest high for the first interval seen."""
    lows, highs, interval = [], [], None
    for m in _AMAZON_PAY.finditer(text or ""):
        unit = "hour" if "hour" in m.group(3).lower() else "year"
        if interval and unit != interval:
            continue
        interval = unit
        lows.append(float(m.group(1).replace(",", "")))
        highs.append(float(m.group(2).replace(",", "")))
    if not lows:
        return None
    return int(min(lows)), int(max(highs)), interval


def _amazon_workplace(locs):
    kinds = {_AMAZON_WORKPLACE.get((l.get("type") or "").upper()) for l in locs}
    return kinds.pop() if len(kinds) == 1 else None   # mixed or unknown: leave it to the screen


def _amazon_position(base, j):
    locs = []
    for l in j.get("locations") or []:
        try:
            locs.append(json.loads(l) if isinstance(l, str) else dict(l))
        except (TypeError, ValueError):
            continue
    names = [l.get("normalizedLocation") or l.get("location") for l in locs]
    parts = [N.html_to_text(j.get("description"))]
    for heading, key in (("Basic Qualifications", "basic_qualifications"),
                         ("Preferred Qualifications", "preferred_qualifications")):
        body = N.html_to_text(j.get(key))
        if body:
            parts.append(f"{heading}\n{body}")
    text = "\n\n".join(p for p in parts if p) or None
    pay = _amazon_pay(text)
    country = (locs[0].get("countryIso2a") if locs else None) or (j.get("country_code") or "")[:2] or None
    return N.base(
        req_id=str(j.get("id_icims") or j.get("id") or ""),
        title=(j.get("title") or "").strip() or None,
        url=f"{base}{j['job_path']}" if j.get("job_path") else None,
        location_primary=j.get("normalized_location") or j.get("location") or (names[0] if names else None),
        locations=N.locations_json(names),
        country=country,
        workplace_type=_amazon_workplace(locs),
        employment_type=N.employment_type(j.get("job_schedule_type")),
        job_family=j.get("job_category") or j.get("job_family"),
        pay_min=pay[0] if pay else None, pay_max=pay[1] if pay else None,
        pay_currency="USD" if pay else None, pay_interval=pay[2] if pay else None,
        pay_source="text" if pay else None,
        posted_at=N.parse_date(re.sub(r"\s+", " ", j.get("posted_date") or "")),
        description_text=text,
        raw_json=N.raw({k: v for k, v in j.items()
                        if k not in ("description", "description_short", "basic_qualifications",
                                     "preferred_qualifications")}),
    )


def amazon_jobs(row, max_pages=None):
    """Every backend/profile.py phrase through amazon.jobs search.json, de-duplicated by job id.
    Always `Truncated` -- see the section comment."""
    base = _amazon_base(row)
    country = (row.get("identifier_2") or "USA").strip()
    phrases = P.FUNCTION_PHRASES + P.SEPARATE_PASS_PHRASES
    seen, out = set(), []
    with client() as c:
        for phrase in phrases:
            offset, pages = 0, 0
            while True:
                params = {"base_query": phrase, "result_limit": AMAZON_PAGE, "offset": offset,
                          "sort": "recent", "normalized_country_code[]": country}
                data = _request(c, "GET", f"{base}/en/search.json", params=params).json()
                if data.get("error"):
                    raise RuntimeError(f"amazon search {phrase!r} offset {offset}: {data['error']}")
                jobs = data.get("jobs") or []
                for j in jobs:
                    p = _amazon_position(base, j)
                    if p["req_id"] and p["req_id"] not in seen:
                        seen.add(p["req_id"])
                        out.append(p)
                pages += 1
                offset += len(jobs)
                hits = data.get("hits") or 0
                if not jobs or offset >= min(hits, AMAZON_WINDOW):
                    break
                if max_pages and pages >= max_pages:
                    break
                time.sleep(AMAZON_PAGE_DELAY)
            time.sleep(AMAZON_PAGE_DELAY)
    return Truncated(out)


def amazon_alive(row, posting):
    """True while the posting's own page answers; raises Gone on 404 (a closed Amazon job 404s)."""
    url = posting.get("url") or f"{_amazon_base(row)}/en/jobs/{posting['req_id']}"
    with client() as c:
        _request(c, "HEAD", url)
    return True


# ================================================================ Radancy (TalentBrew career sites)
# 2026-11-09, first site careers.unitedhealthgroup.com (Optum / UnitedHealth Group; the ATS behind it is
# Taleo, which has no public JSON). `GET /search-jobs/results` answers JSON whose `results` field is the
# rendered list HTML, with data-total-results / data-total-pages on its <section>. Pages of 100 are
# served and the order is stable (three full pulls gave distinct ids == total), so this is a WHOLE-BOARD
# pull scoped to one country facet (FacetType 2): it closes by absence like any other board. The list is
# thin (title, requisition number, one location, a "Remote" work-setting label), so a detail fetch reads
# the posting page's JSON-LD JobPosting. A taken-down posting's page answers 404.
# Registry: identifier_1 = host, identifier_2 = country facet id (default 6252001, United States),
# identifier_3 = that facet's display name (default "United States").
RADANCY_PAGE = 100
RADANCY_PAGE_DELAY = 1.0
RADANCY_SHORT_TOLERANCE = 0.005     # a pull this far short of the board's own count is Truncated
RADANCY_EMPTY_RETRIES = 2           # an empty page before the last one is asked again this many times
_RADANCY_LDJSON = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_RADANCY_TOTAL = re.compile(r'data-total-results="(\d+)"')
_RADANCY_PAGES = re.compile(r'data-total-pages="(\d+)"')
_RADANCY_COUNTRY = {"united states": "US", "united states of america": "US", "usa": "US", "india": "IN",
                    "philippines": "PH", "ireland": "IE", "united kingdom": "GB", "canada": "CA",
                    "puerto rico": "PR"}


def _radancy_base(row):
    host = (row.get("identifier_1") or "").strip().rstrip("/")
    if not host:
        raise ValueError(f"{row.get('employer')}: radancy row needs a host in identifier_1")
    return host if host.startswith("http") else f"https://{host}"


def _radancy_params(row, page):
    fid = (row.get("identifier_2") or "6252001").strip()
    display = (row.get("identifier_3") or "United States").strip()
    return {"ActiveFacetID": 0, "CurrentPage": page, "RecordsPerPage": RADANCY_PAGE,
            "SearchResultsModuleName": "Search Results", "SearchType": 5,
            "FacetFilters[0].ID": fid, "FacetFilters[0].FacetType": 2, "FacetFilters[0].Count": 0,
            "FacetFilters[0].Display": display, "FacetFilters[0].IsApplied": "true",
            "FacetFilters[0].FieldName": ""}


def _radancy_page(base, html, country):
    """(postings, total, pages) from one `results` HTML fragment."""
    total, pages = _RADANCY_TOTAL.search(html or ""), _RADANCY_PAGES.search(html or "")
    if not total or not pages:
        raise RuntimeError("radancy: results carry no data-total-results / data-total-pages")
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    out = []
    for a in soup.select("#search-results-list li a[data-job-id]"):
        def span(cls):
            el = a.select_one(f"span.{cls}")
            return el.get_text(" ", strip=True) if el else None
        title = a.find("h2")
        loc = span("job-location")
        setting = (span("job-worksetting") or "").strip().lower()
        entity = span("job-entity")     # the hiring subsidiary (e.g. a home-health brand), when shown
        out.append(N.base(
            req_id=span("job-id") or a["data-job-id"],
            title=title.get_text(" ", strip=True) if title else None,
            url=base + a["href"] if a["href"].startswith("/") else a["href"],
            location_primary=loc,
            locations=N.locations_json([loc]),
            country=country,
            # The site's own label: "Remote" or nothing. No label is NOT evidence of on-site.
            workplace_type="remote" if setting == "remote" else None,
            job_family=entity,
            raw_json=N.raw({"job_id": a["data-job-id"], "href": a["href"], "location": loc,
                            "worksetting": setting or None, "entity": entity}),
        ))
    return out, int(total.group(1)), int(pages.group(1))


def radancy_jobs(row, max_pages=None):
    base = _radancy_base(row)
    display = (row.get("identifier_3") or "United States").strip()
    country = _RADANCY_COUNTRY.get(display.lower())
    seen, out, page, total = set(), [], 1, 0
    with client() as c:
        while True:
            for attempt in range(RADANCY_EMPTY_RETRIES + 1):
                data = _request(c, "GET", f"{base}/search-jobs/results", params=_radancy_params(row, page),
                                headers={"X-Requested-With": "XMLHttpRequest"}).json()
                postings, total, pages = _radancy_page(base, data.get("results"), country)
                if postings or page >= pages:
                    break
                time.sleep(RADANCY_PAGE_DELAY * 3 * (attempt + 1))   # 2026-11-09: one live page came back empty
            for p in postings:
                if p["req_id"] not in seen:
                    seen.add(p["req_id"])
                    out.append(p)
            if not postings and page < pages:
                print(f"{row['employer']} (radancy): page {page} of {pages} empty after "
                      f"{RADANCY_EMPTY_RETRIES} retries; marking truncated (no close-pass)")
                return Truncated(out)
            if page >= pages:
                break
            if max_pages and page >= max_pages:
                return Truncated(out)
            page += 1
            time.sleep(RADANCY_PAGE_DELAY)
    if total and len(out) < total * (1 - RADANCY_SHORT_TOLERANCE):
        print(f"{row['employer']} (radancy): pulled {len(out)} of {total}; marking truncated (no close-pass)")
        return Truncated(out)
    return out


def _radancy_detail_fields(html, posting):
    job = None
    for blob in _RADANCY_LDJSON.findall(html or ""):
        try:
            d = json.loads(blob)
        except ValueError:
            continue
        for item in d if isinstance(d, list) else [d]:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                job = item
    if job is None:
        # Not a Gone: a closed posting answers 404. A page with no JobPosting is a markup change.
        raise RuntimeError("radancy: no JobPosting JSON-LD on the posting page")
    places, remote = [], False
    for loc in job.get("jobLocation") or []:
        addr = (loc or {}).get("address") or {}
        ctry = (addr.get("addressCountry") or "").strip()
        if ctry.lower() == "remote":
            remote = True        # the site's own "Remote" location entry
            continue
        name = ", ".join(x for x in (addr.get("addressLocality"), addr.get("addressRegion")) if x)
        if name or ctry:
            places.append(name or ctry)
    text = N.html_to_text(job.get("description"))
    pay = N.pay_from_text(text)
    out = {
        "description_text": text,
        "posted_at": N.parse_date(job.get("datePosted")),
        "employment_type": N.employment_type(job.get("employmentType")),
        "pay_min": pay[0] if pay else None, "pay_max": pay[1] if pay else None,
        "pay_interval": pay[2] if pay else None, "pay_currency": "USD" if pay else None,
        "pay_source": "text" if pay else None,
    }
    if places:
        out["locations"] = N.locations_json([posting.get("location_primary")] + places)
    if remote:
        out["workplace_type"] = "remote"
    return out


def radancy_detail(row, posting):
    with client() as c:
        html = _request(c, "GET", posting["url"]).text
    return _radancy_detail_fields(html, posting)


# ================================================================ iCIMS (careers-<tenant>.icims.com)
# 2026-11-09 spike (Peraton, Cadmus, Aptive): the portal's own `jobs/search?ss=1&in_iframe=1&pr=N` pages
# answer plain HTML to a normal browser User-Agent, 50 cards a page ("Page N of M"), and 80 sequential job
# pages at 0.6 s drew no human-verification page and no throttling. The README used to say iCIMS serves a
# verification page to scripts; that held for curl's default agent, not for this. If a verification page
# ever appears, `_icims_check` raises and the board fails (no bypass is attempted).
# The card carries the numeric job id, title, link, "CC-ST-City" location(s) and an exact posted time, but
# only a snippet of the JD, so each posting gets a detail fetch: its JSON-LD JobPosting holds the full JD,
# every location, `jobLocationType: TELECOMMUTE` (the ATS's own remote flag), date and category. A taken-down
# job answers 410. A tenant's free-form "Telecommute Options" field is NOT read: its wording varies.
# Registry: identifier_1 = tenant host ("careers-peraton" or "careers-peraton.icims.com").
ICIMS_PAGE_DELAY = 1.0
ICIMS_MAX_PAGES = 400                # a runaway guard, far past any tenant's size
_ICIMS_PAGE_OF = re.compile(r"Page\s+(\d+)\s+of\s+(\d+)", re.I)
_ICIMS_JOB_ID = re.compile(r"/jobs/(\d+)/")
_ICIMS_LDJSON = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_ICIMS_VERIFY = re.compile(r"human verification|verify (?:that )?you are (?:a )?human|captcha", re.I)
_ICIMS_POSTED = ("%m/%d/%Y %I:%M %p", "%m/%d/%Y")


def _icims_host(row):
    host = (row.get("identifier_1") or "").strip()
    host = re.sub(r"^https?://", "", host).split("/")[0].lower()
    if not host:
        raise ValueError(f"{row.get('employer')}: icims row needs a tenant host in identifier_1")
    return host if host.endswith(".icims.com") else f"{host}.icims.com"


def _icims_check(html, url):
    if _ICIMS_VERIFY.search(html or "") and not _ICIMS_LDJSON.search(html or ""):
        raise RuntimeError(f"icims: human-verification page at {url}; not worked around")


def _icims_place(text):
    """('McLean, VA', 'US') from iCIMS's "US-VA-McLean"; anything else is kept as written."""
    t = (text or "").strip()
    parts = [x.strip() for x in t.split("-", 2)]
    if len(parts) == 3 and re.fullmatch(r"[A-Z]{2}", parts[0]) and parts[1] and parts[2]:
        return f"{parts[2]}, {parts[1]}", parts[0]
    if len(parts) == 2 and re.fullmatch(r"[A-Z]{2}", parts[0]) and parts[1]:
        return parts[1], parts[0]
    return (t or None), None


def _icims_page(host, html):
    """(postings, page, pages) from one search-results page."""
    from bs4 import BeautifulSoup
    m = _ICIMS_PAGE_OF.search(html or "")
    soup = BeautifulSoup(html or "", "lxml")
    cards = soup.select("li.iCIMS_JobCardItem")
    if not cards and not m:
        raise RuntimeError("icims: results page has neither job cards nor 'Page N of M'")
    out = []
    for card in cards:
        a = card.select_one("div.title a[href*='/jobs/']") or card.select_one("a[href*='/jobs/']")
        jid = _ICIMS_JOB_ID.search(a["href"]) if a else None
        if not jid:
            continue
        h3 = a.find("h3")
        spans = card.select("div.header.left span:not(.sr-only)")
        places = [p for p in (_icims_place(x) for x in (spans[0].get_text(" ", strip=True).split("|") if spans else [])) if p[0]]
        stamp = card.select_one("div.header.right span[title]")
        posted = None
        if stamp:
            for fmt in _ICIMS_POSTED:
                try:
                    posted = datetime.strptime(stamp["title"].strip(), fmt).date()
                    break
                except ValueError:
                    continue
        out.append(N.base(
            req_id=jid.group(1),
            title=(h3 or a).get_text(" ", strip=True) or None,
            url=re.sub(r"\?.*$", "", a["href"]),
            location_primary=places[0][0] if places else None,
            locations=N.locations_json([p[0] for p in places]),
            country=places[0][1] if places else None,
            posted_at=posted,
            raw_json=N.raw({"job_id": jid.group(1), "title_attr": a.get("title"),
                            "locations": [p[0] for p in places]}),
        ))
    return out, int(m.group(1)) if m else 1, int(m.group(2)) if m else 1


def icims_jobs(row, max_pages=None):
    host = _icims_host(row)
    base = f"https://{host}"
    seen, out, pr, dup = set(), [], 0, False
    with client() as c:
        while True:
            url = f"{base}/jobs/search"
            html = _request(c, "GET", url, params={"ss": 1, "in_iframe": 1, "pr": pr}).text
            _icims_check(html, url)
            postings, page, pages = _icims_page(host, html)
            if not postings and page < pages:
                print(f"{row['employer']} (icims): page {page} of {pages} empty; marking truncated (no close-pass)")
                return Truncated(out)
            for p in postings:
                if p["req_id"] in seen:
                    dup = True      # the board shifted under the pull: something may have been missed
                else:
                    seen.add(p["req_id"])
                    out.append(p)
            if page >= pages:
                break
            pr += 1
            if (max_pages and pr >= max_pages) or pr >= ICIMS_MAX_PAGES:
                return Truncated(out)
            time.sleep(ICIMS_PAGE_DELAY)
    if dup:
        print(f"{row['employer']} (icims): duplicate cards across pages (board shifted); marking truncated")
        return Truncated(out)
    return out


def _icims_detail_fields(html, posting):
    job = None
    for blob in _ICIMS_LDJSON.findall(html or ""):
        try:
            d = json.loads(blob)
        except ValueError:
            continue
        for item in d if isinstance(d, list) else [d]:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                job = item
    if job is None:
        raise RuntimeError("icims: no JobPosting JSON-LD on the job page")   # a closed job is a 410, not this
    text = N.html_to_text(job.get("description"))
    pay = N.pay_from_text(text)
    places = []
    for loc in job.get("jobLocation") or []:
        a = (loc or {}).get("address") or {}
        name = ", ".join(x for x in (a.get("addressLocality"), a.get("addressRegion")) if x and x != "UNAVAILABLE")
        if name:
            places.append(name)
    emp = (job.get("employmentType") or "")
    out = {
        "description_text": text,
        "posted_at": N.parse_date(job.get("datePosted")),
        "job_family": job.get("occupationalCategory") or None,
        "employment_type": N.employment_type(emp) if emp.upper() != "OTHER" else None,
        "pay_min": pay[0] if pay else None, "pay_max": pay[1] if pay else None,
        "pay_interval": pay[2] if pay else None, "pay_currency": "USD" if pay else None,
        "pay_source": "text" if pay else None,
    }
    if places:
        out["locations"] = N.locations_json(places)
        out["location_primary"] = places[0]
    if str(job.get("jobLocationType") or "").upper() == "TELECOMMUTE":
        out["workplace_type"] = "remote"
    return out


def icims_detail(row, posting):
    with client() as c:
        html = _request(c, "GET", posting["url"], params={"in_iframe": 1}).text
    _icims_check(html, posting["url"])
    return _icims_detail_fields(html, posting)


# ================================================================ Pinpoint (<slug>.pinpointhq.com)
# 2026-11-09: `GET https://<slug>.pinpointhq.com/postings.json` answers {"data": [...]} with every open
# posting and its full text, structured compensation and an explicit workplace_type; there is no posted
# date. Whole-board pull, so absence closes. Registry: identifier_1 = the subdomain slug.
_PINPOINT_WORKPLACE = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite", "on_site": "onsite",
                       "on-site": "onsite"}
_PINPOINT_TEXT_FIELDS = (("", "description"), ("key_responsibilities_header", "key_responsibilities"),
                         ("skills_knowledge_expertise_header", "skills_knowledge_expertise"))
_PINPOINT_INTERVAL = {"year": "year", "annual": "year", "hour": "hour", "hourly": "hour"}


def _pinpoint_position(j):
    loc = j.get("location") or {}
    place = ", ".join(x for x in (loc.get("city"), loc.get("province")) if x) or loc.get("name")
    names = [n for n in (loc.get("name"), place) if n]
    parts = []
    for head_key, body_key in _PINPOINT_TEXT_FIELDS:
        body = N.html_to_text(j.get(body_key))
        if body:
            head = (j.get(head_key) or "").strip() if head_key else ""
            parts.append(f"{head}\n{body}" if head else body)
    text = "\n\n".join(parts) or None
    lo, hi = j.get("compensation_minimum"), j.get("compensation_maximum")
    show = j.get("compensation_visible") and (lo or hi)
    interval = _PINPOINT_INTERVAL.get(str(j.get("compensation_frequency") or "").lower())
    job = j.get("job") or {}
    return N.base(
        req_id=str(j.get("id")),
        title=j.get("title"),
        url=j.get("url"),
        location_primary=loc.get("name") or place,
        locations=N.locations_json(names),
        country="US" if "usa" in (loc.get("name") or "").lower() else None,
        workplace_type=_PINPOINT_WORKPLACE.get(str(j.get("workplace_type") or "").lower()),
        employment_type=N.employment_type(j.get("employment_type")),
        job_family=(job.get("department") or {}).get("name"),
        pay_min=int(float(lo)) if show and lo else None, pay_max=int(float(hi)) if show and hi else None,
        pay_currency=(j.get("compensation_currency") or "USD") if show else None,
        pay_interval=interval if show else None, pay_source="ats" if show else None,
        posting_end_at=N.parse_date(j.get("deadline_at")),
        description_text=text,
        raw_json=N.raw({k: v for k, v in j.items()
                        if k not in ("description", "benefits", "key_responsibilities", "skills_knowledge_expertise")}),
    )


def pinpoint_jobs(row, max_pages=None):
    slug = quote((row.get("identifier_1") or "").strip(), safe="")
    if not slug:
        raise ValueError(f"{row.get('employer')}: pinpoint row needs the subdomain in identifier_1")
    with client() as c:
        data = _request(c, "GET", f"https://{slug}.pinpointhq.com/postings.json").json()
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise RuntimeError("pinpoint: postings.json carries no 'data' list")
    return [_pinpoint_position(j) for j in data["data"]]


# ================================================================ UKG Pro Recruiting (UltiPro job boards)
# 2026-11-09: `POST https://<host>/<TENANT>/JobBoard/<GUID>/JobBoardView/LoadSearchResults` with a JSON
# search body answers {"opportunities": [...], "totalCount": N}; Top/Skip page it. The list carries title,
# requisition number, locations, posted date and a short summary, so each posting gets a detail fetch: the
# OpportunityDetail page embeds the full record (`new US.Opportunity.CandidateOpportunityDetail({...})`).
# Whole-board pull, so absence closes. A missing or closed opportunity answers a normal 200 shell page with
# no embedded record, indistinguishable from a markup change, so detail raises an ordinary error there
# (never Gone); the next whole-board pull is what closes it.
# `JobLocationType` is a number. 2 is remote (every 2 seen had a Virtual/Work-From-Home location or a Remote
# title); 0 and 1 are not confirmed, so they stay unknown instead of being guessed.
# Registry: identifier_1 = tenant code, identifier_2 = board GUID, identifier_3 = host (default
# recruiting.ultipro.com; some tenants live on recruiting2.ultipro.com).
UKG_PAGE = 50
UKG_PAGE_DELAY = 1.0
_UKG_DETAIL_MARK = "new US.Opportunity.CandidateOpportunityDetail("
_UKG_COUNTRY = {"USA": "US", "CAN": "CA", "GBR": "GB", "NLD": "NL", "DEU": "DE", "IND": "IN", "MEX": "MX"}


def _ukg_board(row):
    tenant, guid = (row.get("identifier_1") or "").strip(), (row.get("identifier_2") or "").strip()
    if not tenant or not guid:
        raise ValueError(f"{row.get('employer')}: ukg row needs the tenant in identifier_1 and the board GUID in identifier_2")
    host = (row.get("identifier_3") or "recruiting.ultipro.com").strip()
    host = re.sub(r"^https?://", "", host).split("/")[0]
    if "." not in host:
        host += ".ultipro.com"
    return host, tenant, guid


def _ukg_body(skip):
    return {"opportunitySearch": {"Top": UKG_PAGE, "Skip": skip, "QueryString": "",
                                  "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}],
                                  "Filters": []},
            "matchCriteria": {"PreferredJobs": [], "Criteria": {"PreferredSkills": [], "PreferredLocations": [],
                                                                "PreferredJobTypes": []}, "Keywords": []}}


def _ukg_places(opp):
    names, country = [], None
    for loc in opp.get("Locations") or []:
        a = loc.get("Address") or {}
        city, state = a.get("City"), ((a.get("State") or {}).get("Code"))
        name = (", ".join(x for x in (city, state) if x) or loc.get("LocalizedName")
                or loc.get("LocalizedDescription"))
        if name:
            names.append(name)
        country = country or _UKG_COUNTRY.get(((a.get("Country") or {}).get("Code") or "").upper())
    return names, country


def _ukg_position(host, tenant, guid, o):
    names, country = _ukg_places(o)
    full = o.get("FullTime")
    return N.base(
        req_id=str(o.get("Id")),
        title=o.get("Title"),
        url=f"https://{host}/{tenant}/JobBoard/{guid}/OpportunityDetail?opportunityId={o.get('Id')}",
        location_primary=names[0] if names else None,
        locations=N.locations_json(names),
        country=country,
        workplace_type="remote" if o.get("JobLocationType") == 2 else None,
        employment_type=None if full is None else ("full_time" if full else "part_time"),
        job_family=o.get("JobCategoryName"),
        posted_at=N.parse_date(o.get("PostedDate")),
        raw_json=N.raw({k: v for k, v in o.items() if k not in ("BriefDescription", "Locations")}
                       | {"locations": names}),
    )


def ukg_jobs(row, max_pages=None):
    host, tenant, guid = _ukg_board(row)
    url = f"https://{host}/{tenant}/JobBoard/{guid}/JobBoardView/LoadSearchResults"
    seen, out, skip, pages, total = set(), [], 0, 0, 0
    with client() as c:
        while True:
            data = _request(c, "POST", url, json=_ukg_body(skip), headers={"Accept": "application/json"}).json()
            if not isinstance(data, dict) or not isinstance(data.get("opportunities"), list):
                raise RuntimeError("ukg: search result carries no 'opportunities' list")
            total = int(data.get("totalCount") or 0)
            opps = data["opportunities"]
            for o in opps:
                if o.get("Id") and o["Id"] not in seen:
                    seen.add(o["Id"])
                    out.append(_ukg_position(host, tenant, guid, o))
            pages += 1
            skip += len(opps)
            if not opps or skip >= total:
                break
            if max_pages and pages >= max_pages:
                return Truncated(out)
            time.sleep(UKG_PAGE_DELAY)
    if len(out) < total:
        print(f"{row['employer']} (ukg): pulled {len(out)} of {total}; marking truncated (no close-pass)")
        return Truncated(out)
    return out


def _ukg_detail_fields(html, posting):
    i = (html or "").find(_UKG_DETAIL_MARK)
    if i < 0:
        raise RuntimeError("ukg: no embedded opportunity record on the detail page")
    try:
        d, _ = json.JSONDecoder().raw_decode(html[i + len(_UKG_DETAIL_MARK):])
    except ValueError as e:
        raise RuntimeError(f"ukg: unreadable opportunity record: {e}") from None
    text = N.html_to_text(d.get("Description"))
    pay = None
    rng = d.get("PayRange") or {}
    if d.get("PayRangeVisible") and (rng.get("PayRangeMinimum") or rng.get("PayRangeMaximum")):
        pay = (int(float(rng.get("PayRangeMinimum") or rng["PayRangeMaximum"])),
               int(float(rng.get("PayRangeMaximum") or rng["PayRangeMinimum"])), "year", "ats")
    elif d.get("CompensationAnnualMinimum") or d.get("CompensationAnnualMaximum"):
        lo, hi = d.get("CompensationAnnualMinimum"), d.get("CompensationAnnualMaximum")
        pay = (int(float(lo or hi)), int(float(hi or lo)), "year", "ats")
    elif d.get("CompensationHourlyMinimum") or d.get("CompensationHourlyMaximum"):
        lo, hi = d.get("CompensationHourlyMinimum"), d.get("CompensationHourlyMaximum")
        pay = (int(float(lo or hi)), int(float(hi or lo)), "hour", "ats")
    elif (t := N.pay_from_text(text)):
        pay = (*t, "text")
    out = {"description_text": text}
    if pay:
        out.update(pay_min=pay[0], pay_max=pay[1], pay_interval=pay[2], pay_source=pay[3],
                   pay_currency=d.get("CompensationCurrencyCode") or d.get("PayRangeCurrencyCode") or "USD")
    if d.get("JobLocationType") == 2:
        out["workplace_type"] = "remote"
    return out


def ukg_detail(row, posting):
    with client() as c:
        html = _request(c, "GET", posting["url"]).text
    return _ukg_detail_fields(html, posting)


# ================================================================ Precision Federal (own careers site)
# 2026-11-18: precisionfederal.com runs its own careers site and application form (POST /api/form), no
# third-party ATS. `GET /careers` server-renders every open role as a card (title, slug, category, hourly
# rate, "1099 · Part-time"-style engagement line, location) plus a schema.org ItemList whose
# numberOfItems is the board's own count; the pull refuses a page where the two disagree, so a partial
# render never close-passes the board. The JD, datePosted and validThrough come from the JobPosting
# JSON-LD on each role's page (detail stage). Most roles are 1099 bench roles paid only on funded awards
# (80-600 hours), so a "Part-time" engagement maps to part_time and the hours-cap rule keeps the hourly
# rate from being annualized. Registry: identifier_1 = the site host (precisionfederal.com).
_PF_CARD = re.compile(r'<a class="cb cb-card"([^>]*)>(.*?)</a>', re.S)
_PF_ITEMLIST_N = re.compile(r'"@type":\s*"ItemList".*?"numberOfItems":\s*(\d+)', re.S)


def _pf_text(fragment, cls):
    m = re.search(rf'class="{cls}">(.*?)</', fragment, re.S)
    if not m:
        return None
    return " ".join(N.html_to_text(m.group(1)).split()) or None


def _pf_attr(attrs, name):
    m = re.search(rf'{name}="([^"]*)"', attrs)
    return N.html_to_text(m.group(1)).strip() if m else None


def _pf_employment(engagement):
    """'1099' -> contract; '1099 · Part-time' / 'W-2 · Part-time' -> part_time; 'W-2 · Full-time' -> full_time."""
    e = (engagement or "").lower()
    if "part" in e:
        return "part_time"
    if "full" in e and "1099" not in e:
        return "full_time"
    return "contract" if e else None


def _pf_cards(html, host):
    out = []
    for attrs, body in _PF_CARD.findall(html or ""):
        href = _pf_attr(attrs, "href") or ""
        slug = href.rstrip("/").rsplit("/", 1)[-1]
        if not href.startswith("/careers/") or not slug:
            continue
        rate = _pf_text(body, "cb-rate")
        nums = [float(x) for x in re.findall(r"\$\s*([\d.]+)", rate or "")]
        loc = _pf_text(body, "cb-loc")
        engagement = _pf_text(body, "cb-emp")
        out.append(N.base(
            req_id=slug,
            title=_pf_text(body, "cb-title"),
            url=f"https://{host}/careers/{slug}",
            location_primary=loc,
            locations=N.locations_json([loc]) if loc else None,
            country="US" if loc and "U.S." in loc else None,
            workplace_type=("onsite" if loc and loc.lower().startswith("on site") else N.workplace_type(None, loc) if loc else None),
            employment_type=_pf_employment(engagement),
            job_family=_pf_attr(attrs, "data-cat"),
            pay_min=min(nums) if nums else None, pay_max=max(nums) if nums else None,
            pay_currency="USD" if nums else None,
            pay_interval="hour" if nums and "/hr" in (rate or "") else None,
            pay_source="ats" if nums else None,
            raw_json=N.raw({"slug": slug, "rate": rate, "engagement": engagement, "location": loc,
                            "category": _pf_attr(attrs, "data-cat"), "blurb": _pf_text(body, "cb-blurb")}),
        ))
    return out


def precisionfederal_jobs(row, max_pages=None):
    host = row["identifier_1"]
    with client() as c:
        html = _request(c, "GET", f"https://{host}/careers").text
    out = _pf_cards(html, host)
    m = _PF_ITEMLIST_N.search(html)
    if not m:
        raise RuntimeError(f"precisionfederal: no ItemList count on https://{host}/careers (markup changed?)")
    if len(out) != int(m.group(1)):
        raise RuntimeError(f"precisionfederal: {len(out)} cards parsed but the page lists {m.group(1)}")
    return out


def _pf_detail_fields(html, posting):
    job = None
    for blob in _ICIMS_LDJSON.findall(html or ""):
        try:
            d = json.loads(blob)
        except ValueError:
            continue
        for item in d if isinstance(d, list) else [d]:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                job = item
    if job is None:
        raise RuntimeError("precisionfederal: no JobPosting JSON-LD on the role page")
    out = {
        "description_text": N.html_to_text(job.get("description")),
        "posted_at": N.parse_date(job.get("datePosted")),
        "posting_end_at": N.parse_date(job.get("validThrough")),
    }
    if str(job.get("jobLocationType") or "").upper() == "TELECOMMUTE":
        out["workplace_type"] = "remote"
    val = ((job.get("baseSalary") or {}).get("value") or {})
    lo, hi = val.get("minValue"), val.get("maxValue")
    if lo is not None or hi is not None:
        unit = str(val.get("unitText") or "").upper()
        out.update(pay_min=lo, pay_max=hi if hi is not None else lo, pay_currency=(job.get("baseSalary") or {}).get("currency") or "USD",
                   pay_interval={"HOUR": "hour", "YEAR": "year"}.get(unit), pay_source="ats")
    return out


def precisionfederal_detail(row, posting):
    with client() as c:
        html = _request(c, "GET", posting["url"]).text
    return _pf_detail_fields(html, posting)


_LIST = {
    "workday": workday_jobs,
    "oracle_orc": oracle_orc_jobs,
    "greenhouse": greenhouse_jobs,
    "lever": lever_jobs,
    "ashby": ashby_jobs,
    "workable": workable_jobs,
    "bamboohr": bamboohr_jobs,
    "smartrecruiters": smartrecruiters_jobs,
    "eightfold": eightfold_jobs,
    "paylocity": paylocity_jobs,
    "usajobs": usajobs_jobs,
    "adp": adp_jobs,
    "deel": deel_jobs,
    "phenom": phenom_jobs,
    "successfactors_rmk": successfactors_rmk_jobs,
    "avature": avature_jobs,
    "jibe": jibe_jobs,
    "csod": csod_jobs,
    "brassring": brassring_jobs,
    "amazon": amazon_jobs,
    "radancy": radancy_jobs,
    "icims": icims_jobs,
    "pinpoint": pinpoint_jobs,
    "ukg": ukg_jobs,
    "precisionfederal": precisionfederal_jobs,
}
_DETAIL = {
    "workday": workday_detail,
    "oracle_orc": oracle_orc_detail,
    "workable": workable_detail,
    "bamboohr": bamboohr_detail,
    "smartrecruiters": smartrecruiters_detail,
    "eightfold": eightfold_detail,
    "paylocity": paylocity_detail,
    "adp": adp_detail,
    "deel": deel_detail,
    "phenom": phenom_detail,
    "successfactors_rmk": successfactors_rmk_detail,
    "avature": avature_detail,
    "brassring": brassring_detail,
    "radancy": radancy_detail,
    "icims": icims_detail,
    "ukg": ukg_detail,
    "precisionfederal": precisionfederal_detail,
    "ashby": ashby_detail,             # only rows listed through the GraphQL fallback lack a JD
}
IMPLEMENTED_PLATFORMS = frozenset(_LIST)
DETAIL_PLATFORMS = frozenset(_DETAIL)

# Liveness checks for keyword-search platforms whose postings carry no close date (2026-11-09): a
# posting a search stops returning is NOT evidence it is gone, so sweep.recheck_unseen asks the
# posting's own page instead. Each function returns True while it is live and raises Gone when the
# page says it is gone; any other error leaves the posting alone.
_ALIVE = {
    "amazon": amazon_alive,
}
RECHECK_PLATFORMS = frozenset(_ALIVE)

# Platforms with a real places-strategy implementation (sprint plan §31.3). Orchestrator audit
# 2026-09-21, letter A: `list_jobs` must never silently do an ordinary whole-board pull for a
# `scope={"strategy": "places", ...}` call on a platform NOT in this set -- see the guard below.
PLACES_PLATFORMS = frozenset({"workday", "eightfold"})


def list_jobs(row, max_pages=None, scope=None):
    """Whole-board pull. Raises on hard failure so the caller never close-passes a
    board it didn't actually read. Returns a `Truncated` list if max_pages tripped.

    `scope` is the board's `board_scope` row; adapters that understand it pull to its plan.

    A `scope` whose strategy is `places` (the bridge track, sprint plan §31.3) is never forwarded
    to a platform function that has no `scope` parameter at all -- that used to fall through
    silently into an ordinary, unfiltered whole-board call (orchestrator audit 2026-09-21, letter
    A: `greenhouse_jobs(row, max_pages=None)` has no `scope` param, so the old
    `"scope" in inspect.signature(fn).parameters` guard let a places-scoped pull on such a
    platform quietly become a whole-board pull). A places-strategy scope now raises outright on
    any platform outside PLACES_PLATFORMS, before any request is made."""
    fn = _LIST.get(row["platform"])
    if fn is None:
        raise ValueError(f"no adapter for platform {row['platform']!r}")
    if scope is not None and scope.get("strategy") == "places":
        if row["platform"] not in PLACES_PLATFORMS:
            raise ValueError(
                f"{row['employer']}: platform {row['platform']!r} has no places-scoped adapter "
                f"(supported: {sorted(PLACES_PLATFORMS)}) -- refusing to fall back to a whole-board pull")
        return fn(row, max_pages=max_pages, scope=scope)
    if scope is not None and "scope" in inspect.signature(fn).parameters:
        return fn(row, max_pages=max_pages, scope=scope)
    return fn(row, max_pages=max_pages)


def check_alive(row, posting):
    """The posting's own liveness signal (see _ALIVE). Raises Gone when it has been taken down."""
    fn = _ALIVE.get(row["platform"])
    if fn is None:
        raise ValueError(f"no liveness check for platform {row['platform']!r}")
    return fn(row, posting)


def fetch_detail(row, posting):
    """Per-posting detail for platforms whose list call is thin. Raises Gone when the
    posting has been taken down (which is itself useful: a free liveness check)."""
    fn = _DETAIL.get(row["platform"])
    if fn is None:
        raise ValueError(f"no detail adapter for platform {row['platform']!r}")
    return fn(row, posting)
