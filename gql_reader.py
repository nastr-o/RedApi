"""
The GraphQL layer: reads Reddit through the Android app's GraphQL API (gql-fed.reddit.com) with an anonymous token.

No account and no cookie are ever sent here: the token is the app's logged-out one (the loid endpoint), with its own
TLS session, device headers and request budget, separate from the web layer's signed-in session. When Reddit refuses
the token or the TLS fingerprint, the identity (TLS profile, device, token) is replaced once and the request retried.
The budget follows Reddit's x-ratelimit headers (~550 requests per token per 10 minutes); at the floor the layer gives
way to the next one instead of minting more tokens.

Requests go over HTTP/1.1 (one fork reports HTTP/2 refused on gql-fed; HTTP/1.1 works either way).
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
import uuid
from typing import Any, Optional

from curl_cffi import requests as cffi
from curl_cffi.requests.exceptions import RequestException

import config
import reddit_gql as g
from layers import Budget


class GraphQLError(Exception):
    """A GraphQL read that failed. `code`: refused | rate-limited | hash-outdated | error | transport | not-found."""

    def __init__(self, message: str, code: str, status_code: int = 502):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _snippet(resp: Any) -> str:
    text = re.sub(r"<style.*?</style>|<[^>]*>", " ", getattr(resp, "text", "") or "", flags=re.S)
    return " ".join(text.split())[:80]


class GraphQLReader:
    def __init__(self, profile: Optional[str] = None, http2: bool = False, token_flow: str = "loid") -> None:
        """`profile`, `http2`, `token_flow` ("loid", "web" or "session") are for /probe experiments; the layer uses the
        defaults."""
        self._fixed_profile = profile
        self._http_version = None if http2 else "v1"
        self.token_flow = token_flow
        self.budget = Budget(floor=config.GQL_BUDGET_FLOOR)
        self._lock = asyncio.Lock()
        self._token: Optional[str] = None
        self._token_expires = 0.0
        self._session_headers: dict[str, str] = {}
        self.profile = ""
        self._http: Any = None
        self._new_identity()

    def _new_identity(self) -> None:
        self.profile = self._fixed_profile or random.choice(config.GQL_TLS_IMPERSONATE)
        self._http = cffi.AsyncSession(impersonate=self.profile, timeout=config.REQUEST_TIMEOUT, allow_redirects=False)
        self._headers = config.android_app_headers()
        self._headers["X-Dev-Ad-Id"] = str(uuid.uuid4())
        self._headers["Device-Name"] = random.choice(config.GQL_DEVICE_NAMES)
        self._headers["Accept-Language"] = "en-US"
        self._token = None
        self._session_headers = {}

    async def reset(self) -> None:
        old = self._http
        self._new_identity()
        try:
            await old.close()
        except Exception:  # a broken session must not stop the reset
            pass

    async def aclose(self) -> None:
        try:
            await self._http.close()
        except Exception:
            pass

    # ------------------------------------------------------------ token

    async def _web_token(self) -> str:
        """The website's logged-out token: solve the home page's small JS check, take the token_v2 cookie (no account)."""
        ua = random.choice(config.DESKTOP_USER_AGENTS)
        r1 = await self._http.get("https://www.reddit.com/", headers={"Accept": "text/html", "User-Agent": ua})
        solution = re.search(r'e=>e\+e\)\("([^"]+)"', r1.text or "")
        jsc = re.search(r'name="jsc_token" value="([^"]+)"', r1.text or "")
        if not (solution and jsc):
            tok = r1.cookies.get("token_v2") or self._http.cookies.get("token_v2")
            if tok:
                return tok
            raise GraphQLError(f"graphql: web token: no challenge ({r1.status_code} {_snippet(r1)})", "refused", 403)
        r2 = await self._http.get(
            "https://www.reddit.com/",
            params={"solution": solution.group(1) * 2, "js_challenge": "1", "jsc_token": jsc.group(1), "jsc_orig_r": ""},
            headers={"Accept": "text/html", "Referer": "https://www.reddit.com/", "User-Agent": ua},
        )
        tok = r2.cookies.get("token_v2") or self._http.cookies.get("token_v2")
        if not tok:
            raise GraphQLError(f"graphql: web token: no token_v2 ({r2.status_code})", "refused", 403)
        return tok

    async def _session_token(self) -> str:
        """An app token minted from the throwaway account's session cookie (token flow "session"): signed in, so it
        works where logged-out reads are refused (datacenter addresses), but it spends the account's standing."""
        cookie = config.REDDIT_SESSION_COOKIE
        if not cookie:
            raise GraphQLError("graphql: no session cookie configured", "refused", 503)
        last = ""
        for client_id in config.ANDROID_CLIENT_IDS:
            try:
                resp = await self._http.post(
                    config.SESSION_TOKEN_URL,
                    headers={**self._headers, "Cookie": f"reddit_session={cookie}"},
                    auth=(client_id, ""),
                    data=json.dumps({"scopes": ["*", "email", "pii"]}),
                )
            except RequestException as exc:
                last = f"transport {type(exc).__name__}"
                continue
            if resp.status_code != 200:
                last = f"{resp.status_code} {_snippet(resp)}"
                continue
            try:
                token = resp.json()["access_token"]
            except (ValueError, KeyError, TypeError):
                last = "token answer without access_token"
                continue
            self._session_headers = {
                k: resp.headers[k] for k in ("x-reddit-loid", "x-reddit-session") if resp.headers.get(k)
            }
            return token
        raise GraphQLError(f"graphql: session token refused ({last})", "refused", 403)

    async def _get_token(self) -> str:
        async with self._lock:
            if self._token and time.monotonic() < self._token_expires:
                return self._token
            if self.token_flow == "session":
                self._token = await self._session_token()
                self._token_expires = time.monotonic() + 3000
                return self._token
            if self.token_flow == "web":
                try:
                    self._token = await self._web_token()
                except RequestException as exc:
                    raise GraphQLError(f"graphql: web token transport {type(exc).__name__}", "transport") from None
                self._token_expires = time.monotonic() + 3000
                return self._token
            last = ""
            for client_id in config.ANDROID_CLIENT_IDS:
                try:
                    resp = await self._http.post(
                        config.LOID_TOKEN_URL,
                        headers=self._headers,
                        auth=(client_id, ""),
                        data=json.dumps({"scopes": ["*", "email", "pii"]}),
                    )
                except RequestException as exc:
                    last = f"transport {type(exc).__name__}"
                    continue
                if resp.status_code != 200:
                    last = f"{resp.status_code} {_snippet(resp)}"
                    continue
                try:
                    payload = resp.json()
                    token = payload["access_token"]
                except (ValueError, KeyError, TypeError):
                    last = "token answer without access_token"
                    continue
                self._session_headers = {
                    k: resp.headers[k] for k in ("x-reddit-loid", "x-reddit-session") if resp.headers.get(k)
                }
                lifetime = float(payload.get("expires_in") or config.TOKEN_LIFETIME_SECONDS)
                self._token = token
                self._token_expires = time.monotonic() + max(lifetime - config.TOKEN_SAFETY_MARGIN, 60)
                return token
            raise GraphQLError(f"graphql: token refused ({last})", "refused", 403)

    # ------------------------------------------------------------ one query

    async def query(self, operation: str, variables: dict) -> dict:
        """One persisted query. Raises GraphQLError; returns the answer only when it has `data` and no errors that
        left it empty."""
        if self.budget.exhausted():
            raise GraphQLError(f"graphql: request budget used up (resets in {self.budget.resets_in()} s)",
                               "rate-limited", 429)
        wait = self.budget.wait_seconds()
        if wait:
            await asyncio.sleep(wait)
        body = json.dumps(g.request_body(variables, operation))
        last = GraphQLError("graphql: no answer", "transport")
        for attempt in range(2):
            token = await self._get_token()
            headers = {
                **self._headers,
                **self._session_headers,
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-APOLLO-OPERATION-NAME": operation,
                "X-APOLLO-OPERATION-ID": g.HASHES[operation],
                "Accept": "application/json",
            }
            try:
                kw = {"http_version": self._http_version} if self._http_version else {}
                resp = await self._http.post(g.GQL_URL, headers=headers, data=body, **kw)
            except RequestException as exc:
                last = GraphQLError(f"graphql {operation}: transport {type(exc).__name__}", "transport")
                await asyncio.sleep(config.BACKOFF_BASE_SECONDS)
                continue
            self.budget.update(resp.headers)
            if resp.status_code in (401, 403):
                last = GraphQLError(f"graphql {operation}: {resp.status_code} {_snippet(resp)}".strip(), "refused", 403)
                if attempt == 0:
                    await self.reset()  # a refused token or TLS fingerprint: one try as a brand-new device
                continue
            if resp.status_code == 429:
                raise GraphQLError(f"graphql {operation}: 429 rate limited", "rate-limited", 429)
            if resp.status_code >= 500:
                last = GraphQLError(f"graphql {operation}: {resp.status_code}", "error", 502)
                await asyncio.sleep(config.BACKOFF_BASE_SECONDS)
                continue
            if resp.status_code != 200:
                raise GraphQLError(f"graphql {operation}: {resp.status_code} {_snippet(resp)}".strip(), "error", 502)
            try:
                data = resp.json()
            except ValueError:
                last = GraphQLError(f"graphql {operation}: 200 non-JSON", "error", 502)
                continue
            kind = g.error_kind(data)
            if kind == "hash-outdated":
                raise GraphQLError(f"graphql {operation}: persisted query id unknown to Reddit (update HASHES)",
                                   "hash-outdated", 502)
            if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
                raise GraphQLError(f"graphql {operation}: {g.error_text(data)}", "error", 502)
            return data
        raise last

    # ------------------------------------------------------------ reads in the JSON API's shape

    async def listing(self, subreddit: str, sort: str, params: dict, raw: Optional[list] = None) -> dict:
        """Up to `limit` (≤ 100) posts from one community, paging GraphQL's feed; `after` is a t3_ fullname."""
        limit = max(1, min(int(params.get("limit") or 25), 100))
        t = params.get("t")
        after = params.get("after")
        cursor = g.cursor_for(after) if after else None
        collected: list[dict] = []
        seen: set[str] = set()
        for _ in range(config.GQL_MAX_PAGES):
            answer = await self.query("SubredditFeedElements",
                                      g.feed_variables(subreddit, sort, t, min(limit - len(collected), 50) or 1, cursor))
            if raw is not None:
                raw.append(answer)
            page = g.feed_page(answer)
            if page is None:
                if collected:
                    break
                if answer.get("errors"):
                    raise GraphQLError(f"graphql feed r/{subreddit}: {g.error_text(answer)}", "error", 502)
                # No feed and no error: a community GraphQL can't read (private, banned, missing).
                raise GraphQLError(f"graphql feed r/{subreddit}: no feed", "not-found", 404)
            posts, cursor = page
            fresh = [p for p in posts if p["name"] not in seen]
            for p in fresh:
                seen.add(p["name"])
            collected.extend(fresh)
            if len(collected) >= limit or not cursor or not fresh:
                break
        collected = collected[:limit]
        next_after = collected[-1]["name"] if len(collected) >= limit else None
        return g.post_listing(collected, next_after)

    async def search(self, path: str, params: dict, raw: Optional[list] = None) -> dict:
        """Up to `limit` (≤ 100) posts for a search, NSFW left out; `/r/<sub>/search` with restrict_sr stays in it."""
        scoped = path.startswith("/r/") and str(params.get("restrict_sr", "")).lower() in ("1", "true", "on")
        subreddit = path.split("/")[2] if scoped else None
        limit = max(1, min(int(params.get("limit") or 25), 100))
        query = g.search_query(params, subreddit)
        cursor: Optional[str] = None
        collected: list[dict] = []
        seen: set[str] = set()
        for _ in range(config.GQL_MAX_SEARCH_PAGES):
            answer = await self.query("DynamicSearch",
                                      g.search_variables(query, str(params.get("sort") or "relevance"), params.get("t"), cursor))
            if raw is not None:
                raw.append(answer)
            page = g.search_page(answer)
            if page is None:
                if not collected:
                    raise GraphQLError(f"graphql search: {g.error_text(answer)}", "error", 502)
                break
            posts, cursor = page
            fresh = [p for p in posts if p["name"] not in seen]
            for p in fresh:
                seen.add(p["name"])
            collected.extend(fresh)
            if len(collected) >= limit or not cursor or not fresh:
                break
        return g.post_listing(collected[:limit], None)

    async def by_id(self, fullnames: list[str], raw: Optional[list] = None) -> dict:
        names = [n for n in fullnames if n.startswith("t3_")][: config.GQL_MAX_BY_ID]
        answer = await self.query("PostsByIds", g.posts_by_ids_variables(names))
        if raw is not None:
            raw.append(answer)
        posts = g.posts_by_ids(answer)
        if posts is None:
            raise GraphQLError(f"graphql by_id: {g.error_text(answer)}", "error", 502)
        return g.post_listing(posts, None)

    async def thread(self, post_id: str, comment_id: Optional[str], params: dict, raw: Optional[list] = None) -> list:
        """[postListing, commentListing]: the post from PostsByIds, the comments from PostComments (both at once)."""
        post_task = self.query("PostsByIds", g.posts_by_ids_variables([f"t3_{post_id}"]))
        comments_task = self.query("PostComments", g.variables(post_id, comment_id, params))
        post_answer, comments_answer = await asyncio.gather(post_task, comments_task, return_exceptions=True)
        if isinstance(post_answer, BaseException):
            raise post_answer
        if raw is not None:
            raw.extend([post_answer, comments_answer if not isinstance(comments_answer, BaseException) else str(comments_answer)])
        posts = g.posts_by_ids(post_answer)
        if posts is None:
            raise GraphQLError(f"graphql thread: {g.error_text(post_answer)}", "error", 502)
        if not posts:
            raise GraphQLError(f"graphql thread: post {post_id} not found", "not-found", 404)
        if isinstance(comments_answer, BaseException):
            raise comments_answer
        trees = g.comment_trees(comments_answer)
        if trees is None:
            raise GraphQLError(f"graphql thread comments: {g.error_text(comments_answer)}", "error", 502)
        post = posts[0]
        comments = g.comments_listing(trees, post)
        if str(params.get("raw_json", "")) != "1":
            g.escape_bodies(comments)  # the JSON API escapes &, < and > in bodies unless raw_json=1
        return [g.post_listing([post], None), comments]

    async def about(self, subreddit: str, raw: Optional[list] = None) -> dict:
        answer = await self.query("SubredditInfoByName", {"name": subreddit})
        if raw is not None:
            raw.append(answer)
        thing, status = g.about(answer)
        if thing is not None:
            return thing
        if status == 403:
            raise GraphQLError(f"graphql about r/{subreddit}: private", "not-found", 403)
        if status == 404:
            raise GraphQLError(f"graphql about r/{subreddit}: not found", "not-found", 404)
        raise GraphQLError(f"graphql about r/{subreddit}: {g.error_text(answer)}", "error", 502)

