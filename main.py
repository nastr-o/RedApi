"""
FastAPI REST surface backed by RedditClient.

Routes mirror Reddit's own JSON API shape (and therefore what Redlib calls
internally) -- so paths line up with what you'd hit on reddit.com directly,
just pointed at this server instead. Run with:

    uvicorn main:app --reload --port 8080

Then e.g.:
    curl http://localhost:8080/r/python/hot
    curl http://localhost:8080/r/python/comments/abc123
    curl http://localhost:8080/user/spez/about
    curl "http://localhost:8080/search?q=rust&subreddit=programming"
"""

import asyncio
import hmac
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

import config
from reddit_client import RedditAPIError, reddit_client


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await reddit_client.aclose()


app = FastAPI(
    title="Reddit API Proxy (Redlib-style)",
    description=(
        "Approximate reimplementation of Redlib's spoofed-OAuth + "
        "multi-tier-fallback approach to Reddit's JSON API."
    ),
    version="0.1.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def require_key(request: Request, call_next):
    """With REDAPI_KEY set, every route but /health needs `x-api-key` (DemandLark's scanner and app send it): reads
    now spend a signed-in account's window, so strangers must not be able to use this public address."""
    expected = os.environ.get("REDAPI_KEY", "")
    # The plain /health (no Reddit read) stays open: it is the wake ping. /health?deep=1 reads Reddit on the account's
    # session, so it needs the key like every other route.
    deep = request.url.path == "/health" and request.query_params.get("deep", "").lower() not in ("", "0", "false", "no", "off")
    if request.url.path != "/health" or deep:
        # Without a key configured nothing is served (fail closed), instead of serving everyone.
        if not expected:
            return JSONResponse({"detail": "not_configured"}, status_code=503)
        given = request.headers.get("x-api-key", "")
        if not hmac.compare_digest(given.encode(), expected.encode()):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


async def _fetch(path: str, params: Optional[dict] = None):
    """A read through the layers; the answer says which layer served it (`x-redapi-source`: graphql, web, web-spare,
    json, official, with "+cache" for a cache hit, or stale-cache)."""
    try:
        data, source = await reddit_client.get_with_source(path, params)
    except RedditAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    return JSONResponse(content=data, headers={"x-redapi-source": source})


# What each layer is checked with in /health?deep=1: one small read of a community that always has new posts (a quiet
# one, like r/announcements, can have none in a day and look like a broken layer).
_BUSY = "/r/AskReddit/new.json"
_DEEP_CHECKS = {
    "graphql": ("listing", _BUSY, {"limit": 1}),
    "web": ("listing", _BUSY, {"limit": 1}),
    "old": ("listing", _BUSY, {"limit": 1}),
    "json": ("about", "/r/announcements/about.json", {}),
    "official": ("listing", _BUSY, {"limit": 1}),
}


async def _layer_checks() -> dict:
    """Each layer tried on its own (no cache, no fallback). GraphQL is always checked, listed in REDAPI_LAYERS or not,
    so it can be watched before it serves reads; web only with a cookie, official only with its URL."""
    names = ["graphql", "json"]
    if config.REDDIT_SESSION_COOKIE:
        names[1:1] = ["web", "old"]
    if config.OFFICIAL_API_URL:
        names.insert(0, "official")
    results = await asyncio.gather(*(reddit_client.probe(n, *_DEEP_CHECKS[n]) for n in names))
    out = {}
    for name, r in zip(names, results):
        out[name] = {"ok": r["ok"], "ms": r["ms"], **({"detail": r.get("error") or r.get("reason")} if not r["ok"] else {}),
                     **({"rateLimited": True} if r.get("rateLimited") else {})}
    return out


@app.api_route("/health", methods=["GET", "HEAD"])
async def health(deep: bool = False):
    if not deep:
        return {"status": "ok - checked by @exilonium"}
    # deep=1: is Reddit readable from this instance right now, through the layers in use; and each layer on its own.
    try:
        _, source = await reddit_client.get_with_source("/r/AskReddit/new", {"limit": 1})
        readable, detail = True, None
    except RedditAPIError as exc:
        readable, detail, source = False, str(exc)[:300], None
    checks = await _layer_checks()
    # The first layer for each kind of post read (listings and searches may start at different ones).
    primaries = []
    for kind in ("listing", "search", "thread", "by_id"):
        first = next((n for n in config.LAYERS_BY_KIND.get(kind, config.LAYERS) if n in checks), None)
        if first and first not in primaries:
            primaries.append(first)
    failing = [n for n in primaries if not checks[n]["ok"] and not checks[n].get("rateLimited")]
    return {
        "status": "ok",
        "redditReadable": readable,
        "detail": detail,
        "servedBy": source,
        # A first layer is failing (not just out of its request window for a few minutes): a fallback carries reads.
        "onFallback": bool(readable and failing),
        "fallbackFor": failing,
        "layerChecks": checks,
        **reddit_client.status(),
    }


_PROBE_PATHS = {
    "listing": lambda q: (f"/r/{q['sub']}/{q.get('sort') or 'new'}.json",
                          {k: q[k] for k in ("limit", "after", "t") if q.get(k)}),
    "search": lambda q: (f"/r/{q['sub']}/search.json" if q.get("sub") else "/search.json",
                         {**{k: q[k] for k in ("q", "sort", "t", "limit") if q.get(k)},
                          **({"restrict_sr": "1"} if q.get("sub") else {})}),
    "thread": lambda q: (f"/comments/{q['id']}.json", {k: q[k] for k in ("sort", "limit", "depth") if q.get(k)}),
    "by_id": lambda q: (f"/by_id/{q['ids']}.json", {}),
    "about": lambda q: (f"/r/{q['sub']}/about.json", {}),
}


@app.get("/probe")
async def probe(request: Request):
    """One read through ONE layer, no cache and no fallback, for checking a layer from this instance (key required):
    /probe?layer=graphql&what=listing&sub=SaaS&sort=new&limit=25[&after=t3_x]
    /probe?layer=web&what=search&q=crm&sort=new&t=month&limit=25[&sub=SaaS]
    /probe?layer=graphql&what=thread&id=abc123   /probe?layer=graphql&what=by_id&ids=t3_a,t3_b
    /probe?layer=graphql&what=about&sub=SaaS     add &raw=1 for GraphQL's own answers (to save as test fixtures).
    GraphQL experiments: &tls=<curl_cffi profile> &http2=1 &token=loid|web|session run the read on a throwaway reader."""
    q = dict(request.query_params)
    layer, what = q.get("layer", ""), q.get("what", "")
    if layer not in ("graphql", "web", "old", "json", "official") or what not in _PROBE_PATHS:
        raise HTTPException(400, "layer: graphql|web|old|json|official; what: listing|search|thread|by_id|about")
    try:
        path, params = _PROBE_PATHS[what](q)
    except KeyError as exc:
        raise HTTPException(400, f"missing parameter {exc}")
    variant = {k: q[k] for k in ("tls", "http2", "token") if q.get(k)}
    if variant.get("token") not in (None, "loid", "web", "session"):
        raise HTTPException(400, "token: loid|web|session")
    return await reddit_client.probe(layer, what, path, params, raw=q.get("raw") in ("1", "true"), variant=variant or None)


@app.get("/r/{subreddit}/{sort}")
async def subreddit_listing(
    subreddit: str,
    sort: str = "hot",
    limit: int = Query(25, ge=1, le=100),
    after: Optional[str] = None,
    t: Optional[str] = Query(
        None,
        description="time filter for top/controversial: hour/day/week/month/year/all",
    ),
):
    if sort not in {"hot", "new", "top", "rising", "controversial"}:
        raise HTTPException(400, "sort must be one of hot/new/top/rising/controversial")
    params = {"limit": limit}
    if after:
        params["after"] = after
    if t:
        params["t"] = t
    return await _fetch(f"/r/{subreddit}/{sort}", params)


@app.get("/r/{subreddit}/about")
async def subreddit_about(subreddit: str):
    return await _fetch(f"/r/{subreddit}/about")


@app.get("/r/{subreddit}/comments/{post_id}")
async def post_with_comments(subreddit: str, post_id: str, sort: str = "confidence"):
    return await _fetch(f"/r/{subreddit}/comments/{post_id}", {"sort": sort})


@app.get("/comments/{post_id}")
async def post_with_comments_short(post_id: str, sort: str = "confidence"):
    return await _fetch(f"/comments/{post_id}", {"sort": sort})


@app.get("/user/{username}/about")
async def user_about(username: str):
    return await _fetch(f"/user/{username}/about")


@app.get("/user/{username}/{sort}")
async def user_listing(
    username: str,
    sort: str = "overview",
    limit: int = Query(25, ge=1, le=100),
    after: Optional[str] = None,
):
    if sort not in {"overview", "submitted", "comments", "upvoted", "gilded"}:
        raise HTTPException(400, "unsupported sort for user listing")
    params = {"limit": limit}
    if after:
        params["after"] = after
    return await _fetch(f"/user/{username}/{sort}", params)


@app.get("/search")
async def search(
    q: str,
    subreddit: Optional[str] = None,
    sort: str = "relevance",
    t: Optional[str] = Query(
        None,
        description="time filter: hour/day/week/month/year/all",
    ),
    limit: int = Query(25, ge=1, le=100),
):
    if sort not in {"relevance", "hot", "top", "new", "comments"}:
        raise HTTPException(400, "sort must be one of relevance/hot/top/new/comments")
    if t and t not in {"hour", "day", "week", "month", "year", "all"}:
        raise HTTPException(400, "t must be one of hour/day/week/month/year/all")
    params = {"q": q, "sort": sort, "limit": limit}
    if t:
        params["t"] = t
    path = f"/r/{subreddit}/search" if subreddit else "/search"
    if subreddit:
        params["restrict_sr"] = 1
    return await _fetch(path, params)


@app.get("/best")
async def best(limit: int = Query(25, ge=1, le=100), after: Optional[str] = None):
    params = {"limit": limit}
    if after:
        params["after"] = after
    return await _fetch("/best", params)


@app.get("/raw/{path:path}")
async def raw_passthrough(path: str, request: Request):
    """Escape hatch: hit any reddit.com JSON path through the same fallback
    chain, forwarding along whatever query params were given, e.g.
    /raw/r/python/top?t=week"""
    return await _fetch(f"/{path}", dict(request.query_params))
