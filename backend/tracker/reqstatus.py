"""Is a posting still open? A read-only check against the employer's own ATS JSON (backlog #304).

    check(url) -> ReqStatus(state, detail, api_url)    state: 'open' | 'closed' | 'unknown'

Supported:
- Workday (`<tenant>.wdN.myworkdayjobs.com/[locale/]<site>/job/...`): the careers site's cxs endpoint
  `/wday/cxs/<tenant>/<site>/job/...`. Open = jobPostingInfo.canApply and no postingEndDate in the past;
  a 404/410 means the posting was taken down.
- Oracle Cloud Recruiting (`<pod>.fa.<dc>.oraclecloud.com/hcmUI/CandidateExperience/<lang>/sites/<site>/
  {job|requisitions/preview}/<id>`, and careers.oracle.com, which is Oracle's own site CX_45001 on eeho.fa.us2):
  `recruitingCEJobRequisitionDetails` finder ById. No item = closed; ExternalPostedEndDate in the past = closed.
Anything else, a network error or an unexpected answer is 'unknown': this never guesses 'closed'.
Nothing here writes anywhere.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import quote, urlsplit

import httpx

TIMEOUT = 20.0
_HEADERS = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 (req-status check)"}
_LOCALE = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$")
_ORACLE_PATH = re.compile(r"/sites/([^/]+)/(?:job|requisitions/preview)/(\d+)")
_ORACLE_CAREERS = ("eeho.fa.us2.oraclecloud.com", "CX_45001")   # careers.oracle.com's backend


@dataclass
class ReqStatus:
    state: str          # open | closed | unknown
    detail: str
    api_url: str | None = None


def _past(value, today: date) -> bool:
    """True when an ISO date or datetime string is before today. Unparseable or empty: False."""
    if not value:
        return False
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date() < today
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10]) < today
        except ValueError:
            return False


def workday_api_url(url: str) -> str | None:
    """The cxs JSON URL for a Workday posting URL, or None when the URL is not a Workday job page."""
    u = urlsplit(url)
    host = u.hostname or ""
    if not host.endswith(".myworkdayjobs.com"):
        return None
    parts = [p for p in u.path.split("/") if p]
    if parts and _LOCALE.match(parts[0]):
        parts = parts[1:]
    if len(parts) < 3 or parts[1] != "job":
        return None
    tenant, site = host.split(".")[0], parts[0]
    return f"https://{host}/wday/cxs/{tenant}/{site}/" + "/".join(parts[1:])


def oracle_api_url(url: str) -> str | None:
    """The recruiting REST URL for an Oracle Cloud posting URL, or None when it is not one."""
    u = urlsplit(url)
    host = u.hostname or ""
    m = _ORACLE_PATH.search(u.path + "/" + u.fragment.lstrip("/"))
    if not m:
        return None
    site, req = m.groups()
    if host == "careers.oracle.com":
        host, site = _ORACLE_CAREERS
    elif not host.endswith(".oraclecloud.com"):
        return None
    finder = quote(f'ById;Id="{req}",siteNumber={site}', safe=";=,")
    return (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
            f"?expand=all&onlyData=true&finder={finder}")


def _get(api_url: str, client):
    return client.get(api_url, headers=_HEADERS, timeout=TIMEOUT, follow_redirects=True)


def check_workday(api_url: str, client, today: date) -> ReqStatus:
    resp = _get(api_url, client)
    if resp.status_code in (404, 410):
        return ReqStatus("closed", f"Workday answered {resp.status_code}: the posting is gone", api_url)
    if resp.status_code != 200:
        return ReqStatus("unknown", f"Workday answered HTTP {resp.status_code}", api_url)
    try:
        info = resp.json()["jobPostingInfo"]
    except (ValueError, KeyError, TypeError):
        return ReqStatus("unknown", "Workday answered without jobPostingInfo", api_url)
    end = info.get("postingEndDate")
    bits = [f"canApply={info.get('canApply')}", f"postingEndDate={end or 'none'}"]
    if info.get("startDate"):
        bits.append(f"posted {info['startDate']}")
    detail = ", ".join(bits)
    if info.get("canApply") is False or _past(end, today):
        return ReqStatus("closed", detail, api_url)
    if info.get("canApply") is True:
        return ReqStatus("open", detail, api_url)
    return ReqStatus("unknown", detail, api_url)


def check_oracle(api_url: str, client, today: date) -> ReqStatus:
    resp = _get(api_url, client)
    if resp.status_code != 200:
        return ReqStatus("unknown", f"Oracle answered HTTP {resp.status_code}", api_url)
    try:
        items = resp.json()["items"]
    except (ValueError, KeyError, TypeError):
        return ReqStatus("unknown", "Oracle answered without an items list", api_url)
    if not items:
        return ReqStatus("closed", "Oracle has no external requisition with this id on this site", api_url)
    it = items[0]
    end = it.get("ExternalPostedEndDate")
    detail = f"ExternalPostedEndDate={end or 'none'}"
    if it.get("ExternalPostedStartDate"):
        detail += f", posted {str(it['ExternalPostedStartDate'])[:10]}"
    if _past(end, today):
        return ReqStatus("closed", detail, api_url)
    return ReqStatus("open", detail, api_url)


def check(url: str | None, client=None, today: date | None = None) -> ReqStatus:
    """open / closed / unknown for a posting URL. Network problems are 'unknown', never an exception."""
    if not url:
        return ReqStatus("unknown", "no posting URL on this row")
    today = today or date.today()
    for to_api, checker in ((workday_api_url, check_workday), (oracle_api_url, check_oracle)):
        api_url = to_api(url)
        if api_url:
            own = client is None
            client = client or httpx.Client()
            try:
                return checker(api_url, client, today)
            except httpx.HTTPError as exc:
                return ReqStatus("unknown", f"request failed ({type(exc).__name__})", api_url)
            finally:
                if own:
                    client.close()
    host = urlsplit(url).hostname or url
    return ReqStatus("unknown", f"no checker for {host} (Workday and Oracle Cloud only)")
