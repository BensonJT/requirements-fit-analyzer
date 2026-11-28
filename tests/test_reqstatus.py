"""backend/tracker/reqstatus: URL mapping and open/closed/unknown rules (fake HTTP client, no network)."""
from datetime import date

import httpx
import pytest

from backend.tracker import reqstatus

TODAY = date(2026, 11, 28)
WD = "https://capitalone.wd12.myworkdayjobs.com/en-US/Capital_One/job/McLean-VA/Manager--Data-Analysis_R236829-1"
OR = "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_45001/requisitions/preview/348093"


class FakeClient:
    def __init__(self, status=200, body=None, exc=None):
        self.status, self.body, self.exc, self.urls = status, body, exc, []

    def get(self, url, **kw):
        self.urls.append(url)
        if self.exc:
            raise self.exc
        return httpx.Response(self.status, json=self.body, request=httpx.Request("GET", url))


def test_workday_api_url_drops_locale_and_adds_tenant():
    assert reqstatus.workday_api_url(WD) == ("https://capitalone.wd12.myworkdayjobs.com/wday/cxs/capitalone/"
                                             "Capital_One/job/McLean-VA/Manager--Data-Analysis_R236829-1")
    assert reqstatus.workday_api_url(WD.replace("/en-US", "")) == reqstatus.workday_api_url(WD)
    assert reqstatus.workday_api_url("https://capitalone.wd12.myworkdayjobs.com/Capital_One") is None
    assert reqstatus.workday_api_url("https://example.com/Capital_One/job/x") is None


def test_oracle_api_url_preview_job_and_careers_site():
    api = reqstatus.oracle_api_url(OR)
    assert api.startswith("https://eeho.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/"
                          "recruitingCEJobRequisitionDetails?")
    assert 'finder=ById;Id=%22348093%22,siteNumber=CX_45001' in api
    assert reqstatus.oracle_api_url(OR.replace("requisitions/preview", "job")) == api
    assert reqstatus.oracle_api_url("https://careers.oracle.com/jobs/#en/sites/jobsearch/job/348093") == api
    assert reqstatus.oracle_api_url("https://example.com/sites/CX_1/job/5") is None


@pytest.mark.parametrize("info,state", [
    ({"canApply": True, "postingEndDate": None}, "open"),
    ({"canApply": True, "postingEndDate": "2026-12-15"}, "open"),
    ({"canApply": True, "postingEndDate": "2026-11-27"}, "closed"),
    ({"canApply": False}, "closed"),
    ({}, "unknown"),
])
def test_workday_states(info, state):
    assert reqstatus.check(WD, FakeClient(body={"jobPostingInfo": info}), TODAY).state == state


def test_workday_404_is_closed_and_500_unknown():
    assert reqstatus.check(WD, FakeClient(status=404), TODAY).state == "closed"
    assert reqstatus.check(WD, FakeClient(status=500), TODAY).state == "unknown"


@pytest.mark.parametrize("items,state", [
    ([{"ExternalPostedEndDate": None, "ExternalPostedStartDate": "2026-10-27T16:48:08+00:00"}], "open"),
    ([{"ExternalPostedEndDate": "2026-11-01T00:00:00+00:00"}], "closed"),
    ([], "closed"),
])
def test_oracle_states(items, state):
    client = FakeClient(body={"items": items, "count": len(items)})
    r = reqstatus.check(OR, client, TODAY)
    assert r.state == state and client.urls == [r.api_url]


def test_network_error_other_hosts_and_no_url_are_unknown():
    assert reqstatus.check(WD, FakeClient(exc=httpx.ConnectTimeout("t")), TODAY).state == "unknown"
    assert reqstatus.check("https://boards.greenhouse.io/x/jobs/1", FakeClient(), TODAY).state == "unknown"
    assert reqstatus.check(None).state == "unknown"
