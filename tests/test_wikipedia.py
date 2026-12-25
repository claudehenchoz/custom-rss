from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

import pytest

from custom_rss import cli
from custom_rss.config import load_config
from custom_rss.http import FetchError
from custom_rss.jobs import wikipedia
from custom_rss.models import JobContext
from custom_rss.rss import sort_items

NOW = datetime(2026, 12, 1, 0, 41, tzinfo=timezone.utc)
API = "https://api.example.test/featured"


def write_config(tmp_path: Path, *, job: str = "", api_url: str = API) -> Path:
    path = tmp_path / "feeds" / "wikipedia" / "feed.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""title = "Wikipedia"
description = "Test description."
link = "https://en.wikipedia.org/wiki/Main_Page"
self_url = "https://example.test/feeds/wikipedia/feed.xml"
language = "en"
ttl = 60
max_items = 100

[schedule]
every = "hour"

[job]
api_url = {json.dumps(api_url)}
{job}
""",
        encoding="utf-8",
    )
    return path


def article(name: str, **overrides: object) -> dict:
    base: dict = {
        "title": name.replace(" ", "_"),
        "normalizedtitle": name,
        "content_urls": {"desktop": {"page": link(name)}},
        "extract": f"About {name}.",
        "timestamp": "2026-11-30T21:12:32Z",
    }
    base.update(overrides)
    return base


def link(name: str) -> str:
    return "https://en.wikipedia.org/wiki/" + name.replace(" ", "_")


def payload() -> dict:
    return {
        "tfa": article("Some Cantata"),
        "news": [
            {
                "story": '<!--Nov 30--><b><a href="./X">Smith &amp; Co</a></b> <i></i> wins.',
                "links": [article("Smith"), article("Other")],
            },
            {"story": "No links", "links": []},
        ],
        "mostread": {"articles": [article("Smith", views=9), article("King", views=1234567)]},
    }


class FakeHttp:
    """Answers per date path; an int is an HTTP error status."""

    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def get_json(self, url: str) -> object:
        day = url.removeprefix(API + "/")
        self.calls.append(day)
        response = self.responses.get(day, 404)
        if isinstance(response, int):
            raise FetchError(f"HTTP {response}") from HTTPError(url, response, "error", None, None)  # type: ignore[arg-type]
        return response


def build(tmp_path: Path, http: FakeHttp):
    config = load_config("wikipedia", tmp_path)
    return wikipedia.build(JobContext(config=config, http=http, now=NOW))  # type: ignore[arg-type]


def test_builds_all_sections_and_lists_an_article_once(tmp_path: Path) -> None:
    write_config(tmp_path)

    featured, news, read = build(tmp_path, FakeHttp({"2026/12/01": payload()}))

    assert featured.title == "[Featured Article] Some Cantata"
    assert featured.description == "About Some Cantata."
    assert featured.guid == featured.link == link("Some Cantata")
    assert featured.guid_is_permalink
    assert news.title == "[In the News] Smith & Co wins."
    assert news.link == link("Smith")
    assert read.title == "[Most Read #2] King"    # keeps its rank; #1 is already in the news
    assert read.description == "Daily Views: 1,234,567 — About King."


def test_most_read_limit(tmp_path: Path) -> None:
    write_config(tmp_path, job="most_read_limit = 1")
    data = {"mostread": {"articles": [article("A"), article("B")]}}
    assert [i.guid for i in build(tmp_path, FakeHttp({"2026/12/01": data}))] == [link("A")]


def test_entry_without_link_is_skipped(tmp_path: Path) -> None:
    write_config(tmp_path)
    data = {"tfa": article("A"), "mostread": {"articles": [article("B", content_urls={})]}}
    assert [i.guid for i in build(tmp_path, FakeHttp({"2026/12/01": data}))] == [link("A")]


def test_feed_keeps_section_and_rank_order_regardless_of_edits(tmp_path: Path) -> None:
    write_config(tmp_path)
    data = payload()
    data["mostread"]["articles"] = [
        article(f"Read {n}", timestamp=f"2026-12-01T00:{n:02d}:00Z") for n in range(1, 11)
    ]
    items = build(tmp_path, FakeHttp({"2026/12/01": data}))
    assert sort_items(reversed(items)) == list(items)
    assert [i.title.split("]")[0][1:] for i in items] == [
        "Featured Article", "In the News", *(f"Most Read #{n}" for n in range(1, 11))
    ]
    assert items[0].published == datetime(2026, 12, 1, 0, 0, 59, tzinfo=timezone.utc)


def test_unpublished_day_falls_back_across_month_boundary(tmp_path: Path) -> None:
    write_config(tmp_path)
    http = FakeHttp({"2026/11/30": payload()})
    items = build(tmp_path, http)
    assert len(items) == 3
    assert items[0].published == datetime(2026, 11, 30, 0, 0, 59, tzinfo=timezone.utc)
    assert http.calls == ["2026/12/01", "2026/11/30"]


def test_gives_up_after_lookback(tmp_path: Path) -> None:
    write_config(tmp_path)
    http = FakeHttp({})
    with pytest.raises(FetchError, match="last 3 days"):
        build(tmp_path, http)
    assert http.calls == ["2026/12/01", "2026/11/30", "2026/11/29"]


@pytest.mark.parametrize("response", [503, {}, []])
def test_failure_keeps_previous_feed(tmp_path: Path, response: object) -> None:
    write_config(tmp_path)
    output = tmp_path / "feeds" / "wikipedia" / "feed.xml"
    output.write_bytes(b"previous")
    http = FakeHttp({"2026/12/01": response, "2026/11/30": payload()})
    with pytest.raises(FetchError):
        cli.run_feed(tmp_path, "wikipedia", client=http, now=NOW)  # type: ignore[arg-type]
    assert output.read_bytes() == b"previous"
    assert http.calls == ["2026/12/01"]


def test_output_does_not_depend_on_the_clock(tmp_path: Path) -> None:
    write_config(tmp_path)
    output = tmp_path / "feeds" / "wikipedia" / "feed.xml"
    rendered = []
    for minute in (0, 41):
        http = FakeHttp({"2026/12/01": payload()})
        cli.run_feed(tmp_path, "wikipedia", client=http, now=NOW.replace(minute=minute))  # type: ignore[arg-type]
        rendered.append(output.read_bytes())
    assert rendered[0] == rendered[1]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"job": "nope = 1"}, "unknown .* nope"),
        ({"job": "most_read_limit = 0"}, "most_read_limit"),
        ({"job": "most_read_limit = true"}, "most_read_limit"),
        ({"api_url": "ftp://x"}, "api_url"),
    ],
)
def test_invalid_settings(tmp_path: Path, kwargs: dict, message: str) -> None:
    write_config(tmp_path, **kwargs)
    with pytest.raises(ValueError, match=message):
        build(tmp_path, FakeHttp({}))
