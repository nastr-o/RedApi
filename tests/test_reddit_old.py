"""reddit_old against small hand-written pages shaped like old.reddit.com's (captured from Render on 2026-12-21), and
the old layer's listing merge (listing page + subreddit search for the text). No network.
Run: python -m unittest discover -s tests (from the repo root)."""

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import no_network  # noqa: E402,F401  (blocks every HTTP request)

import config  # noqa: E402
import reddit_client  # noqa: E402
import reddit_old as o  # noqa: E402


def thing(pid, *, cls="", comments=3, score=7, author="alice", title="Need a CRM &amp; more", body=None, promoted="false"):
    expando = (f'<div class="expando"><form action="#" class="usertext"><div class="usertext-body may-blank-within md-container " >'
               f'<div class="md"><p>{body}</p></div></div></form></div>') if body is not None else \
        '<div class="expando expando-uninitialized" style=\'display: none\'><span class="error">loading...</span></div>'
    return (
        f'<div class=" thing id-t3_{pid} odd&#32; {cls} link self" id="thing_t3_{pid}" data-fullname="t3_{pid}" data-type="link" '
        f'data-author="{author}" data-author-fullname="t2_{author}" data-subreddit="SaaS" data-subreddit-prefixed="r/SaaS" '
        f'data-subreddit-fullname="t5_2qkq6" data-timestamp="1797848303000" data-url="/r/SaaS/comments/{pid}/slug/" '
        f'data-permalink="/r/SaaS/comments/{pid}/slug/" data-domain="self.SaaS" data-comments-count="{comments}" '
        f'data-score="{score}" data-promoted="{promoted}" data-nsfw="false" data-spoiler="false" data-context="listing" >'
        f'<p class="parent"></p><div class="entry unvoted"><div class="top-matter"><p class="title">'
        f'<a class="title may-blank loggedin " href="/r/SaaS/comments/{pid}/slug/" >{title}</a></p></div>{expando}</div>'
        f'<div class="child" ></div><div class="clearleft"></div></div>'
    )


LISTING = (
    '<div id="siteTable" class="sitetable linklisting">'
    + thing("aaa111", cls="stickied locked")
    + thing("bbb222", comments=0)
    + thing("ad0000", promoted="true")
    + '</div><div class="nav-buttons"><span class="nextprev">view more:&#32;<span class="next-button">'
    '<a href="https://old.reddit.com/r/SaaS/new/?limit=2&amp;count=2&amp;after=t3_bbb222" rel="nofollow next" >next &rsaquo;</a></span></span></div>'
)


def result(pid, body, author="bob", score="5 points", comments="4 comments", link=None):
    link_html = f'<a href="{link}" class="search-link may-blank" >{link}</a>' if link else ""
    return (
        f'<div class=" search-result search-result-link has-thumbnail no-linkflair " data-fullname="t3_{pid}">'
        f'<a href="/r/SaaS/comments/{pid}/slug/" class="may-blank thumbnail self"></a><div><header class="search-result-header">'
        f'<a href="https://old.reddit.com/r/SaaS/comments/{pid}/slug/" class="search-title may-blank" >Looking for a CRM</a></header>'
        f'<div class="search-result-meta"><span class="search-score">{score}</span>&#32;<a href="https://old.reddit.com/r/SaaS/comments/{pid}/slug/" '
        f'class="search-comments may-blank" >{comments}</a>&#32;<span class="search-time">submitted&#32;<time title="x" '
        f'datetime="2026-12-21T10:18:23+00:00">1 hour ago</time></span>&#32;<span class="search-author">by&#32;'
        f'<a href="https://old.reddit.com/user/{author}" class="author may-blank id-t2_{author}9" >{author}</a></span>&#32;'
        f'<span>to&#32;<a href="https://old.reddit.com/r/SaaS/" class="search-subreddit-link may-blank" >r/SaaS</a></span></div>'
        f'{link_html}<div class="search-expando collapsed"><div class="search-result-body"><div class="md"><p>{body}</p> </div> </div></div></div></div>'
    )


SEARCH = (
    '<div class="search-result-group"><header class="search-result-group-header"><span class="search-header-label">posts</span></header>'
    + result("aaa111", "We need a CRM for 5 people. Any ideas?")
    + result("ccc333", "Link post", link="https://example.com/a?b=1&amp;c=2")
    + '<span class="nextprev">view more:&#32;<a href="https://old.reddit.com/search?q=x&amp;count=25&amp;after=t3_ccc333" rel="nofollow next" >next &rsaquo;</a></span></div>'
)


