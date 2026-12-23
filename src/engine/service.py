import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from urllib.parse import urlparse
from redis.asyncio import Redis

from src.engine.extractors import (
    extract_basic_page_data,
    extract_competitor_page,
    extract_directory_listing,
    extract_fair_exhibitor_detail,
    extract_fair_exhibitor,
    extract_geo_page,
    extract_geo_robots,
    extract_lead_page,
    extract_website_analysis,
)
from src.engine.fetcher import fetch_page
from src.engine.pdf import extract_pdf_url
from src.engine.selectors import extract_selectors
from src.lib.cache import build_cache_key, get_cached, set_cached
from src.schemas.scrape import ScrapeRequest, ScrapeResponse


def _robots_url(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/robots.txt"


async def perform_scrape(
    payload: ScrapeRequest,
    redis: Redis,
    *,
    cache_bypass: bool = False,
    is_abandoned: Callable[[], Awaitable[bool]] | None = None,
) -> ScrapeResponse:
    cache_key = build_cache_key(payload)

    if not cache_bypass:
        cached = await get_cached(redis, cache_key)
        if cached:
            cached["cache_hit"] = True
            if not payload.return_html:
                cached["html"] = None
            if payload.profile == "pdf-document" and payload.return_text:
                cached["text"] = "\n\n".join(page["text"] for page in cached.get("data", {}).get("pages", []))
            elif not payload.return_text:
                cached["text"] = None
            return ScrapeResponse.model_validate(cached)

    started = time.perf_counter()
    if payload.profile == "pdf-document":
        data = await extract_pdf_url(str(payload.url))
        response = ScrapeResponse(
            success=data.get("state") != "failed", url=str(payload.url), profile=payload.profile,
            profile_version="v1", final_url=data.get("final_url"), status_code=200 if data.get("content_hash") else None,
            fetched_at=datetime.now(timezone.utc), cache_hit=False,
            duration_ms=int((time.perf_counter() - started) * 1000), data=data,
            text="\n\n".join(page["text"] for page in data.get("pages", [])) if payload.return_text else None,
            error=data.get("error"),
        )
        if response.success:
            await set_cached(redis, cache_key, response.model_dump(mode="json"))
        return response
    fetch_payload = payload
    if payload.profile == "geo-robots":
        fetch_payload = ScrapeRequest.model_validate(
            {
                **payload.model_dump(mode="json"),
                "url": _robots_url(str(payload.url)),
                "mode": "fast",
                "profile": payload.profile,
            }
        )

    fetched = await fetch_page(fetch_payload, is_abandoned)

    if payload.profile == "geo-page":
        data = extract_geo_page(fetched.html, str(payload.url), fetched.response)
    elif payload.profile == "geo-robots":
        data = extract_geo_robots(fetched.text or fetched.html, str(fetch_payload.url), fetched.status_code)
    elif payload.profile in ("lead-page", "website-analysis"):
        if payload.profile == "lead-page":
            data = extract_lead_page(fetched.html, str(payload.url), fetched.response)
        else:
            data = extract_website_analysis(fetched.html, str(payload.url), fetched.response)
    elif payload.profile == "directory-listing":
        data = extract_directory_listing(fetched.html, str(payload.url), fetched.response)
    elif payload.profile == "fair-exhibitor":
        data = extract_fair_exhibitor(fetched.html, str(payload.url), fetched.response)
    elif payload.profile == "fair-exhibitor-detail":
        data = extract_fair_exhibitor_detail(fetched.html, str(payload.url), fetched.response)
    elif payload.profile == "competitor-page":
        data = extract_competitor_page(fetched.html, str(payload.url), fetched.response)
    else:
        data = extract_basic_page_data(fetched.response)
        data.update(extract_selectors(fetched.response, payload.selectors))

    duration_ms = int((time.perf_counter() - started) * 1000)

    response = ScrapeResponse(
        success=True,
        url=str(payload.url),
        profile=payload.profile,
        profile_version="v1" if payload.profile else None,
        final_url=fetched.final_url,
        status_code=fetched.status_code,
        fetched_at=datetime.now(timezone.utc),
        cache_hit=False,
        duration_ms=duration_ms,
        data=data,
        html=fetched.html if payload.return_html else None,
        text=fetched.text if payload.return_text else None,
        cookies=fetched.cookies if payload.return_cookies else None,
    )
    await set_cached(redis, cache_key, response.model_dump(mode="json"))
    return response
