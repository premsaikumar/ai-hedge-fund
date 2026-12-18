"""FreeDataClient against canned Yahoo/SEC/FMP responses (no network)."""

from unittest.mock import Mock

import pandas as pd
import pytest

from hedge_fund.data import free
from hedge_fund.data.client import FDClientError
from hedge_fund.data.free import FreeDataClient

CIK = "0000000001"
DAY = 86400
SPLIT_DAY = 1735689600  # 2025-01-01


def _flow(start, end, val, filed, accn):
    return {"start": start, "end": end, "val": val, "filed": filed, "accn": accn, "form": "10-Q"}


def _instant(end, val, filed, accn):
    return {"end": end, "val": val, "filed": filed, "accn": accn, "form": "10-Q"}


FY23, Q1, Q2 = "acc-fy23", "acc-q1", "acc-q2"
FACTS = {
    "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
        _instant("2024-07-20", 100, "2024-08-01", Q2),
    ]}}},
    "us-gaap": {
        "Revenues": {"units": {"USD": [
            _flow("2023-01-01", "2023-12-31", 1000, "2024-02-15", FY23),
            _flow("2023-01-01", "2023-06-30", 450, "2024-08-01", Q2),   # year-ago YTD comparative
            _flow("2024-01-01", "2024-06-30", 600, "2024-08-01", Q2),   # current YTD
            _flow("2024-04-01", "2024-06-30", 320, "2024-08-01", Q2),   # current quarter
        ]}},
        "NetIncomeLoss": {"units": {"USD": [
            _flow("2023-01-01", "2023-12-31", 100, "2024-02-15", FY23),
            _flow("2023-01-01", "2023-06-30", 40, "2024-08-01", Q2),
            _flow("2024-01-01", "2024-06-30", 60, "2024-08-01", Q2),
        ]}},
        "EarningsPerShareDiluted": {"units": {"USD/shares": [
            _flow("2023-01-01", "2023-12-31", 1.0, "2024-02-15", FY23),
            _flow("2023-01-01", "2023-06-30", 0.4, "2024-08-01", Q2),
            _flow("2024-01-01", "2024-06-30", 0.6, "2024-08-01", Q2),
        ]}},
        "StockholdersEquity": {"units": {"USD": [_instant("2024-06-30", 500, "2024-08-01", Q2)]}},
    },
}
Q3 = "0000000001-24-000003"  # filed in a taxonomy company facts does not cover yet


def _submissions(forms, filed, periods, accns):
    return {"name": "Fixture Co", "sic": "1000", "sicDescription": "Widgets", "exchanges": ["NYSE"],
            "filings": {"recent": {"form": forms, "filingDate": filed, "reportDate": periods,
                                   "accessionNumber": accns, "primaryDocument": ["doc.htm"] * len(forms)},
                        "files": []}}


SUBMISSIONS = {
    "CIK0000000001": _submissions(["10-Q", "10-Q"], ["2024-11-01", "2024-08-01"], ["2024-09-30", "2024-06-30"], [Q3, Q2]),
    # FIX moved into a new holding company; its first 10-Q is co-filed under the old CIK.
    "CIK0000000002": _submissions(["10-Q", "8-K12B"], ["2024-11-01", "2024-10-01"], ["2024-09-30", ""],
                                  [Q3, "0001193125-24-000001"]),
}
INSTANCE = b"""<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:us-gaap="http://fasb.org/us-gaap/2026"
      xmlns:xbrldi="http://xbrl.org/2006/xbrldi">
  <context id="ytd"><entity><identifier scheme="x">1</identifier></entity>
    <period><startDate>2024-01-01</startDate><endDate>2024-09-30</endDate></period></context>
  <context id="ytd-prior"><entity><identifier scheme="x">1</identifier></entity>
    <period><startDate>2023-01-01</startDate><endDate>2023-09-30</endDate></period></context>
  <context id="segment"><entity><identifier scheme="x">1</identifier>
    <segment><xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">x:Widgets</xbrldi:explicitMember></segment>
    </entity><period><startDate>2024-01-01</startDate><endDate>2024-09-30</endDate></period></context>
  <us-gaap:Revenues contextRef="ytd" unitRef="usd">900</us-gaap:Revenues>
  <us-gaap:Revenues contextRef="ytd-prior" unitRef="usd">700</us-gaap:Revenues>
  <us-gaap:Revenues contextRef="segment" unitRef="usd">1</us-gaap:Revenues>
  <us-gaap:NetIncomeLoss contextRef="ytd" unitRef="usd">90</us-gaap:NetIncomeLoss>
  <us-gaap:NetIncomeLoss contextRef="ytd-prior" unitRef="usd">70</us-gaap:NetIncomeLoss>
</xbrl>"""