def comment(cid, body, *, author="carol", score=4, cls="", children="", submitter=False):
    if "deleted" in cls:
        head = f'<div class=" thing noncollapsed &#32; deleted comment " data-subreddit="SaaS" data-permalink="/r/SaaS/comments/aaa111/slug/{cid}/" >'
        tagline = '<p class="tagline"><em>[deleted]</em>&#32;<time datetime="2026-12-21T11:00:00+00:00">now</time></p>'
        md = ""
    else:
        head = (f'<div class=" thing id-t1_{cid} noncollapsed &#32; {cls} comment " id="thing_t1_{cid}" data-fullname="t1_{cid}" '
                f'data-type="comment" data-subreddit="SaaS" data-author="{author}" data-author-fullname="t2_{author}" '
                f'data-permalink="/r/SaaS/comments/aaa111/slug/{cid}/" >')
        tagline = (f'<p class="tagline"><a href="https://old.reddit.com/user/{author}" class="author {"submitter " if submitter else ""}may-blank id-t2_{author}" >{author}</a>'
                   f'<span class="score unvoted" title="{score}">{score} points</span>&#32;'
                   f'<time title="x" datetime="2026-12-21T11:00:00+00:00" class="live-timestamp">now</time></p>')
        md = f'<form action="#" class="usertext"><div class="usertext-body may-blank-within md-container " ><div class="md"><p>{body}</p></div></div></form>'
    return (head + '<p class="parent"></p><div class="entry unvoted">' + tagline + md + '</div>'
            f'<div class="child" >{"<div class=\"sitetable listing\">" + children + "</div>" if children else ""}</div>'
            '<div class="clearleft"></div></div>')


THREAD = (
    '<div id="siteTable_t3_aaa111" class="sitetable linklisting">' + thing("aaa111", cls="stickied", body="Post &amp; text", comments=5) + '</div>'
    "<div class='commentarea'><div class=\"panestack-title\">all 5 comments</div><div class=\"sitetable nestedlisting\">"
    + comment("c1", "Try X.", children=comment("c2", "Thanks!", author="alice", submitter=True,
                                                  children=comment("c3", "Welcome &lt;3")))
    + comment("d1", "", cls="deleted", children=comment("c4", "Reply to a deleted one"))
    + '<div class=" thing noncollapsed morechildren" ><div class="entry"><span class="morecomments">'
    '<a href="javascript:void()" onclick="return morechildren(this)">load more comments</a>&#32;<span class="gray">(7 replies)</span></span></div></div>'
    + "</div></div><div class=\"footer\"></div>"
)


class ListingPage(unittest.TestCase):
    def test_posts_flags_and_cursor(self):
        posts = o.posts(LISTING)
        self.assertEqual([p["id"] for p in posts], ["aaa111", "bbb222"], "promoted posts left out")
        first = posts[0]
        self.assertEqual(first["title"], "Need a CRM & more")
        self.assertTrue(first["stickied"] and first["locked"] and first["is_self"])
        self.assertEqual(first["created_utc"], 1797848303)
        self.assertEqual((first["score"], first["num_comments"]), (7, 3))
        self.assertEqual(first["url"], "https://www.reddit.com/r/SaaS/comments/aaa111/slug/")
        self.assertEqual(first["selftext"], "", "a listing has no post text")
        self.assertFalse(posts[1]["stickied"])
        self.assertEqual(o.next_after(LISTING), "t3_bbb222")
        self.assertNotIn(None, first.values())


class SearchPage(unittest.TestCase):
    def test_results_with_text(self):
        found = o.search_posts(SEARCH)
        self.assertEqual([p["id"] for p in found], ["aaa111", "ccc333"])
        a = found[0]
        self.assertEqual(a["selftext"], "We need a CRM for 5 people. Any ideas?")
        self.assertEqual((a["author"], a["author_fullname"], a["subreddit"]), ("bob", "t2_bob9", "SaaS"))
        self.assertEqual((a["score"], a["num_comments"]), (5, 4))
        self.assertEqual(a["permalink"], "/r/SaaS/comments/aaa111/slug/")
        self.assertTrue(a["is_self"])
        self.assertEqual(found[1]["url"], "https://example.com/a?b=1&c=2")
        self.assertFalse(found[1]["is_self"])
        self.assertEqual(o.next_after(SEARCH), "t3_ccc333")

    def test_hidden_score_and_singular(self):
        found = o.search_posts(result("x1", "b", score="", comments="1 comment"))
        self.assertEqual((found[0]["score"], found[0]["num_comments"]), (0, 1))

    def test_urls(self):
        url, q = o.search_url({"q": '"a" OR "b"', "sort": "new", "t": "month"}, "SaaS", "t3_z", 100)
        self.assertEqual(url, "https://old.reddit.com/r/SaaS/search")
        self.assertEqual(q, {"q": '"a" OR "b"', "sort": "new", "limit": 100, "type": "link", "t": "month", "after": "t3_z", "restrict_sr": "on"})
        self.assertEqual(o.listing_text_url("SaaS", "new", {"limit": 100})[1]["q"], "subreddit:SaaS")
        self.assertIsNone(o.listing_text_url("SaaS", "rising", {}))


