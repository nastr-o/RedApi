"""
Reddit's GraphQL API (gql-fed.reddit.com), the API the Android app reads with, converted to the JSON API's shape.

2026-12-21: anonymous GraphQL answers again (it was refused 2026-11-11 .. some time before 12-21), so it is a reading
layer of its own (gql_reader.py does the requests): community listings (SubredditFeedElements), search (DynamicSearch),
posts by id (PostsByIds), community info (SubredditInfoByName) and comment threads (PostComments). Operation names and
persisted-query ids are facts of Reddit's app API (as listed by Redlib, src/backends/gql.rs); the code here is our own.

History of the comments path:

Since 2026-10-20 Reddit's edge refuses the comments JSON routes (/r/<sub>/comments/<id>, /comments/<id>, /api/info,
/api/morechildren) for logged-out tokens with its "blocked by network security" page; the %2F-encoded separator Redlib
used as a workaround was blocked too on 2026-10-22. Listings, search, /about and /by_id still work with the same token,
and so does GraphQL's PostComments persisted query (the approach of polak14/redlib, src/gql.rs).

The answer keeps the shape of Reddit's comments JSON, [postListing, commentListing]: the post comes from /by_id (the JSON
API), the comments are converted from GraphQL's comment forest into t1 things with nested `replies` listings and `more`
stubs. This module is pure (no I/O) so it can be tested on its own; reddit_client.py does the requests.
"""

import base64
import re
import uuid
from datetime import datetime
from typing import Any, Optional

GQL_URL = "https://gql-fed.reddit.com/"
# Persisted query id from the Android app (Reddit refuses raw query text). Source: polak14/redlib src/gql.rs, which
# cites github.com/Amqx/reddit-gql src/operations.ts and the APK's Apollo classes. If Reddit retires it, the answer is an
# error (PersistedQueryNotFound) and comments reads fail as before; listings are unaffected.
POST_COMMENTS_HASH = "314f29c2494fd78c7844ef2c6b09acb4bef5b37ab50b4ddc01691d6d5c8433f8"
HASHES = {
    "PostComments": POST_COMMENTS_HASH,
    "PostsByIds": "0e471495bcba33554b6c540b3cf1cae23dd5432a8b741dddc7fd6717dc2520a7",
    "SubredditFeedElements": "97046e2a48050f10a507db354a8da60955ffccb586dcf63163bdfc6610d5cf7a",
    "SubredditInfoByName": "6b9c1679e69097e1c6df364adc11183afe6e2b6545dd1c0c1cc8f7490448c3e5",
    "DynamicSearch": "4acac653e5aac2ae2f08114d07ba7582e852464a57e324547c259ea3ef2ebd40",
}
MAX_COUNT = 200  # GraphQL returns at most 200 comments per request, filled breadth-first
MAX_DEPTH = 10

_SORTS = {
    "confidence": "CONFIDENCE",
    "best": "CONFIDENCE",
    "top": "TOP",
    "new": "NEW",
    "controversial": "CONTROVERSIAL",
    "old": "OLD",
    "qa": "QA",
}

_ID = r"[a-z0-9]{1,16}"
# /r/<sub>/comments/<id>[/<slug>[/<comment>]] and /comments/<id>[/<slug>[/<comment>]], with or without .json / a slash.
_THREAD = re.compile(
    rf"^(?:/r/(?P<sub>[A-Za-z0-9_]{{1,64}}))?/comments/(?P<post>{_ID})(?:/(?P<slug>[^/]*)(?:/(?P<comment>{_ID}))?)?/?$",
    re.IGNORECASE,
)


def parse_thread_path(path: str) -> Optional[dict]:
    """The post id (and focused comment id) of a comments route, or None for any other path."""
    base = path.split("?", 1)[0]
    if base.endswith(".json"):
        base = base[: -len(".json")]
    match = _THREAD.match(base)
    if not match:
        return None
    return {
        "subreddit": match.group("sub"),
        "post_id": match.group("post").lower(),
        "comment_id": (match.group("comment") or "").lower() or None,
    }


