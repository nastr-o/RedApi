"""The reading layers: which layer serves what, skipping a failing layer, budgets, answer checks, and the fallback walk
in RedditClient.get_with_source (with fake layers; no network).
Run: python -m unittest discover -s tests (from the repo root)."""

import asyncio
import importlib
import os
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import no_network  # noqa: E402,F401  (blocks every HTTP request)

import config  # noqa: E402
import layers  # noqa: E402
import reddit_client  # noqa: E402


def post(pid, title="Need a CRM", sub="SaaS", comments=0):
    return {"kind": "t3", "data": {"id": pid, "name": f"t3_{pid}", "title": title, "subreddit": sub, "num_comments": comments}}


def listing(*children):
    return {"kind": "Listing", "data": {"after": None, "children": list(children)}}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Classify(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(layers.classify("/r/SaaS/new.json"), "listing")
        self.assertEqual(layers.classify("/search.json"), "search")
        self.assertEqual(layers.classify("/r/SaaS/search.json"), "search")
        self.assertEqual(layers.classify("/comments/abc123.json"), "thread")
        self.assertEqual(layers.classify("/r/SaaS/comments/abc123.json"), "thread")
        self.assertEqual(layers.classify("/r/SaaS/comments/abc123/slug/c1.json"), "thread")
        self.assertEqual(layers.classify("/by_id/t3_a,t3_b.json"), "by_id")
        self.assertEqual(layers.classify("/r/SaaS/about.json"), "about")
        self.assertEqual(layers.classify("/r/SaaS/about/rules.json"), "other")
        self.assertEqual(layers.classify("/user/x/about.json"), "other")

    def test_order(self):
        both = ["graphql", "web", "json"]
        self.assertEqual(layers.layer_order("listing", both, has_cookie=True), ["graphql", "web"])
        self.assertEqual(layers.layer_order("listing", both, has_cookie=False), ["graphql", "json"])
        self.assertEqual(layers.layer_order("listing", ["web", "json"], has_cookie=True), ["web"])
        self.assertEqual(layers.layer_order("about", both, has_cookie=True), ["json", "graphql"])
        self.assertEqual(layers.layer_order("about", ["web", "json"], has_cookie=True), ["json"])
        self.assertEqual(layers.layer_order("other", both, has_cookie=True), ["json"])
        self.assertEqual(layers.layer_order("thread", ["official", "graphql", "web"], has_cookie=True),
                         ["official", "graphql", "web"])
        self.assertEqual(layers.layer_order("listing", ["old", "web", "json"], has_cookie=True), ["old", "web"])
        self.assertEqual(layers.layer_order("listing", ["old", "web", "json"], has_cookie=False), ["json"])


class BreakerTest(unittest.TestCase):
    def test_skips_after_failures_then_lets_one_trial_through(self):
        clock = Clock()
        b = layers.Breaker(threshold=3, cooldown=900, clock=clock)
        for _ in range(2):
            b.failure("403")
            self.assertTrue(b.allow())
        b.failure("403")
        self.assertFalse(b.allow())
        clock.now += 901
        self.assertTrue(b.allow(), "the trial read after the cooldown")
        self.assertFalse(b.allow(), "only one trial at a time")
        b.success()
        self.assertTrue(b.allow())
        self.assertEqual(b.state()["state"], "ok")

    def test_failed_trial_skips_again(self):
        clock = Clock()
        b = layers.Breaker(threshold=1, cooldown=60, clock=clock)
        b.failure("x")
        clock.now += 61
        self.assertTrue(b.allow())
        b.failure("x")
        self.assertFalse(b.allow())
        self.assertEqual(b.state()["state"], "skipped")


class BudgetTest(unittest.TestCase):
    def test_floor_and_pacing(self):
        clock = Clock()
        b = layers.Budget(floor=5, slow_share=0.10, clock=clock)
        self.assertFalse(b.exhausted())
        self.assertEqual(b.wait_seconds(), 0.0)
        b.update({"x-ratelimit-remaining": "500", "x-ratelimit-used": "50", "x-ratelimit-reset": "300"})
        self.assertEqual(b.wait_seconds(), 0.0)
        b.update({"x-ratelimit-remaining": "30", "x-ratelimit-used": "520", "x-ratelimit-reset": "250"})
        self.assertGreater(b.wait_seconds(), 0.0)
        self.assertLessEqual(b.wait_seconds(), 3.0)
        b.update({"x-ratelimit-remaining": "5", "x-ratelimit-used": "545", "x-ratelimit-reset": "200"})
        self.assertTrue(b.exhausted())
        clock.now += 201
        self.assertFalse(b.exhausted(), "a new window")

    def test_ignores_missing_or_bad_headers(self):
        b = layers.Budget()
        b.update({})
        b.update({"x-ratelimit-remaining": "n/a"})
        self.assertFalse(b.exhausted())


class CheckTest(unittest.TestCase):
    def test_listing(self):
        self.assertEqual(layers.check("listing", listing(post("a")))[0], "ok")
        self.assertEqual(layers.check("listing", listing())[0], "empty")
        self.assertEqual(layers.check("listing", {"oops": 1})[0], "bad")
        self.assertEqual(layers.check("listing", listing({"kind": "t3", "data": {"id": "a"}}))[0], "bad")

    def test_thread(self):
        thread = [listing(post("a", comments=5)), listing({"kind": "t1", "data": {"id": "c"}})]
        self.assertEqual(layers.check("thread", thread)[0], "ok")
        self.assertEqual(layers.check("thread", [listing(post("a", comments=5)), listing()])[0], "empty")
        self.assertEqual(layers.check("thread", [listing(post("a", comments=1)), listing()])[0], "ok")
        self.assertEqual(layers.check("thread", [listing(), listing()])[0], "bad")

    def test_about(self):
        self.assertEqual(layers.check("about", {"kind": "t5", "data": {"display_name": "SaaS"}})[0], "ok")
        self.assertEqual(layers.check("about", {"data": {}})[0], "bad")


class FakeLayers:
    """Stands in for RedditClient._read_layer: each layer answers from a list (an answer or an exception)."""

    def __init__(self, answers):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls = []

    async def __call__(self, layer, kind, path, params, raw=None):
        self.calls.append(layer)
        queue = self.answers.get(layer) or [reddit_client.RedditAPIError(f"{layer}: no answer", 502)]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


class ChainTest(unittest.TestCase):
    def setUp(self):
        self._saved = (config.LAYERS, config.REDDIT_SESSION_COOKIE, config.REDDIT_SESSION_COOKIE_SPARE, config.LAYERS_BY_KIND)
        config.LAYERS, config.LAYERS_BY_KIND = ["graphql", "web", "json"], {}
        config.REDDIT_SESSION_COOKIE, config.REDDIT_SESSION_COOKIE_SPARE = "cookie", ""
        self.client = reddit_client.RedditClient()

    def tearDown(self):
        config.LAYERS, config.REDDIT_SESSION_COOKIE, config.REDDIT_SESSION_COOKIE_SPARE, config.LAYERS_BY_KIND = self._saved

    def run_get(self, path="/r/SaaS/new", params=None):
        return asyncio.run(self.client.get_with_source(path, params or {"limit": 5}))

    def fake(self, **answers):
        fake = FakeLayers(answers)
        self.client._read_layer = fake
        return fake

    def test_first_layer_serves(self):
        fake = self.fake(graphql=[listing(post("a"))])
        data, source = self.run_get()
        self.assertEqual(source, "graphql")
        self.assertEqual(fake.calls, ["graphql"])
        self.assertEqual(self.client.status()["served"], {"graphql": 1})

    def test_falls_through_to_the_next_layer(self):
        fake = self.fake(graphql=[reddit_client.RedditAPIError("graphql: 403 blocked", 403)], web=[listing(post("a"))])
        _, source = self.run_get()
        self.assertEqual(source, "web")
        self.assertEqual(fake.calls, ["graphql", "web"])

    def test_cache_hit_names_its_source(self):
        self.fake(graphql=[listing(post("a"))])
        self.run_get()
        _, source = self.run_get()
        self.assertEqual(source, "graphql+cache")

    def test_bad_answer_counts_and_falls_through(self):
        self.fake(graphql=[{"not": "a listing"}], web=[listing(post("a"))])
        _, source = self.run_get()
        self.assertEqual(source, "web")
        self.assertEqual(self.client._breaker("graphql", "listing").failures, 1)

    def test_empty_is_checked_against_the_next_layer(self):
        self.fake(graphql=[listing()], web=[listing(post("a"))])
        data, source = self.run_get()
        self.assertEqual(source, "web")
        self.assertEqual(len(data["data"]["children"]), 1)
        self.assertEqual(self.client._breaker("graphql", "listing").failures, 1, "graphql said empty wrongly")

    def test_empty_everywhere_is_a_real_empty_answer(self):
        self.fake(graphql=[listing()], web=[listing()])
        data, source = self.run_get()
        self.assertEqual(source, "graphql")
        self.assertEqual(data["data"]["children"], [])
        self.assertEqual(self.client._breaker("graphql", "listing").failures, 0)

    def test_not_found_everywhere_is_a_404(self):
        nf = reddit_client.RedditAPIError("not found", 404)
        self.fake(graphql=[nf], web=[nf])
        with self.assertRaises(reddit_client.RedditAPIError) as caught:
            self.run_get("/comments/abc123", {})
        self.assertEqual(caught.exception.status_code, 404)

    def test_not_found_on_one_layer_is_checked(self):
        self.fake(graphql=[reddit_client.RedditAPIError("not found", 404)],
                  web=[[listing(post("abc123")), listing()]])
        _, source = self.run_get("/comments/abc123", {})
        self.assertEqual(source, "web")

    def test_a_failing_layer_is_skipped_then_retried(self):
        fail = reddit_client.RedditAPIError("graphql: 403 blocked", 403)
        fake = self.fake(graphql=[fail], web=[listing(post("a"))])
        for i in range(config.BREAKER_THRESHOLD):
            self.run_get(params={"limit": 5, "after": f"t3_{i}"})
        fake.calls.clear()
        self.run_get(params={"limit": 5, "after": "t3_next"})
        self.assertEqual(fake.calls, ["web"], "graphql skipped while its breaker is open")
        self.assertEqual(self.client.status()["breakers"]["graphql:listing"]["state"], "skipped")

    def test_skipped_layers_are_tried_when_nothing_else_answers(self):
        fail = reddit_client.RedditAPIError("down", 502)
        breaker = self.client._breaker("graphql", "listing")
        for _ in range(config.BREAKER_THRESHOLD):
            breaker.failure("down")
        fake = self.fake(graphql=[listing(post("a"))], web=[fail])
        _, source = self.run_get()
        self.assertEqual(source, "graphql")
        self.assertEqual(fake.calls, ["web", "graphql"])

    def test_stale_cache_is_the_last_resort(self):
        self.fake(graphql=[listing(post("a"))])
        self.run_get()
        key = next(iter(self.client._cache._store))
        stamp, value = self.client._cache._store[key]
        self.client._cache._store[key] = (stamp - config.CACHE_TTL_SECONDS - 1, value)
        self.fake(graphql=[reddit_client.RedditAPIError("down", 502)], web=[reddit_client.RedditAPIError("down", 502)])
        data, source = self.run_get()
        self.assertEqual(source, "stale-cache")
        self.assertEqual(data["data"]["children"][0]["data"]["id"], "a")

    def test_everything_down_names_each_layer(self):
        self.fake(graphql=[reddit_client.RedditAPIError("graphql: 403 blocked", 403)],
                  web=[reddit_client.RedditAPIError("web: login redirect", 403)])
        with self.assertRaises(reddit_client.RedditAPIError) as caught:
            self.run_get()
        self.assertIn("graphql:", str(caught.exception))
        self.assertIn("web:", str(caught.exception))
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(self.client._refused_in_a_row, 1, "a listing refused everywhere counts toward self-heal")

    def test_about_uses_json_first(self):
        about = {"kind": "t5", "data": {"display_name": "SaaS"}}
        fake = self.fake(json=[about], graphql=[about])
        _, source = self.run_get("/r/SaaS/about", {})
        self.assertEqual((source, fake.calls), ("json", ["json"]))

    def test_a_layer_that_cannot_do_a_read_is_not_a_failure(self):
        fake = self.fake(old=[reddit_client.RedditAPIError("old: focused comment threads are read by the other layers", 501)],
                         web=[[listing(post("abc123")), listing()]])
        config.LAYERS = ["old", "web", "json"]
        _, source = self.run_get("/r/SaaS/comments/abc123/slug/c1", {})
        self.assertEqual((source, fake.calls), ("web", ["old", "web"]))
        self.assertEqual(self.client._breaker("old", "thread").failures, 0)

    def test_rate_limits_do_not_skip_a_layer(self):
        limited = reddit_client.RedditAPIError("old: page-load budget used up (resets in 60 s)", 429)
        config.LAYERS = ["old", "web", "json"]
        self.fake(old=[limited], web=[listing(post("a"))])
        for i in range(config.BREAKER_THRESHOLD + 1):
            _, source = self.run_get(params={"limit": 5, "after": f"t3_{i}"})
            self.assertEqual(source, "web")
        self.assertEqual(self.client._breaker("old", "listing").failures, 0)

    def test_default_order_per_kind(self):
        # Without REDAPI_LAYERS: searches and threads try old.reddit first, listings and posts by id the new site.
        env = {k: v for k, v in os.environ.items() if not k.startswith("REDAPI_LAYERS")}
        with mock.patch.dict(os.environ, env, clear=True):
            fresh = importlib.reload(config)
            try:
                self.assertEqual(fresh.LAYERS, ["old", "web", "json"])
                self.assertEqual(fresh.LAYERS_BY_KIND, {"listing": ["web", "old", "json"], "by_id": ["web", "old", "json"]})
            finally:
                with mock.patch.dict(os.environ, {"REDAPI_LAYERS": "web,json"}):
                    self.assertEqual(importlib.reload(config).LAYERS_BY_KIND, {}, "REDAPI_LAYERS alone sets every kind")
        importlib.reload(config)
        config.LAYERS, config.LAYERS_BY_KIND = ["graphql", "web", "json"], {}
        config.REDDIT_SESSION_COOKIE, config.REDDIT_SESSION_COOKIE_SPARE = "cookie", ""

    def test_spare_session_is_named(self):
        self.client._on_spare = True
        self.fake(graphql=[reddit_client.RedditAPIError("x", 502)], web=[listing(post("a"))])
        _, source = self.run_get()
        self.assertEqual(source, "web-spare")


if __name__ == "__main__":
    unittest.main()


class IdentityResetTest(unittest.TestCase):
    def test_reset_does_not_close_the_connection_under_running_reads(self):
        client = reddit_client.RedditClient()
        closed = []

        class Session:
            async def close(self):
                closed.append(True)

        async def run():
            client._http = Session()
            web_before = client._web_http
            await client._reset_identity()
            self.assertEqual(closed, [], "not closed at once")
            self.assertIs(client._web_http, web_before, "the page layers' connection is untouched")

        asyncio.run(run())


class CacheTest(unittest.TestCase):
    def test_bounded(self):
        from cache import TTLCache

        c = TTLCache(max_age=3600, max_entries=3)
        for i in range(5):
            c.set(f"k{i}", i)
        self.assertEqual(len(c), 3)
        self.assertIsNone(c.get_stale("k0", 3600), "oldest dropped first")
        self.assertEqual(c.get_stale("k4", 3600), 4)
        stamp, value = c._store["k2"]
        c._store["k2"] = (stamp - 4000, value)
        c.prune()
        self.assertIsNone(c.get_stale("k2", 99999), "past max_age dropped")


class WebSearchWindow(unittest.TestCase):
    def test_new_sorted_search_keeps_the_window_and_stops_early(self):
        import time as _t

        config.REDDIT_SESSION_COOKIE, saved = "cookie", config.REDDIT_SESSION_COOKIE
        try:
            client = reddit_client.RedditClient()
            now = _t.time()
            ages = {f"p{i}": now - i * 10 * 86400 for i in range(10)}  # every 10 days: p0..p3 inside a month
            loaded = []

            async def fake_web_get(url, params=None):
                return "page"

            async def fake_posts(ids):
                loaded.extend(ids)
                return [{"id": i, "name": f"t3_{i}", "title": "t", "subreddit": "s", "created_utc": ages[i]} for i in ids]

            client._web_get = fake_web_get
            client._web_posts = fake_posts
            import reddit_web

            saved_hits, saved_cursor = reddit_web.search_hits, reddit_web.search_cursor
            reddit_web.search_hits = lambda page: [{"id": i, "nsfw": False} for i in ages]
            reddit_web.search_cursor = lambda page: None
            try:
                data = asyncio.run(client._web_search("/search.json", {"q": "x", "sort": "new", "t": "month", "limit": 25}))
            finally:
                reddit_web.search_hits, reddit_web.search_cursor = saved_hits, saved_cursor
            self.assertEqual([c["data"]["id"] for c in data["data"]["children"]], ["p0", "p1", "p2", "p3"])
            self.assertEqual(len(loaded), 2 * config.WEB_CONCURRENCY, "stopped after the batch that reached older posts")
        finally:
            config.REDDIT_SESSION_COOKIE = saved
