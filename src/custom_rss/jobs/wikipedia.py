"""Wikipedia's daily featured article, "In the news" stories and most-read articles.

The feed is a snapshot of Wikimedia's featured-content API for the current UTC
day, so it has no ``[cache]``. An article's canonical link is its guid; one that
appears in several sections is listed once, under the first of: featured
article, news, most read.

The renderer and most feed readers sort by date, so ``published`` encodes that
section order: the content's UTC day, one second earlier per item. The API's own
timestamp is only the article's last edit, which would shuffle the feed hourly.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit

from ..http import FetchError
from ..models import FeedConfig, FeedItem, JobContext

log = logging.getLogger("custom_rss.jobs.wikipedia")

_JOB_KEYS = {"api_url", "most_read_limit"}
_TAG_RE = re.compile(r"<!--.*?-->|<[^>]+>", re.DOTALL)
LOOKBACK_DAYS = 3   # today, then up to two earlier days while a day is unpublished (404)


@dataclass(frozen=True)
class WikipediaSettings:
    api_url: str
    most_read_limit: int


def _is_web_link(link: object) -> bool:
    if not isinstance(link, str):
        return False
    try:
        parts = urlsplit(link)
        parts.port  # noqa: B018 - raises ValueError for malformed ports
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


def load_settings(config: FeedConfig) -> WikipediaSettings:
    where = config.directory / "feed.toml"
    raw: dict[str, Any] = dict(config.settings)

    unknown = sorted(set(raw) - _JOB_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown [job] setting(s): {', '.join(unknown)}")

    api_url = raw.get("api_url")
    if not _is_web_link(api_url):
        raise ValueError(f"{where}: setting 'api_url' must be an absolute HTTP(S) URL")

    limit = raw.get("most_read_limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError(f"{where}: setting 'most_read_limit' must be a positive integer")

    return WikipediaSettings(api_url=api_url.rstrip("/"), most_read_limit=limit)


def _fetch(context: JobContext, api_url: str) -> tuple[datetime, dict[str, Any]]:
    """Newest published day (UTC midnight) and its content. Only a 404 falls back a day; other failures abort the run."""
    today = context.now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for offset in range(LOOKBACK_DAYS):
        day = today - timedelta(days=offset)
        url = f"{api_url}/{day:%Y/%m/%d}"
        try:
            data = context.http.get_json(url)
        except FetchError as error:
            cause = error.__cause__
            if isinstance(cause, HTTPError) and cause.code == 404:
                log.info("%s is not published yet", url)
                continue
            raise
        if not isinstance(data, dict):
            raise FetchError(f"GET {url} returned {type(data).__name__}, expected an object")
        return day, data
    raise FetchError(f"no featured content published in the last {LOOKBACK_DAYS} days")


def _plain_text(markup: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub("", markup)).split())


def _name(article: dict[str, Any]) -> str:
    return article.get("normalizedtitle") or article.get("title") or ""


def _item(article: dict[str, Any], label: str, text: str, description: str) -> FeedItem | None:
    link = ((article.get("content_urls") or {}).get("desktop") or {}).get("page")
    if not text or not _is_web_link(link):
        log.warning("skipping %s entry without title or HTTP(S) link", label)
        return None
    return FeedItem(
        title=f"[{label}] {text}",
        link=link,
        guid=link,
        guid_is_permalink=True,
        description=description,
    )


def build(context: JobContext) -> tuple[FeedItem, ...]:
    settings = load_settings(context.config)
    day, data = _fetch(context, settings.api_url)
    candidates: list[FeedItem | None] = []

    if featured := data.get("tfa"):
        description = featured.get("extract") or "Today's featured article."
        candidates.append(_item(featured, "Featured Article", _name(featured), description))

    for entry in data.get("news") or ():
        links = entry.get("links")
        if not links:
            continue
        story = _plain_text(entry.get("story") or "")
        candidates.append(_item(links[0], "In the News", story, links[0].get("extract") or story))

    most_read = (data.get("mostread") or {}).get("articles") or []
    for rank, article in enumerate(most_read[: settings.most_read_limit], start=1):
        extract = article.get("extract") or "No description available."
        description = f"Daily Views: {article.get('views') or 0:,} — {extract}"
        candidates.append(_item(article, f"Most Read #{rank}", _name(article), description))

    items: dict[str, FeedItem] = {}
    for item in candidates:
        if item is not None:
            items.setdefault(item.guid, item)
    if not items:
        raise FetchError("the featured-content API returned no usable items")
    first = day + timedelta(seconds=59)
    return tuple(
        replace(item, published=first - timedelta(seconds=position))
        for position, item in enumerate(items.values())
    )
