"""Run against a disposable remote Dashboard. This test changes its model and approval settings."""
import argparse
import asyncio

from playwright.async_api import async_playwright

from browser_config_center_state import open_from_rca


async def verify(url):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=["--no-sandbox"])
        a, b = await browser.new_page(), await browser.new_page()
        endpoint = url.rstrip("/") + "/api/platform/config"
        seed = {"llm": {"codex_provider": "deployment"}, "remediation": {"require_approval": False}}
        assert (await a.request.put(endpoint, data=seed)).ok
        await asyncio.gather(open_from_rca(a, url), open_from_rca(b, url))
        for page in (a, b):
            await page.wait_for_function("!document.getElementById('cfg-fields').disabled")
        await a.locator("#cfg-codex-provider").select_option("dedicated")
        await a.locator("#cfg-heal-approval").check()
        await a.locator("#cfg-save").click()
        await a.get_by_text("配置已保存。", exact=True).wait_for()
        await b.locator("#cfg-llm-model").fill("qa-disjoint-edit")
        await b.locator("#cfg-save").click()
        await b.get_by_text("配置已保存。", exact=True).wait_for()
        assert await b.locator("#cfg-heal-approval").is_checked()
        assert await b.locator("#cfg-codex-provider").input_value() == "dedicated"
        baseline = await (await a.request.get(endpoint)).json()
        assert baseline["effective"]["llm"]["model"] == "qa-disjoint-edit"
        await a.locator("#cfg-codex-provider").select_option("platform")
        await a.locator("#cfg-save").click()
        await a.get_by_text("配置已保存。", exact=True).wait_for()
        await b.locator("#cfg-codex-provider").select_option("deployment")
        await b.locator("#cfg-heal-approval").uncheck()
        await b.locator("#cfg-save").click()
        await b.locator("#cfg-load-message").get_by_text("配置冲突", exact=False).wait_for()
        assert await b.locator("#cfg-codex-provider").input_value() == "deployment"
        assert not await b.locator("#cfg-heal-approval").is_checked()
        latest = await (await a.request.get(endpoint)).json()
        assert latest["effective"]["remediation"]["require_approval"] is True
        assert latest["effective"]["llm"]["codex_provider"] == "platform"
        await b.locator("#cfg-refresh").click()
        await b.wait_for_function("document.getElementById('cfg-codex-provider').value === 'platform'")
        assert await b.locator("#cfg-heal-approval").is_checked()
        await browser.close()
        print("Two-admin merge, same-field conflict, atomic approval protection and refresh passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-dashboard", required=True)
    asyncio.run(verify(parser.parse_args().disposable_dashboard))
