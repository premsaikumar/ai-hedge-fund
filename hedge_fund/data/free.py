"""DataClient built from free public sources.

- Prices: Yahoo Finance's chart endpoint (no key).
- Fundamentals: SEC EDGAR XBRL company facts (no key; SEC_USER_AGENT
  required), topped up from a filing's own XBRL instance when the company
  facts summary lags it. Trailing-twelve-month figures are rebuilt per
  10-Q/10-K from the facts that filing (and earlier ones) made public, so
  every row is point-in-time by its filing date. Valuation ratios use the
  Yahoo close on that filing date.
- Company facts: SEC submissions, with sector/industry from Yahoo, then
  FMP's profile, then SEC's SIC description.
- Earnings surprises: Yahoo Finance's earnings calendar, falling back to
  FMP's (whose free tier covers only some symbols).
- News: Yahoo Finance RSS. Insider trades: SEC Form 4 XML.
"""

from __future__ import annotations

import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests
import yfinance as yf

from hedge_fund.data.client import FDClientError
from hedge_fund.data.models import (
    CompanyFacts,
    CompanyNews,
    Earnings,
    EarningsData,
    EarningsRecord,
    FinancialMetrics,
    InsiderTrade,
    Price,
)

logger = logging.getLogger(__name__)

_YAHOO_CHART = "https://query2.finance.yahoo.com/v8/finance/chart/{ticker}"
_YAHOO_RSS = "https://feeds.finance.yahoo.com/rss/2.0/headline"
_SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
_SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
_SEC_SUBMISSIONS_PAGE = "https://data.sec.gov/submissions/{name}"
_SEC_FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
_SEC_ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{accn}/{doc}"
_XBRLI = "{http://www.xbrl.org/2003/instance}"
_FMP = "https://financialmodelingprep.com/stable/{path}"

_PERIODIC_FORMS = {"10-Q", "10-K"}

