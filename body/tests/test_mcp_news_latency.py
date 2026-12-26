import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from body.core.data_engine import core_engine as ce


def test_fetch_news_loads_independent_feeds_concurrently(monkeypatch):
    feeds = [{"kind": "rss", "name": "feed-%d" % i, "url": "https://example.test/%d" % i}
             for i in range(4)]
    monkeypatch.setattr(ce, "_cfg_feeds", lambda section, key: feeds)
    monkeypatch.setattr(ce, "_sina724_items", lambda limit: [
        {"title": "gold headline", "url": "sina", "source": "sina", "published": "now"}])

    def slow_feed(url, limit):
        time.sleep(0.25)
        return [{"title": "gold headline", "url": url, "source": url, "published": "now"}]

    monkeypatch.setattr(ce, "_rss_items", slow_feed)
    start = time.monotonic()
    items = ce.fetch_news(keywords="gold", max_per_source=1)
    elapsed = time.monotonic() - start

    assert len(items) == 5
    assert elapsed < 0.7
    assert [item["source"] for item in items] == [
        "sina", "https://example.test/0", "https://example.test/1",
        "https://example.test/2", "https://example.test/3"]
