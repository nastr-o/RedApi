"""
Reading layers: which layer may serve which read, when a layer is skipped, and whether an answer is good enough.

RedApi reads Reddit through several independent layers (config.LAYERS, set by REDAPI_LAYERS), tried in order:

- official: DemandLark's official-API Worker (workers/reddit), a RedApi-compatible proxy; off until Reddit grants access
- graphql:  Reddit's app GraphQL API with an anonymous token (gql_reader.py); no account
- web:      Reddit's web pages signed in as the throwaway account (reddit_web.py), main cookie, then the spare
- old:      old.reddit.com pages signed in with the same session (reddit_old.py): stable markup, different from web's
- json:     the JSON API tiers (oauth / www / old); serves community about/rules and anything else

Each layer fails for its own reasons (GraphQL closed again, the account banned or the page markup changed, the
official API's terms), so one event rarely takes out all of them. Pure logic only (no I/O): tested on its own.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Optional

KINDS = ("listing", "search", "thread", "by_id", "about", "other")
POST_KINDS = ("listing", "search", "thread", "by_id")

_LISTING = re.compile(r"^/r/[A-Za-z0-9_]{1,64}/(hot|new|top|rising|controversial)\.json$")
_SEARCH = re.compile(r"^(/r/[A-Za-z0-9_]{1,64})?/search\.json$")
_THREAD = re.compile(r"^(/r/[A-Za-z0-9_]{1,64})?/comments/[a-z0-9]{1,16}(/[^/]*(/[a-z0-9]{1,16})?)?/?\.json$", re.I)
_BY_ID = re.compile(r"^/by_id/(t3_[a-z0-9]{1,16},?)+\.json$", re.I)
_ABOUT = re.compile(r"^/r/[A-Za-z0-9_]{1,64}/about\.json$")


def classify(path: str) -> str:
    """The kind of read a JSON-API path is ('/r/SaaS/new.json' → 'listing'); 'other' for rules, users, raw paths."""
    if _LISTING.match(path):
        return "listing"
    if _SEARCH.match(path):
        return "search"
    if _THREAD.match(path):
        return "thread"
    if _BY_ID.match(path):
        return "by_id"
    if _ABOUT.match(path):
        return "about"
    return "other"


def layer_order(kind: str, layers: list[str], has_cookie: bool) -> list[str]:
    """The layers that may serve this kind of read, in the configured order.

    About and other reads keep their own order: the JSON route (exact Reddit answers: 403 for a private community, 404
    for a banned one, which the scanner's community checks rely on) first; GraphQL can stand in for about. The web
    layer needs the cookie and serves post reads only. The JSON tiers serve post reads only without a cookie (with a
    cookie they are refused for posts since 2026-11-15, and trying them would only cost time)."""
    out: list[str] = []
    if kind in ("about", "other"):
        if "official" in layers:
            out.append("official")
        out.append("json")
        if kind == "about" and "graphql" in layers:
            out.append("graphql")
        return out
    for name in layers:
        if name in ("web", "old") and not has_cookie:
            continue
        if name == "json" and has_cookie:
            continue
        if name in ("official", "graphql", "web", "old", "json") and name not in out:
            out.append(name)
    return out


class Breaker:
    """Skips a layer that keeps failing: after `threshold` failures in a row it is skipped for `cooldown` seconds; then
    one read is let through to see whether it is back (a success closes it, a failure skips it again)."""

    def __init__(self, threshold: int = 3, cooldown: float = 900.0, clock: Callable[[], float] = time.monotonic):
        self.threshold = threshold
        self.cooldown = cooldown
        self._clock = clock
        self.failures = 0
        self.open_until: Optional[float] = None
        self.last_error: Optional[str] = None
        self.last_change: float = clock()

    @property
    def is_open(self) -> bool:
        return self.open_until is not None

    def allow(self) -> bool:
        """Whether this read may use the layer. When the cooldown is over, one read gets through as the trial and the
        next trial is pushed a cooldown further, so parallel reads don't all try a broken layer at once."""
        if self.open_until is None:
            return True
        now = self._clock()
        if now >= self.open_until:
            self.open_until = now + self.cooldown
            return True
        return False

    def success(self) -> None:
        if self.open_until is not None:
            self.last_change = self._clock()
        self.failures = 0
        self.open_until = None

    def failure(self, error: str) -> None:
        self.failures += 1
        self.last_error = error[:160]
        if self.failures >= self.threshold:
            if self.open_until is None:
                self.last_change = self._clock()
            self.open_until = self._clock() + self.cooldown

    def state(self) -> dict:
        now = self._clock()
        out: dict[str, Any] = {"state": "skipped" if self.is_open else "ok", "failuresInARow": self.failures}
        if self.open_until is not None:
            out["retryInSeconds"] = max(0, int(self.open_until - now))
        if self.last_error:
            out["lastError"] = self.last_error
        out["sinceSeconds"] = int(now - self.last_change)
        return out


class Budget:
    """A layer's request window as Reddit reports it (x-ratelimit-remaining / -reset). Below `slow_share` of the window
    reads are spaced out; at `floor` the layer is not used until the window resets. Never worked around with extra
    tokens or accounts."""

    def __init__(self, floor: int = 5, slow_share: float = 0.10, clock: Callable[[], float] = time.monotonic):
        self.floor = floor
        self.slow_share = slow_share
        self._clock = clock
        self.remaining: Optional[float] = None
        self.used: Optional[float] = None
        self.reset_at: Optional[float] = None

    def update(self, headers: Any) -> None:
        try:
            remaining = headers.get("x-ratelimit-remaining")
            if remaining is None:
                return
            self.remaining = float(remaining)
            used = headers.get("x-ratelimit-used")
            self.used = float(used) if used is not None else self.used
            reset = headers.get("x-ratelimit-reset")
            self.reset_at = self._clock() + float(reset) if reset is not None else self.reset_at
        except (TypeError, ValueError, AttributeError):
            return

    def _window_over(self) -> bool:
        return self.reset_at is not None and self._clock() >= self.reset_at

    def exhausted(self) -> bool:
        if self.remaining is None or self._window_over():
            return False
        return self.remaining <= self.floor

    def wait_seconds(self) -> float:
        """How long to wait before the next request: 0 with plenty left, else the rest of the window spread over what
        is left (at most 3 s)."""
        if self.remaining is None or self._window_over() or self.reset_at is None:
            return 0.0
        window = (self.used or 0) + self.remaining
        if window <= 0 or self.remaining > window * self.slow_share:
            return 0.0
        left = max(self.reset_at - self._clock(), 0.0)
        return min(left / max(self.remaining - self.floor, 1.0), 3.0)

    def resets_in(self) -> Optional[int]:
        if self.reset_at is None:
            return None
        return max(0, int(self.reset_at - self._clock()))

    def state(self) -> dict:
        return {"remaining": self.remaining, "used": self.used, "resetsInSeconds": self.resets_in()}


# ------------------------------------------------------------------ answer checks

def _posts(listing: Any) -> Optional[list]:
    if not isinstance(listing, dict):
        return None
    data = listing.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("children"), list):
        return None
    return data["children"]


