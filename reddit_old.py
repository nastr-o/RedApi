"""
old.reddit.com pages, read signed in as the same throwaway account as the web layer, converted to the JSON API's shape.

Why (2026-12-21): old.reddit is server-rendered with stable markup (unchanged for years) and different from the new
site's (shreddit), so a change to the new site's pages doesn't break it. Measured from Render the same day:

- community listing  /r/<sub>/<sort>/?limit=100   100 posts per page, with locked/pinned classes, but no post text
- search             /search?q=…                  up to 100 results per page WITH the full post text
- subreddit search   /search?q=subreddit:<sub>&sort=new   the same 100 posts in the same order as the listing, with text
- thread             /comments/<id>/?limit=200    the post (with text) and ~200 comments, nested
- /by_id/…           refused (403); posts by id are read from their thread pages instead

Pure functions only (no I/O), tested against hand-written pages shaped like the real ones (tests/test_reddit_old.py).
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import datetime
from typing import Any, Optional

from reddit_web import attrs, html_to_text

BASE = "https://old.reddit.com"

_DIV = re.compile(r"<div\b[^>]*>|</div\s*>", re.I)
_THING = re.compile(r'<div class="[^"]*\bthing\b[^"]*"[^>]*>')
_SEARCH_RESULT = re.compile(r'<div class="[^"]*\bsearch-result-link\b[^"]*"[^>]*>')


def _present(fields: dict) -> dict:
    """Fields without a value are left out, as the JSON API omits them (DemandLark's zod refuses null)."""
    return {k: v for k, v in fields.items() if v is not None}


def _classes(tag_attrs: dict) -> set[str]:
    return set((tag_attrs.get("class") or "").replace("&#32;", " ").split())


def _int(value: Any) -> int:
    try:
        return int(str(value).replace(",", "").strip() or 0)
    except ValueError:
        return 0


def _iso(stamp: Optional[str]) -> Optional[float]:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def _balanced(page: str, start: int) -> tuple[str, int]:
    """(inner HTML, end position) of the <div> whose start tag begins at `start`."""
    open_end = page.find(">", start)
    if open_end < 0:
        return "", len(page)
    depth = 1
    for m in _DIV.finditer(page, open_end + 1):
        depth += -1 if m.group(0).startswith("</") else 1
        if depth == 0:
            return page[open_end + 1:m.start()], m.end()
    return page[open_end + 1:], len(page)


def _md_before(page: str, start: int, stop: int) -> Optional[str]:
    """Text of the first <div class="md"> between start and stop (a post's or comment's own body), else None."""
    m = re.compile(r'<div class="md">').search(page, start, stop)
    if not m:
        return None
    inner, _ = _balanced(page, m.start())
    return html_to_text(inner)


# ------------------------------------------------------------------ posts (listing, thread page)

def _post_from_thing(tag: str, page: str, start: int) -> Optional[dict]:
    a = attrs(tag)
    fullname = a.get("data-fullname", "")
    if a.get("data-type") != "link" or not fullname.startswith("t3_"):
        return None
    if a.get("data-promoted") == "true":
        return None
    cls = _classes(a)
    child = page.find('<div class="child"', start)
    stop = child if child > 0 else min(len(page), start + 200_000)
    title_m = re.compile(r'<a class="title[^"]*"[^>]*>(.*?)</a>', re.S).search(page, start, stop)
    flair_m = re.compile(r'<span class="linkflairlabel[^"]*"[^>]*title="([^"]*)"').search(page, start, stop)
    body = _md_before(page, start, stop)
    permalink = a.get("data-permalink") or None
    url = a.get("data-url") or None
    if url and url.startswith("/"):
        url = "https://www.reddit.com" + url
    subreddit = a.get("data-subreddit") or None
    stamp = _int(a.get("data-timestamp"))
    domain = a.get("data-domain") or None
    return _present({
        "id": fullname[3:],
        "name": fullname,
        "title": html_to_text(title_m.group(1)) if title_m else "",
        "subreddit": subreddit,
        "subreddit_id": a.get("data-subreddit-fullname") or None,
        "subreddit_name_prefixed": a.get("data-subreddit-prefixed") or (f"r/{subreddit}" if subreddit else None),
        "author": a.get("data-author") or "[deleted]",
        "author_fullname": a.get("data-author-fullname") or None,
        "permalink": permalink,
        "url": url,
        "selftext": body or "",
        "link_flair_text": flair_m.group(1) if flair_m else None,
        "created_utc": stamp / 1000 if stamp else 0,
        "score": _int(a.get("data-score")),
        "num_comments": _int(a.get("data-comments-count")),
        "domain": domain,
        "is_self": "self" in cls or bool(domain and domain.startswith("self.")),
        "over_18": a.get("data-nsfw") == "true" or "over18" in cls,
        "spoiler": a.get("data-spoiler") == "true",
        "locked": "locked" in cls,
        "stickied": "stickied" in cls,
        "archived": "archived" in cls,
        "removed_by_category": "moderator" if "spam" in cls or "removed" in cls else None,
    })


def posts(page: str) -> list[dict]:
    """Every post (data-type="link" thing) on a listing or thread page, in order, once each; promoted posts left out."""
    out: list[dict] = []
    seen: set[str] = set()
    for m in _THING.finditer(page):
        post = _post_from_thing(m.group(0), page, m.start())
        if post and post["name"] not in seen:
            seen.add(post["name"])
            out.append(post)
    return out


def next_after(page: str) -> Optional[str]:
    """The `after` of the page's "next" link (a t3_ fullname), or None on the last page."""
    found = re.findall(r'<a href="[^"]*[?&](?:amp;)?after=(t3_[a-z0-9]+)[^"]*"[^>]*rel="nofollow next"', page)
    return found[-1] if found else None


# ------------------------------------------------------------------ search

def search_posts(page: str) -> list[dict]:
    """Search results with their full text: {id, name, title, subreddit, author, author_fullname, permalink, url,
    selftext, created_utc, score, num_comments, over_18, is_self}. Promoted and NSFW results are left out."""
    out: list[dict] = []
    seen: set[str] = set()
    starts = [m for m in _SEARCH_RESULT.finditer(page)]
    for i, m in enumerate(starts):
        a = attrs(m.group(0))
        fullname = a.get("data-fullname", "")
        if not fullname.startswith("t3_") or fullname in seen:
            continue
        cls = _classes(a)
        if "promoted" in cls or "promotedlink" in cls:
            continue
        stop = starts[i + 1].start() if i + 1 < len(starts) else min(len(page), m.start() + 200_000)
        block = page[m.start():stop]
        title = re.search(r'<a href="([^"]*)" class="search-title[^"]*"[^>]*>(.*?)</a>', block, re.S)
        sub = re.search(r'class="search-subreddit-link[^"]*"[^>]*>r/([A-Za-z0-9_]+)<', block)
        if not title or not sub:
            continue
        author = re.search(r'class="author([^"]*)"[^>]*>([^<]+)</a>', block)
        author_id = re.search(r"\bid-(t2_[a-z0-9]+)", author.group(1)) if author else None
        stamp = re.search(r'<time[^>]*datetime="([^"]+)"', block)
        score = re.search(r'class="search-score">(-?[\d,]+) point', block)
        comments = re.search(r'class="search-comments[^"]*"[^>]*>([\d,]+) comment', block)
        link = re.search(r'<a href="([^"]+)" class="search-link[^"]*"', block)
        body_at = block.find('<div class="md">')
        body = html_to_text(_balanced(block, body_at)[0]) if body_at >= 0 else ""
        nsfw = "nsfw-stamp" in block or "over18" in cls
        if nsfw:
            continue
        href = urllib.parse.unquote(title.group(1).replace("&amp;", "&"))
        permalink = urllib.parse.urlparse(href).path or None
        seen.add(fullname)
        out.append(_present({
            "id": fullname[3:],
            "name": fullname,
            "title": html_to_text(title.group(2)),
            "subreddit": sub.group(1),
            "subreddit_name_prefixed": f"r/{sub.group(1)}",
            "author": author.group(2).strip() if author else "[deleted]",
            "author_fullname": author_id.group(1) if author_id else None,
            "permalink": permalink,
            "url": link.group(1).replace("&amp;", "&") if link else (f"https://www.reddit.com{permalink}" if permalink else None),
            "selftext": body,
            "created_utc": _iso(stamp.group(1)) if stamp else 0,
            "score": _int(score.group(1)) if score else 0,
            "num_comments": _int(comments.group(1)) if comments else 0,
            "over_18": False,
            "is_self": link is None,
        }))
    return out


# ------------------------------------------------------------------ threads

def _comment_id(a: dict) -> Optional[str]:
    fullname = a.get("data-fullname") or ""
    if fullname.startswith("t1_"):
        return fullname[3:]
    permalink = (a.get("data-permalink") or "").rstrip("/")
    tail = permalink.rsplit("/", 1)[-1] if permalink else ""
    return tail if re.fullmatch(r"[a-z0-9]{1,16}", tail or "") else None


def comments(page: str, post_id: str) -> list[dict]:
    """The thread page's comment forest as JSON API t1 things (nested `replies` Listings; `more` stubs where Reddit
    cut the tree). Nesting follows the page's <div> structure, so a deleted comment keeps its replies."""
    found = re.search(r"""<div class=['"]commentarea['"]""", page)
    if not found:
        return []
    area = found.start()
    post_name = f"t3_{post_id}"
    roots: list[dict] = []
    stack: list[Optional[dict]] = []  # one entry per open <div>: the comment it opens, else None
    for m in _DIV.finditer(page, area):
        token = m.group(0)
        if token.startswith("</"):
            if stack:
                stack.pop()
            if not stack:
                break  # the comment area closed
            continue
        thing = None
        cm = re.match(r'<div class="([^"]*)"', token)
        words = set(cm.group(1).replace("&#32;", " ").split()) if cm else set()
        if "thing" in words:
            a = attrs(token)
            cls = _classes(a)
            if "comment" in cls:
                thing = _comment(page, m.start(), a, cls, post_name)
            elif "morechildren" in cls:
                count = re.search(r"\((\d+) repl", page[m.start():m.start() + 2000])
                thing = {"kind": "more", "data": {"count": _int(count.group(1)) if count else 0, "name": "t1__",
                                                  "id": "_", "children": []}}
        elif "deepthread" in words:
            thing = {"kind": "more", "data": {"count": 0, "name": "t1__", "id": "_", "children": []}}
        if thing is not None:
            parent = next((s for s in reversed(stack) if s is not None and s["kind"] == "t1"), None)
            data = thing["data"]
            if parent is None:
                data["parent_id"] = post_name
                data["depth"] = 0
                roots.append(thing)
            else:
                pdata = parent["data"]
                data["parent_id"] = pdata["name"]
                data["depth"] = pdata["depth"] + 1
                if not isinstance(pdata["replies"], dict):
                    pdata["replies"] = {"kind": "Listing", "data": {"after": None, "children": []}}
                pdata["replies"]["data"]["children"].append(thing)
        stack.append(thing)
    return roots


def _comment(page: str, start: int, a: dict, cls: set[str], post_name: str) -> Optional[dict]:
    cid = _comment_id(a)
    if not cid:
        return None
    child = page.find('<div class="child"', start)
    stop = child if child > 0 else min(len(page), start + 100_000)
    deleted = "deleted" in cls
    body = _md_before(page, start, stop)
    stamp = re.compile(r'<time[^>]*datetime="([^"]+)"').search(page, start, stop)
    score = re.compile(r'<span class="score unvoted" title="(-?\d+)"').search(page, start, stop)
    author_tag = re.compile(r'<a href="[^"]*/user/[^"]*" class="author ([^"]*)"').search(page, start, stop)
    author = a.get("data-author") or "[deleted]"
    if deleted:
        author = "[deleted]"
        body = body if body and body.strip() not in ("", "[removed]") else "[deleted]"
    return {"kind": "t1", "data": _present({
        "id": cid,
        "name": f"t1_{cid}",
        "link_id": post_name,
        "subreddit": a.get("data-subreddit") or None,
        "author": author,
        "body": body or "",
        "score": _int(score.group(1)) if score else 0,
        "created_utc": _iso(stamp.group(1)) if stamp else 0,
        "is_submitter": bool(author_tag and "submitter" in author_tag.group(1).split()),
        "stickied": "stickied" in cls,
        "permalink": a.get("data-permalink") or None,
        "replies": "",
    })}


def thread(page: str, post_id: str) -> Optional[list]:
    """A thread page as the JSON API's [postListing, commentListing]; None when the page has no such post."""
    post = next((p for p in posts(page) if p["id"] == post_id), None)
    if post is None:
        return None
    return [listing([post], None), {"kind": "Listing", "data": {"after": None, "children": comments(page, post_id)}}]


def listing(children: list[dict], after: Optional[str]) -> dict:
    return {"kind": "Listing", "data": {"after": after, "before": None, "dist": len(children),
                                        "children": [{"kind": "t3", "data": c} for c in children]}}


# ------------------------------------------------------------------ URLs

_SEARCH_SORTS = {"new": "new", "top": "top", "hot": "hot"}


def listing_url(subreddit: str, sort: str, params: dict) -> tuple[str, dict]:
    q = {"limit": max(1, min(int(params.get("limit") or 25), 100))}
    for k in ("after", "t"):
        if params.get(k):
            q[k] = params[k]
    return f"{BASE}/r/{subreddit}/{sort}/", q


def listing_text_url(subreddit: str, sort: str, params: dict) -> Optional[tuple[str, dict]]:
    """The search that returns the same posts as a listing, with their text (None for sorts search can't follow)."""
    s = _SEARCH_SORTS.get(sort)
    if not s:
        return None
    q = {"q": f"subreddit:{subreddit}", "sort": s, "limit": max(1, min(int(params.get("limit") or 25), 100))}
    for k in ("after", "t"):
        if params.get(k):
            q[k] = params[k]
    return f"{BASE}/search", q


def search_url(params: dict, subreddit: Optional[str], after: Optional[str], limit: int) -> tuple[str, dict]:
    q: dict[str, Any] = {"q": str(params.get("q") or ""), "sort": str(params.get("sort") or "relevance"),
                         "limit": max(1, min(limit, 100)), "type": "link"}
    if params.get("t"):
        q["t"] = params["t"]
    if after:
        q["after"] = after
    if subreddit:
        q["restrict_sr"] = "on"
        return f"{BASE}/r/{subreddit}/search", q
    return f"{BASE}/search", q


def thread_url(post_id: str, params: dict, comments_limit: int = 200) -> tuple[str, dict]:
    q: dict[str, Any] = {"limit": comments_limit}
    sort = str(params.get("sort") or "")
    if sort and sort not in ("confidence", "best"):
        q["sort"] = sort
    return f"{BASE}/comments/{post_id}/", q
