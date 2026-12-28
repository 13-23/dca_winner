"""Collect comparable public Treasury and NVIDIA observations."""
import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import pathlib
import re
import time
import urllib.error
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"
TREASURY = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_yield_curve&field_tdr_date_value_month="
SEC = "https://data.sec.gov"
NEWSROOM = "https://nvidianews.nvidia.com/news/nvidia-announces-financial-results-for-"
EDGAR = "https://www.sec.gov/Archives/edgar/data/1045810/"
UA = "DCA Winner financial research https://github.com/13-23/dca_winner"
REVENUE = ("RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet", "Revenues")
BALANCES = {"inventory": ("InventoryNet",), "receivables": ("AccountsReceivableNetCurrent",)}


def get(url):
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read()


def yield_pair(observations, source, url):
    rows = sorted((day, value) for day, value in observations.items() if math.isfinite(value) and 0 <= value <= 30)
    latest, value = rows[-1]
    prior, previous = next(row for row in reversed(rows) if row[0] <= latest - dt.timedelta(days=7))
    return {"yield": {"current":value, "previous":previous, "date":latest.isoformat(),
                      "source": f"{source} · {prior.isoformat()} 비교", "url": url}}


def collect():
    today = dt.datetime.now(dt.timezone.utc).date()
    try:
        rows = {}
        months = {today.strftime("%Y%m"), (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y%m")}
        for month in sorted(months):
            root = ET.fromstring(get(TREASURY + month))
            for entry in root.findall(".//{*}properties"):
                date = entry.findtext("{*}NEW_DATE")
                value = entry.findtext("{*}BC_10YEAR")
                if date and value and date[:10] <= today.isoformat():
                    rows[dt.date.fromisoformat(date[:10])] = float(value)
        return yield_pair(rows, "미 재무부 Daily Treasury Par Yield", TREASURY + max(rows).strftime("%Y%m"))
    except Exception as error:
        print("Treasury feed:", error)
    rows = {}
    for row in csv.DictReader(io.StringIO(get(FRED).decode())):
        try:
            day = dt.date.fromisoformat(row.get("observation_date", row.get("DATE", "")))
            if day <= today:
                rows[day] = float(row["DGS10"])
        except (KeyError, ValueError, TypeError):
            continue
    return yield_pair(rows, "FRED DGS10", "https://fred.stlouisfed.org/series/DGS10")


class SecAccessError(ValueError):
    """A public diagnostic containing only controlled text."""


class NoSecRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SecClient:
    """One serial client per update, shared by all SEC consumers."""

    def __init__(self):
        self.cache = {}
        self.failures = {}
        self.stop_reason = None
        self.next_request = 0
        self.opener = urllib.request.build_opener(NoSecRedirect())
        self.archive = os.environ.get("SEC_COMPANYFACTS_ZIP")

    def get(self, url):
        if self.stop_reason:
            raise SecAccessError(self.stop_reason)
        contact = os.environ.get("SEC_CONTACT_EMAIL", "")
        if not contact.isascii() or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", contact) or not contact.isprintable():
            raise SecAccessError("SEC_CONTACT_EMAIL missing or invalid")
        request = urllib.request.Request(url)
        request.add_unredirected_header("User-Agent", f"{UA} ({contact})")
        time.sleep(max(0, self.next_request - time.monotonic()))
        self.next_request = time.monotonic() + 0.5
        try:
            with self.opener.open(request, timeout=20) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            message = f"SEC HTTP {error.code}"
            error.close()
            if error.code in (403, 429):
                self.stop_reason = message + " (remaining SEC requests suspended for this run)"
            raise SecAccessError(self.stop_reason or message) from None
        except (OSError, ValueError) as error:
            raise SecAccessError(f"SEC request failed ({type(error).__name__})") from None

    def facts(self, cik):
        if cik in self.failures:
            raise ValueError(self.failures[cik])
        if cik not in self.cache:
            filename = f"CIK{cik:010d}.json"
            try:
                if self.archive:
                    with zipfile.ZipFile(self.archive) as archive, archive.open(filename) as member:
                        payload = json.load(member)
                else:
                    payload = json.loads(self.get(f"{SEC}/api/xbrl/companyfacts/{filename}"))
                if int(payload["cik"]) != cik or not isinstance(payload["facts"]["us-gaap"], dict):
                    raise ValueError("unexpected issuer or taxonomy")
                self.cache[cik] = payload["facts"]["us-gaap"]
            except Exception as error:
                reason = str(error) if isinstance(error, SecAccessError) else type(error).__name__
                self.failures[cik] = f"CIK {cik}: Company Facts unavailable ({reason})"
                raise ValueError(self.failures[cik]) from None
        return self.cache[cik]


def series(facts_data, tags, flow=False):
    out = {}
    for tag in tags:
        for row in facts_data.get(tag, {}).get("units", {}).get("USD", []):
            if row.get("form") not in ("10-K", "10-Q", "10-K/A", "10-Q/A"):
                continue
            day = dt.date.fromisoformat(row["end"])
            start = row.get("start")
            if flow:
                if not start or not 75 <= (day - dt.date.fromisoformat(start)).days <= 110:
                    continue
            elif start:
                continue
            if day not in out or row["filed"] > out[day]["filed"]:
                out[day] = row
    return {day: row["val"] for day, row in out.items()}


class Release(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.lines, self.text = [], []
        self.row = None
        self.cell = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        if self.row is not None and tag in ("td", "th"):
            self.cell = []

    def handle_data(self, data):
        self.text.append(data)
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if self.cell is not None and tag in ("td", "th"):
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        if tag == "tr" and self.row is not None:
            self.lines.append(self.row)
            self.row = None


def earnings_values(html):
    release = Release(html)
    match = re.search(r"(?:quarter|year) ended\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})",
                      " ".join(" ".join(release.text).split()), re.I)
    if not match:
        raise ValueError("Missing financial period in earnings release")
    period = dt.datetime.strptime(match[1], "%B %d, %Y").date()
    values = {}
    aliases = {"revenue":"revenue", "inventories":"inventory", "accounts receivable, net":"receivables"}
    for row in release.lines:
        cells = [cell for cell in row if cell]
        if not cells or cells[0].lower() not in aliases:
            continue
        metric = aliases[cells[0].lower()]
        numeric = [int(cell.replace(",", "")) for cell in cells[1:]
                   if re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)", cell)]
        if metric == "revenue" and not any(cell == "$" for cell in cells[1:]):
            continue
        if metric not in values and numeric:
            values[metric] = numeric[0] * 1_000_000
    if values.keys() != set(aliases.values()):
        raise ValueError("Missing financial values in earnings release")
    return period, values


def supplemental_quarter(last_period, client):
    recent = json.loads(client.get(SEC + "/submissions/CIK0001045810.json"))["filings"]["recent"]
    for i, form in enumerate(recent["form"]):
        if form != "8-K" or "2.02" not in recent["items"][i].split(","):
            continue
        filed = dt.date.fromisoformat(recent["filingDate"][i])
        if filed <= last_period:
            return None
        location = EDGAR + recent["accessionNumber"][i].replace("-", "") + "/"
        filing = client.get(location + recent["primaryDocument"][i]).decode("utf-8")
        exhibit = re.search(r'href="(q[1-4]fy\d+pr\.htm)"', filing, re.I)
        if not exhibit:
            continue
        url = location + exhibit[1]
        period, values = earnings_values(client.get(url).decode("utf-8"))
        if period > last_period:
            return period, values, url
        return None
    return None


def sec_quarters(client):
    company = client.facts(1045810)
    revenue = series(company, REVENUE, True)
    balances = {key: series(company, tags) for key, tags in BALANCES.items()}
    url = "https://data.sec.gov/api/xbrl/companyfacts/CIK0001045810.json"
    latest = max(set(revenue).intersection(*map(set, balances.values())))
    try:
        supplement = supplemental_quarter(latest, client)
        if supplement:
            period, values, url = supplement
            revenue[period] = values["revenue"]
            for key in balances:
                balances[key][period] = values[key]
    except Exception as error:
        raise RuntimeError("SEC 8-K supplemental release unavailable") from error
    return revenue, balances, "SEC NVIDIA", url


def newsroom_release(candidate):
    year, index = divmod(candidate, 4)
    suffix = ("fourth-quarter-and-fiscal", "first-quarter-fiscal",
              "second-quarter-fiscal", "third-quarter-fiscal")[index]
    url = f"{NEWSROOM}{suffix}-{year + bool(index)}"
    try:
        day, values = earnings_values(get(url).decode("utf-8"))
        expected = dt.date(year, 1 + 3 * index, 25)
        if abs((day - expected).days) <= 15:
            return day, values, url
    except (OSError, ValueError):
        return None
    return None


def newsroom_quarters():
    today = dt.datetime.now(dt.timezone.utc).date()
    quarter = today.year * 4 + (today.month - 1) // 3
    with ThreadPoolExecutor(max_workers=3) as pool:
        releases = list(filter(None, pool.map(newsroom_release, range(quarter, quarter - 7, -1))))
    if not releases:
        raise ValueError("No comparable NVIDIA Newsroom releases")
    revenue = {day: values["revenue"] for day, values, _ in releases}
    balances = {key: {day: values[key] for day, values, _ in releases} for key in BALANCES}
    return revenue, balances, "NVIDIA 공식 실적 발표", max(releases, key=lambda row: row[0])[2]


def nv(client=None):
    try:
        return growth_gaps(*sec_quarters(client or SecClient()))
    except Exception as error:
        print("SEC NVIDIA:", error)
    return growth_gaps(*newsroom_quarters())


def growth_gaps(revenue, balances, source, url):
    result = {}
    for key, balance in balances.items():
        dates = sorted(set(balance) & set(revenue))
        gaps = {}
        for day in dates:
            prior = next((previous for previous in reversed(dates) if 357 <= (day - previous).days <= 371), None)
            if prior is not None and min(balance[prior], revenue[prior]) > 0:
                gaps[day] = 100 * (balance[day] / balance[prior] - revenue[day] / revenue[prior])
        latest, previous = sorted(gaps)[-2:][::-1]
        if not 75 <= (latest - previous).days <= 110:
            raise ValueError("Latest two comparable quarters are not consecutive")
        result[key] = {"current":gaps[latest], "previous":gaps[previous], "date":latest.isoformat(),
                       "source":f"{source} · 전년 동기 대비 · 직전 분기 {previous.isoformat()} 비교", "url":url}
    return result


BIGTECH = (320193, 789019, 1652044, 1018724, 1326801)
CFO = ("NetCashProvidedByUsedInOperatingActivities",)
# Cash purchases of PP&E. Broader productive-asset tags may include other assets.
CAPEX = ("PaymentsToAcquirePropertyPlantAndEquipment",)
CASH = ("CashAndCashEquivalentsAtCarryingValue",)
DEBT_CURRENT = ("LongTermDebtCurrent",)
DEBT_LONG = ("LongTermDebtNoncurrent",)
ANNUAL_FORMS = ("10-K", "10-K/A")
METRIC_SOURCES = {
    "fcf": "영업활동 현금흐름 − 유형자산 현금 취득액",
    "debt": "장기차입금(유동+비유동) − 현금및현금성자산 · 별도 단기차입금 제외",
    "capex": "유형자산 현금 취득액",
}


def fiscal_rows(company, tags, instant=False):
    rows = {}
    for tag in tags:
        for row in company.get(tag, {}).get("units", {}).get("USD", []):
            value = row.get("val")
            if row.get("form") not in ANNUAL_FORMS or type(value) not in (int, float) or not math.isfinite(value):
                continue
            start, end = row.get("start"), dt.date.fromisoformat(row["end"])
            if instant:
                if start:
                    continue
            elif not start or not 350 <= (end - dt.date.fromisoformat(start)).days <= 380:
                continue
            if end not in rows or row["filed"] > rows[end]["filed"]:
                rows[end] = row
    return rows


def issuer_metrics(company, cik):
    cfo = fiscal_rows(company, CFO)
    capex = fiscal_rows(company, CAPEX)
    cash, short, long = (fiscal_rows(company, tags, instant=True) for tags in (CASH, DEBT_CURRENT, DEBT_LONG))
    # Assets anchors the latest annual balance sheet even if a required cash-flow tag disappeared.
    assets = fiscal_rows(company, ("Assets",), instant=True)
    years = sorted(set(cfo) | set(capex) | set(assets))
    if len(years) < 2 or not 350 <= (years[-1] - years[-2]).days <= 380:
        raise ValueError(f"CIK {cik}: missing consecutive fiscal years")
    latest, prior = years[-2:][::-1]
    amounts = {key: {} for key in METRIC_SOURCES}
    for day in (latest, prior):
        if day in capex and capex[day]["val"] >= 0:
            amounts["capex"][day] = capex[day]["val"]
            if day in cfo and cfo[day]["start"] == capex[day]["start"]:
                amounts["fcf"][day] = cfo[day]["val"] - capex[day]["val"]
        if day in short and day in long and day in cash:
            amounts["debt"][day] = short[day]["val"] + long[day]["val"] - cash[day]["val"]
    components = {}
    for key, series_values in amounts.items():
        if len(series_values) == 2:
            components[key] = {
                "cik": cik, "date": latest.isoformat(), "previous_date": prior.isoformat(),
                "current": series_values[latest] / 1e9, "previous": series_values[prior] / 1e9,
                "url": f"{SEC}/api/xbrl/companyfacts/CIK{cik:010d}.json",
            }
    return components


def bigtech(client):
    components = {key: [] for key in METRIC_SOURCES}
    errors = {}
    for cik in BIGTECH:
        try:
            values = issuer_metrics(client.facts(cik), cik)
        except ValueError as error:
            values = {}
            reason = str(error)
        else:
            reason = f"CIK {cik}: missing comparable annual USD facts"
        for key, rows in components.items():
            if key in values:
                rows.append(values[key])
            else:
                errors.setdefault(key, []).append(reason)
        if client.stop_reason and not client.archive:
            break
    source = "SEC Company Facts ZIP" if client.archive else "SEC Company Facts API"
    result = {}
    for key, rows in components.items():
        if len(rows) == len(BIGTECH):
            result[key] = {
                "current": sum(row["current"] for row in rows),
                "previous": sum(row["previous"] for row in rows),
                "date": min(row["date"] for row in rows), "unit": "USD billion",
                "source": f"{source} · 10-K · AAPL/MSFT/GOOGL/AMZN/META · {METRIC_SOURCES[key]} · 최근 2개 회계연도 · 가장 오래된 결산일",
                "url": "https://www.sec.gov/edgar/search/", "components": rows,
            }
    return result, {key: "; ".join(messages) for key, messages in errors.items()}


def update(path=pathlib.Path("data/ai-cycle.json")):
    path.parent.mkdir(exist_ok=True)
    old = json.loads(path.read_text()) if path.exists() else {}
    status = {}
    errors = {}
    client = SecClient()

    def record(keys, values, failures):
        for key in keys:
            if key not in values:
                status[key] = "retained" if key in old else "unavailable"
                errors[key] = failures[key]
            elif key in old and values[key]["date"] < old[key]["date"]:
                status[key] = "retained"
                errors[key] = "Source period precedes the saved observation"
            else:
                old[key] = values[key]
                status[key] = "ok"

    for keys, collector in [(("yield",), collect), (tuple(BALANCES), lambda: nv(client))]:
        try:
            values = collector()
            record(keys, values, dict.fromkeys(keys, "Missing observation"))
        except Exception as error:
            record(keys, {}, dict.fromkeys(keys, f"{type(error).__name__}: {error}"))
    try:
        values, failures = bigtech(client)
        record(METRIC_SOURCES, values, failures)
    except Exception as error:
        record(METRIC_SOURCES, {}, dict.fromkeys(METRIC_SOURCES, f"Financial collection failed ({type(error).__name__})"))
    old.update(_status=status, _errors=errors, _attempted=dt.datetime.now(dt.timezone.utc).isoformat())
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(old, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)
    return old


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--diagnose-cik", type=int, choices=BIGTECH, help="inspect one issuer without writing data")
    args = parser.parse_args()
    if args.diagnose_cik is None:
        update()
    else:
        client = SecClient()
        try:
            metrics = issuer_metrics(client.facts(args.diagnose_cik), args.diagnose_cik)
        except ValueError as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps({"cik": args.diagnose_cik, "unit": "USD billion", "metrics": metrics}))
        if metrics.keys() != METRIC_SOURCES.keys():
            parser.exit(1, "Incomplete annual metrics\n")