def _post_ok(child: Any) -> bool:
    d = (child or {}).get("data") if isinstance(child, dict) else None
    return (isinstance(d, dict) and isinstance(d.get("id"), str) and bool(d["id"])
            and isinstance(d.get("title"), str) and bool(d.get("subreddit")))


def check(kind: str, data: Any) -> tuple[str, str]:
    """('ok' | 'empty' | 'bad', reason). 'bad': the answer isn't Reddit's shape (a parsing break): the next layer is
    tried and this one counts a failure. 'empty': no posts, which may be true (a quiet community, a rare phrase) or a
    silent break (an empty page shell): the next layer is asked, and the empty answer is used only if every layer
    agrees."""
    if kind in ("listing", "search", "by_id"):
        children = _posts(data)
        if children is None:
            return "bad", "not a listing"
        if not children:
            return "empty", "no posts"
        bad = sum(1 for c in children if not _post_ok(c))
        if bad * 2 > len(children):
            return "bad", f"{bad} of {len(children)} posts lack id/title/community"
        return "ok", ""
    if kind == "thread":
        if not isinstance(data, list) or len(data) < 2:
            return "bad", "not [post, comments]"
        posts, comments = _posts(data[0]), _posts(data[1])
        if posts is None or comments is None:
            return "bad", "thread listings missing"
        if not posts or not _post_ok(posts[0]):
            return "bad", "thread without its post"
        expected = (posts[0].get("data") or {}).get("num_comments") or 0
        try:
            expected = float(expected)
        except (TypeError, ValueError):
            expected = 0
        if not comments and expected >= 3:
            return "empty", f"no comments of {int(expected)}"
        return "ok", ""
    if kind == "about":
        d = (data or {}).get("data") if isinstance(data, dict) else None
        if not isinstance(d, dict) or not d.get("display_name"):
            return "bad", "about without display_name"
        return "ok", ""
    return ("ok", "") if data is not None else ("bad", "no data")