class ThreadPage(unittest.TestCase):
    def test_post_and_nested_comments(self):
        post_listing, comments = o.thread(THREAD, "aaa111")
        post = post_listing["data"]["children"][0]["data"]
        self.assertEqual(post["selftext"], "Post & text")
        self.assertTrue(post["stickied"])
        top = comments["data"]["children"]
        self.assertEqual([c["kind"] for c in top], ["t1", "t1", "more"])
        c1 = top[0]["data"]
        self.assertEqual((c1["id"], c1["body"], c1["score"], c1["depth"], c1["parent_id"]), ("c1", "Try X.", 4, 0, "t3_aaa111"))
        c2 = c1["replies"]["data"]["children"][0]["data"]
        self.assertEqual((c2["id"], c2["parent_id"], c2["depth"], c2["is_submitter"]), ("c2", "t1_c1", 1, True))
        c3 = c2["replies"]["data"]["children"][0]["data"]
        self.assertEqual((c3["body"], c3["depth"]), ("Welcome <3", 2))
        self.assertEqual(c3["replies"], "")
        deleted = top[1]["data"]
        self.assertEqual((deleted["id"], deleted["author"], deleted["body"]), ("d1", "[deleted]", "[deleted]"))
        self.assertEqual(deleted["replies"]["data"]["children"][0]["data"]["body"], "Reply to a deleted one")
        self.assertEqual(top[2]["data"]["count"], 7)

    def test_missing_post(self):
        self.assertIsNone(o.thread(THREAD, "zzz999"))


class OldListingMerge(unittest.TestCase):
    """_old_listing: flags from the listing page, text from the subreddit search, thread pages for the rest."""

    def setUp(self):
        self._cookie = config.REDDIT_SESSION_COOKIE
        config.REDDIT_SESSION_COOKIE = "cookie"
        self.client = reddit_client.RedditClient()
        self.loaded = []

        async def fake_web_get(url, params=None):
            self.loaded.append(url)
            if url.endswith("/r/SaaS/new/"):
                return LISTING
            if url.endswith("/search"):
                return SEARCH  # has aaa111 only (bbb222 is missing: the index lags)
            if "/comments/bbb222/" in url:
                return thing("bbb222", body="Filled from the thread page", comments=0)
            raise reddit_client.RedditAPIError("unexpected", 500)

        self.client._web_get = fake_web_get

    def tearDown(self):
        config.REDDIT_SESSION_COOKIE = self._cookie

    def test_merge(self):
        data = asyncio.run(self.client._read_layer("old", "listing", "/r/SaaS/new.json", {"limit": 2}))
        posts = [c["data"] for c in data["data"]["children"]]
        self.assertEqual([p["id"] for p in posts], ["aaa111", "bbb222"])
        self.assertTrue(posts[0]["locked"], "flags come from the listing page")
        self.assertEqual(posts[0]["selftext"], "We need a CRM for 5 people. Any ideas?")
        self.assertEqual(posts[1]["selftext"], "Filled from the thread page")
        self.assertEqual(data["data"]["after"], "t3_bbb222")
        self.assertEqual(len(self.loaded), 3)


if __name__ == "__main__":
    unittest.main()


class SearchReserve(unittest.TestCase):
    def test_low_window_keeps_old_for_searches(self):
        config.REDDIT_SESSION_COOKIE, saved = "cookie", config.REDDIT_SESSION_COOKIE
        try:
            client = reddit_client.RedditClient()
            client._web_budgets["old"].update({"x-ratelimit-remaining": "20", "x-ratelimit-used": "80", "x-ratelimit-reset": "300"})
            loaded = []

            async def fake_web_get(url, params=None):
                loaded.append(url)
                return SEARCH

            client._web_get = fake_web_get
            with self.assertRaises(reddit_client.RedditAPIError) as caught:
                asyncio.run(client._read_layer("old", "listing", "/r/SaaS/new.json", {"limit": 2}))
            self.assertEqual(caught.exception.status_code, 429)
            self.assertEqual(loaded, [])
            data = asyncio.run(client._read_layer("old", "search", "/search.json", {"q": "crm", "limit": 2}))
            self.assertEqual(len(data["data"]["children"]), 2)
            # Threads keep old.reddit too (one page, twice the comments).
            client._web_get = lambda url, params=None: asyncio.sleep(0, THREAD)
            asyncio.run(client._read_layer("old", "thread", "/comments/aaa111.json", {}))
        finally:
            config.REDDIT_SESSION_COOKIE = saved