def _chart(url_params):
    if url_params.get("events") == "split" and url_params.get("range") == "max":
        return {"chart": {"result": [{"events": {"splits": {"x": {"date": SPLIT_DAY, "numerator": 2, "denominator": 1}}}}]}}
    start = 1722470400  # 2024-08-01 00:00 UTC; bars at 14:30 UTC (market open)
    stamps = [start - 3 * DAY + 52200, start + 52200]
    return {"chart": {"result": [{
        "meta": {"exchangeTimezoneName": "America/New_York"},
        "timestamp": stamps,
        "indicators": {"quote": [{"open": [9, 10], "high": [11, 11], "low": [8, 9], "close": [9.5, 10.0],
                                  "volume": [1000, 2000]}]},
    }]}}


def _fake_get(url, params=None, headers=None, timeout=None):
    params = params or {}
    if "chart" in url:
        body = _chart(params)
    elif url.endswith("company_tickers.json"):
        body = {"0": {"cik_str": 1, "ticker": "FIX", "title": "Fixture Co"},
                "1": {"cik_str": 2, "ticker": "NEWFIX", "title": "Fixture Holdings"}}
    elif "submissions" in url:
        body = SUBMISSIONS[url.rsplit("/", 1)[1].removesuffix(".json")]
    elif "companyfacts" in url:
        body = {"facts": FACTS if "CIK0000000001" in url else {}}
    elif url.endswith("000000000124000003/index.json"):
        body = {"directory": {"item": [{"name": "doc.htm"}, {"name": "fix-20240930_htm.xml"}]}}
    elif url.endswith("fix-20240930_htm.xml"):
        return Mock(status_code=200, content=INSTANCE)
    elif "financialmodelingprep" in url and "earnings" in url:
        body = [
            {"date": "2024-07-30", "epsActual": 0.32, "epsEstimated": 0.30, "revenueActual": 320, "revenueEstimated": 330},
            {"date": "2024-11-01", "epsActual": None, "epsEstimated": 0.35},
        ]
    else:
        raise AssertionError(f"unexpected GET {url}")
    return Mock(status_code=200, json=lambda: body)


@pytest.fixture
def yahoo_earnings(monkeypatch):
    """What Yahoo's earnings calendar returns; empty unless a test fills it."""
    frame = {"value": pd.DataFrame()}
    monkeypatch.setattr(free.yf, "Ticker", lambda symbol: Mock(get_earnings_dates=lambda limit: frame["value"],
                                                               info={"sector": "Industrials", "industry": "Widgets"}))
    return frame


@pytest.fixture
def client(yahoo_earnings):
    data = FreeDataClient(sec_user_agent="test test@example.com", fmp_api_key="k")
    data._session.get = Mock(side_effect=_fake_get)
    return data


def test_prices_are_dated_in_exchange_time(client):
    bars = client.get_prices("FIX", "2024-07-29", "2024-08-01")
    assert [(b.time, b.close, b.volume) for b in bars] == [("2024-07-29", 9.5, 1000), ("2024-08-01", 10.0, 2000)]


