"""Browser-based lookup of public background information for the goal planner."""

import asyncio
import re
from urllib.parse import quote, urlencode, urlsplit

from playwright.async_api import Error as BrowserError, Route, async_playwright


BROWSER_LOOKUPS = asyncio.Semaphore(2)
_ANNOTATION = re.compile(r"\([^()]{0,180}\)|\[[^\]]{0,30}\]")
_SENTENCE = re.compile(r"(?:^|[.!?]\s+)([^.!?\n]{20,260}[.!?])(?:\s|$)")


async def public_reference(topic: str, en: bool) -> dict[str, str] | None:
    """Search Wikipedia for a public topic and extract one sentence from its article."""
    host = "en.wikipedia.org" if en else "ru.wikipedia.org"
    origin = f"https://{host}"
    params = urlencode({
        "action": "query", "format": "json", "formatversion": 2, "list": "search",
        "srsearch": topic, "srnamespace": 0, "srlimit": 1,
    })

    async def allow_wikipedia(route: Route) -> None:
        target = urlsplit(route.request.url)
        if (
            route.request.is_navigation_request()
            and target.scheme == "https"
            and target.netloc == host
            and (target.path == "/w/api.php" or target.path.startswith("/wiki/"))
        ):
            await route.continue_()
        else:
            await route.abort()

    try:
        async with asyncio.timeout(12), BROWSER_LOOKUPS, async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                context = await browser.new_context(java_script_enabled=False, service_workers="block")
                await context.route("**/*", allow_wikipedia)
                page = await context.new_page()
                search = await page.goto(f"{origin}/w/api.php?{params}", wait_until="domcontentloaded")
                if search is None or not search.ok:
                    return None
                results = (await search.json()).get("query", {}).get("search") or []
                if not results or not results[0].get("title"):
                    return None
                slug = quote(results[0]["title"].replace(" ", "_"), safe="")
                article = await page.goto(f"{origin}/wiki/{slug}", wait_until="domcontentloaded")
                if article is None or not article.ok or urlsplit(page.url).netloc != host:
                    return None
                paragraphs = await page.locator(".mw-parser-output p").all_text_contents()
                for paragraph in paragraphs[:6]:
                    text = " ".join(_ANNOTATION.sub("", paragraph[:2000]).split())
                    sentence = _SENTENCE.search(text)
                    if sentence:
                        return {"text": sentence[1].strip(), "url": page.url}
            finally:
                await browser.close()
    except (TimeoutError, BrowserError, ValueError, TypeError, AttributeError):
        return None
    return None
