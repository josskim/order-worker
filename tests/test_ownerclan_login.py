import asyncio
import pytest
from playwright.async_api import async_playwright
from order_worker.sites.ownerclan_login import login_supplier, VENDER_URL


@pytest.mark.parametrize("choice,bounces", [(False, None), (True, None), (False, 0), (True, 1), (True, 2), (False, 3)])
def test_supplier_login(choice, bounces):
    async def run():
        async with async_playwright() as engine:
            browser = await engine.chromium.launch()
            page = await browser.new_page()
            posts, visits, selections = [], [], []
            main = "<span>로그아웃</span>"
            if bounces is None:
                main += '<a target="_blank" href="/vender/home.php">공급사 시스템</a>'

            async def respond(route):
                req = route.request
                if req.method == "POST":
                    posts.append(req.url)
                    body = '<a href="/supplier">공급사회원으로 이용</a>' if choice else main
                elif req.url.endswith("/supplier"):
                    selections.append(req.url)
                    body = main
                elif req.url == VENDER_URL:
                    visits.append(req.url)
                    if bounces and len(visits) <= bounces:
                        return await route.fulfill(status=302, headers={"Location": "/"})
                    body = "공급사시스템"
                elif "loginform" in req.url:
                    body = '<form method="post"><input name="id"><input name="passwd"><button type="submit">OK</button></form>'
                else:
                    body = "로그아웃"
                await route.fulfill(content_type="text/html; charset=utf-8", body=body)

            await page.route("**/*", respond)
            if bounces == 3:
                with pytest.raises(RuntimeError, match="3회"):
                    await login_supplier(page, "", "")
            else:
                await login_supplier(page, "", "")
            assert len(posts) == 1
            assert len(selections) == int(choice)
            if bounces is None:
                assert not visits
                assert page.url == VENDER_URL + "home.php"
            else:
                assert len(visits) == min(3, bounces + 1)
            await browser.close()

    asyncio.run(run())
