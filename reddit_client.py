"""
RedditClient -- an approximate reimplementation of how Redlib talks to Reddit.

Flow, in priority order, matching what redlib-org/redlib documents about
itself (README "Built with" section + the maintainer's public write-up on
fixing Libreddit's rate-limit problems):

1. OAuth "installed_client" token spoofing
   POST to /api/v1/access_token with
     grant_type=https://oauth.reddit.com/grants/installed_client
   plus a random per-process device_id, authenticated with HTTP Basic auth
   using a public Android client_id and a blank secret. This is the same
   anonymous/logged-out flow the real Reddit Android app uses, so Reddit
   treats it like real app traffic (and applies the app's much higher rate
   limit) instead of throttling it like a generic script.

2. Authenticated requests to oauth.reddit.com
   Every call carries `Authorization: Bearer <token>` plus an Android-shaped
   User-Agent, mimicking the real app's headers.

3. Token refresh
   Cached in memory and refreshed ~24h, matching the official app's cadence,
   instead of re-authenticating on every request.

4. Fallbacks, attempted in order whenever a tier is exhausted:
   a. Retry the same tier with exponential backoff on 429 / 5xx
      (soft rate limit or transient server error)
   b. Force-refresh the token once on 401/403 (token expired/revoked early)
   c. Rotate to the next client_id in the pool if the current one keeps
      getting rejected at the token endpoint itself
   d. Drop OAuth entirely and hit the public, unauthenticated *.json
      endpoint on www.reddit.com (no token, no app-tier rate limit boost,
      but still works for public subreddits/posts/users)
   e. If www.reddit.com is also failing, try old.reddit.com/*.json
   f. If every live tier fails, serve the last good cached response for
      that exact request if it isn't too stale, rather than erroring out
"""

import asyncio
import json
import os
import re
import random
import time
import uuid
from typing import Any, Optional

from curl_cffi import requests as cffi
from curl_cffi.requests.exceptions import RequestException

import config
import layers
import reddit_gql
import reddit_old
import reddit_web
from cache import TTLCache
from gql_reader import GraphQLError, GraphQLReader


def comments_transport_path(path: str) -> str:
    """Encode one separator in a comments route, as Redlib does (src/client.rs, comments_transport_path): Reddit blocks
    literal anonymous comments routes, so "/r/sub/comments/id" goes out as "/r/sub%2Fcomments/id" and "/comments/id" as
    "/comments%2Fid". Every other path is unchanged."""
    if path.startswith("/comments/"):
        separator = len("/comments")
    elif path.startswith("/r/"):
        subreddit, _, rest = path[3:].partition("/")
        if not subreddit or not rest.startswith("comments/"):
            return path
        separator = 3 + len(subreddit)
    else:
        return path
    post_id = path[separator + 1:].split("/")[0] if path.startswith("/comments/") else path[separator + 1:].split("/")[1]
    if not post_id or post_id == ".json":
        return path
    return f"{path[:separator]}%2F{path[separator + 1:]}"


class RedditAPIError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class _Token:
    __slots__ = ("value", "expires_at", "client_id", "flow")

    def __init__(self, value: str, expires_in: int, client_id: str, flow: str = "installed_client"):
        self.value = value
        self.flow = flow
        self.expires_at = time.monotonic() + expires_in
        self.client_id = client_id

    @property
    def is_fresh(self) -> bool:
        return time.monotonic() < (self.expires_at - config.TOKEN_SAFETY_MARGIN)


_WINDOWS = {"hour": 3600, "day": 86400, "week": 7 * 86400, "month": 31 * 86400, "year": 366 * 86400}


def _window_start(t: Any) -> Optional[float]:
    """The oldest created_utc a search's time window `t` allows (a little generous), or None for all time."""
    seconds = _WINDOWS.get(str(t or "").lower())
    return time.time() - seconds if seconds else None


def _is_comments_path(path: str) -> bool:
    """Reddit refuses anonymous comments reads on their own while listings and search work, so a refused comments read
    says nothing about this instance being blocked."""
    return "/comments/" in path or path.startswith("/comments")