# First concept a company reports wins.
# Banks report net revenue; it comes first because their
# RevenueFromContractWithCustomer covers fee income only.
_REVENUE = ("RevenuesNetOfInterestExpense", "RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
            "SalesRevenueNet",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet")
_COST_OF_REVENUE = ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold")
_GROSS_PROFIT = ("GrossProfit",)
# Pre-tax income stands in where no operating line is reported (banks, insurers).
_OPERATING_INCOME = ("OperatingIncomeLoss",
                     "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                     "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments")
_NET_INCOME = ("NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic")
_EPS = ("EarningsPerShareDiluted", "EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted")
_OPERATING_CASH_FLOW = ("NetCashProvidedByUsedInOperatingActivities",
                        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")
_CAPEX = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets")
_EQUITY = ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest")
_ASSETS = ("Assets",)
_CURRENT_ASSETS = ("AssetsCurrent",)
_CURRENT_LIABILITIES = ("LiabilitiesCurrent",)
_CASH = ("CashAndCashEquivalentsAtCarryingValue",
         "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents")
_TOTAL_DEBT = ("DebtLongtermAndShorttermCombinedAmount",)
_LONG_TERM_DEBT = ("LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations", "LongTermDebt",
                   "LongTermNotesPayable", "UnsecuredLongTermDebt", "SeniorNotes", "ConvertibleDebtNoncurrent",
                   "SecuredLongTermDebt")
_SHORT_TERM_DEBT = ("DebtCurrent", "LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent",
                    "ShortTermBorrowings", "CommercialPaper", "NotesPayableCurrent", "UnsecuredDebtCurrent",
                    "OtherShortTermBorrowings")
_SHARES = ("EntityCommonStockSharesOutstanding",)
_DILUTED_SHARES = ("WeightedAverageNumberOfDilutedSharesOutstanding",)


class FreeDataClient:
    """Yahoo + SEC EDGAR + FMP free tier behind the DataClient protocol.

    Usage::

        with FreeDataClient() as data:
            prices = data.get_prices("AAPL", "2024-01-01", "2024-12-31")
    """

    _RETRY_DELAYS = (2, 5, 15)

    def __init__(self, sec_user_agent: str | None = None, fmp_api_key: str | None = None,
                 timeout: float = 30.0) -> None:
        self._sec_user_agent = sec_user_agent or os.environ.get("SEC_USER_AGENT", "")
        self._fmp_api_key = fmp_api_key or os.environ.get("FMP_API_KEY", "")
        self._timeout = timeout
        self._session = requests.Session()
        self._ciks: dict[str, str] | None = None
        self._submissions: dict[str, dict] = {}
        self._facts: dict[str, dict] = {}
        self._instances: dict[str, dict] = {}
        self._split_history: dict[str, list[tuple[str, float]]] = {}

    def __enter__(self) -> FreeDataClient:
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def close(self) -> None:
        self._session.close()

    # ------------------------------------------------------------------
    # Prices
    # ------------------------------------------------------------------

    def get_prices(self, ticker: str, start_date: str, end_date: str,
                   interval: str = "day", interval_multiplier: int = 1) -> list[Price]:
        """Daily split-adjusted OHLCV bars from Yahoo Finance."""
        if interval != "day" or interval_multiplier != 1:
            raise ValueError("FreeDataClient serves daily bars only")
        start = datetime.fromisoformat(start_date).replace(tzinfo=timezone.utc)
        end = datetime.fromisoformat(end_date).replace(tzinfo=timezone.utc) + timedelta(days=1)
        resp = self._request(_YAHOO_CHART.format(ticker=_yahoo_symbol(ticker)), params={
            "period1": int(start.timestamp()), "period2": int(end.timestamp()),
            "interval": "1d", "events": "split,div",
        }, headers={"User-Agent": "Mozilla/5.0"})
        if resp is None:
            return []
        result = (resp.json().get("chart", {}).get("result") or [None])[0]
        if not result or not result.get("timestamp"):
            return []
        tz = _zone(result["meta"].get("exchangeTimezoneName"))
        quote = result["indicators"]["quote"][0]
        bars = []
        for i, ts in enumerate(result["timestamp"]):
            row = {k: quote[k][i] for k in ("open", "high", "low", "close", "volume")}
            if any(v is None for v in row.values()):
                continue
            day = _epoch_day(ts, tz)
            if start_date <= day <= end_date:
                bars.append(Price(time=day, volume=int(row.pop("volume")), **row))
        return bars

    # ------------------------------------------------------------------
    # Financial metrics
    # ------------------------------------------------------------------

    def get_financial_metrics(self, ticker: str, end_date: str, period: str = "ttm",
                              limit: int = 10) -> list[FinancialMetrics]:
        """TTM metrics, one row per 10-Q/10-K filed on or before *end_date*, newest first."""
        if period != "ttm":
            raise ValueError("FreeDataClient computes ttm metrics only")
        ciks = self._lineage(ticker)
        filings = [f for f in self._periodic_filings(ciks, end_date, limit) if f["filing_date"] <= end_date][:limit]
        if not filings:
            return []
        facts = _Facts(self._facts_covering(ciks, filings))
        closes = self._closes_around(ticker, filings[-1]["filing_date"], filings[0]["filing_date"])
        splits = self._splits(ticker)
        return [m for f in filings
                if (m := _metrics_for(ticker, f, facts, closes, _split_factor_after(splits, f["filing_date"])))
                is not None]

    def _splits(self, ticker: str) -> list[tuple[str, float]]:
        """(date, ratio) for every split Yahoo knows, e.g. 4.0 for a 4-for-1."""
        if ticker not in self._split_history:
            resp = self._request(_YAHOO_CHART.format(ticker=_yahoo_symbol(ticker)), params={
                "range": "max", "interval": "3mo", "events": "split",
            }, headers={"User-Agent": "Mozilla/5.0"})
            result = (resp.json().get("chart", {}).get("result") or [None])[0] if resp is not None else None
            events = ((result or {}).get("events") or {}).get("splits", {}).values()
            self._split_history[ticker] = sorted(
                (_epoch_day(e["date"], timezone.utc), e["numerator"] / e["denominator"])
                for e in events if e.get("denominator"))
        return self._split_history[ticker]

    def _closes_around(self, ticker: str, first: str, last: str) -> list[tuple[str, float]]:
        start = (date.fromisoformat(first) - timedelta(days=10)).isoformat()
        return [(p.time, p.close) for p in self.get_prices(ticker, start, last)]

    # ------------------------------------------------------------------
    # News and insider trades
    # ------------------------------------------------------------------

    def get_news(self, ticker: str, end_date: str, start_date: str | None = None,
                 limit: int = 1000) -> list[CompanyNews]:
        """Recent headlines from Yahoo Finance RSS (Yahoo keeps only the latest few dozen)."""
        resp = self._request(_YAHOO_RSS, params={"s": ticker, "region": "US", "lang": "en-US"},
                             headers={"User-Agent": "Mozilla/5.0"})
        if resp is None:
            return []
        news = []
        for item in ET.fromstring(resp.content).iter("item"):
            published = item.findtext("pubDate")
            day = parsedate_to_datetime(published).date().isoformat() if published else None
            if day is not None and (day > end_date or (start_date and day < start_date)):
                continue
            news.append(CompanyNews(ticker=ticker, title=item.findtext("title") or "",
                                    source="Yahoo Finance", date=day, url=item.findtext("link")))
        return news[:limit]

    def get_insider_trades(self, ticker: str, end_date: str, start_date: str | None = None,
                           limit: int = 1000) -> list[InsiderTrade]:
        """Non-derivative transactions parsed from SEC Form 4 filings, newest first."""
        cik = self._cik(ticker)
        if cik is None:
            return []
        recent = self._submissions_for(cik)["filings"]["recent"]
        trades: list[InsiderTrade] = []
        for form, filed, accn, doc in zip(recent["form"], recent["filingDate"],
                                          recent["accessionNumber"], recent["primaryDocument"]):
            if form != "4" or filed > end_date:
                continue
            if start_date and filed < start_date:
                break
            raw_doc = doc.split("/")[-1]
            resp = self._sec(_SEC_ARCHIVE.format(cik=int(cik), accn=accn.replace("-", ""), doc=raw_doc))
            if resp is None:
                continue
            trades.extend(_parse_form4(ticker, filed, resp.content))
            if len(trades) >= limit:
                break
        return trades[:limit]

    # ------------------------------------------------------------------
    # Company facts and earnings
    # ------------------------------------------------------------------

    def get_company_facts(self, ticker: str) -> CompanyFacts | None:
        cik = self._cik(ticker)
        if cik is None:
            return None
        sub = self._submissions_for(cik)
        sector, industry = self._classification(ticker)
        return CompanyFacts(
            ticker=ticker,
            name=sub.get("name"),
            cik=cik,
            sector=sector or sub.get("sicDescription"),
            industry=industry or sub.get("sicDescription"),
            exchange=(sub.get("exchanges") or [None])[0],
            location=(sub.get("addresses", {}).get("business") or {}).get("stateOrCountry"),
            sec_filings_url=f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}",
            sic_code=sub.get("sic"),
            sic_industry=sub.get("sicDescription"),
        )

    def _classification(self, ticker: str) -> tuple[str | None, str | None]:
        """(sector, industry) from the first source that has them. Sector is
        a slow-moving label, so a source being down or out of quota falls
        through to the next rather than failing the run."""
        try:
            info = yf.Ticker(_yahoo_symbol(ticker)).info
            if info.get("sector"):
                return info["sector"], info.get("industry")
        except Exception as exc:
            logger.warning("Yahoo profile for %s failed: %s", ticker, exc)
        if self._fmp_api_key:
            try:
                profile = self._fmp("profile", ticker)
            except FDClientError as exc:
                logger.warning("FMP profile for %s failed: %s", ticker, exc)
                profile = None
            if profile and profile[0].get("sector"):
                return profile[0]["sector"], profile[0].get("industry")
        return None, None

    def get_earnings_history(self, ticker: str, limit: int = 12) -> list[EarningsRecord]:
        """Reported quarters with consensus EPS, newest first.

        filing_date is the announcement date. report_period is the latest
        10-Q/10-K period end before it, from SEC. source_type is "8-K" since
        the announcement is what an 8-K earnings release files.
        """
        rows = self._yahoo_earnings(ticker, limit) or self._fmp_earnings(ticker)
        rows.sort(key=lambda r: r["date"], reverse=True)
        period_ends = sorted({f["report_period"] for f in self._periodic_filings(self._lineage(ticker), need=limit + 4)})
        records = []
        for r in rows[:limit]:
            prior = [p for p in period_ends if p < r["date"]]
            if not prior:
                continue
            records.append(EarningsRecord(
                ticker=ticker,
                report_period=prior[-1],
                source_type="8-K",
                filing_date=r["date"],
                filing_datetime=r.get("datetime"),
                quarterly=EarningsData(
                    earnings_per_share=r["eps"],
                    estimated_earnings_per_share=r["eps_estimate"],
                    eps_surprise=_surprise(r["eps"], r["eps_estimate"]),
                    revenue=r.get("revenue"),
                    estimated_revenue=r.get("revenue_estimate"),
                    revenue_surprise=(_surprise(r["revenue"], r["revenue_estimate"])
                                      if r.get("revenue") is not None and r.get("revenue_estimate") is not None
                                      else None),
                ),
            ))
        return records

    def _yahoo_earnings(self, ticker: str, limit: int) -> list[dict]:
        # Yahoo's calendar includes upcoming dates; ask for extra rows to cover them.
        for delay in (*self._RETRY_DELAYS, None):
            try:
                frame = yf.Ticker(_yahoo_symbol(ticker)).get_earnings_dates(limit=limit + 8)
                break
            except yf.exceptions.YFRateLimitError as exc:
                if delay is None:
                    raise FDClientError(f"Yahoo earnings for {ticker} rate limited after retries") from exc
                time.sleep(delay)
            except Exception as exc:
                raise FDClientError(f"Yahoo earnings for {ticker} failed: {exc}") from exc
        if frame is None or frame.empty:
            return []
        return [
            {"date": when.date().isoformat(), "datetime": when.isoformat(),
             "eps": float(row["Reported EPS"]), "eps_estimate": float(row["EPS Estimate"])}
            for when, row in frame.iterrows()
            if row["Reported EPS"] == row["Reported EPS"] and row["EPS Estimate"] == row["EPS Estimate"]
        ]

    def _fmp_earnings(self, ticker: str) -> list[dict]:
        if not self._fmp_api_key:
            return []
        return [
            {"date": r["date"], "eps": r["epsActual"], "eps_estimate": r["epsEstimated"],
             "revenue": r.get("revenueActual"), "revenue_estimate": r.get("revenueEstimated")}
            for r in self._fmp("earnings", ticker) or []
            if r.get("epsActual") is not None and r.get("epsEstimated") is not None
        ]

    def get_earnings(self, ticker: str) -> Earnings | None:
        history = self.get_earnings_history(ticker, limit=1)
        if not history:
            return None
        latest = history[0]
        return Earnings(ticker=ticker, report_period=latest.report_period, quarterly=latest.quarterly)

    def get_market_cap(self, ticker: str, end_date: str) -> float | None:
        metrics = self.get_financial_metrics(ticker, end_date, limit=1)
        return metrics[0].market_cap if metrics else None

    # ------------------------------------------------------------------
    # SEC plumbing
    # ------------------------------------------------------------------

    def _cik(self, ticker: str) -> str | None:
        if self._ciks is None:
            resp = self._sec(_SEC_TICKERS)
            rows = resp.json().values() if resp is not None else []
            self._ciks = {r["ticker"].upper(): str(r["cik_str"]).zfill(10) for r in rows}
        return self._ciks.get(ticker.upper().replace(".", "-"))

    def _submissions_for(self, cik: str) -> dict:
        if cik not in self._submissions:
            resp = self._sec(_SEC_SUBMISSIONS.format(cik=cik))
            self._submissions[cik] = resp.json() if resp is not None else {"filings": {"recent": {
                "form": [], "filingDate": [], "accessionNumber": [], "reportDate": [], "primaryDocument": []}}}
        return self._submissions[cik]

    def _lineage(self, ticker: str) -> list[str]:
        """The ticker's CIK, then its predecessor's when it was reorganized
        into a new holding company (an 8-K12B succession). The new holding
        company's first reports are co-filed under the predecessor's CIK, so
        the predecessor is whichever CIK shares one of its 10-Q/10-K filings."""
        cik = self._cik(ticker)
        if cik is None:
            return []
        if "8-K12B" not in self._submissions_for(cik)["filings"]["recent"]["form"]:
            return [cik]
        own = {f["accn"] for f in self._periodic_filings([cik])}
        for prefix in {accn[:10] for accn in own} - {cik}:
            if own & {f["accn"] for f in self._periodic_filings([prefix])}:
                return [cik, prefix]
        return [cik]

    def _periodic_filings(self, ciks: list[str], end_date: str = "9999-12-31", need: int = 0) -> list[dict]:
        """10-Q/10-K filings across the CIKs, newest first. Amendments are
        skipped: the original filing date is when the period first became public.

        Prolific filers (banks issuing daily prospectuses) push old 10-Qs out
        of the submissions "recent" page, so older pages load until *need*
        filings on or before *end_date* are in hand.
        """
        filings: list[dict] = []
        for cik in ciks:
            sub = self._submissions_for(cik)
            pages = [sub["filings"]["recent"]]
            older = list(sub["filings"].get("files", []))
            while True:
                found = [
                    {"form": form, "filing_date": filed, "report_period": period, "accn": accn, "cik": cik}
                    for page in pages
                    for form, filed, period, accn in zip(page["form"], page["filingDate"],
                                                         page["reportDate"], page["accessionNumber"])
                    if form in _PERIODIC_FORMS and period
                ]
                if not older or sum(f["filing_date"] <= end_date for f in filings + found) >= need:
                    break
                pages.append(self._submissions_page(cik, older.pop(0)["name"]))
            filings += [f for f in found if f["accn"] not in {g["accn"] for g in filings}]
        return sorted(filings, key=lambda f: f["filing_date"], reverse=True)

    def _submissions_page(self, cik: str, name: str) -> dict:
        key = f"{cik}/{name}"
        if key not in self._submissions:
            resp = self._sec(_SEC_SUBMISSIONS_PAGE.format(name=name))
            self._submissions[key] = resp.json() if resp is not None else {
                "form": [], "filingDate": [], "accessionNumber": [], "reportDate": []}
        return self._submissions[key]

    def _company_facts(self, cik: str) -> dict:
        if cik not in self._facts:
            resp = self._sec(_SEC_FACTS.format(cik=cik))
            self._facts[cik] = resp.json().get("facts", {}) if resp is not None else {}
        return self._facts[cik]

    def _facts_covering(self, ciks: list[str], filings: list[dict]) -> dict:
        """Company facts for every CIK, plus each filing's own XBRL when the
        summary does not include it yet (SEC adds a new taxonomy year to
        company facts months after filers start using it)."""
        parts = [self._company_facts(cik) for cik in ciks]
        summarized = {r.get("accn") for facts in parts for concepts in facts.values()
                      for concept in concepts.values() for rows in concept.get("units", {}).values() for r in rows}
        parts += [self._instance_facts(f) for f in filings if f["accn"] not in summarized]
        return _merge_facts(parts)

    def _instance_facts(self, filing: dict) -> dict:
        """A filing's dimensionless us-gaap/dei facts, shaped like company facts."""
        accn = filing["accn"]
        if accn not in self._instances:
            base = _SEC_ARCHIVE.format(cik=int(filing["cik"]), accn=accn.replace("-", ""), doc="")
            index = self._sec(base + "index.json")
            names = [i["name"] for i in index.json()["directory"]["item"]] if index is not None else []
            instance = next((n for n in names if n.endswith("_htm.xml")), None) or next(
                (n for n in names if re.fullmatch(r"[a-z0-9]+-\d{8}\.xml", n)), None)
            resp = self._sec(base + instance) if instance else None
            self._instances[accn] = _parse_instance(resp.content, filing) if resp is not None else {}
        return self._instances[accn]

    def _sec(self, url: str) -> requests.Response | None:
        if not self._sec_user_agent:
            raise FDClientError("SEC_USER_AGENT is not set. SEC EDGAR requires a contact string, "
                                "e.g. SEC_USER_AGENT='my-app me@example.com'")
        return self._request(url, headers={"User-Agent": self._sec_user_agent})

    def _fmp(self, path: str, ticker: str) -> list[dict] | None:
        """None when the free tier does not cover this symbol (HTTP 402)."""
        try:
            resp = self._request(_FMP.format(path=path), params={"symbol": ticker, "apikey": self._fmp_api_key})
        except FDClientError as exc:
            if exc.status_code == 402:
                return None
            raise
        return resp.json() if resp is not None else None

    def _request(self, url: str, **kwargs) -> requests.Response | None:
        """GET with retry on 429/5xx. None only for 404 (data does not exist);
        every other failure raises, per the DataClient contract."""
        for attempt, delay in enumerate((*self._RETRY_DELAYS, None)):
            try:
                resp = self._session.get(url, timeout=self._timeout, **kwargs)
            except requests.RequestException as exc:
                raise FDClientError(f"GET {_redact(url)} failed: {_redact(str(exc))}", path=_redact(url)) from exc
            if (resp.status_code == 429 or resp.status_code >= 500) and delay is not None:
                logger.info("%s returned %d, retrying in %ds (attempt %d)",
                            _redact(url), resp.status_code, delay, attempt + 1)
                time.sleep(delay)
                continue
            if resp.status_code == 404:
                return None
            if resp.status_code >= 400:
                raise FDClientError(f"GET {_redact(url)} returned {resp.status_code}: {resp.text[:200]}",
                                    status_code=resp.status_code, path=url)
            return resp
        raise FDClientError(f"GET {_redact(url)} kept failing after retries", path=url)


# ---------------------------------------------------------------------------
# TTM reconstruction from XBRL facts
# ---------------------------------------------------------------------------

class _Facts:
    """Point-in-time lookups over one company's XBRL facts.

    Each lookup tries the concept names in order and returns the first that
    has a value: companies switch concepts over the years, so a name with
    data in 2019 can be silent in 2024.
    """

    def __init__(self, facts: dict) -> None:
        self._concepts = {**facts.get("dei", {}), **facts.get("us-gaap", {})}

    def _rows(self, name: str, filed_by: str) -> list[dict]:
        units = self._concepts.get(name, {}).get("units", {})
        return [r for rows in units.values() for r in rows if r.get("filed", "9999") <= filed_by]

    def _first(self, names: tuple[str, ...], filed_by: str, lookup) -> float | None:
        for name in names:
            value = lookup(self._rows(name, filed_by))
            if value is not None:
                return value
        return None

    def instant(self, names: tuple[str, ...], end: str, filed_by: str) -> float | None:
        return self._first(names, filed_by, lambda rows: _latest(
            [r for r in rows if "start" not in r and _near(r["end"], end)]))

    def cover(self, names: tuple[str, ...], accn: str, filed_by: str) -> float | None:
        """A dei value reported on the filing's own cover page."""
        return self._first(names, filed_by, lambda rows: _latest([r for r in rows if r.get("accn") == accn]))

    def ending(self, names: tuple[str, ...], end: str, filed_by: str) -> float | None:
        """Any duration value ending *end* (e.g. weighted-average share counts)."""
        return self._first(names, filed_by, lambda rows: _latest(
            [r for r in rows if "start" in r and _near(r["end"], end)]))

    def ttm(self, names: tuple[str, ...], end: str, filed_by: str) -> float | None:
        return self._first(names, filed_by, lambda rows: _ttm(rows, end))


def _ttm(rows: list[dict], end: str) -> float | None:
    """Twelve months ending *end*: the annual figure when the period is a
    fiscal year end, else year-to-date + prior fiscal year - prior year-to-date."""
    rows = [r for r in rows if "start" in r]
    ending = [r for r in rows if _near(r["end"], end)]
    annual = _latest([r for r in ending if 350 <= _days(r) <= 380])
    if annual is not None:
        return annual
    partial = [r for r in ending if _days(r) < 350]
    if not partial:
        return None
    span = max(_days(r) for r in partial)
    ytd = [r for r in partial if _days(r) == span]
    fy_end = (date.fromisoformat(ytd[0]["start"]) - timedelta(days=1)).isoformat()
    prior_fy = _latest([r for r in rows if _near(r["end"], fy_end) and 350 <= _days(r) <= 380])
    year_ago = (date.fromisoformat(end) - timedelta(days=364)).isoformat()
    prior_ytd = _latest([r for r in rows if _near(r["end"], year_ago) and abs(_days(r) - span) <= 10])
    if prior_fy is None or prior_ytd is None:
        return None
    return _latest(ytd) + prior_fy - prior_ytd


def _metrics_for(ticker: str, filing: dict, facts: _Facts,
                 closes: list[tuple[str, float]], split_factor: float) -> FinancialMetrics | None:
    """One TTM row as of a filing.

    Yahoo closes are adjusted for every later split while the filing reports
    shares and EPS as they stood then. Valuation multiplies the close back up
    by *split_factor* to match the filing; per-share outputs are divided by it
    so the series stays comparable with today's share count.
    """
    end, filed = filing["report_period"], filing["filing_date"]
    year_ago = (date.fromisoformat(end) - timedelta(days=364)).isoformat()

    revenue = facts.ttm(_REVENUE, end, filed)
    if revenue is None:
        revenue = _bank_revenue(facts, end, filed)
    net_income = facts.ttm(_NET_INCOME, end, filed)
    if revenue is None and net_income is None:
        return None
    gross = facts.ttm(_GROSS_PROFIT, end, filed)
    if gross is None and revenue is not None:
        cost = facts.ttm(_COST_OF_REVENUE, end, filed)
        gross = revenue - cost if cost is not None else None
    operating = facts.ttm(_OPERATING_INCOME, end, filed)
    eps = facts.ttm(_EPS, end, filed)
    ocf = facts.ttm(_OPERATING_CASH_FLOW, end, filed)
    capex = facts.ttm(_CAPEX, end, filed)
    fcf = ocf - capex if ocf is not None and capex is not None else None

    equity = facts.instant(_EQUITY, end, filed)
    assets = facts.instant(_ASSETS, end, filed)
    current_assets = facts.instant(_CURRENT_ASSETS, end, filed)
    current_liabilities = facts.instant(_CURRENT_LIABILITIES, end, filed)
    cash = facts.instant(_CASH, end, filed)
    debt = facts.instant(_TOTAL_DEBT, end, filed)
    if debt is None:
        debt_parts = [facts.instant(_LONG_TERM_DEBT, end, filed), facts.instant(_SHORT_TERM_DEBT, end, filed)]
        debt = sum(d for d in debt_parts if d is not None) if any(d is not None for d in debt_parts) else None
    shares = facts.cover(_SHARES, filing["accn"], filed) or facts.ending(_DILUTED_SHARES, end, filed)

    adjusted_close = next((c for d, c in reversed(closes) if d <= filed), None)
    price = adjusted_close * split_factor if adjusted_close is not None else None
    market_cap = price * shares if price is not None and shares else None
    enterprise_value = (market_cap + (debt or 0) - (cash or 0)) if market_cap is not None else None

    prior_revenue = facts.ttm(_REVENUE, year_ago, filed)
    if prior_revenue is None:
        prior_revenue = _bank_revenue(facts, year_ago, filed)
    prior_net_income = facts.ttm(_NET_INCOME, year_ago, filed)
    prior_eps = facts.ttm(_EPS, year_ago, filed)
    prior_operating = facts.ttm(_OPERATING_INCOME, year_ago, filed)
    prior_equity = facts.instant(_EQUITY, year_ago, filed)

    return FinancialMetrics(
        ticker=ticker,
        report_period=end,
        period="ttm",
        currency="USD",
        filing_date=filed,
        market_cap=market_cap,
        enterprise_value=enterprise_value,
        price_to_earnings_ratio=_ratio(price, eps) if eps and eps > 0 else None,
        price_to_book_ratio=_ratio(market_cap, equity) if equity and equity > 0 else None,
        price_to_sales_ratio=_ratio(market_cap, revenue),
        enterprise_value_to_revenue_ratio=_ratio(enterprise_value, revenue),
        free_cash_flow_yield=_ratio(fcf, market_cap),
        gross_margin=_ratio(gross, revenue),
        operating_margin=_ratio(operating, revenue),
        net_margin=_ratio(net_income, revenue),
        return_on_equity=_ratio(net_income, equity) if equity and equity > 0 else None,
        return_on_assets=_ratio(net_income, assets),
        asset_turnover=_ratio(revenue, assets),
        current_ratio=_ratio(current_assets, current_liabilities),
        cash_ratio=_ratio(cash, current_liabilities),
        operating_cash_flow_ratio=_ratio(ocf, current_liabilities),
        debt_to_equity=_ratio(debt, equity) if equity and equity > 0 else None,
        debt_to_assets=_ratio(debt, assets),
        revenue_growth=_growth(revenue, prior_revenue),
        earnings_growth=_growth(net_income, prior_net_income),
        earnings_per_share_growth=_growth(eps, prior_eps),
        operating_income_growth=_growth(operating, prior_operating),
        book_value_growth=_growth(equity, prior_equity),
        earnings_per_share=_ratio(eps, split_factor),
        book_value_per_share=_ratio(equity, shares * split_factor if shares else None),
        free_cash_flow_per_share=_ratio(fcf, shares * split_factor if shares else None),
    )


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _bank_revenue(facts: _Facts, end: str, filed: str) -> float | None:
    """Net interest income plus non-interest income, for banks that report no revenue line."""
    interest = facts.ttm(("InterestIncomeExpenseNet",), end, filed)
    fees = facts.ttm(("NoninterestIncome",), end, filed)
    return interest + fees if interest is not None and fees is not None else None


def _merge_facts(parts: list[dict]) -> dict:
    merged: dict = {}
    for facts in parts:
        for taxonomy, concepts in facts.items():
            for name, concept in concepts.items():
                units = merged.setdefault(taxonomy, {}).setdefault(name, {"units": {}})["units"]
                for unit, rows in concept.get("units", {}).items():
                    units.setdefault(unit, []).extend(rows)
    return merged


def _parse_instance(content: bytes, filing: dict) -> dict:
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return {}
    periods = {}
    for ctx in root.iter(f"{_XBRLI}context"):
        if ctx.find(f"{_XBRLI}entity/{_XBRLI}segment") is not None:
            continue
        period = ctx.find(f"{_XBRLI}period")
        instant = period.findtext(f"{_XBRLI}instant")
        periods[ctx.get("id")] = ({"end": instant} if instant else
                                  {"start": period.findtext(f"{_XBRLI}startDate"),
                                   "end": period.findtext(f"{_XBRLI}endDate")})
    facts: dict = {}
    for el in root:
        namespace, _, name = el.tag[1:].partition("}")
        taxonomy = "us-gaap" if "us-gaap" in namespace else "dei" if "/dei/" in namespace else None
        span = periods.get(el.get("contextRef"))
        value = _num(el.text)
        if taxonomy is None or span is None or value is None:
            continue
        units = facts.setdefault(taxonomy, {}).setdefault(name, {"units": {}})["units"]
        units.setdefault(el.get("unitRef") or "pure", []).append(
            {**span, "val": value, "accn": filing["accn"], "filed": filing["filing_date"], "form": filing["form"]})
    return facts


def _parse_form4(ticker: str, filed: str, content: bytes) -> list[InsiderTrade]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return []
    owner = root.find("reportingOwner")
    name = owner.findtext("reportingOwnerId/rptOwnerName") if owner is not None else None
    rel = owner.find("reportingOwnerRelationship") if owner is not None else None
    is_director = rel is not None and rel.findtext("isDirector", "").strip() in ("1", "true")
    title = rel.findtext("officerTitle") if rel is not None else None
    trades = []
    for tx in root.iterfind("nonDerivativeTable/nonDerivativeTransaction"):
        shares = _num(tx.findtext("transactionAmounts/transactionShares/value"))
        price = _num(tx.findtext("transactionAmounts/transactionPricePerShare/value"))
        code = tx.findtext("transactionAmounts/transactionAcquiredDisposedCode/value")
        after = _num(tx.findtext("postTransactionAmounts/sharesOwnedFollowingTransaction/value"))
        signed = -shares if shares is not None and code == "D" else shares
        trades.append(InsiderTrade(
            ticker=ticker,
            name=name or "",
            filing_date=filed,
            is_board_director=is_director,
            issuer=root.findtext("issuer/issuerName"),
            title=title,
            transaction_date=tx.findtext("transactionDate/value"),
            transaction_type=tx.findtext("transactionCoding/transactionCode"),
            transaction_shares=signed,
            transaction_price_per_share=price,
            transaction_value=signed * price if signed is not None and price is not None else None,
            shares_owned_before_transaction=(after - signed) if after is not None and signed is not None else None,
            shares_owned_after_transaction=after,
            security_title=tx.findtext("securityTitle/value"),
        ))
    return trades


def _split_factor_after(splits: list[tuple[str, float]], day: str) -> float:
    factor = 1.0
    for split_day, ratio in splits:
        if split_day > day:
            factor *= ratio
    return factor


def _surprise(actual: float, estimate: float) -> str:
    diff = round(actual - estimate, 2)
    return "BEAT" if diff > 0 else "MISS" if diff < 0 else "MEET"


def _latest(rows: list[dict]) -> float | None:
    """The most recently filed value (restatements supersede originals)."""
    return max(rows, key=lambda r: r.get("filed", ""))["val"] if rows else None


def _days(row: dict) -> int:
    return (date.fromisoformat(row["end"]) - date.fromisoformat(row["start"])).days


def _near(a: str, b: str, tolerance: int = 7) -> bool:
    """Same period end, allowing for 52/53-week fiscal calendars drifting a week."""
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days) <= tolerance


def _ratio(a: float | None, b: float | None) -> float | None:
    return round(a / b, 6) if a is not None and b else None


def _growth(now: float | None, then: float | None) -> float | None:
    return round(now / then - 1, 6) if now is not None and then and then > 0 else None


def _num(text: str | None) -> float | None:
    try:
        return float(text) if text is not None else None
    except ValueError:
        return None


def _epoch_day(ts: int, tz) -> str:
    """Calendar day of a Unix timestamp. Arithmetic rather than fromtimestamp,
    which rejects pre-1970 values on Windows."""
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=ts)).astimezone(tz).date().isoformat()


def _yahoo_symbol(ticker: str) -> str:
    return ticker.upper().replace(".", "-")


def _zone(name: str | None):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name or "America/New_York")
    except Exception:
        return ZoneInfo("America/New_York")


def _redact(url: str) -> str:
    return url.split("apikey=")[0]
