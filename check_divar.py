import sys

from playwright.sync_api import sync_playwright

URL = ("https://divar.ir/s/shiraz/car?car_body_type=ALL_POSSIBLE_OPTIONS%2C&motor_status=healthy"
       "&price=1500000000-30000000000&production-year=1370-1405&usage=0-10000000")

with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_context(locale="fa-IR").new_page()
    try:
        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("article.kt-post-card", timeout=45000)
        n = len(page.query_selector_all("article.kt-post-card"))
        print(f"OK: found {n} listing cards")
    except Exception as e:
        print("FAILED:", e)
        print("page title:", page.title(), "| url:", page.url)
        page.screenshot(path="debug.png")
        sys.exit(1)
    finally:
        browser.close()
