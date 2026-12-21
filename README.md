# RedApi

A small FastAPI service that re-implements, approximately, how
[Redlib](https://github.com/redlib-org/redlib) talks to Reddit - so you get a
REST API that serves Reddit data the way Redlib's own backend does, instead of
hitting Reddit's official rate-limited public API directly.

## How Redlib actually does it (and what this copies)

Per Redlib's own README and the maintainer's public write-up:

1. **OAuth "installed_client" token spoofing** - Reddit's official Android app
   supports anonymous/logged-out browsing via the
   `https://oauth.reddit.com/grants/installed_client` grant. It needs no
   username/password, just a public Android `client_id` + a random
   `device_id`. Using this grant makes Reddit treat your traffic like the real
   app, which gets a much higher rate limit than a generic script hitting
   `reddit.com/.json` cold.
2. **Token refresh every ~24h**, matching the real app's cadence, instead of
   re-authenticating per request.
3. **Header mimicking** - Android-shaped `User-Agent` on every call.
4. **Fallbacks** when something breaks: retry with backoff on 429/5xx,
   force-refresh the token on 401/403, rotate to another client_id if one's
   blocked, and if OAuth itself is unreachable, drop down to the public
   unauthenticated `*.json` endpoints on `www.reddit.com` then
   `old.reddit.com`.

This project implements that same chain in Python:

```
reddit_client.py
 ├── _fetch_token()        # installed_client OAuth grant
 ├── _get_token()           # cache + refresh + client_id rotation
 ├── _request_oauth()       # oauth.reddit.com, retries once on 401/403
 ├── _request_public_json() # unauthenticated *.json fallback
 └── get()                  # walks FALLBACK_TIERS, retries, stale-cache last resort
```

It's an **approximation**, not a port of Redlib's Rust source - the request
shape and fallback *strategy* match, the exact header set and edge-case
handling don't claim byte-for-byte parity.

## Setup

```bash
pip install -r requirements.txt
uvicorn main:app --reload --port 8080
```

## Endpoints

| Route | Mirrors |
|---|---|
| `GET /r/{subreddit}/{sort}` | `reddit.com/r/{sub}/{hot,new,top,rising,controversial}.json` |
| `GET /r/{subreddit}/about` | subreddit info |
| `GET /r/{subreddit}/comments/{post_id}` | post + comment tree |
| `GET /comments/{post_id}` | same, short form |
| `GET /user/{username}/about` | user profile |
| `GET /user/{username}/{sort}` | overview/submitted/comments/upvoted/gilded |
| `GET /search?q=...&subreddit=...` | search, optionally scoped to a sub |
| `GET /best` | r/popular-style front page |
| `GET /raw/{path}` | escape hatch - any reddit.com JSON path through the same fallback chain |

```bash
curl http://localhost:8080/r/python/hot
curl http://localhost:8080/r/python/comments/abc123
curl "http://localhost:8080/search?q=rust&subreddit=programming"
curl "http://localhost:8080/raw/r/python/top?t=week"
```

## Things to know before you run this for real

- **`ANDROID_CLIENT_IDS` in `config.py`** holds the historical public Android
  client_id. Reddit rotates/blocks these from time to time - if token
  requests start failing with 400/401, you'll need to capture a current one
  yourself (mitmproxy against the real app, same technique the Redlib
  maintainer used) or pull whatever Redlib's `src/client.rs` currently uses,
  and add it to the list. Multiple entries let the rotation logic actually
  do something when one gets blocked.
- **Cache is in-memory and per-process** - fine for a single `uvicorn`
  worker, not for a multi-process/multi-machine deployment as-is.
- **ToS** - this hits Reddit the same way Redlib does. Whether that's fine
  for your use case (personal self-hosted frontend vs. high-volume scraping)
  is worth checking against [Reddit's terms](https://www.redditinc.com/policies)
  yourself.

## Files

- `config.py` - client_id pool, UA pools, fallback tier order, timing constants
- `cache.py` - tiny TTL cache (fresh + stale reads)
- `reddit_client.py` - the actual client + fallback chain
- `main.py` - FastAPI routes

## DemandLark fork notes (2026-10-23)

Reddit closed logged-out access on 2026-10-22: public `*.json` answers 403 or redirects to a login page, and reads made
with the old anonymous `installed_client` token, or with a non-browser TLS handshake, answer 403 "blocked by network
security". Following the note in `config.py` (take the current approach from Redlib), this fork:

- gets the logged-out token from the Android app's loid endpoint (`/auth/v2/oauth/access-token/loid`), as Redlib's
  `MobileSpoofAuth` does, and sends back the `x-reddit-loid` / `x-reddit-session` headers and the app's device headers;
- talks to Reddit through `curl_cffi` with a browser TLS profile (Redlib uses `wreq` emulation for the same reason);
- encodes the comments separator (`/r/sub%2Fcomments/id`) like Redlib.

Verified 2026-10-23: listings, search, subreddit about/rules, `/by_id` and `/duplicates` answer 200. Comment threads
still answer 403. For development and proof-of-concept use only: low request volume, to be replaced by the official
Reddit Data API before any launch.

### Comment threads through GraphQL (2026-11-02)

Reddit's edge refuses every comments JSON route for logged-out tokens ("blocked by network security": `/comments/…`,
`/r/<sub>/comments/…`, `/api/info`, `/api/morechildren`); the `%2F` separator trick stopped working on 2026-10-22.
Comments routes (`/r/{sub}/comments/{id}`, `/comments/{id}`, and `/raw/…/comments/{id}/{slug}/{comment}.json`) now
read the post from `/by_id/t3_{id}` and the comments from the Android app's GraphQL API (`gql-fed.reddit.com`,
persisted query `PostComments`, see `reddit_gql.py`), converted to Reddit's JSON shape `[postListing, commentListing]`
(t1 things with nested `replies` Listings and `more` stubs). `sort`, `limit` (≤ 200), `depth` (≤ 10) and a focused
comment (path or `?comment=`) are honoured; `context` is not. When GraphQL fails the old JSON route is tried as
before. A missing post answers 404. Comments reads never count toward the self-heal restart.