def test_quarterly_filing_rebuilds_trailing_twelve_months(client):
    [row] = client.get_financial_metrics("FIX", "2024-10-31")
    # TTM = YTD (600) + prior fiscal year (1000) - year-ago YTD (450)
    assert row.report_period == "2024-06-30" and row.filing_date == "2024-08-01"
    assert row.net_margin == pytest.approx((60 + 100 - 40) / 1150, abs=1e-6)
    assert row.return_on_equity == pytest.approx(120 / 500, abs=1e-6)


def test_valuation_undoes_later_splits_and_per_share_uses_todays_count(client):
    [row] = client.get_financial_metrics("FIX", "2024-10-31")
    # Yahoo's 10.0 is adjusted for the later 2-for-1; the filing-day price was 20.
    assert row.market_cap == pytest.approx(20.0 * 100)
    assert row.price_to_earnings_ratio == pytest.approx(20.0 / 1.2)
    assert row.earnings_per_share == pytest.approx(1.2 / 2)
    assert row.book_value_per_share == pytest.approx(500 / 200)


def test_metrics_filed_after_the_as_of_date_are_invisible(client):
    assert client.get_financial_metrics("FIX", "2024-07-31") == []


def test_filing_missing_from_company_facts_is_read_from_its_own_xbrl(client):
    latest, _ = client.get_financial_metrics("FIX", "2024-12-31")
    # TTM = 9M YTD (900) + prior fiscal year (1000) - year-ago 9M (700); the segment row is ignored.
    assert (latest.report_period, latest.filing_date) == ("2024-09-30", "2024-11-01")
    assert latest.net_margin == pytest.approx((90 + 100 - 70) / 1200, abs=1e-6)


def test_successor_company_inherits_its_predecessors_filings(client):
    rows = client.get_financial_metrics("NEWFIX", "2024-12-31")
    assert [r.report_period for r in rows] == ["2024-09-30", "2024-06-30"]


def test_earnings_surprises_come_from_yahoo(client, yahoo_earnings):
    when = pd.to_datetime(["2024-11-05 16:00", "2024-07-30 16:00", "2024-04-30 16:00"]).tz_localize("America/New_York")
    yahoo_earnings["value"] = pd.DataFrame(
        {"EPS Estimate": [0.40, 0.30, 0.25], "Reported EPS": [float("nan"), 0.28, 0.25]}, index=when)
    records = client.get_earnings_history("FIX")
    # The unreported quarter is skipped; April predates any known period end.
    assert [(r.report_period, r.filing_date, r.quarterly.eps_surprise) for r in records] == [("2024-06-30", "2024-07-30", "MISS")]
    assert records[0].filing_datetime.startswith("2024-07-30T16:00")


def test_earnings_fall_back_to_fmp_when_yahoo_has_none(client):
    [record] = client.get_earnings_history("FIX")
    assert (record.report_period, record.filing_date, record.quarterly.eps_surprise) == ("2024-06-30", "2024-07-30", "BEAT")
    assert record.quarterly.revenue_surprise == "MISS"


def test_sec_requests_need_a_contact_string(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    data = FreeDataClient(fmp_api_key="k")
    data._session.get = Mock(side_effect=AssertionError("no request without a contact string"))
    with pytest.raises(FDClientError, match="SEC_USER_AGENT"):
        data.get_company_facts("FIX")


def test_sector_comes_from_yahoo(client):
    facts = client.get_company_facts("FIX")
    assert (facts.name, facts.sector, facts.industry) == ("Fixture Co", "Industrials", "Widgets")


def test_sector_falls_back_to_sic_when_yahoo_fails_and_fmp_is_out_of_quota(client, monkeypatch):
    def broken(symbol):
        raise RuntimeError("Yahoo down")
    monkeypatch.setattr(free.yf, "Ticker", broken)
    fake = client._session.get.side_effect
    client._session.get.side_effect = lambda url, **kw: (
        Mock(status_code=429, text="Limit Reach") if "profile" in url else fake(url, **kw))
    client._RETRY_DELAYS = ()
    facts = client.get_company_facts("FIX")
    assert (facts.sector, facts.industry) == ("Widgets", "Widgets")
