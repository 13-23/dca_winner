"""Run with Playwright and CHROMIUM_PATH. All requests are intercepted locally."""
import mimetypes
import os
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from playwright.sync_api import expect, sync_playwright

SITE = Path(os.environ.get("SITE_DIR", Path(__file__).resolve().parents[1])).resolve()
BASELINE = os.environ.get("EXPECT_BASELINE") == "1"
SYMBOL = "QAMOCK"
CHART = dict(symbol=SYMBOL, name="QA Mock", currency="KRW", adjustedCloseVersion=1,
             fetchedAt="2026-11-05T00:00:00Z",
             data=[["2026-11-02", 100, 100], ["2026-11-03", 110, None]])


def check(browser, width):
    context = browser.new_context(viewport=dict(width=width, height=900), service_workers="block")
    context.add_init_script("window.QUOTE_API='https://qa.invalid/mock'")
    pending, unexpected = [], []
    mode = "ok"

    def route(request):
        url = urlsplit(request.request.url)
        if url.hostname != "qa.invalid":
            if url.hostname == "cdn.jsdelivr.net" and request.request.resource_type == "stylesheet":
                return request.fulfill(content_type="text/css", body="")
            unexpected.append(request.request.url)
            return request.abort()
        if url.path == "/mock":
            query = parse_qs(url.query)
            if query["action"] == ["search"]:
                return request.fulfill(json={"quotes": [{"symbol": SYMBOL, "name": "QA Mock"}]})
            assert query["symbol"] == [SYMBOL], query
            if mode == "hold":
                pending.append(request)
                return
            if mode == "fail":
                return request.fulfill(status=503, json={"error": "mock quote unavailable"})
            return request.fulfill(json=CHART)
        path = (SITE / unquote(url.path.lstrip("/") or "index.html")).resolve()
        if path.is_relative_to(SITE) and path.is_file():
            return request.fulfill(path=path, content_type=mimetypes.guess_type(path)[0] or "application/octet-stream")
        request.fulfill(status=404, body="")

    context.route("**/*", route)
    page = context.new_page()
    page.goto("https://qa.invalid/")
    page.click("#tab-btn-dca")
    page.click("#dca-kind [data-v=single]")
    rows = page.locator("#txbody tr")
    preset = page.locator("#preset")
    expect(rows.first).to_be_attached()
    page.locator("details").filter(has=page.locator("#q")).locator("summary").click()
    page.fill("#q", SYMBOL)
    if not BASELINE:
        mode = "hold"
    page.click("#results button")
    page.click("#freq [data-v=day]")
    if not BASELINE:
        expect(rows).to_have_count(0)
        expect(page.locator("#kpis")).to_contain_text(SYMBOL)
        pending.pop().fulfill(json=CHART)
        mode = "ok"
    expect(rows).to_have_count(2)
    before = page.locator("#txbody").inner_text()
    page.reload()
    if BASELINE:
        expect(preset).to_have_value("^KS11")
        expect(rows.first).to_be_attached()
        print(width, "baseline restored ^KS11;", rows.count(), "transactions")
    else:
        expect(preset).to_have_value(SYMBOL)
        expect(page.locator("#freq [data-v=day]")).to_have_attribute("aria-pressed", "true")
        expect(rows).to_have_count(2)
        assert page.locator("#txbody").inner_text() == before
        page.check("#adj")
        expect(page.locator("#kpis")).to_contain_text("수정")
        expect(rows).to_have_count(0)
        expect(page.locator("#risk")).to_be_empty()
        page.uncheck("#adj")
        expect(rows).to_have_count(2)
        mode = "fail"
        page.reload()
        expect(page.locator("#assetinfo")).to_contain_text(SYMBOL + " 불러오기 실패")
        expect(preset).to_have_value(SYMBOL)
        page.fill("#amt", "15")
        expect(rows).to_have_count(0)
        mode = "hold"
        page.reload()
        expect(page.locator("#kpis")).to_contain_text(SYMBOL)
        preset.select_option("^KS11")
        expect(rows.first).to_be_attached()
        pending.pop().fulfill(json=CHART)
        expect(page.locator("#assetinfo")).to_contain_text("^KS11")
        page.reload()
        expect(preset).to_have_value("^KS11")
        expect(rows.first).to_be_attached()
        print(width, "restore, input race, failure, stale response, adjusted and regular prices passed")
    assert not unexpected, unexpected
    context.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"),
                                        args=["--disable-background-networking", "--disable-gpu"]) as browser:
            for viewport in (390, 1440):
                check(browser, viewport)