### Signed-in web reads (2026-11-15)

Reddit now refuses every post-reading JSON and app route (listings, search, `/by_id`, comments, GraphQL) with the
"blocked by network security" page, for logged-out tokens and for app tokens minted from a logged-in session alike;
only community `/about` and rules still answer. The normal website still serves a signed-in browser. With
`REDDIT_SESSION_COOKIE` set (the `reddit_session` cookie of a separate throwaway account; env only, never logged),
`reddit_web.py` reads listings, single posts, threads and search from those pages and converts them to the JSON shape:

| Route | Pages loaded |
| --- | --- |
| `/r/{sub}/{new,top,hot}` (`limit`, `after`, `t`) | the community page (3 posts), then "more posts" pages (~25 each), at most 5 |
| `/comments/{id}`, `/r/{sub}/comments/{id}`, focused comment | the post page (the post and the first batch of comments) |
| `/by_id/t3_…` | one post page per id (≤ 10, 4 at a time) |
| `/search` | result pages (7 each, ≤ 4), then one post page per result (≤ 25, 4 at a time) |

The account's web window is about 600 page loads per 10 minutes (`x-ratelimit-*` headers; `/health?deep=1` shows
`webRateRemaining`). About/rules keep using the JSON route (with the cookie). Tests: `python -m unittest discover -s tests`.

### Reading layers (2026-12-21)

Reads go through independent layers, tried in order (`layers.py`); each fails for its own reasons, so one event rarely
stops every read:

| Layer | What it reads with | Serves |
| --- | --- | --- |
| `official` | DemandLark's official-API Worker (`OFFICIAL_API_URL`, same `x-api-key`) | everything it allows; off until Reddit grants access |
| `graphql` | the Android app's GraphQL API with an anonymous token, no account (`gql_reader.py`, `reddit_gql.py`) | listings, search, threads, posts by id, community about |
| `old` | old.reddit.com pages, signed in with the same session (`reddit_old.py`): stable markup, different from the new site's | listings (listing page for flags + the subreddit search for text), search (up to 100 results a page, with text), threads (~200 comments), posts by id (thread pages) |
| `web` | Reddit's web pages, signed in as the throwaway account (main cookie, then the spare) | listings, search, threads, posts by id |
| `json` | the JSON API tiers (oauth / www / old) | community about and rules, users, anything else; post reads only without a cookie |

- **Order**: `REDAPI_LAYERS` (default `old,web,json`) for post reads, `REDAPI_LAYERS_<KIND>` (LISTING, SEARCH, THREAD,
  BY_ID) per kind. By default listings and posts by id go `web,old,json` (unless `REDAPI_LAYERS` is set): a real first
  scan (12 communities read 2-3 pages deep, 31 listing reads) used old.reddit's whole window ~70 s in on listings, where
  it saves little, so searches and threads (one old.reddit page instead of ~30, twice the comments) keep it. Measured from Render (2026-12-21), a first-scan-shaped burst (6 listings + 3 searches of 100): web
  only 62.6 s, 675 posts, ~267 window units; old first 26.6 s, 754 posts (search honours the time window and returns
  up to 100), ~40 units. GraphQL is refused from Render's address (every TLS profile, HTTP version and token tried).
- **Windows**: old.reddit ~100 units per 10 minutes, the new site ~550; a page load costs ~2. Below 30 units left,
  old.reddit serves searches and threads only (one search there replaces ~30 page loads on the new site). About and rules always go to
  `json` first (exact 403/404 answers for private and banned communities), with `graphql` standing in for about.
- **Skipping a failing layer**: 3 failed reads in a row (per layer and kind of read) skip that layer for 15 minutes,
  then one read tries it again (`REDAPI_BREAKER_THRESHOLD`, `REDAPI_BREAKER_COOLDOWN`). When nothing else answers, the
  skipped layers are tried anyway.
- **Answers are checked**: a malformed answer counts as a failure and the next layer is asked. An empty listing or a
  404 is checked against the next layer too: if that one has posts, the first layer counts a failure; if every layer
  agrees, the empty answer (or 404) is returned.
- **Budgets**: each layer follows Reddit's `x-ratelimit-*` headers, spaces reads out in the last 10% of the window and
  stops at a floor (GraphQL 10 requests, web 15 page loads) so the next layer reads instead. No extra tokens or
  accounts to get around a limit.
- **Connections**: the page layers (web, old) have their own connection; a JSON-tier identity reset no longer closes a
  connection other reads are using (it did, and broke parallel reads).
- **Last resort**: the last good answer for the same request (10 minutes; threads and posts by id an hour), then an error naming each layer's
  failure. An outdated GraphQL query id is reported as `hash-outdated` (update `HASHES` in `reddit_gql.py`).
- **Which layer answered**: every response has `x-redapi-source` (`graphql`, `web`, `web-spare`, `json`, `official`,
  `+cache`, `stale-cache`). `/health?deep=1` adds `layerChecks` (each layer tried on its own; GraphQL always, even when
  not in `REDAPI_LAYERS`), `onFallback` with `fallbackFor` (the first layers, of any kind of read, that fail), `breakers`, `budgets` and `served` (reads per source since start).
- **`/probe`** (key required): one read through one layer, no cache or fallback, e.g.
  `/probe?layer=graphql&what=listing&sub=SaaS&sort=new&limit=25`, `what=search&q=…`, `what=thread&id=…`,
  `what=by_id&ids=t3_a,t3_b`, `what=about&sub=…`; `&raw=1` adds GraphQL's own answers.
- **Tests** never reach the network (`tests/no_network.py`); live checks go through the deployed service's `/probe`.