class RedditClient:
    def __init__(self) -> None:
        self._started = time.monotonic()
        self._token_lock = asyncio.Lock()
        self._client_id_index = 0
        self._cache = TTLCache()
        # Listing/search/about reads refused on the oauth tier in a row (each after a fresh identity); see _self_heal.
        self._refused_in_a_row = 0
        self._exit_scheduled = False
        self._web_remaining: Optional[str] = None  # x-ratelimit-remaining of the last web page load
        self._on_spare = False  # survives identity resets: the main session stays logged out
        self._gql = GraphQLReader()
        # One budget per site: old.reddit and the new site may report separate windows for the account.
        self._web_budgets = {"www": layers.Budget(floor=config.WEB_BUDGET_FLOOR), "old": layers.Budget(floor=config.WEB_BUDGET_FLOOR)}
        self._breakers: dict[tuple[str, str], layers.Breaker] = {}
        self._served: dict[str, int] = {}  # reads served per layer since start (x-redapi-source values)
        self._page_loads: dict[str, int] = {}  # page loads per host since start
        # The page layers (web, old) have their own connection: an identity reset on the JSON tiers (which happens on
        # every refused oauth read) must not swap or close the connection a page read is using.
        self._web_http = cffi.AsyncSession(
            impersonate=random.choice(config.TLS_IMPERSONATE),
            timeout=config.REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        self._new_identity()

    def _new_identity(self) -> None:
        """A fresh device: browser TLS profile, connection pool, app headers, device id and token. Reddit's edge
        ("blocked by network security") rejects clients by their TLS fingerprint, so requests go out with a real
        browser's handshake, as Redlib does with wreq's emulation profiles."""
        self._http = cffi.AsyncSession(
            impersonate=random.choice(config.TLS_IMPERSONATE),
            timeout=config.REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        self._token: Optional[_Token] = None
        # Session headers Reddit returns with a loid token; sent back on every authenticated read.
        self._session_headers: dict[str, str] = {}
        self._app_headers = config.android_app_headers()
        self._device_id = str(uuid.uuid4())

    async def _reset_identity(self) -> None:
        """A new identity for the JSON tiers. The old connection is closed a minute later, not now: reads running in
        parallel may still be using it (closing it under them broke them, 2026-12-21)."""
        old = self._http
        self._new_identity()

        async def close_later() -> None:
            await asyncio.sleep(60)
            try:
                await old.close()
            except Exception:  # an already broken session must not matter
                pass

        asyncio.get_running_loop().create_task(close_later())

    def _self_heal(self) -> None:
        """2026-10-31: one instance was refused on every read all morning while the same code read fine from elsewhere and
        from a fresh instance. When listing/search reads keep being refused even with a fresh identity, exit so Render
        starts a new instance. Never in the first minutes after a start, so a real outage can't become a crash loop."""
        if self._exit_scheduled or self._refused_in_a_row < config.REFUSALS_BEFORE_RESTART:
            return
        if time.monotonic() - self._started < config.MIN_UPTIME_BEFORE_RESTART:
            return
        self._exit_scheduled = True
        print(f"redapi: {self._refused_in_a_row} reads refused in a row with fresh identities; restarting", flush=True)
        asyncio.get_running_loop().call_later(2, os._exit, 3)

    async def aclose(self) -> None:
        await self._http.close()
        await self._web_http.close()
        await self._gql.aclose()

    def status(self) -> dict:
        """What /health?deep=1 reports: no secrets, only whether reads are being refused."""
        token = self._token
        return {
            "refusedInARow": self._refused_in_a_row,
            "tokenFlow": token.flow if token else None,
            "sessionConfigured": bool(config.REDDIT_SESSION_COOKIE),
            "session": "spare" if self._on_spare else "main",
            "spareConfigured": bool(config.REDDIT_SESSION_COOKIE_SPARE),
            "webRateRemaining": self._web_remaining,
            "uptimeSeconds": int(time.monotonic() - self._started),
            "layers": config.LAYERS,
            "layersByKind": config.LAYERS_BY_KIND,
            "breakers": {f"{layer}:{kind}": b.state() for (layer, kind), b in sorted(self._breakers.items())},
            "budgets": {"graphql": self._gql.budget.state(), "web": self._web_budgets["www"].state(),
                        "old": self._web_budgets["old"].state()},
            "served": dict(self._served),
            "pageLoads": dict(self._page_loads),
        }

    # ---------------------------------------------------------------- token

    def _current_client_id(self) -> str:
        return config.ANDROID_CLIENT_IDS[self._client_id_index % len(config.ANDROID_CLIENT_IDS)]

    def _rotate_client_id(self) -> None:
        self._client_id_index += 1

    async def _fetch_token(self, client_id: str) -> _Token:
        """A logged-in app token from the session cookie when one is configured; otherwise (or if that fails) the
        logged-out token the way Redlib gets it: the Android app's loid endpoint, then the older installed_client grant."""
        if config.REDDIT_SESSION_COOKIE:
            try:
                return await self._fetch_session_token(client_id)
            except (RedditAPIError, RequestException, ValueError, KeyError) as exc:
                print(f"redapi: session token failed ({type(exc).__name__}: {str(exc)[:80]}); logged-out token", flush=True)
        try:
            return await self._fetch_loid_token(client_id)
        except (RedditAPIError, RequestException, ValueError, KeyError):
            return await self._fetch_installed_client_token(client_id)

    async def _fetch_session_token(self, client_id: str) -> _Token:
        resp = await self._http.post(
            config.SESSION_TOKEN_URL,
            headers={**self._app_headers, "Cookie": f"reddit_session={config.REDDIT_SESSION_COOKIE}"},
            auth=(client_id, ""),
            data=json.dumps({"scopes": ["*", "email", "pii"]}),
        )
        if resp.status_code != 200:
            raise RedditAPIError(f"session token request failed ({resp.status_code})", status_code=resp.status_code)
        payload = resp.json()
        self._session_headers = {
            name: resp.headers[name] for name in ("x-reddit-loid", "x-reddit-session") if resp.headers.get(name)
        }
        return _Token(
            value=payload["access_token"],
            expires_in=payload.get("expires_in", config.TOKEN_LIFETIME_SECONDS),
            client_id=client_id,
            flow="session",
        )

    async def _fetch_loid_token(self, client_id: str) -> _Token:
        resp = await self._http.post(
            config.LOID_TOKEN_URL,
            headers=self._app_headers,
            auth=(client_id, ""),
            data=json.dumps({"scopes": ["*", "email", "pii"]}),
        )
        if resp.status_code != 200:
            raise RedditAPIError(f"loid token request failed ({resp.status_code})", status_code=resp.status_code)
        payload = resp.json()
        self._session_headers = {
            name: resp.headers[name] for name in ("x-reddit-loid", "x-reddit-session") if resp.headers.get(name)
        }
        return _Token(
            value=payload["access_token"],
            expires_in=payload.get("expires_in", config.TOKEN_LIFETIME_SECONDS),
            client_id=client_id,
            flow="loid",
        )

    async def _fetch_installed_client_token(self, client_id: str) -> _Token:
        """Anonymous 'installed_client' grant -- the flow the official
        Android app used for logged-out browsing. No username/password."""
        self._session_headers = {}
        headers = {
            "User-Agent": config.random_android_user_agent(),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {
            "grant_type": "https://oauth.reddit.com/grants/installed_client",
            "device_id": self._device_id,
        }
        resp = await self._http.post(
            config.OAUTH_TOKEN_URL,
            data=data,
            headers=headers,
            auth=(client_id, ""),  # public client id, blank secret
        )
        if resp.status_code != 200:
            raise RedditAPIError(
                f"token request failed ({resp.status_code}): {resp.text[:200]}",
                status_code=resp.status_code,
            )
        payload = resp.json()
        return _Token(
            value=payload["access_token"],
            expires_in=payload.get("expires_in", config.TOKEN_LIFETIME_SECONDS),
            client_id=client_id,
        )

    async def _get_token(self, force_refresh: bool = False) -> _Token:
        async with self._token_lock:
            if self._token and self._token.is_fresh and not force_refresh:
                return self._token

            last_error: Optional[Exception] = None
            for _ in range(len(config.ANDROID_CLIENT_IDS)):
                client_id = self._current_client_id()
                try:
                    self._token = await self._fetch_token(client_id)
                    return self._token
                except (RedditAPIError, RequestException) as exc:
                    last_error = exc
                    self._rotate_client_id()  # this id looks burnt, try next
            raise RedditAPIError(f"all OAuth client ids failed: {last_error}")

    # ------------------------------------------------------------- requests

    async def _request_oauth(self, path: str, params: dict) -> cffi.Response:
        token = await self._get_token()
        headers = {
            **self._app_headers,
            **self._session_headers,
            "Authorization": f"Bearer {token.value}",
        }
        headers.pop("Content-Type", None)
        url = f"{config.FALLBACK_TIERS[0]['base']}{comments_transport_path(path)}"
        resp = await self._http.get(url, params=params, headers=headers)
        if resp.status_code in (401, 403):
            # token likely expired/revoked early -- refresh once and retry
            token = await self._get_token(force_refresh=True)
            headers.update(self._session_headers)
            headers["Authorization"] = f"Bearer {token.value}"
            resp = await self._http.get(url, params=params, headers=headers)
        return resp

    async def _request_public_json(self, base: str, path: str, params: dict) -> cffi.Response:
        url = f"{base}{path}"
        if config.REDDIT_SESSION_COOKIE:
            # Signed in as a browser: keep the TLS profile's own User-Agent (a mismatched one is refused) and send
            # the session cookie. Reddit answers about/rules and comments this way; listings and search stay refused.
            return await self._http.get(url, params=params, cookies={"reddit_session": config.REDDIT_SESSION_COOKIE})
        headers = {"User-Agent": random.choice(config.DESKTOP_USER_AGENTS)}
        return await self._http.get(url, params=params, headers=headers)

    async def _request_tier(self, tier: dict, path: str, params: dict) -> cffi.Response:
        if tier["auth"]:
            return await self._request_oauth(path, params)
        return await self._request_public_json(tier["base"], path, params)

    async def get(self, path: str, params: Optional[dict] = None) -> Any:
        """Fetch a Reddit JSON resource by path, e.g. '/r/python/hot', through the reading layers. Returns parsed JSON."""
        data, _source = await self.get_with_source(path, params)
        return data

    def _breaker(self, layer: str, kind: str) -> layers.Breaker:
        key = (layer, kind)
        if key not in self._breakers:
            self._breakers[key] = layers.Breaker(config.BREAKER_THRESHOLD, config.BREAKER_COOLDOWN)
        return self._breakers[key]

    def _source_name(self, layer: str) -> str:
        return f"{layer}-spare" if layer in ("web", "old") and self._on_spare else layer

    async def get_with_source(self, path: str, params: Optional[dict] = None) -> tuple[Any, str]:
        """(data, source): the read through the layers for its kind (layers.layer_order), in order.

        - A layer whose breaker is open is skipped (tried again at the end if nothing else answered).
        - An answer is checked (layers.check): a malformed one counts as that layer's failure and the next layer is
          asked; an empty one or a 404 is kept and the next layer is asked too. If a later layer has the posts, the
          layer that said empty/missing counts a failure; if every layer agrees, that answer is returned.
        - Nothing at all: the last good answer for the same request (up to CACHE_STALE_MAX_SECONDS old), then an error
          naming each layer's failure.
        `source` is the layer that served it (web-spare when the spare session did), with "+cache" for a fresh cache hit
        and "stale-cache" for the last resort."""
        params = dict(params or {})
        if not path.endswith(".json"):
            path = f"{path}.json"
        cache_key = f"{path}?{sorted(params.items())}"
        cached = self._cache.get_fresh(cache_key, config.CACHE_TTL_SECONDS)
        if cached is not None:
            data, source = cached
            return data, f"{source}+cache"

        kind = layers.classify(path)
        order = layers.layer_order(kind, config.LAYERS_BY_KIND.get(kind, config.LAYERS), bool(config.REDDIT_SESSION_COOKIE))
        trail: list[str] = []
        soft: Optional[tuple[str, Any, Optional[RedditAPIError]]] = None  # first empty/404 answer: (layer, data, error)
        soft_layers: list[str] = []
        statuses: list[int] = []
        skipped: list[str] = []

        async def attempt(layer: str) -> Optional[tuple[Any, str]]:
            nonlocal soft
            breaker = self._breaker(layer, kind)
            try:
                data = await self._read_layer(layer, kind, path, params)
            except RedditAPIError as exc:
                if exc.status_code == 501:  # this layer has no way to do this read (e.g. old: focused comments)
                    trail.append(f"{layer}:n/a")
                    return None
                if exc.status_code == 404:
                    trail.append(f"{layer}:404")
                    soft_layers.append(layer)
                    if soft is None:
                        soft = (layer, None, exc)
                    return None
                statuses.append(exc.status_code)
                if exc.status_code != 429:  # out of its window isn't broken: the budget already keeps it out until reset
                    breaker.failure(str(exc))
                trail.append(f"{layer}:{str(exc)[:110]}")
                return None
            verdict, reason = layers.check(kind, data)
            if verdict == "bad":
                breaker.failure(f"bad answer: {reason}")
                trail.append(f"{layer}:bad answer ({reason})")
                statuses.append(502)
                return None
            if verdict == "empty":
                trail.append(f"{layer}:empty ({reason})")
                soft_layers.append(layer)
                if soft is None:
                    soft = (layer, data, None)
                return None
            breaker.success()
            for other in soft_layers:  # it said empty/missing, this layer has the posts
                self._breaker(other, kind).failure(f"said empty/missing where {layer} had an answer")
            return data, self._source_name(layer)

        for layer in order:
            if not self._breaker(layer, kind).allow():
                skipped.append(layer)
                continue
            found = await attempt(layer)
            if found:
                return self._served_answer(kind, cache_key, *found)
        for layer in skipped:  # nothing else answered: try the skipped layers once before giving up
            found = await attempt(layer)
            if found:
                return self._served_answer(kind, cache_key, *found)

        if soft is not None:
            layer, data, error = soft
            for name in soft_layers:  # every layer that answered agrees: it really is empty/missing
                self._breaker(name, kind).success()
            if kind in ("listing", "search"):
                self._refused_in_a_row = 0
            if error is not None:
                raise error
            return self._served_answer(kind, cache_key, data, self._source_name(layer))

        if kind in ("listing", "search") and statuses and all(code == 403 for code in statuses):
            self._refused_in_a_row += 1
            self._self_heal()
        stale = self._cache.get_stale(cache_key, config.CACHE_STALE_BY_KIND.get(kind, config.CACHE_STALE_MAX_SECONDS))
        if stale is not None:
            self._served["stale-cache"] = self._served.get("stale-cache", 0) + 1
            return stale[0], "stale-cache"
        detail = " | ".join(trail) or (f"no layer serves {kind} reads" if not order else "every layer skipped")
        status = 429 if statuses and all(code == 429 for code in statuses) else (statuses[-1] if statuses else 502)
        raise RedditAPIError(f"all layers failed: {detail}"[:900], status_code=status)

    def _served_answer(self, kind: str, cache_key: str, data: Any, source: str) -> tuple[Any, str]:
        if kind in ("listing", "search"):
            self._refused_in_a_row = 0
        self._cache.set(cache_key, (data, source))
        self._served[source] = self._served.get(source, 0) + 1
        return data, source

    async def _read_layer(self, layer: str, kind: str, path: str, params: dict, raw: Optional[list] = None) -> Any:
        """One read through one layer, no fallback. Raises RedditAPIError (404 = Reddit says it doesn't exist)."""
        if layer == "graphql":
            try:
                return await self._graphql_read(kind, path, params, raw)
            except GraphQLError as exc:
                if exc.code == "hash-outdated":
                    print(f"redapi: {exc}", flush=True)
                raise RedditAPIError(str(exc), status_code=exc.status_code) from None
        if layer == "web":
            if not config.REDDIT_SESSION_COOKIE:
                raise RedditAPIError("web: no session cookie configured", status_code=503)
            data = await self._web_route(path, params, reddit_gql.parse_thread_path(path))
            if data is None:
                raise RedditAPIError(f"web: no page for {kind} reads", status_code=501)
            return data
        if layer == "json":
            return await self._get_chain(path, params, counts=kind in ("listing", "search", "about"))
        if layer == "official":
            return await self._official_get(path, params)
        if layer == "old":
            return await self._old_read(kind, path, params, raw)
        raise RedditAPIError(f"unknown layer {layer}", status_code=500)

    # ------------------------------------------------------------ old.reddit.com pages

    async def _old_read(self, kind: str, path: str, params: dict, raw: Optional[list]) -> Any:
        """A read from old.reddit.com pages, signed in with the web layer's session (same account, same page-load
        window), parsed by reddit_old. Its markup is old and stable and different from the new site's."""
        if not config.REDDIT_SESSION_COOKIE:
            raise RedditAPIError("old: no session cookie configured", status_code=503)
        budget = self._web_budgets["old"]
        if kind not in ("search", "thread") and budget.remaining is not None and not budget.exhausted() and budget.resets_in() \
                and budget.remaining < config.OLD_SEARCH_RESERVE:
            raise RedditAPIError(f"old: last {int(budget.remaining)} page loads kept for searches and threads "
                                 f"(resets in {budget.resets_in()} s)", status_code=429)

        async def page(url: str, query: dict) -> str:
            text = await self._web_get(url, query)
            if raw is not None:
                raw.append({"url": url, "query": query, "length": len(text), "html": text[:600_000]})
            return text

        if kind == "listing":
            sub, sort = reddit_gql.parse_listing_path(path)
            return await self._old_listing(sub, sort, params, page)
        if kind == "search":
            return await self._old_search(path, params, page)
        if kind == "thread":
            thread = reddit_gql.parse_thread_path(path)
            if thread["comment_id"]:
                raise RedditAPIError("old: focused comment threads are read by the other layers", status_code=501)
            text = await page(*reddit_old.thread_url(thread["post_id"], params, config.OLD_THREAD_COMMENTS))
            data = reddit_old.thread(text, thread["post_id"])
            if data is None:
                raise RedditAPIError(f"old: post {thread['post_id']} not found", status_code=404)
            if str(params.get("raw_json", "")) != "1":
                reddit_gql.escape_bodies(data[1])
            return data
        if kind == "by_id":
            names = [n for n in path[len("/by_id/"):].removesuffix(".json").split(",") if n.startswith("t3_")]
            found = await self._old_posts([n[3:] for n in names[: config.WEB_MAX_BY_ID]], page)
            return reddit_old.listing([found[n[3:]] for n in names if n[3:] in found], None)
        raise RedditAPIError(f"old: no page for {kind} reads", status_code=501)

    async def _old_posts(self, post_ids: list[str], page) -> dict[str, dict]:
        """Posts (with text and flags) from their thread pages with one comment each, WEB_CONCURRENCY at a time;
        missing posts are left out."""
        gate = asyncio.Semaphore(config.WEB_CONCURRENCY)

        async def one(post_id: str) -> Optional[dict]:
            async with gate:
                try:
                    text = await page(*reddit_old.thread_url(post_id, {}, 1))
                except RedditAPIError as exc:
                    if exc.status_code == 404:
                        return None
                    raise
            return next((p for p in reddit_old.posts(text) if p["id"] == post_id), None)

        results = await asyncio.gather(*(one(i) for i in post_ids))
        return {p["id"]: p for p in results if p}

    async def _old_listing(self, sub: str, sort: str, params: dict, page) -> Any:
        """The listing page (which posts, in order, with locked/pinned flags) plus the subreddit search that returns
        the same posts with their text. A self post the search didn't have (its index lags a little) is read from its
        thread page, up to OLD_MAX_TEXT_FILLS; any left over keep an empty text."""
        listing_text = await page(*reddit_old.listing_url(sub, sort, params))
        found = reddit_old.posts(listing_text)
        texts: dict[str, dict] = {}
        search = reddit_old.listing_text_url(sub, sort, params)
        if found and search is not None:
            try:
                texts = {p["id"]: p for p in reddit_old.search_posts(await page(*search))}
            except RedditAPIError as exc:
                if exc.status_code == 429:
                    raise
        missing = [p["id"] for p in found if p.get("is_self") and p["id"] not in texts][: config.OLD_MAX_TEXT_FILLS]
        if missing:
            filled = await self._old_posts(missing, page)
            texts.update(filled)
        for p in found:
            other = texts.get(p["id"])
            if other and not p.get("selftext"):
                p["selftext"] = other.get("selftext") or ""
        limit = max(1, min(int(params.get("limit") or 25), 100))
        found = found[:limit]
        after = reddit_old.next_after(listing_text) if len(found) >= limit else None
        return reddit_old.listing(found, after or (found[-1]["name"] if len(found) >= limit else None))

    async def _old_search(self, path: str, params: dict, page) -> Any:
        """Search result pages (up to 100 results each, with text), up to OLD_MAX_SEARCH_PAGES, until `limit`."""
        scoped = path.startswith("/r/") and str(params.get("restrict_sr", "")).lower() in ("1", "true", "on")
        subreddit = path.split("/")[2] if scoped else None
        limit = max(1, min(int(params.get("limit") or 25), 100))
        collected: list[dict] = []
        seen: set[str] = set()
        after = params.get("after")
        for _ in range(config.OLD_MAX_SEARCH_PAGES):
            text = await page(*reddit_old.search_url(params, subreddit, after, limit - len(collected)))
            fresh = [p for p in reddit_old.search_posts(text) if p["name"] not in seen]
            for p in fresh:
                seen.add(p["name"])
            collected.extend(fresh)
            after = reddit_old.next_after(text)
            if len(collected) >= limit or not after or not fresh:
                break
        return reddit_old.listing(collected[:limit], None)

    async def _graphql_read(self, kind: str, path: str, params: dict, raw: Optional[list]) -> Any:
        if kind == "listing":
            sub, sort = reddit_gql.parse_listing_path(path)
            return await self._gql.listing(sub, sort, params, raw)
        if kind == "search":
            return await self._gql.search(path, params, raw)
        if kind == "thread":
            thread = reddit_gql.parse_thread_path(path)
            return await self._gql.thread(thread["post_id"], thread["comment_id"], params, raw)
        if kind == "by_id":
            names = path[len("/by_id/"):].removesuffix(".json").split(",")
            return await self._gql.by_id(names, raw)
        if kind == "about":
            return await self._gql.about(path.split("/")[2], raw)
        raise GraphQLError(f"graphql: no query for {kind} reads", "error", 501)

    async def _official_get(self, path: str, params: dict) -> Any:
        """The official-API Worker (RedApi-compatible) through its /raw route, with RedApi's own key."""
        if not config.OFFICIAL_API_URL:
            raise RedditAPIError("official: OFFICIAL_API_URL not set", status_code=503)
        key = os.environ.get("REDAPI_KEY", "")
        try:
            resp = await self._http.get(f"{config.OFFICIAL_API_URL}/raw{path}", params=params,
                                        headers={"x-api-key": key, "Accept": "application/json"})
        except RequestException as exc:
            raise RedditAPIError(f"official: transport {type(exc).__name__}") from None
        if resp.status_code == 200:
            try:
                return resp.json()
            except ValueError:
                raise RedditAPIError("official: 200 non-JSON") from None
        detail = " ".join((resp.text or "")[:120].split())
        raise RedditAPIError(f"official: {resp.status_code} {detail}".strip(), status_code=resp.status_code)

    async def probe(self, layer: str, kind: str, path: str, params: dict, raw: bool = False,
                    variant: Optional[dict] = None) -> dict:
        """One read through one layer, no cache, no breaker, no fallback: what /probe and /health?deep=1 report.
        `variant` (GraphQL only: tls profile, http2, token flow) runs the read on a throwaway reader with those
        settings, to find out what Reddit accepts from this instance."""
        captured: Optional[list] = [] if raw else None
        started = time.monotonic()
        loads_before = dict(self._page_loads)
        out: dict[str, Any] = {"layer": layer, "kind": kind, "path": path}
        reader = None
        if layer == "graphql" and variant:
            try:
                reader = GraphQLReader(profile=variant.get("tls") or None, http2=bool(variant.get("http2")),
                                       token_flow=variant.get("token") or "loid")
            except Exception as exc:  # an unknown TLS profile
                return {**out, "ok": False, "verdict": "error", "error": f"variant: {type(exc).__name__}: {exc}"[:200]}
            out["variant"] = {"tls": reader.profile, "http2": bool(variant.get("http2")), "token": reader.token_flow}
        try:
            if reader is not None:
                saved, self._gql = self._gql, reader
                try:
                    data = await self._read_layer(layer, kind, path, dict(params), captured)
                finally:
                    self._gql = saved
                    await reader.aclose()
            else:
                data = await self._read_layer(layer, kind, path, dict(params), captured)
            verdict, reason = layers.check(kind, data)
            out.update(ok=verdict == "ok", verdict=verdict, reason=reason or None, data=data)
        except RedditAPIError as exc:
            out.update(ok=False, verdict="error", status=exc.status_code, error=str(exc)[:300])
            if exc.status_code == 429:
                out["rateLimited"] = True
        out["ms"] = int((time.monotonic() - started) * 1000)
        out["pageLoads"] = {h: n - loads_before.get(h, 0) for h, n in self._page_loads.items() if n != loads_before.get(h, 0)}
        out["budgetsAfter"] = {"www": self._web_budgets["www"].state(), "old": self._web_budgets["old"].state()}
        if raw:
            out["raw"] = captured
        return out

    # ------------------------------------------------------------ web pages

    async def _web_get(self, url: str, params: Optional[dict] = None) -> str:
        """One signed-in page load. Raises RedditAPIError with the status (403 for the block page, 404 for a missing
        page). A 429 waits for Retry-After once. Logs when the account's window runs low; at WEB_BUDGET_FLOOR left it
        stops (429) so the next layer reads instead of running the account into Reddit's limit."""
        site = "old" if url.startswith("https://old.reddit.com") else "www"
        budget = self._web_budgets[site]
        if budget.exhausted():
            raise RedditAPIError(f"{'old' if site == 'old' else 'web'}: page-load budget used up (resets in {budget.resets_in()} s)",
                                 status_code=429)
        wait = budget.wait_seconds()
        if wait:
            await asyncio.sleep(wait)
        for attempt in range(2):
            try:
                # Redirects are followed (a post URL without its slug redirects to the full one); a login page means
                # the session is gone.
                resp = await self._web_http.get(url, params=params or {}, allow_redirects=True, max_redirects=3,
                                            cookies={"reddit_session": config.REDDIT_SESSION_COOKIE})
            except RequestException as exc:
                if attempt == 0:
                    await asyncio.sleep(config.BACKOFF_BASE_SECONDS)
                    continue
                raise RedditAPIError(f"web: transport {type(exc).__name__}") from None
            self._page_loads[url.split("/")[2]] = self._page_loads.get(url.split("/")[2], 0) + 1
            remaining = resp.headers.get("x-ratelimit-remaining")
            self._web_remaining = remaining
            budget.update(resp.headers)
            try:
                if remaining is not None and float(remaining) < 20:
                    print(f"redapi: web window low ({remaining} left, resets in {resp.headers.get('x-ratelimit-reset')} s)", flush=True)
            except ValueError:
                pass
            if resp.status_code == 429 and attempt == 0:
                await asyncio.sleep(min(float(resp.headers.get("retry-after") or 5), 30))
                continue
            text = resp.text or ""
            login = "/login" in str(getattr(resp, "url", "") or "") or (
                resp.status_code in (301, 302, 303, 307, 308) and "login" in resp.headers.get("location", ""))
            if login and attempt == 0 and self._switch_to_spare():
                continue
            if "/login" in str(getattr(resp, "url", "") or ""):
                raise RedditAPIError("web: login redirect (session expired?)", status_code=403)
            if resp.status_code == 200 and "blocked by network security" not in text.lower():
                return text
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location", "")
                if "login" in location:
                    raise RedditAPIError("web: login redirect (session expired?)", status_code=403)
                raise RedditAPIError(f"web: {resp.status_code} redirect", status_code=404)
            status = resp.status_code if resp.status_code != 200 else 403
            raise RedditAPIError(f"web: {status}" + (" blocked" if status == 403 else ""), status_code=status)
        raise RedditAPIError("web: 429 rate limited", status_code=429)

    def _switch_to_spare(self) -> bool:
        """The main session was logged out: use the spare account's session from now on (once per process)."""
        if self._on_spare or not config.REDDIT_SESSION_COOKIE_SPARE:
            return False
        self._on_spare = True
        config.REDDIT_SESSION_COOKIE = config.REDDIT_SESSION_COOKIE_SPARE
        self._token = None  # the app token was minted from the old session
        self._session_headers = {}
        print("redapi: main session got a login redirect; switched to the spare session", flush=True)
        return True

    async def _web_route(self, path: str, params: dict, thread: Optional[dict]) -> Any:
        """Post reads served from the website, or None for reads it has no page for (about, rules, anything else)."""
        listing = reddit_web.parse_listing_path(path)
        if listing is not None:
            return await self._web_listing(*listing, params)
        if thread is not None:
            return await self._web_thread(thread, params)
        if path.startswith("/by_id/"):
            return await self._web_by_id(path)
        if path in ("/search.json",) or re.match(r"^/r/[A-Za-z0-9_]+/search\.json$", path):
            return await self._web_search(path, params)
        return None

    async def _web_listing(self, subreddit: str, sort: str, params: dict) -> Any:
        """Up to `limit` posts (≤ 100) from "more posts" pages (~24 each), starting after `after`."""
        limit = max(1, min(int(params.get("limit") or 25), 100))
        t = params.get("t")
        after = params.get("after")
        url, query = reddit_web.listing_url(subreddit, sort, t, reddit_web.cursor_for(after) if after else None)
        collected: list[dict] = []
        seen: set[str] = set()
        for _ in range(config.WEB_MAX_PAGES):
            page = await self._web_get(url, query)
            fresh = [p for p in reddit_web.posts(page) if p["name"] not in seen]
            for p in fresh:
                seen.add(p["name"])
            collected.extend(fresh)
            cursor = reddit_web.more_cursor(page)
            if len(collected) >= limit or not cursor or not fresh:
                break
            url, query = reddit_web.listing_url(subreddit, sort, t, cursor)
        collected = collected[:limit]
        next_after = collected[-1]["name"] if len(collected) >= limit else None
        return reddit_web.listing(collected, next_after)

    async def _web_thread(self, thread: dict, params: dict) -> Any:
        post_id, comment_id, sub = thread["post_id"], thread["comment_id"], thread.get("subreddit")
        url = reddit_web.post_url(post_id, comment_id, sub)
        sort = str(params.get("sort") or "")
        query = {"sort": sort} if sort and sort not in ("confidence", "best") else {}
        page = await self._web_get(url, query)
        data = reddit_web.thread(page, post_id)
        if data is None:
            raise RedditAPIError(f"post {post_id} not found", status_code=404)
        return data

    async def _web_posts(self, post_ids: list[str]) -> list[dict]:
        """Post pages for these ids, WEB_CONCURRENCY at a time, in order; missing posts (404) are left out."""
        gate = asyncio.Semaphore(config.WEB_CONCURRENCY)

        async def one(post_id: str) -> Optional[dict]:
            async with gate:
                try:
                    page = await self._web_get(reddit_web.post_url(post_id))
                except RedditAPIError as exc:
                    if exc.status_code == 404:
                        return None
                    raise
            return next((p for p in reddit_web.posts(page) if p["id"] == post_id), None)

        results = await asyncio.gather(*(one(i) for i in post_ids))
        return [p for p in results if p]

    async def _web_by_id(self, path: str) -> Any:
        """/by_id/t3_a,t3_b.json: one post page per id (at most WEB_MAX_BY_ID)."""
        names = [n for n in path[len("/by_id/"):].removesuffix(".json").split(",") if n.startswith("t3_")]
        return reddit_web.listing(await self._web_posts([n[3:] for n in names[: config.WEB_MAX_BY_ID]]), None)

    async def _web_search(self, path: str, params: dict) -> Any:
        """Search results (7 per page, thin) filled in from each result's post page, up to WEB_MAX_SEARCH_POSTS."""
        subreddit = path.split("/")[2] if path.startswith("/r/") else None
        limit = max(1, min(int(params.get("limit") or 25), config.WEB_MAX_SEARCH_POSTS))
        hits: list[dict] = []
        cursor: Optional[str] = None
        for _ in range(config.WEB_MAX_SEARCH_PAGES):
            url, query = reddit_web.search_url(str(params.get("q") or ""), str(params.get("sort") or "relevance"),
                                               params.get("t"), subreddit, cursor)
            page = await self._web_get(url, query)
            fresh = [h for h in reddit_web.search_hits(page) if h["id"] not in {x["id"] for x in hits}]
            hits.extend(h for h in fresh if not h["nsfw"])
            cursor = reddit_web.search_cursor(page)
            if len(hits) >= limit or not cursor or not fresh:
                break
        ids = [h["id"] for h in hits[:limit]]
        cutoff = _window_start(params.get("t"))
        if cutoff is None:
            return reddit_web.listing(await self._web_posts(ids), None)
        # Reddit's search ignores the time window when sorting by new: keep only posts inside it, as old.reddit does.
        # Sorted by new, results are newest first, so stop loading post pages once a batch reaches older posts.
        found: list[dict] = []
        newest_first = str(params.get("sort") or "") == "new"
        for i in range(0, len(ids), config.WEB_CONCURRENCY if newest_first else len(ids) or 1):
            batch = await self._web_posts(ids[i:i + (config.WEB_CONCURRENCY if newest_first else len(ids))])
            found.extend(p for p in batch if (p.get("created_utc") or 0) >= cutoff)
            if newest_first and any((p.get("created_utc") or 0) < cutoff for p in batch):
                break
        return reddit_web.listing(found, None)

    # ------------------------------------------------------- JSON API chain

    async def _get_chain(self, path: str, params: dict, counts: bool) -> Any:
        """One JSON API read through the fallback tiers (the json layer). `counts`: a read refused on the oauth tier
        gets one retry as a brand-new device (listing/search/about reads only; Reddit refuses comments reads on their
        own, which says nothing about this instance)."""

        last_status = 502
        last_detail = "unknown error"
        # One entry per failed attempt, e.g. "oauth(loid):403 blocked by network security", so an outage says which
        # tier failed and how, not just the last fallback's answer.
        trail: list[str] = []

        def note(tier_name: str, resp: Any = None, error: str = "") -> None:
            label = tier_name
            if tier_name == "oauth" and self._token is not None:
                label = f"oauth({self._token.flow})"
            if resp is None:
                trail.append(f"{label}:{error}"[:120])
                return
            snippet = " ".join((resp.text or "")[:200].split())
            if "<" in snippet:  # an HTML block page: keep only its readable words

                snippet = " ".join(re.sub(r"<[^>]*>|\{[^}]*\}", " ", resp.text or "").split())[:80]
            trail.append(f"{label}:{resp.status_code} {snippet[:80]}".strip())

        identity_reset = False
        for tier in config.FALLBACK_TIERS:
            for attempt in range(config.MAX_RETRIES_PER_TIER):
                try:
                    resp = await self._request_tier(tier, path, params)
                except RequestException as exc:
                    last_detail = f"{tier['name']} transport error: {exc}"
                    note(tier["name"], error=f"transport {type(exc).__name__}")
                    await asyncio.sleep(config.BACKOFF_BASE_SECONDS * (2 ** attempt))
                    continue

                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        last_detail = f"{tier['name']} returned non-JSON body"
                        note(tier["name"], resp)
                        break  # don't retry a parse failure, just try next tier
                    return data

                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("retry-after", 0)) or (
                        config.BACKOFF_BASE_SECONDS * (2 ** attempt)
                    )
                    last_status, last_detail = 429, f"{tier['name']} rate limited"
                    note(tier["name"], resp)
                    await asyncio.sleep(retry_after)
                    continue

                if resp.status_code in (401, 403) or 300 <= resp.status_code < 400:
                    # 401/403, or a redirect to the login page: this tier is refused; try the next one.
                    last_status = resp.status_code
                    last_detail = f"{tier['name']} returned {resp.status_code}"
                    note(tier["name"], resp)
                    if tier["auth"] and counts and not identity_reset:
                        # Refused even after a token refresh: try once more as a brand-new device.
                        identity_reset = True
                        await self._reset_identity()
                        continue
                    break  # next tier, retrying here won't help

                if 500 <= resp.status_code < 600:
                    last_status = resp.status_code
                    last_detail = f"{tier['name']} server error {resp.status_code}"
                    note(tier["name"], resp)
                    await asyncio.sleep(config.BACKOFF_BASE_SECONDS * (2 ** attempt))
                    continue

                # any other 4xx (404, etc.) is a real answer -- don't mask it
                raise RedditAPIError(
                    f"{tier['name']} returned {resp.status_code}",
                    status_code=resp.status_code,
                )

        raise RedditAPIError(f"all tiers failed: {' | '.join(trail) or last_detail}", status_code=last_status)


reddit_client = RedditClient()
