import os
import re
from playwright.sync_api import sync_playwright

URL = os.environ["KEEP_AWAKE_URL"]

with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page()
    page.goto(URL, wait_until="domcontentloaded", timeout=90_000)

    wake = page.get_by_role("button", name=re.compile("get this app back up", re.I))
    app = page.frame_locator('iframe[src*="/~/+/"]').locator('[data-testid="stApp"]')

    # Wait until either the sleep screen or the running app appears
    # (Playwright can't combine a frame locator with or_(), so poll both)
    for _ in range(90):
        if wake.is_visible():
            print("App was asleep, waking it")
            wake.click()
            break
        if app.is_visible():
            break
        page.wait_for_timeout(1_000)

    app.wait_for(timeout=300_000)
    page.wait_for_timeout(30_000)  # stay long enough to count as a visit
    print("App is awake")
    browser.close()
