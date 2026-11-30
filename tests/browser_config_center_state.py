"""Check config-center load, retry and save in a running Dashboard with Playwright.

Run on the remote QA host: python tests/browser_config_center_state.py <dashboard-url>
Requests that would change platform configuration are intercepted in the browser.
"""
import argparse
import asyncio

from playwright.async_api import async_playwright


async def open_from_rca(page, base_url):
    await page.goto(base_url, wait_until="domcontentloaded")
    sidebar = page.locator("#toggle-sidebar")
    if await sidebar.get_attribute("aria-expanded") == "false":
        await sidebar.click()
    nav = page.locator('[data-view="rca"]').first
    if not await nav.is_visible():
        await page.locator("summary").filter(has_text="高级工具").first.click()
    await nav.focus()
    await page.keyboard.press("Enter")
    await page.locator("#rca-planner").select_option("codex")
    shortcut = page.get_by_role("button", name="配置模型来源")
    await shortcut.focus()
    await page.keyboard.press("Enter")


async def verify(browser, base_url, width, fail_first):
    page = await browser.new_page(viewport={"width": width, "height": 844})
    received = asyncio.Event()
    release = asyncio.Event()
    writes = []
    unavailable = fail_first

    async def config_response(route):
        if route.request.method == "PUT":
            writes.append(route.request.post_data_json["llm"]["codex_provider"])
            await route.fulfill(status=503, json={"detail": "QA save failure"})
            return
        received.set()
        if unavailable:
            await route.fulfill(status=503, json={"detail": "QA load failure"})
            return
        await release.wait()
        await route.fulfill(json={"revision": "default", "effective": {"llm": {"model": "qa-model", "codex_provider": "platform"},
                                              "detection": {}, "remediation": {}}})

    await page.route("**/api/platform/config", config_response)
    await open_from_rca(page, base_url)
    await asyncio.wait_for(received.wait(), 10)
    provider = page.locator("#cfg-codex-provider")
    save = page.locator("#cfg-save")
    assert await provider.is_disabled() and await save.is_disabled()
    if fail_first:
        await page.locator("#cfg-load-message").get_by_text("读取失败", exact=False).wait_for()
        await page.evaluate("saveConfigCenter()")
        assert not writes
        unavailable = False
        await page.locator("#cfg-refresh").click()
    release.set()
    await page.wait_for_function("document.getElementById('cfg-codex-provider').value === 'platform'")
    assert await save.is_enabled()
    if not fail_first:
        assert await page.evaluate("document.activeElement.id") == "cfg-codex-provider"
    await provider.select_option("dedicated")
    await save.click()
    await page.locator("#cfg-load-message").get_by_text("保存失败", exact=False).wait_for()
    assert writes == ["dedicated"]
    assert await provider.input_value() == "dedicated" and await save.is_enabled()
    await page.close()


async def main(base_url):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=["--no-sandbox"])
        for width, fail_first in [(1280, False), (390, True)]:
            await verify(browser, base_url, width, fail_first)
            print(f"width={width} fail_first={fail_first} passed")
        await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    asyncio.run(main(parser.parse_args().base_url))