def _int_param(params: dict, name: str, default: int, upper: int) -> int:
    try:
        value = int(params.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(1, min(value, upper))


def variables(post_id: str, comment_id: Optional[str], params: dict) -> dict:
    """PostComments variables for the comments JSON route's query: sort, limit (count) and depth (maxDepth); a comment
    in the path (or ?comment=) focuses that comment's thread, as the JSON route's comment permalinks do."""
    sort = _SORTS.get(str(params.get("sort") or "confidence").lower(), "CONFIDENCE")
    focused = comment_id or str(params.get("comment") or "").lower().removeprefix("t1_") or None
    result: dict[str, Any] = {
        "id": f"t3_{post_id}",
        "sortType": sort,
        "count": _int_param(params, "limit", MAX_COUNT, MAX_COUNT),
        "maxDepth": _int_param(params, "depth", MAX_DEPTH, MAX_DEPTH),
        "includeConsistencyToken": False,
        "includePremiumAvatarTreatment": False,
    }
    if focused:
        result["focusedCommentContext"] = {"commentId": f"t1_{focused}", "isFocusedThreadOnly": True}
    return result


def request_body(variables_: dict, operation: str = "PostComments") -> dict:
    return {
        "operationName": operation,
        "variables": variables_,
        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": HASHES[operation]}},
    }


def comment_trees(response: Any) -> Optional[list]:
    """The forest's entries (depth-first, each with depth/parentId and a node or a `more`), or None when the answer has
    no comment forest (an error, a missing post, or a focused comment Reddit can't find: DEPENDENCY_FAILURE)."""
    if not isinstance(response, dict):
        return None
    post = (response.get("data") or {}).get("postInfoById")
    if not isinstance(post, dict):
        return None
    forest = post.get("commentForest")
    if not isinstance(forest, dict) or not isinstance(forest.get("trees"), list):
        return None
    return forest["trees"]


def _timestamp(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        try:
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
        except ValueError:
            return None


def listing(children: list) -> dict:
    return {"kind": "Listing", "data": {"after": None, "before": None, "dist": None, "children": children}}


def _thing(entry: dict, post: dict) -> Optional[dict]:
    """One forest entry as a thing of the comments JSON: a t1 comment or a `more` stub."""
    post_name = f"t3_{post.get('id', '')}"
    parent = entry.get("parentId") or post_name
    depth = int(entry.get("depth") or 0)

    more = entry.get("more")
    if isinstance(more, dict):
        count = int(more.get("count") or 0)
        return {
            "kind": "more",
            "data": {"count": count, "name": "t1__", "id": "_", "parent_id": parent, "depth": depth, "children": []},
        }

    node = entry.get("node")
    if not isinstance(node, dict):
        return None
    fullname = str(node.get("id") or "")
    comment_id = fullname.removeprefix("t1_")
    author = ((node.get("authorInfo") or {}).get("name")) or "[deleted]"
    content = node.get("content") or {}
    body = content.get("markdown") or ""
    removed_by = node.get("removedByCategory")
    if node.get("__typename") == "DeletedComment":
        author, body = "[deleted]", "[deleted]"
    elif node.get("isAdminTakedown"):
        body, removed_by = "[ Removed by Reddit ]", removed_by or "reddit"
    elif node.get("isRemoved"):
        author, body = "[deleted]", "[removed]"

    edited = _timestamp(node.get("editedAt"))
    data = {
        "id": comment_id,
        "name": fullname or None,
        "parent_id": parent,
        "link_id": post_name,
        "subreddit": post.get("subreddit"),
        "subreddit_id": post.get("subreddit_id"),
        "author": author,
        "body": body,
        "score": int(node.get("score") or 0),
        "ups": int(node.get("score") or 0),
        "score_hidden": bool(node.get("isScoreHidden")),
        "created_utc": _timestamp(node.get("createdAt")) or 0,
        "edited": edited if edited is not None else False,
        "is_submitter": bool(node.get("isOP")),
        "stickied": bool(node.get("isStickied")),
        "locked": bool(node.get("isLocked")),
        "archived": bool(node.get("isArchived")),
        "distinguished": (node.get("distinguishedAs") or "").lower() or None,
        "removed_by_category": removed_by,
        "permalink": node.get("permalink"),
        "depth": depth,
        "replies": "",
    }
    if content.get("html"):
        data["body_html"] = content["html"]
    return {"kind": "t1", "data": data}


def comments_listing(trees: list, post: dict) -> dict:
    """Nest the depth-first forest into the comments JSON's tree: each comment's `replies` is a Listing (or "" when it
    has none), `more` stubs sit where Reddit cut the tree. Goes by depth, not parent ids (deleted comments have none).
    A focused read starts at the focused comment (depth 0)."""
    top: list = []
    open_: list[tuple[int, dict]] = []  # the chain of t1 comments the next entry may be a reply to

    def attach(thing: dict) -> None:
        if not open_:
            top.append(thing)
            return
        parent = open_[-1][1]["data"]
        if not isinstance(parent["replies"], dict):
            parent["replies"] = listing([])
        parent["replies"]["data"]["children"].append(thing)

    for entry in trees:
        if not isinstance(entry, dict):
            continue
        thing = _thing(entry, post)
        if thing is None:
            continue
        depth = int(entry.get("depth") or 0)
        while open_ and open_[-1][0] >= depth:
            attach(open_.pop()[1])
        if thing["kind"] == "more":
            attach(thing)
        else:
            open_.append((depth, thing))
    while open_:
        attach(open_.pop()[1])
    return listing(top)


# ------------------------------------------------------------ errors

def error_kind(response: Any) -> Optional[str]:
    """What a GraphQL answer's `errors` say, in one word: "hash-outdated" when Reddit no longer knows a persisted query
    id (the app shipped new queries: update HASHES from Redlib), "error" for any other error, None when there are none."""
    if not isinstance(response, dict):
        return "error"
    errors = response.get("errors")
    if not errors:
        return None
    text = " ".join(
        f"{(e or {}).get('message', '')} {((e or {}).get('extensions') or {}).get('code', '')}" for e in errors
        if isinstance(e, dict)
    ).lower()
    if "persistedquerynotfound" in text.replace(" ", "") or "persisted query not found" in text:
        return "hash-outdated"
    return "error"


def error_text(response: Any) -> str:
    errors = (response or {}).get("errors") if isinstance(response, dict) else None
    parts = []
    for e in errors or []:
        if isinstance(e, dict):
            code = ((e.get("extensions") or {}).get("code")) or ""
            parts.append(f"{code} {e.get('message') or ''}".strip())
    return "; ".join(parts)[:160] or "no data"


# ------------------------------------------------------------ posts

_POST_TYPES = ("SubredditPost", "ProfilePost")


def _present(fields: dict) -> dict:
    """Leave out fields without a value, as the JSON API does: DemandLark's zod schemas accept a missing optional
    field but not null."""
    return {k: v for k, v in fields.items() if v is not None}


def _num(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def post_data(node: Any) -> Optional[dict]:
    """One GraphQL post (SubredditPost / ProfilePost, or an edge node wrapping one in `postInfo`) as a JSON API t3
    `data` dict; None for anything else (ads, deleted or unavailable posts)."""
    if not isinstance(node, dict):
        return None
    if isinstance(node.get("postInfo"), dict):
        node = node["postInfo"]
    if node.get("__typename") not in _POST_TYPES:
        return None
    fullname = str(node.get("id") or "")
    if not fullname.startswith("t3_"):
        return None
    sub = node.get("subreddit") if isinstance(node.get("subreddit"), dict) else {}
    profile = node.get("profile") if isinstance(node.get("profile"), dict) else {}
    author = node.get("authorInfo") if isinstance(node.get("authorInfo"), dict) else {}
    content = node.get("content") if isinstance(node.get("content"), dict) else {}
    flair = node.get("flair") if isinstance(node.get("flair"), dict) else {}
    subreddit = sub.get("name") or (profile.get("name") and f"u_{profile.get('name')}") or None
    is_self = bool(node.get("isSelfPost"))
    permalink = node.get("permalink")
    edited = _timestamp(node.get("editedAt"))
    removed = node.get("removedByCategory")
    if not removed and node.get("isRemoved"):
        removed = "moderator"
    if not removed and node.get("isAdminTakedown"):
        removed = "reddit"
    if isinstance(removed, str):
        removed = removed.lower()
    crosspost = node.get("crosspostRoot")
    crosspost_id = None
    if isinstance(crosspost, dict):
        root = crosspost.get("postInfo") if isinstance(crosspost.get("postInfo"), dict) else crosspost
        crosspost_id = root.get("id")
    score = _num(node.get("score"))
    return _present({
        "id": fullname[3:],
        "name": fullname,
        "title": node.get("title") or node.get("postTitle") or "",
        "subreddit": subreddit,
        "subreddit_id": sub.get("id") or None,
        "subreddit_name_prefixed": sub.get("prefixedName") or (f"r/{subreddit}" if sub.get("name") else None),
        "subreddit_subscribers": _num(sub.get("subscribersCount")),
        "author": author.get("name") or author.get("displayName") or "[deleted]",
        "author_fullname": author.get("id") or None,
        "permalink": permalink,
        "url": node.get("url") or (f"https://www.reddit.com{permalink}" if permalink else None),
        "selftext": content.get("markdown") or "",
        "link_flair_text": flair.get("text") or None,
        "created_utc": _timestamp(node.get("createdAt")) or 0,
        "edited": edited if edited is not None else False,
        "score": score if score is not None else 0,
        "ups": score,
        "upvote_ratio": _num(node.get("upvoteRatio")),
        "num_comments": _num(node.get("commentCount")) or 0,
        "over_18": bool(node.get("isNsfw")),
        "spoiler": bool(node.get("isSpoiler")),
        "locked": bool(node.get("isLocked")),
        "stickied": bool(node.get("isStickied")),
        "archived": bool(node.get("isArchived")),
        "is_self": is_self,
        "domain": node.get("domain") or None,
        "removed_by_category": removed or None,
        "distinguished": (node.get("distinguishedAs") or "").lower() or None,
        "crosspost_parent": crosspost_id or None,
    })


def post_listing(children: list[dict], after: Optional[str]) -> dict:
    return {
        "kind": "Listing",
        "data": {"after": after, "before": None, "dist": len(children),
                 "children": [{"kind": "t3", "data": c} for c in children]},
    }


# ------------------------------------------------------------ community listings

_FEED_SORTS = {"hot": "HOT", "new": "NEW", "top": "TOP", "rising": "RISING", "controversial": "CONTROVERSIAL"}
_RANGES = {"hour", "day", "week", "month", "year", "all"}
_LISTING_PATH = re.compile(r"^/r/([A-Za-z0-9_]{1,64})/(hot|new|top|rising|controversial)\.json$")


def parse_listing_path(path: str) -> Optional[tuple[str, str]]:
    """'/r/SaaS/new.json' → ('SaaS', 'new'); anything else → None."""
    m = _LISTING_PATH.match(path)
    return (m.group(1), m.group(2)) if m else None


def cursor_for(fullname: str) -> str:
    """The JSON API's `after` (a t3_ fullname) as a GraphQL cursor (base64 of the fullname)."""
    return base64.b64encode(fullname.encode()).decode()


def feed_variables(subreddit: str, sort: str, t: Optional[str], page_size: int, cursor: Optional[str]) -> dict:
    v: dict[str, Any] = {
        "subredditName": subreddit,
        "sort": _FEED_SORTS.get(sort, "HOT"),
        "pageSize": page_size,
        "includeSubredditInPosts": True,
    }
    if sort in ("top", "controversial") and t in _RANGES:
        v["range"] = t.upper()
    if cursor:
        v["after"] = cursor
    return v


def feed_page(response: Any) -> Optional[tuple[list[dict], Optional[str]]]:
    """(posts, next cursor) of one SubredditFeedElements answer; None when the answer has no feed (an error, or a
    community that can't be read)."""
    feed = ((response or {}).get("data") or {}).get("postFeed") if isinstance(response, dict) else None
    if not isinstance(feed, dict):
        return None
    elements = feed.get("elements")
    if not isinstance(elements, dict) or not isinstance(elements.get("edges"), list):
        return None
    out = [p for p in (post_data((e or {}).get("node")) for e in elements["edges"]) if p]
    page = elements.get("pageInfo") or {}
    cursor = page.get("endCursor") if page.get("hasNextPage") else None
    return out, cursor or None


# ------------------------------------------------------------ search

def search_query(params: dict, subreddit: Optional[str]) -> str:
    q = str(params.get("q") or "")
    return f"{q} subreddit:{subreddit}" if subreddit else q


def search_variables(query: str, sort: str, t: Optional[str], cursor: Optional[str]) -> dict:
    sort_u = (sort or "relevance").upper()
    filters = [{"key": "safe_search", "value": "on"}, {"key": "sort", "value": sort_u}]
    if t in _RANGES and sort_u not in ("NEW", "HOT"):
        filters.append({"key": "time_range", "value": t})
    options = [
        {"key": "page_type", "value": "search_results"},
        {"key": "pane", "value": "posts"},
        {"key": "pref_allow_nsfw", "value": "0"},
        {"key": "is_eligible_for_kwf", "value": "0"},
        {"key": "after", "value": cursor or ""},
        {"key": "treatment", "value": "default"},
    ]
    return {
        "query": query,
        "queryId": str(uuid.uuid5(uuid.NAMESPACE_DNS, query)),
        "filters": filters,
        "options": options,
        "includeSubredditUnit": False,
    }


def search_page(response: Any) -> Optional[tuple[list[dict], Optional[str]]]:
    """(posts, next cursor) of one DynamicSearch answer, NSFW posts left out; None when the answer has no results
    component."""
    search = ((response or {}).get("data") or {}).get("search") if isinstance(response, dict) else None
    main = ((((search or {}).get("dynamic") or {}).get("components") or {}).get("main")) if isinstance(search, dict) else None
    if not isinstance(main, dict) or not isinstance(main.get("edges"), list):
        return None
    out: list[dict] = []
    seen: set[str] = set()
    for edge in main["edges"]:
        node = (edge or {}).get("node") or {}
        children = node.get("children") if isinstance(node.get("children"), list) else [node]
        for child in children:
            if not isinstance(child, dict) or child.get("__typename") not in ("SearchPost", "SearchMediaPost"):
                continue
            post = post_data(child.get("post"))
            if post and not post.get("over_18") and post["name"] not in seen:
                seen.add(post["name"])
                out.append(post)
    page = main.get("pageInfo") or {}
    cursor = page.get("endCursor") if page.get("hasNextPage") else None
    return out, cursor or None


# ------------------------------------------------------------ posts by id

def posts_by_ids_variables(fullnames: list[str]) -> dict:
    return {"ids": fullnames, "includePostContentPostHint": True, "includePostContentThumbnailEnabled": True}


def posts_by_ids(response: Any) -> Optional[list[dict]]:
    """Posts of a PostsByIds answer, in order; missing or deleted ones left out. None when the answer has no list."""
    items = ((response or {}).get("data") or {}).get("postsInfoByIds") if isinstance(response, dict) else None
    if not isinstance(items, list):
        return None
    return [p for p in (post_data(i) for i in items) if p]


# ------------------------------------------------------------ community info

def about(response: Any) -> tuple[Optional[dict], Optional[int]]:
    """(t5 thing, None) for a readable community; (None, 403) private or quarantined; (None, 404) banned or missing;
    (None, None) when the answer says nothing usable."""
    if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
        return None, None
    info = response["data"].get("subredditInfoByName")
    if info is None:
        return (None, 404) if "subredditInfoByName" in response["data"] else (None, None)
    if not isinstance(info, dict):
        return None, None
    typename = info.get("__typename") or ""
    if typename == "UnavailableSubreddit" or (typename and typename != "Subreddit" and not info.get("name")):
        reason = str(info.get("forbiddenReason") or info.get("reason") or "").upper()
        return None, (403 if reason in ("PRIVATE", "QUARANTINED", "GOLD_RESTRICTED") else 404)
    if not info.get("name"):
        return None, None
    stype = str(info.get("type") or "").lower() or None
    return {
        "kind": "t5",
        "data": _present({
            "name": info.get("id") or None,
            "display_name": info["name"],
            "display_name_prefixed": info.get("prefixedName") or f"r/{info['name']}",
            "title": info.get("title") or None,
            "public_description": info.get("publicDescriptionText") or "",
            "subscribers": _num(info.get("subscribersCount")) or 0,
            "active_user_count": _num(info.get("activeCount")),
            "created_utc": _timestamp(info.get("createdAt")) or 0,
            "over18": bool(info.get("isNsfw")),
            "subreddit_type": stype,
            "quarantine": bool(info.get("isQuarantined")) or None,
            "url": f"/r/{info['name']}/",
        }),
    }, None


def escape_bodies(listing: Any) -> None:
    """Escape comment bodies the way the JSON API does without raw_json=1 (&amp; &lt; &gt;)."""
    for child in ((listing or {}).get("data") or {}).get("children") or []:
        data = child.get("data") or {}
        if child.get("kind") == "t1":
            body = data.get("body") or ""
            data["body"] = body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            if isinstance(data.get("replies"), dict):
                escape_bodies(data["replies"])
