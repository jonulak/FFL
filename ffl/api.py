"""FastAPI glue for the season UI: ESPN/Sleeper state behind a short cache, a few writes.

    uv run uvicorn ffl.api:app --host 127.0.0.1 --port 8300

Loopback only; Next.js on :3300 proxies /api/* here. Stale payloads are kept past the TTL and
served, flagged, when a source is down — never a blank page on Sunday.

Only these endpoints write anything: POST /refresh runs the journal sync, POST /outlook/refresh starts the background run that writes
the week's outlooks to the DB for every league's players (the only outlook write),
POST /claims saves the week's claim plan to the DB (never touches ESPN), and POST /claims/submit is
the one route that writes to ESPN (instant free-agent adds + waiver claims, through ffl/espn_write.py) and journals it;
POST /lineup writes to ESPN too (moves players between lineup slots, one transaction) and journals it.
POST /decisions/{id} gives a decision its reason and outcome; POST /decisions/prefs sets the Settings switches.
POST /notify/subscribe, /notify/unsubscribe and /notify/prefs write the DB's notify tables; POST /notify/tick syncs
the log and sends push notifications; POST /notify/test sends one. POST /news/run runs the news desk (ffl/newsdesk),
which writes the news tables and queues its pushes.
Every GET is read-only.
"""
from __future__ import annotations

import functools
import itertools
import json
import logging
import os
import re
import threading
import subprocess
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Callable, Literal

import requests
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.middleware.cors import CORSMiddleware

from . import calibrate, db, espn_season, espn_write, leagues, live, nfl, notify, outlook, player_card, player_views, season, sources
from . import appconf, auth, claude_cli, embed, espn_auth, espn_connect, fastcast, news, playbook, vault, watch
from . import claims as claims_mod
from . import db
from . import decisions as decisions_mod
from . import plays as plays_mod
from . import journal
from .flight import Flight
from .journal import sync_results, sync_transactions
from .newsdesk import feed as news_feed
from .newsdesk import pipeline
from .newsdesk import players as news_players
from .leagues import LeagueRef
from .settings import load
from .sources import fantasycalc

log = logging.getLogger(__name__)
TTL = 120.0


# The page keys a persisted Cache writes through to the DB's page_cache (by the part before the first ":"). Not the
# live runner's starters (a stale copy would side plays to the wrong team), logos (bytes) or the draft (not a page).
PERSIST = ("week", "roster", "league", "waivers", "team", "transactions", "player")
PLAYER_KEEP = 7 * 86400.0  # a stored player card older than this is pruned at load: one per player ever opened
# A page GET waits this long on a key's first build, then answers 503 `building` while the build carries on (a league
# just added reads its whole season the first time; the web's own timeout is 20 s): the page says the league is still
# being imported and asks again, and the build in flight answers it.
PAGE_WAIT_S = 8.0


class Building(HTTPException):
    def __init__(self):
        super().__init__(503, {"source": "api", "error": "building"}, headers={"Retry-After": "3"})


class Entry:
    def __init__(self, expires: float, built_at: float, payload: object, fn: Callable[[], object] | None, ttl: float):
        # fn is None only on a page loaded from the DB at boot, until its first request hands it a builder
        self.expires, self.built_at, self.payload, self.fn, self.ttl = expires, built_at, payload, fn, ttl
        self.failed = False  # the latest build attempt raised: the payload is older than it should be


class Cache:
    """TTL cache that serves stale while it revalidates, and keeps expired entries so a dead
    source can still be answered.

    A cold ESPN build is one to four seconds, so a request never waits on one when there is any
    payload to hand back: an expired entry is served at once and rebuilt on a thread behind it,
    one thread per key however many requests arrive. Only the very first build of a key (and the
    Refresh button, which is the user asking to wait) is inline, and that one is shared: a caller
    arriving while it runs waits for it rather than building again (ffl.flight). `stale_since` is set only when
    the latest attempt failed — an entry that is merely past its TTL is not "source down".

    With `persist`, every installed page (PERSIST) is written through to the DB's page_cache, and `load()` at boot
    takes the rows back as expired entries: the first open after a restart is served at once and rebuilt behind,
    never cold. A drop deletes the rows too, so a page a league move dropped never comes back from the DB.
    """

    def __init__(self, ttl: float, persist: bool = False, *, ref):
        self.ttl = ttl
        self._d: dict[str, Entry] = {}
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self._flight = Flight()  # a key's first build in flight, shared by its concurrent callers
        self._behind: dict[str, Future] = {}  # a first build a page GET stopped waiting on, running on its own thread
        # bumped by drop_prefixes (a league move): a build that began before it read the rosters from before it,
        # so it hands its payload to its caller but never installs it
        self._gen = 0
        self._persist = persist
        self._ref = ref  # the member and league whose page rows this cache reads and writes
        # held (before _lock, never inside it) across each DB write and each drop's pop + delete, so a write for an
        # entry a drop has popped can never land after the drop's delete
        self._db_lock = threading.Lock()

    def get_or_build(self, key: str, fn: Callable[[], object], ttl: float | None = None, *, wait: float | None = None):
        """(payload, stale_since). `wait`: a first build longer than this raises `Building` and goes on behind (page
        GETs only; a job or a write waits it out)."""
        now = time.time()
        with self._lock:
            hit = self._d.get(key)
            if hit and hit.fn is None:  # loaded from the DB: this request brings the builder
                hit.fn, hit.ttl = fn, ttl or self.ttl
        if hit and hit.expires > now:
            return hit.payload, self._stale(hit)
        if hit:
            stale = self._stale(hit)  # read before the rebuild starts: a thread that fails fast must not flag this reply
            self._revalidate(key)
            return hit.payload, stale
        if wait is None:
            return self._flight.do(key, lambda: self._first_build(key, fn, ttl))
        with self._lock:
            fut = self._behind.get(key)
            if fut is None:
                fut = self._behind[key] = Future()
                threading.Thread(target=self._build_behind, args=(key, fn, ttl, fut), daemon=True,
                                 name=f"first build {key}").start()
        try:
            return fut.result(timeout=wait)
        except FutureTimeout:
            raise Building()

    def _build_behind(self, key: str, fn: Callable[[], object], ttl: float | None, fut: Future) -> None:
        try:
            fut.set_result(self._flight.do(key, lambda: self._first_build(key, fn, ttl)))
        except BaseException as e:  # noqa: BLE001 — the waiting GET gets the 502 a direct build would raise
            fut.set_exception(e)
        finally:
            with self._lock:
                self._behind.pop(key, None)

    def _first_build(self, key: str, fn: Callable[[], object], ttl: float | None):
        """The inline build of a key with nothing cached, shared by every caller that arrives while it runs (warm()
        and the first open, a move's rewarm and the notice's link): one build, its payload or its 502 to each."""
        now = time.time()
        with self._lock:
            hit = self._d.get(key)
        if hit and hit.fn is not None and hit.expires > now:  # the flight before this one installed it
            return hit.payload, self._stale(hit)
        gen = self._gen
        try:
            payload = fn()
        except Exception as e:  # noqa: BLE001 — a first build with nothing to fall back on
            src = "sleeper" if "sleeper" in repr(e).lower() else "espn"
            raise HTTPException(status_code=502, detail={"source": src, "error": str(e)})
        entry = Entry(now + (ttl or self.ttl), now, payload, fn, ttl or self.ttl)
        with self._lock:
            if self._gen == gen:
                self._d[key] = entry
        self._store(key, entry)
        return payload, None

    def load(self) -> None:
        """Take every stored page back as an expired entry (boot). Old player cards are pruned instead."""
        if not self._persist:
            return
        try:
            rows = db.pages(ref=self._ref)
        except (db.DBError, db.SchemaError) as e:
            print(f"page cache load failed: {e}")
            return
        old = [r["key"] for r in rows
               if r["key"].split(":", 1)[0] == "player" and r["built_at"] < time.time() - PLAYER_KEEP]
        with self._lock:
            for r in rows:
                if r["key"] not in old and r["key"] not in self._d:
                    self._d[r["key"]] = Entry(0.0, r["built_at"], r["payload"], None, self.ttl)
        with self._db_lock:
            self._unstore(old)  # housekeeping: a failure is logged and the load stands

    def _store(self, key: str, entry: Entry) -> None:
        """Write `entry` through to the DB if it is still the installed one. Only payloads that come back from JSON
        as they went in are stored: int keys or tuples would be served after a restart in another shape."""
        if not self._persist or key.split(":", 1)[0] not in PERSIST:
            return
        try:
            if json.loads(json.dumps(entry.payload)) != entry.payload:
                print(f"page cache: {key} does not survive JSON; not stored")
                return
        except (TypeError, ValueError) as e:
            print(f"page cache: {key} is not JSON ({e}); not stored")
            return
        with self._db_lock:
            with self._lock:
                if self._d.get(key) is not entry:
                    return  # dropped, or replaced by a newer install that writes its own row
            try:
                db.put_page(key, entry.payload, entry.built_at, ref=self._ref)
            except (db.DBError, db.SchemaError) as e:
                print(f"page cache write of {key} failed: {e}")

    def _unstore(self, keys: list[str] | None = None, prefixes: tuple[str, ...] = ()) -> None:
        """Delete these keys' rows, or every `prefix`/`prefix:...` row, or (neither) every row. Called holding
        _db_lock."""
        if not self._persist:
            return
        try:
            if keys is not None:
                db.drop_pages(keys, ref=self._ref)
            elif prefixes:
                db.drop_page_prefixes(prefixes, ref=self._ref)
            else:
                db.clear_pages(ref=self._ref)
        except (db.DBError, db.SchemaError) as e:
            print(f"page cache delete failed: {e}")

    @staticmethod
    def _stale(hit: Entry) -> str | None:
        return datetime.fromtimestamp(hit.built_at).strftime("%H:%M") if hit.failed else None

    def _revalidate(self, key: str) -> None:
        with self._lock:
            t = self._threads.get(key)
            if t is not None and t.is_alive():
                return
            t = threading.Thread(target=self._rebuild, args=(key,), daemon=True, name=f"cache-{key}")
            self._threads[key] = t
        t.start()

    def _rebuild(self, key: str) -> None:
        """Build `key` again in place. A failure keeps the old payload and flags it."""
        with self._lock:
            hit = self._d.get(key)
        if hit is None or hit.fn is None:
            return  # never built, or loaded from the DB and not yet asked for: its first request rebuilds it
        started, gen = time.time(), self._gen
        try:
            payload = hit.fn()
        except Exception as e:  # noqa: BLE001 — any source failure keeps the stale payload
            print(f"cache rebuild of {key} failed: {e}")
            hit.failed = True
            return
        now = time.time()
        with self._lock:
            if self._gen != gen:
                return  # a league move dropped the pages while this build ran; its read is from before it
            cur = self._d.get(key)
            if cur is not None and cur.built_at > started:
                return  # something was installed (put) while this build ran; its read is older
            entry = self._d[key] = Entry(now + hit.ttl, now, payload, hit.fn, hit.ttl)
        self._store(key, entry)

    def put(self, key: str, payload: object) -> None:
        """Install a payload built by the caller, fresh. A revalidate that began before this lands cannot replace it."""
        now = time.time()
        with self._lock:
            hit = self._d.get(key)
            if hit is None:
                return
            entry = self._d[key] = Entry(now + hit.ttl, now, payload, hit.fn, hit.ttl)
        self._store(key, entry)

    def rebuild(self, *keys: str) -> None:
        """These keys rebuilt inline, in this thread (the ones never built are skipped). Failures are flagged, not raised."""
        for k in keys:
            self._rebuild(k)

    def rebuild_expired(self) -> None:
        """Every expired key rebuilt inline, in this thread. Failures are flagged, not raised."""
        with self._lock:
            keys = [k for k, e in self._d.items() if e.expires <= time.time()]
        for k in keys:
            self._rebuild(k)

    def join(self, timeout: float = 10.0) -> None:
        """Wait for every rebuild in flight (tests, and the startup warm-up)."""
        with self._lock:
            threads = list(self._threads.values())
        for t in threads:
            t.join(timeout)

    def has(self, key: str) -> bool:
        return key in self._d

    def peek(self, key: str) -> object | None:
        """The installed payload, fresh or not, without building it; None when nothing is cached."""
        with self._lock:
            hit = self._d.get(key)
        return hit.payload if hit else None

    def expire(self, prefix: str):
        """Mark `prefix` and every `prefix:...` key expired: served stale once, rebuilt behind the request."""
        with self._lock:
            for k, e in self._d.items():
                if k == prefix or k.startswith(prefix + ":"):
                    e.expires = 0.0

    def drop(self, key: str):
        """Forget `key`: the next request builds it inline, never served from the old payload."""
        with self._db_lock:
            with self._lock:
                self._d.pop(key, None)
            self._unstore([key])

    def drop_prefixes(self, prefixes: tuple[str, ...]) -> list[tuple[str, Callable[[], object], float]]:
        """Forget every key that is a prefix or `prefix:...`, and every such stored row (loaded or not); returns
        (key, builder, ttl) of each that has a builder, to rebuild."""
        with self._db_lock:
            with self._lock:
                self._gen += 1
                keys = [k for k in self._d if any(k == p or k.startswith(p + ":") for p in prefixes)]
                popped = [(k, self._d.pop(k)) for k in keys]
            self._unstore(prefixes=prefixes)
        return [(k, e.fn, e.ttl) for k, e in popped if e.fn is not None]

    def expire_all(self):
        with self._lock:
            for e in self._d.values():
                e.expires = 0.0

    def clear(self):
        with self._db_lock:
            with self._lock:
                self._d.clear()
            self._unstore(None)


# One page cache per (user, league) (ffl-soc.6.2.2: a page is never served to another member), made on its first
# request and loaded from its own rows; the lifespan loads and warms each league's owner's.
_CACHES = threading.Lock()
caches: dict[tuple[int | None, str], Cache] = {}


def cache_for(ref: LeagueRef) -> Cache:
    """The page cache of the member and league `ref` names."""
    key = (ref.user_id, ref.key)
    with _CACHES:
        c = caches.get(key)
    if c is None:  # load reads the DB: never under _CACHES, which every request takes
        c = Cache(TTL, persist=True, ref=ref)
        c.load()
        with _CACHES:
            c = caches.setdefault(key, c)  # a duplicate that lost is dropped; load only reads
    return c


def forget_user(user_id: int) -> None:
    """A deleted account's page caches leave memory (db.delete_user took their rows)."""
    with _CACHES:
        for key in [k for k in caches if k[0] == user_id]:
            del caches[key]


auth.ON_DELETE.append(forget_user)
auth.ON_DELETE.append(espn_auth.forget)  # the Leagues built with their cookies


def forget_memberships(user_id: int, keys: list[str]) -> None:
    """Leagues the user left (an ESPN login disconnected) leave their page caches (db.drop_memberships took the rows)."""
    with _CACHES:
        for key in [k for k in caches if k[0] == user_id and k[1] in keys]:
            del caches[key]


espn_connect.ON_LEAVE.append(forget_memberships)


def caches_for_league(ref: LeagueRef) -> list[Cache]:
    """Every member's page cache of the league `ref` names that is open in this process, `ref`'s first (made when
    absent): what a league-wide change (a move, a correction, a pregame pull) drops or expires."""
    first = cache_for(ref)
    key = ref.key
    with _CACHES:
        rest = [c for (_, k), c in caches.items() if k == key and c is not first]
    return [first, *rest]


def open_league(request: Request, league: str | None = Query(None)) -> LeagueRef:
    """The signed-in user's view of the league ?league=<registry key> names: one of their memberships, else 404
    unknown_league (a league they are not in answers exactly as one that does not exist); none (or empty) is their
    default, 404 no_leagues when they have none. A job's request (no user) opens the league it names through its
    owner, 400 league_required when it names none."""
    user = (request.scope.get("state") or {}).get("user")
    if user is None:
        if not league:
            raise HTTPException(status_code=400, detail={"error": "league_required"})
        try:
            return leagues.get(league)
        except SystemExit:
            raise HTTPException(status_code=404, detail={"error": "unknown_league", "league": league}) from None
    if not league:
        ref = leagues.default_for(user["id"])
        if ref is None:
            raise HTTPException(status_code=404, detail={"error": "no_leagues"})
        return ref
    try:
        return leagues.membership(user["id"], league)
    except SystemExit:
        raise HTTPException(status_code=404, detail={"error": "unknown_league", "league": league}) from None


PROVIDERS = {"espn": "ESPN"}


def _league_format(ref: LeagueRef) -> str | None:
    """'2QB · 10 teams' for the switcher; None when the league's settings cannot be read."""
    try:
        s = espn_season.load(ref=ref)
        qbs = "2QB" if s["starters"].get("QB", 1) > 1 or "OP" in s["starters"] else "1QB"  # slots.is_multi_qb
        return f"{qbs} · {s['team_count']} teams"
    except (Exception, SystemExit) as e:  # noqa: BLE001 — load exits on missing settings; the switcher still lists him
        log.warning("format of %s not read: %s", ref.key, e)
        return None


# The pages a league move makes stale: the log, every roster (mine, a team's, the boards'), the pool, the live
# starters, a player's card (owner, record). Logos, the draft and finished weeks' box scores never change.
MOVE_KEYS = ("transactions", "roster", "waivers", "week", "league", "team", "starters", "player")
# The pages a lineup move makes stale: every board and tile showing my starters, and the live feed's starters
LINEUP_KEYS = ("week", "league", "team", "starters")
REWARM_SKIP = ("player",)  # one card per player ever opened: built again on its next open, not all at once


def on_new_rows(rows: list[dict], *, ref: LeagueRef) -> None:
    """A sync logged a move in the league `ref` names, whichever path ran it (the tick, a page build, the
    reconcile). Drop every page of that league it makes stale: not expire, which serves the old page once while it
    rebuilds, so a move notice's link would open the page from before the move. Then rebuild them behind and tick
    /live's moves, so an open page refetches."""
    espn_season.forget_current_boxes(ref=ref)
    for c in caches_for_league(ref):  # every member's pages show the move
        _start_rewarm(c, c.drop_prefixes(move_keys(rows, c._ref.team_id)))


def move_keys(rows: list[dict], team_id: int | None) -> tuple[str, ...]:
    """The page keys the move `rows` make stale in the cache of a member on `team_id`: the league-wide pages (the
    week's boards and tiles read the boxes again, one fetch for the league), but a roster and a player's card only
    for the teams and players in it. No rows (a rollover) or a row naming no team or player is every MOVE_KEYS page."""
    teams = {_tx_team(r.get("id", "")) for r in rows}
    players = {r.get("player_id") for r in rows}
    if not rows or None in teams or None in players:
        return MOVE_KEYS
    mine = ("roster",) if team_id in teams else ()
    return ("transactions", "waivers", "week", "league", "starters", *mine,
            *(f"team:{t}" for t in sorted(teams)), *(f"player:{p}" for p in sorted(players)))


def _tx_team(tx_id: str) -> int | None:
    """The team of a transaction row id (journal.sync_transactions: date-team-action-player)."""
    parts = tx_id.split("-", 3)
    try:
        return int(parts[1]) if len(parts) == 4 else None
    except ValueError:
        return None


_REWARMS = itertools.count()


def _start_rewarm(c: Cache, dropped: list[tuple[str, Callable[[], object], float]]) -> None:
    """Rebuild the dropped pages on a thread, then tick /live's moves. Each move gets its own thread, all of them
    in the cache's thread table so join() waits for every one; a second move's drop stops the first's builds from
    installing (Cache._gen), and its own rewarm builds them again."""
    t = threading.Thread(target=_rewarm, args=(c, dropped), daemon=True, name="cache-moves")
    with c._lock:
        for k in [k for k, th in c._threads.items() if k.startswith("moves:") and not th.is_alive()]:
            del c._threads[k]
        c._threads[f"moves:{next(_REWARMS)}"] = t
    t.start()


def _rewarm(c: Cache, dropped: list[tuple[str, Callable[[], object], float]]) -> None:
    for key, fn, ttl in dropped:
        if key.split(":", 1)[0] in REWARM_SKIP:
            continue
        try:
            c.get_or_build(key, fn, ttl)
            if not c.has(key):  # it joined a build from before the drop, which hands out but never installs
                c.get_or_build(key, fn, ttl)
        except HTTPException as e:  # a source down: the page builds inline on its next open instead
            print(f"rebuild of {key} after a move failed: {e.detail}")
    live.STATE.moved()


journal.ON_NEW_ROWS.append(on_new_rows)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # No key ring, no start (ffl-soc.3): every ESPN cookie and push key is sealed with it, like FFL_DB_URL's database.
    vault.ring()
    # Warm each league's owner's page cache so the first browser hit after a (re)start is not the cold build.
    # Registered with that cache's thread table so join() covers it; a failure is logged and the
    # request path builds inline as it always did. The pages stored before the restart load first (expired), so
    # the warm-up and every first open serve them at once and rebuild behind.
    try:
        refs = leagues.joined()
    except (db.DBError, db.SchemaError) as e:  # the pages build on first open instead
        print(f"warm-up skipped, the registry is unreadable: {e}")
        refs = []
    for r in refs:
        with _CACHES:
            made = (r.user_id, r.key) in caches
        c = cache_for(r)  # a new one loads its stored pages
        if made:
            c.load()  # one made before the app started (tests) takes them back too
        t = threading.Thread(target=warm, args=(r,), daemon=True, name=f"cache-warm-{r.key}")
        c._threads["warm"] = t
        t.start()
    # One FastCast subscription per process, every league a lane of it; overlays live points on the cached payloads
    # and wakes /live. FFL_LIVE=0 keeps it off (tests, a second dev API).
    runner = live.Runner(leagues=live_leagues(refs)) if live.enabled() else None
    if runner:
        runner.start()
    app.state.runner = runner
    yield
    if runner:
        runner.stop.set()


def _starters_fn(ref: LeagueRef) -> Callable[[], dict]:
    return lambda: cache_for(ref).get_or_build("starters:current", lambda: espn_season.league_starters(ref=ref))[0]


def live_leagues(refs: list[LeagueRef]) -> list[tuple]:
    """Every league as the runner takes it: (ref, settings, starters). One whose settings cannot be read is left out
    (logged), never the reason another's feed does not start."""
    out = []
    for r in refs:
        try:
            out.append((r, load(r), _starters_fn(r)))
        except (Exception, SystemExit) as e:  # noqa: BLE001 — load exits on missing settings
            log.warning("live scoring off for %s: %s", r.key, e)
    return out


def warm(ref: LeagueRef) -> None:
    for key, fn in (("week:current", lambda: espn_season.week_state(ref=ref)),
                    ("roster", lambda: espn_season.roster_state(ref=ref)),
                    ("league:current", lambda: espn_season.league_state(ref=ref)),
                    ("waivers", lambda: espn_season.free_agent_pool(ref=ref))):
        try:
            cache_for(ref).get_or_build(key, fn)
        except HTTPException as e:
            print(f"warm-up of {ref.key} {key} failed: {e.detail}")


app = FastAPI(title="FFL season API", lifespan=lifespan)
app.add_middleware(auth.AuthMiddleware)  # every route needs a session or the job token (auth.decide)
# The browser extension (ffl-soc.6.3.2) calls its three public routes from its own origin with a bearer, never a
# cookie. Outermost, so a preflight is answered before AuthMiddleware: extension origins only, no credentials, so no
# session-bound route opens to them (they still need a session cookie the extension never sends).
app.add_middleware(CORSMiddleware, allow_origin_regex=espn_connect.EXTENSION_ORIGINS, allow_methods=["POST"],
                   allow_headers=["authorization", "content-type"], allow_credentials=False, max_age=600)
app.add_exception_handler(auth.SignedOut, auth.signed_out_handler)
app.include_router(auth.router)
app.include_router(espn_connect.router)  # /espn/*: pairing the extension, the cookies, the connection


def _serve(key: str, fn: Callable[[], dict], ttl: float | None = None, *, ref: LeagueRef, page: bool = False) -> dict:
    """`page`: a page's GET, which answers 503 `building` past PAGE_WAIT_S of a first build rather than hold the page."""
    payload, stale = cache_for(ref).get_or_build(key, fn, ttl, wait=PAGE_WAIT_S if page else None)
    return {**payload, "stale_since": stale}


@app.api_route("/health", methods=["GET", "HEAD"])  # HEAD for uptime checks
def health():
    return {"ok": True, "app": "ffl"}


@app.get("/leagues")
def league_list(request: Request):
    """The signed-in user's leagues, their default first: the switcher's rows (name · provider · format). `home` is
    the user's default (the league the web opens with no ?league=). A job's request lists every league through its
    owner."""
    user = (request.scope.get("state") or {}).get("user")
    refs = leagues.for_user(user["id"]) if user else leagues.all_leagues()
    return [{"key": r.key, "name": r.name, "provider": PROVIDERS.get(r.provider, r.provider), "format": _league_format(r),
             "home": r.is_default} for r in refs]


class NameIn(BaseModel):
    name: str


@app.post("/leagues/name")
def league_rename(body: NameIn, ref: LeagueRef = Depends(open_league)):
    """Rename the open league (League settings). 422 on a blank or overlong name."""
    try:
        r = leagues.rename(ref, body.name)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"key": r.key, "name": r.name}


# --- waiver claim groups ("get K of N"): plan file, instant adds, ESPN claims with read-back ---

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[tuple[str, str, int | None], threading.Lock] = {}


def _lock(name: str, ref: LeagueRef) -> threading.Lock:
    """The write lock `name` of a team in its league, one per team so a move by one never 409s another's: "lineup"
    (one move at a time: the answer is read back from ESPN, and two would read each other's half) and "submit" (one
    claims submit at a time: it cancels and reposts ESPN's whole claim list). Co-managers share their team's."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault((name, ref.key, ref.team_id), threading.Lock())


# token -> None while that submit runs, then its answer {status, body}. A phone that leaves the app mid-send loses
# the request ("Load failed") while the server finishes it; the dialog asks GET /claims/submit/{token} for the answer.
_SUBMITS: dict[str, dict | None] = {}
_SUBMIT_LEAGUE: dict[str, tuple] = {}  # token -> (league, user) whose send it was; anyone else's token is a 404
_SUBMITS_KEPT = 20


class GroupIn(BaseModel):
    targets: list[int]
    cuts: list[int]
    open: int = 0


class PlanIn(BaseModel):
    groups: list[GroupIn]


class MoveIn(BaseModel):
    group: int
    add: int
    drop: int | None = None


class SubmitIn(BaseModel):
    replace_outside: bool = False
    # the "Add now" list the dialog showed: Submit refuses (409) when the fresh statuses would add anything else
    expect_now: list[MoveIn] = []
    # the dialog's id for this send, so it can collect the answer if its own request drops
    token: str | None = None


def _instant_adds() -> bool:
    # Read at call time. On unless FFL_INSTANT_ADDS=0 (the FREEAGENT body was accepted on 2026-10-09, ffl-ut0.7).
    return os.environ.get("FFL_INSTANT_ADDS") != "0"


def _roster_size(*, ref: LeagueRef) -> int:
    return int(load(ref)["roster_size"])


def _limits(*, ref: LeagueRef) -> dict:
    return load(ref).get("position_limits", {})


def _positions(data) -> dict:
    """player_id -> position over my roster, the pool and the other rosters: what the position caps are counted on."""
    rows = list(_rostered_rows(data).values()) + list(_pool_rows(data).values()) + data.get("roster", [])
    return {r["player_id"]: r.get("pos") for r in rows}


def _validate(plan, roster, data, status, *, ref: LeagueRef):
    return claims_mod.validate(plan["groups"], roster, set(_pool_rows(data)), _roster_size(ref=ref), status, _instant_adds(),
                               _owners(data), _positions(data), _limits(ref=ref))


def _load_plan(week, max_age=0, *, ref: LeagueRef):
    # a plan the waiver run already processed reads as retired (an empty week); the next save writes that down
    plan = db.claim_plan(week, ref=ref)
    if plan is not None:
        return claims_mod.retire(plan, espn_write.last_waiver_run(max_age, ref=ref))
    # ESPN rolls its week on Tuesday, before the Wednesday run: last week's plan, sent or not, is still the plan
    # until the run retires it (its retired history stays on last week's row); the next save writes it under this week
    last = db.claim_plan(week - 1, ref=ref)
    if last is not None:
        last = claims_mod.retire(last, espn_write.last_waiver_run(max_age, ref=ref))
        if last["groups"] or last["submits"]:
            return {k: v for k, v in last.items() if k != "retired"} | {"week": week}
    return {"week": week, "groups": [], "submits": []}


def _save_plan(plan, *, ref: LeagueRef):
    plan["saved_at"] = datetime.now().isoformat(timespec="seconds")
    db.put_claim_plan(plan, ref=ref)


def _pool_rows(data):
    return {r["player_id"]: r for rows in data["positions"].values() for r in rows}


def _status(data):
    return {i: r.get("status") for i, r in _pool_rows(data).items() if r.get("status")}


def _fresh_status(data, *, ref: LeagueRef):
    """ESPN's statuses now (the pool is cached, and the Wednesday run turns WAIVERS into FREEAGENT); the cached
    ones when the read fails, where unknown counts as WAIVERS."""
    try:
        return {i: v["status"] for i, v in espn_season.pool_status(ref=ref).items() if v.get("status")}
    except Exception:  # noqa: BLE001
        return _status(data)


def _rostered_rows(data):
    """Every other team's players (the pool's `rostered` half): a target another team took keeps his name here."""
    return {r["player_id"]: r for rows in data.get("rostered", {}).values() for r in rows if not r.get("mine")}


def _owners(data):
    """player_id -> the name of the fantasy team that took him, for the claims' "taken by" error."""
    return {i: (r.get("owner") or {}).get("name") or (r.get("owner") or {}).get("abbrev") or "another team"
            for i, r in _rostered_rows(data).items()}


def _players(groups, data):
    # droppable None: the panel reads a non-null droppable as one of my own (its cut picker)
    rows = {i: {**r, "droppable": None, "locked": None} for i, r in _rostered_rows(data).items()} | _pool_rows(data)
    roster = {r["player_id"]: r for r in data.get("roster", [])}
    want = {i for g in groups for i in g["targets"] + g["cuts"]} | set(roster)
    # the schedule and injury fields are the player dialog's header (a claims-panel name opens it)
    keys = ("name", "pos", "team", "add", "ros_adj", "slot", "status", "waiver_date", "droppable", "locked",
            "opponent", "home", "kickoff", "bye", "injury", "injury_note", "return_week")
    return {str(i): {k: (rows.get(i) or roster.get(i)).get(k) for k in keys} for i in want if rows.get(i) or roster.get(i)}


def _locked(roster, data) -> set:
    """Players whose game has started: my locked ones (a claim-only cut no instant add can drop), and the pool's past
    kickoff, locked the moment a Submit adds him. ESPN takes no claim dropping either until the rollover."""
    now = datetime.now(timezone.utc)
    started = {i for i, r in _pool_rows(data).items() if r.get("kickoff") and datetime.fromisoformat(r["kickoff"]) <= now}
    return {p["player_id"] for p in roster if p.get("locked")} | started


def _claims_roster(data, *, ref: LeagueRef):
    """My roster as the claims read it: the cached pool's rows with the slots a fake lineup move (FFL_WRITES=0) put
    players in laid over, as the Roster page does, so a fake move off IR clears the IR block here too."""
    fake = espn_write.fake_slots(ref=ref)
    return [{**p, "slot": fake.get(p["player_id"], p.get("slot"))} for p in data.get("roster", [])]


# The Claims page's GET and save take ESPN's pending read when it is younger than this (any write drops it): a save
# changes nothing on ESPN, and each request paid two serial reads (1.5-2.3 s) before. Submit and fresh=1 read anew,
# once: the plan's retire check reads ESPN and the pending list takes that same read (JUST_READ_S).
CLAIMS_REUSE_S = 60
JUST_READ_S = 5


def _claims_payload(plan, data, status=None, max_age=CLAIMS_REUSE_S, *, ref: LeagueRef):
    roster, status = _claims_roster(data, ref=ref), _status(data) if status is None else status
    last = plan["submits"][-1] if plan["submits"] else None
    ids = set(last["ids"]) if last else set()
    locked = _locked(roster, data)
    now = claims_mod.plan_now(plan["groups"], status, locked)
    expansion, held = claims_mod.split_held(claims_mod.expand(plan["groups"], status, now), locked)
    try:
        pending, perr = espn_write.pending_state(max_age, ref=ref)[0], None
    except espn_write.WriteError as e:
        log.warning("pending claims not read: %s", e)  # the page shows only e.message; the cause is here
        pending, perr = [], e.message
    key = lambda ms: [(m["add"], m["drop"]) for m in ms]  # noqa: E731
    # ESPN holds the plan's claims, in order, once the claims filed on ESPN directly (kept outside) are set aside
    # and only when ESPN numbered them: an unnumbered claim (priority None) means its order is unknown
    on_espn = (bool(last) and perr is None and all(c.get("priority", 0) is not None for c in pending)
               and claims_mod.matches(expansion, [c for c in pending if c["id"] in ids]))
    return {"week": plan["week"], "groups": plan["groups"], "now": now, "claims": expansion, "held": held,
            "errors": _validate(plan, roster, data, status, ref=ref),
            "warnings": claims_mod.cap_warnings(plan["groups"], roster, _positions(data), _limits(ref=ref)),
            "open_spots": claims_mod.open_spots(roster, _roster_size(ref=ref)),
            "position_caps": season.position_caps(roster, _limits(ref=ref)),
            "status": {str(i): s for i, s in status.items()},
            "pending": [{**c, "from_app": c["id"] in ids} for c in pending], "pending_error": perr,
            "last_submit": last,
            # claims only: instant adds already happened, and the plan's free agents are on the roster after a refresh
            "edited_since_submit": bool(last) and key(last["claims"]) != key(expansion),
            "on_espn": on_espn,
            # False under FFL_WRITES=0: every submit goes to the in-memory fake, and the UI must say so
            "writes": espn_write.writes(),
            "players": _players(plan["groups"], data)}


def _pool(ref: LeagueRef) -> dict:
    return _serve("waivers", lambda: espn_season.free_agent_pool(None, ref=ref), ref=ref)


@app.get("/claims")
def claims_get(fresh: bool = False, ref: LeagueRef = Depends(open_league)):
    # fresh=1 (the Submit dialog on open): statuses re-read from ESPN, so "Add now" is what Submit will run
    data = _pool(ref)
    if not fresh:
        return _claims_payload(_load_plan(data["week"], CLAIMS_REUSE_S, ref=ref), data, ref=ref)
    return _claims_payload(_load_plan(data["week"], ref=ref), data, _fresh_status(data, ref=ref), JUST_READ_S, ref=ref)


@app.post("/claims")
def claims_save(body: PlanIn, ref: LeagueRef = Depends(open_league)):
    # a save during a submit would overwrite its record (or be overwritten by it)
    lock = _lock("submit", ref)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "a submit is running")
    try:
        data = _pool(ref)
        plan = {**_load_plan(data["week"], CLAIMS_REUSE_S, ref=ref), "groups": [g.model_dump() for g in body.groups]}
        _save_plan(plan, ref=ref)
        return _claims_payload(plan, data, ref=ref)
    finally:
        lock.release()


def _keep_submit(token, answer, ref: LeagueRef):
    _SUBMITS.pop(token, None)
    _SUBMITS[token] = answer
    _SUBMIT_LEAGUE[token] = (ref.key, ref.user_id)
    while len(_SUBMITS) > _SUBMITS_KEPT:
        old = next(iter(_SUBMITS))
        _SUBMITS.pop(old)
        _SUBMIT_LEAGUE.pop(old, None)


@app.post("/claims/submit")
def claims_submit(body: SubmitIn, ref: LeagueRef = Depends(open_league)):
    if not body.token:
        return _claims_submit(body, ref)
    _keep_submit(body.token, None, ref)
    try:
        res = _claims_submit(body, ref)
    except HTTPException as e:
        _keep_submit(body.token, {"status": e.status_code, "body": {"detail": e.detail}}, ref)
        raise
    except Exception as e:
        _keep_submit(body.token, {"status": 500, "body": {"detail": str(e)}}, ref)
        raise
    _keep_submit(body.token, {"status": 200, "body": res}, ref)
    return res


@app.get("/claims/submit/{token}")
def claims_submit_answer(token: str, ref: LeagueRef = Depends(open_league)):
    """A send's answer by the dialog's token: running, or the status and body the POST answered (404: never arrived,
    or another league's)."""
    if token not in _SUBMITS or _SUBMIT_LEAGUE.get(token) != (ref.key, ref.user_id):
        raise HTTPException(404, "no submit with that token")
    answer = _SUBMITS[token]
    return {"state": "running"} if answer is None else {"state": "done", **answer}


def _claims_submit(body: SubmitIn, ref: LeagueRef):
    lock = _lock("submit", ref)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "a submit is already running")
    try:
        data = _pool(ref)
        plan, roster = _load_plan(data["week"], ref=ref), _claims_roster(data, ref=ref)
        status = _fresh_status(data, ref=ref)
        # the dialog showed an "Add now" list from its own read: instant adds can't be undone, so any other is a 409
        locked = _locked(roster, data)
        now = claims_mod.plan_now(plan["groups"], status, locked)
        if now != [m.model_dump() for m in body.expect_now]:
            raise HTTPException(409, {"error": "statuses changed — review again", "now": now})
        errs = _validate(plan, roster, data, status, ref=ref)
        if errs:
            raise HTTPException(422, {"errors": errs})
        try:
            pending, period = espn_write.pending_state(JUST_READ_S, ref=ref)
        except espn_write.WriteError as e:
            raise _espn_error(e)
        # ESPN's current scoring period, which is what its write bodies want; the plan's week is the cached pool's
        if period is not None and espn_season.league_period(period, ref=ref) != data["week"]:
            # as /lineup does: drop the cached League and pool, or the reload serves the same old week
            espn_season.refresh_league()
            for c in caches_for_league(ref):
                c.drop("waivers")
            raise HTTPException(409, {"error": "ESPN's week changed — reload"})
        last = plan["submits"][-1] if plan["submits"] else None
        wk = data["week"] if period is None else period
        w = SimpleNamespace(pending_claims=lambda: espn_write.pending_claims(ref=ref),
                            cancel_claim=lambda i: espn_write.cancel_claim(i, wk, ref=ref),
                            submit_claim=lambda a, d: espn_write.submit_claim(a, d, wk, ref=ref),
                            add_free_agent=lambda a, d: espn_write.add_free_agent(a, d, wk, ref=ref),
                            reorder_claims=lambda ids: espn_write.reorder_claims(ids, ref=ref))
        res = claims_mod.run_submit(plan["groups"], status, pending, set(last["ids"]) if last else set(), body.replace_outside, w, locked)
        strip = lambda m: {k: m[k] for k in ("group", "add", "drop")}  # noqa: E731
        # ids = what ESPN still holds of ours (sent now, or kept from the last submit when a cancel failed), so the
        # next submit cancels them; with no read-back, assume sent + last
        sent_ids, last_ids = [c["id"] for c in res["sent"]], list(last["ids"]) if last else []
        if res["readback_failed"]:
            ids = list(dict.fromkeys(sent_ids + last_ids))
        else:
            ids = [c["id"] for c in res["pending"] if c["id"] in sent_ids or c["id"] in last_ids]
        plan["submits"].append({"at": datetime.now().isoformat(timespec="seconds"), "now": [strip(m) for m in res["now"]],
                                "claims": [strip(c) for c in res["sent"]], "held": [strip(c) for c in res["held"]],
                                "ids": ids, "match": res["match"]})
        submitted = plan["groups"]
        plan["groups"] = claims_mod.consume(submitted, res["now"])  # landed adds are on the roster now
        _save_plan(plan, ref=ref)
        decs = []
        if _records(ref=ref) and (res["now"] or res["sent"]):
            names = {i: r["name"] for i, r in _pool_rows(data).items()} | {r["player_id"]: r["name"] for r in roster}
            if res["sent"]:
                try:
                    decs.append(db.put_week_claims(data["week"], _mark_fake(claims_mod.decision_row(
                        submitted, names, res["now"], data["week"], len(plan["submits"]), len(plan.get("retired", [])))), ref=ref))
                except db.DBError as e:
                    log.warning("claims not recorded: %s", e)
            decs += [r for r in (_record(_mark_fake(row), ref=ref) for row in claims_mod.free_add_rows(res["now"], names, data["week"])) if r]
        elif res["now"] or res["sent"]:
            log.info("claims not recorded (logging off, or FFL_WRITES=0 without FFL_RECORD_FAKE=1)")
        if res["now"]:
            _roster_changed(ref)
        return {**res, "decisions": decs}
    finally:
        lock.release()


def _roster_changed(ref: LeagueRef):
    """After an add: the pages that show the roster rebuilt inline, so the next one shows the add, not the dropped
    player; the rest are served stale once and rebuilt behind it (all of them inline outlasts the client's 60 s)."""
    espn_season.forget_current_boxes(ref=ref)
    c, *others = caches_for_league(ref)  # every member's pages show the rosters
    for o in (c, *others):
        o.expire_all()
    c.rebuild("waivers", "roster", "week:current", "league:current")


class AddIn(BaseModel):
    add: int
    drop: int | None = None


def _read_roster(data, ref: LeagueRef) -> tuple[dict, int | None]:
    """ESPN's roster flags read now, and its scoring period (None: unsaid); refused once its week is past the page's."""
    try:
        flags = espn_season.roster_flags(espn_season.fresh_league(ref=ref), ref=ref)
        _, period = espn_write.pending_state(JUST_READ_S, ref=ref)
    except espn_write.WriteError as e:
        raise _espn_error(e)
    except Exception as e:  # noqa: BLE001 — the mRoster read
        raise HTTPException(502, {"source": "espn", "error": str(e)})
    if period is not None and espn_season.league_period(period, ref=ref) != data["week"]:
        espn_season.refresh_league()
        for c in caches_for_league(ref):
            c.drop("waivers")
        raise HTTPException(409, {"error": "ESPN's week changed — reload"})
    return flags, period


def _unanswered(what: str, ref: LeagueRef) -> HTTPException:
    """ESPN may have executed a write before the connection died, as /lineup: the pages are read anew."""
    for c in caches_for_league(ref):
        c.drop("waivers")
        c.drop("roster")
    return HTTPException(502, {"source": "espn", "error": f"ESPN did not answer — the {what} may have happened; reload",
                               "uncertain": True})


def _leave_plan(week: int, add: int | None, drop: int | None, ref: LeagueRef):
    """Both out of the claims plan after ESPN took a roster change; a DB error leaves them there, flagged, until edited."""
    try:
        plan = _load_plan(week, CLAIMS_REUSE_S, ref=ref)
        groups = claims_mod.taken_out(plan["groups"], add, drop)
        if groups != plan["groups"]:
            _save_plan({**plan, "groups": groups}, ref=ref)
    except db.DBError as e:
        log.warning("roster changed, but the claims plan not updated: %s", e)


LOCKED_DROP = "his game has started: ESPN won't drop him for a free agent"


@app.post("/roster/add")
def roster_add(body: AddIn, ref: LeagueRef = Depends(open_league)):
    """Add one free agent now, dropping `drop` (None: into an open spot): the quick path beside the claims sheet.
    Statuses and locks are re-read here, and the add runs the claims' own checks as a one-group plan."""
    lock = _lock("submit", ref)  # the claims' lock: an add and a submit never race the roster or the plan
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "a submit or add is already running")
    try:
        data = _pool(ref)
        status = _fresh_status(data, ref=ref)
        if status.get(body.add) != claims_mod.FREE:
            raise HTTPException(409, {"error": "no longer a free agent: put him on the claims sheet"})
        flags, period = _read_roster(data, ref)
        # locks and droppable from this read; slots as the claims see them (the fake's overlay included)
        roster = [{**p, **{k: v for k, v in flags.get(p["player_id"], {}).items() if k in ("locked", "droppable")}}
                  for p in _claims_roster(data, ref=ref)]
        if body.drop is not None and body.drop in _locked(roster, data):
            raise HTTPException(409, {"error": LOCKED_DROP})
        spots = claims_mod.open_spots(roster, _roster_size(ref=ref))
        if body.drop is None and not spots:
            raise HTTPException(409, {"error": "no open roster spot: pick someone to drop"})
        g = {"targets": [body.add], "cuts": [] if body.drop is None else [body.drop], "open": spots if body.drop is None else 0}
        errs = _validate({"groups": [g]}, roster, data, status, ref=ref)
        if errs:
            raise HTTPException(409, {"error": "; ".join(e["reason"] for e in errs)})
        try:
            espn_write.add_free_agent(body.add, body.drop, data["week"] if period is None else period, ref=ref)
        except espn_write.WriteError as e:
            raise _espn_error(e)
        except requests.RequestException as e:
            raise _unanswered("add", ref) from e
        dec = None
        if _records(ref=ref):
            names = {i: r["name"] for i, r in _pool_rows(data).items()} | {r["player_id"]: r["name"] for r in roster}
            row = claims_mod.free_add_rows([{"group": None, "add": body.add, "drop": body.drop}], names, data["week"])[0]
            dec = _record(_mark_fake(row), ref=ref)
        # he is on the roster now, and the dropped player gone: both out of the claims plan
        _leave_plan(data["week"], body.add, body.drop, ref)
        _roster_changed(ref)
        return {"decision": dec}
    finally:
        lock.release()


class DropIn(BaseModel):
    player_id: int


@app.post("/roster/drop")
def roster_drop(body: DropIn, ref: LeagueRef = Depends(open_league)):
    """Drop one player now, nobody added. The claims' checks stay out of it: they refuse an IR player, and any plan
    while one sits on IR with no designation, which is the roster a drop gets unstuck."""
    lock = _lock("submit", ref)  # the claims' lock, as /roster/add
    if not lock.acquire(blocking=False):
        raise HTTPException(409, {"error": "a submit, add or drop is already running"})
    try:
        data = _pool(ref)
        flags, period = _read_roster(data, ref)
        p = flags.get(body.player_id)
        if p is None:
            raise HTTPException(409, {"error": "not on your roster: reload"})
        if p.get("locked"):
            raise HTTPException(409, {"error": "his game has started: ESPN won't drop him now"})
        if p.get("droppable") is False:
            raise HTTPException(409, {"error": "he is on ESPN's undroppable list"})
        try:
            espn_write.drop_player(body.player_id, data["week"] if period is None else period, ref=ref)
        except espn_write.WriteError as e:
            raise _espn_error(e)
        except requests.RequestException as e:
            raise _unanswered("drop", ref) from e
        dec = None
        if _records(ref=ref):
            names = {r["player_id"]: r["name"] for r in data.get("roster", [])}
            name = p.get("name") or names.get(body.player_id, str(body.player_id))
            dec = _record(_mark_fake({"at": decisions_mod.now_iso(), "week": data["week"], "kind": "drop", "source": "app",
                                      "title": f"Week {data['week']} drop: {name}", "decision": f"drop {name}", "facts": {},
                                      "rationale": None, "player_ids": [body.player_id]}), ref=ref)
        _leave_plan(data["week"], None, body.player_id, ref)
        _roster_changed(ref)
        return {"decision": dec}
    finally:
        lock.release()


class LineupMove(BaseModel):
    player_id: int
    to_slot: str


class LineupIn(BaseModel):
    moves: list[LineupMove]


def _decision_prefs(*, ref: LeagueRef) -> dict:
    """The Settings switches; read after ESPN took a move, so a DB error falls back to the defaults, never a 500."""
    try:
        return decisions_mod.merge_prefs(db.get_league_state("decision_prefs", {}, ref=ref), {})
    except (db.DBError, ValueError) as e:
        log.warning("decision prefs unreadable, defaults used: %s", e)
        return dict(decisions_mod.DEFAULT_PREFS)


def _records(*, ref: LeagueRef) -> bool:
    """Real writes record their decisions unless logging is off in Settings; a dev API records only under
    FFL_RECORD_FAKE=1 (a worktree test server, own DB)."""
    return (espn_write.writes() or os.environ.get("FFL_RECORD_FAKE") == "1") and _decision_prefs(ref=ref)["log"]


def _mark_fake(row: dict) -> dict:
    return row if espn_write.writes() else {**row, "title": "[fake] " + row["title"], "facts": {**(row.get("facts") or {}), "fake": True}}


def _record(row: dict, *, ref: LeagueRef) -> dict | None:
    """Store a decision the app just made; the move stands whatever the DB says, so a failure is a warning and no ref."""
    try:
        return {"id": db.add_decision(row, ref=ref), "needs_rationale": row["rationale"] is None}
    except db.DBError as e:
        log.warning("decision not recorded (%s): %s", row["title"], e)
        return None


def _espn_error(e: espn_write.WriteError) -> HTTPException:
    log.warning("ESPN: %s", e)  # the page shows only e.message; the cause is here
    return HTTPException(502, {"source": "espn", "error": e.message})


@app.post("/lineup")
def lineup(body: LineupIn, ref: LeagueRef = Depends(open_league)):
    """Move players between ESPN slots (one transaction), then answer with the Roster page as ESPN now has it.
    Locks are re-read here, not trusted from the page: a game can kick off between the load and the tap."""
    c = cache_for(ref)  # before the acquire: an error here must not leave the lock held
    lock = _lock("lineup", ref)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "a lineup move is already running")
    try:
        data = _serve("roster", lambda: espn_season.roster_state(None, ref=ref), ref=ref)
        # the two reads are independent: both in flight at once (0.45 s + 0.2 s, one after the other)
        with ThreadPoolExecutor(2) as pool:
            reading = pool.submit(lambda: espn_season.roster_flags(espn_season.fresh_league(ref=ref), ref=ref))
            pending = pool.submit(lambda: espn_write.pending_state(ref=ref))
        try:
            flags = reading.result()
            _, period = pending.result()
        except espn_write.WriteError as e:
            raise _espn_error(e)
        except Exception as e:  # noqa: BLE001 — the mRoster read
            raise HTTPException(502, {"source": "espn", "error": str(e)})
        # a league before its first week: ESPN's period is behind the page's week, which is the league's first
        if period is not None and espn_season.league_period(period, ref=ref) != data["week"]:
            # the League is cached up to LEAGUE_TTL_S: drop it and the page, or the Reload rebuilds the same old week
            espn_season.refresh_league()
            c.drop("roster")
            raise HTTPException(409, {"error": "ESPN's week changed — reload"})
        # slots and locks both from this one mRoster read: the cached page may be minutes behind
        # under FFL_WRITES=0 the page shows the fake store's slots, so the moves are validated against those ({} for real)
        roster = espn_season.with_espn_slots(data["cards"], flags, espn_write.fake_slots(ref=ref))
        items, errs = season.lineup_moves([m.model_dump() for m in body.moves], roster, espn_season.load(ref=ref))
        if errs:
            raise HTTPException(409, {"errors": errs})
        dec = None
        if items:
            uncertain = False
            try:
                espn_write.move_lineup(items, data["week"] if period is None else period, ref=ref)  # ESPN's period: what its body wants
            except espn_write.WriteError as e:
                raise _espn_error(e)
            except requests.RequestException:  # ESPN may have executed it before the connection died
                uncertain = True
            # recorded the moment ESPN may have taken the move, whatever the read-back does; a fake move
            # (FFL_WRITES=0) is recorded only under FFL_RECORD_FAKE=1, and nothing with logging off (_records)
            entry = season.lineup_entry(items, data["cards"], data["week"])
            if uncertain:
                entry["facts"]["uncertain"] = True
                entry["decision"] += " — ESPN did not answer; the move may not have happened, check ESPN"
            if _records(ref=ref):
                dec = _record(_mark_fake(entry), ref=ref)
            else:
                log.info("lineup move not recorded (logging off, or FFL_WRITES=0 without FFL_RECORD_FAKE=1): %s", entry["title"])
            # the moved players keep the rows they took (season.reseat), before the read-back reads the seats
            try:
                db.put_seats(season.reseat(items, data["cards"], db.seat_map(ref=ref)), ref=ref)
            except db.DBError as e:
                log.warning("lineup moved but its rows not kept: %s", e)
            espn_season.forget_current_boxes(ref=ref)  # the box scores carry the slots; read them again
            # the Matchup board, the League tile and my Team page show this lineup too: dropped, not expired, which
            # would serve the pre-move board once more; rebuilt behind, and /live ticks so an open board refetches
            _start_rewarm(c, c.drop_prefixes(LINEUP_KEYS))
            for o in caches_for_league(ref)[1:]:  # every other member's boards show this lineup too
                _start_rewarm(o, o.drop_prefixes(LINEUP_KEYS))
            # the claims validate against the pool's roster slots (an IR player with no designation blocks every
            # claim): the next /claims or /players builds it from the moved roster, never from the pre-move one
            c.drop("waivers")
            if uncertain:
                c.drop("roster")
                raise HTTPException(502, {"source": "espn", "error": "ESPN did not answer — it may have moved; reload", "moved": True})
            # the read-back reuses this request's mRoster read, the moves applied (ESPN said EXECUTED): a second
            # read would only say the same; locks cannot have changed in the second since
            moved = {**flags, **{p: {**flags.get(p, {}), "slot": to} for p, _, to in items}}
            try:
                c.put("roster", espn_season.roster_state(None, flags=moved, ref=ref))
            except Exception as e:  # noqa: BLE001 — ESPN took the move; say so, never show the old slots as current
                c.drop("roster")  # the reload this asks for must build from ESPN, not serve the pre-move page
                raise HTTPException(502, {"source": "espn", "error": "moved in ESPN — the read-back failed, reload", "moved": True}) from e
        return {**roster_(ref), "decision": dec}
    finally:
        lock.release()


class SitIn(BaseModel):
    sat: bool


@app.post("/roster/sit/{player_id:int}")
def roster_sit(player_id: int, body: SitIn, ref: LeagueRef = Depends(open_league)):
    """Sit him for the week, or stand him back up: the call is re-made without him (season.roster_cards) and the
    page answers at once. Nothing reaches ESPN. Under the lineup lock, so a move's read-back and a sit never land
    over each other."""
    c = cache_for(ref)  # before the acquire: an error here must not leave the lock held
    lock = _lock("lineup", ref)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "a lineup move is running")
    try:
        data = _serve("roster", lambda: espn_season.roster_state(None, ref=ref), ref=ref)
        before = next((card for card in data["cards"] if card["player_id"] == player_id), None)
        if before is None:
            raise HTTPException(404, f"player {player_id} is not on the roster")
        week = data["week"]
        dec = None
        if before.get("sat") != body.sat:
            try:
                db.put_sit(week, player_id, body.sat, ref=ref)
            except db.DBError as e:
                raise HTTPException(500, f"sit not saved: {e}") from e
            # a fake sit (FFL_WRITES=0) is recorded only under FFL_RECORD_FAKE=1, and nothing with logging off (_records)
            entry = season.sit_entry(before, body.sat, week)
            if _records(ref=ref):
                dec = _record(_mark_fake(entry), ref=ref)
            else:
                log.info("sit not recorded (logging off, or FFL_WRITES=0 without FFL_RECORD_FAKE=1): %s", entry["title"])
        # the cards carry every player field, so the call is re-made from them without an ESPN read
        sat = db.sat_ids(week, ref=ref)
        rows = espn_season.with_sits(data["cards"], sat)
        payload = {k: v for k, v in data.items() if k != "stale_since"}
        c.put("roster", {**payload, "cards": season.roster_cards(rows, espn_season.load(ref=ref), week)})
        if before.get("sat") != body.sat:  # the Matchup board's by-projection lineup leaves him out too (as /lineup)
            _start_rewarm(c, c.drop_prefixes(("week",)))
        return {**roster_(ref), "decision": dec}
    finally:
        lock.release()


# --- the watchlist (ffl/watch.py): the star, the Watch page, and the tick's hourly pass ---

WATCH_SINCE = "2000"  # every signal of the season: an unlit chip still names his last one of its kind


class WatchIn(BaseModel):
    watched: bool


def _watched(data: dict, *, ref: LeagueRef) -> list[dict]:
    """The pool's watched rows still watched now (an unwatch does not rebuild the pool). One now on my roster stops
    being watched: the Watch page is for players I do not have."""
    ids = set(db.watched_ids(ref=ref))
    rows = []
    for r in data.get("watched", []):
        if r["player_id"] not in ids:
            continue
        if r.get("mine"):
            db.put_watch(r["player_id"], False, ref=ref)
        else:
            rows.append(r)
    return rows


WATCH_BASELINES = ("above", "bench", "owner")


def _prune_watch_state(ids: set[int], st: dict | None = None, *, ref: LeagueRef) -> dict:
    """The pass's baselines kept only for the watched ids, written back and returned: an unwatched player's old
    owner would read as a drop when he is watched again. By the watchlist, never by the rows a pass priced: a read
    that missed a watched player keeps his baselines."""
    keep = {str(i) for i in ids}

    def prune(cur):
        out = dict(st if st is not None else (cur or {}))
        for f in WATCH_BASELINES:
            out[f] = {k: v for k, v in (out.get(f) or {}).items() if k in keep}
        return out
    return db.update_league_state("watch_state", prune, {}, ref=ref)


@app.get("/watch/ids")
def watch_ids(ref: LeagueRef = Depends(open_league)):
    return {"ids": db.watched_ids(ref=ref)}


@app.post("/watch/{player_id:int}")
def watch_set(player_id: int, body: WatchIn, ref: LeagueRef = Depends(open_league)):
    """Watch him or stop. Nothing reaches ESPN and nothing is a decision. A newly watched player the cached pool
    has no row for (a free agent deeper than its lists) rebuilds it behind the next request."""
    was = player_id in db.watched_ids(ref=ref)
    db.put_watch(player_id, body.watched, ref=ref)
    if not body.watched:
        _prune_watch_state(set(db.watched_ids(ref=ref)), ref=ref)
    if body.watched and not was:
        c = cache_for(ref)
        cached = c.peek("waivers")
        if cached is not None and player_id not in {r["player_id"] for r in cached.get("watched", [])}:
            c.expire("waivers")
    return {"watched": body.watched, "ids": db.watched_ids(ref=ref)}


@app.get("/watch")
def watch_page(ref: LeagueRef = Depends(open_league)):
    data = _serve("waivers", lambda: espn_season.free_agent_pool(None, ref=ref), ref=ref, page=True)
    groups = watch.page(_watched(data, ref=ref), db.watch_signals(WATCH_SINCE, ref=ref), datetime.now().astimezone())
    return {"week": data["week"], "ros_week": data.get("ros_week", data["week"]), "groups": groups,
            "ids": db.watched_ids(ref=ref), "stale_since": data["stale_since"]}


def _live_for(week: int | None, ref: LeagueRef) -> bool:
    """Whether the feed's stored points belong to `week`. The state is tagged with the week the
    runner scored (live.State.week_for); after Monday night it keeps last week's totals
    until the next kickoff, while the week payload has already rolled over, so a plain "is this the
    current week" check would lay last week's points on this week's zeros. A league before its first week pages
    a week the feed has not reached, so it gets nothing either."""
    return week is None or week == live.STATE.week_for(ref.key)


def _live_points(week: int | None, ref: LeagueRef) -> dict[int, float]:
    """The league's live overlay for `week`: only the week the feed scored, only once it has scored something."""
    points = live.STATE.points_for(ref.key)
    if not points or not _live_for(week, ref):
        return {}
    return points


def _live_games(week: int | None, ref: LeagueRef) -> dict[str, dict]:
    """Game clocks for the overlay (the NFL's, one for every league), gated like the league's points."""
    if not live.STATE.games or not _live_for(week, ref):
        return {}
    return live.STATE.games


def _live_stats(week: int | None, ref: LeagueRef) -> dict[int, dict]:
    """Raw stat rows for the overlay's stat lines, gated like the league's points."""
    if not live.STATE.stats or not _live_for(week, ref):
        return {}
    return live.STATE.stats


def _scoring(*, ref: LeagueRef) -> list[dict] | None:
    """The league's stat table for the overlay's scoring breakdown; None (no breakdown) when the
    settings file cannot be read, rather than failing the page."""
    try:
        return live.box_items(load(ref))
    except (Exception, SystemExit):  # noqa: BLE001 — load() exits when the file is missing
        return None


def _playoff_weeks(*, ref: LeagueRef) -> list[int]:
    """The fantasy playoffs' NFL weeks, for the NFL tab's flags; none when the settings file cannot be read."""
    try:
        return load(ref).get("playoff_weeks", [])
    except (Exception, SystemExit):  # noqa: BLE001 — load() exits when the file is missing
        return []


def _sigma() -> dict:
    """The win meter's spread per position (the fallback table when calibrate has not fitted one)."""
    return calibrate.load_sigma()[0]


FEED_ROWS = 5


def _plays(data: dict, limit: int | None = None, *, ref: LeagueRef) -> list[dict]:
    """The feed rows of one board's two teams, newest first, sided for that board. The runner's store is the
    week it last scored (after Tuesday's rollover still last week's); any other week reads its stored rows,
    the in-game plays it recorded and any stat correction after it."""
    sides = [s for s in (data.get("me"), data.get("opp")) if s]
    if not sides:
        return []
    teams = {s.get("team_id") for s in sides}
    try:
        store = _play_store(data.get("week"), ref=ref)
    except db.DBError as e:
        log.warning("plays for week %s not read: %s", data.get("week"), e)
        return []
    return plays_mod.for_board(store.latest(limit, teams=teams), sides[0].get("team_id"))


def _lane(ref: LeagueRef):
    """The runner's lane of a league (week, store, roster, table). None: no runner, or one that does not score that
    league."""
    runner = getattr(app.state, "runner", None)
    return runner.lane(ref.key) if runner is not None else None


def _play_store(week: int, *, ref: LeagueRef) -> plays_mod.Store:
    """The runner's store of the league when it holds `week`, else that week's rows, plays and called-back rows
    from the DB."""
    lane = _lane(ref)
    if lane is not None and lane.store is not None and lane.week == week:
        return lane.store
    return plays_mod.Store(week, ref=ref)


def _record_plays(week: int, entries: list[dict], *, ref: LeagueRef) -> int:
    """NFL plays read off ESPN's drives into a league's `week` feed store, with that week's starters; the number
    of called-back rows the week holds after."""
    lane = _lane(ref)
    live_week = lane is not None and lane.week == week and lane.roster
    roster = lane.roster if live_week else plays_mod.roster_index(espn_season.league_starters(week, ref=ref))
    table = lane.table if live_week else fastcast.scoring_table(load(ref))
    store = _play_store(week, ref=ref)
    store.record(entries, roster, table)
    return len(store.called)


FINAL_PLAYS_AFTER = 30 * 60  # ESPN's drives can lag the final whistle: a game is read this long after it is seen final
_FINAL_SEEN: dict[str, float] = {}  # event id -> when the tick first saw it final


def final_plays() -> dict:
    """The tick's step: each finished game of the NFL tab's week and the one before whose plays ESPN's drives have
    not written yet, read once it has been final FINAL_PLAYS_AFTER, so every game's plays (and the plays called back
    in it) are ESPN's final word whether or not anyone opened it on the NFL tab. Into every league's feed, each
    league keeping its own record of the games read; a game's drives are fetched once for all of them."""
    shown = nfl.scoreboard(None)[0]["week"]
    out: dict[str, int] = {}
    # its own record of the games read: a game opened on the NFL tab mid-game has ESPN rows for what had been
    # played, not ESPN's final word
    done = {r.key: set(db.get_league_state("final_plays_done", [], ref=r)) for r in leagues.joined()}
    refs = {r.key: r for r in leagues.joined()}
    for week in (shown - 1, shown):
        if week < 1:
            continue
        now, due = time.time(), []
        for g in nfl.scoreboard(week)[0]["games"]:
            if g["status"] == "post" and any(g["event_id"] not in d for d in done.values()) \
                    and now - _FINAL_SEEN.setdefault(g["event_id"], now) >= FINAL_PLAYS_AFTER:
                due.append(g)
        entries: dict[str, list[dict]] = {}
        for g in due:
            clubs = (g["away"]["abbr"], g["home"]["abbr"])
            drives, _ = nfl.drives(g["event_id"], g["status"], {g["away"]["id"]: clubs[0], g["home"]["id"]: clubs[1]})
            entries[g["event_id"]] = playbook.from_drives(drives, g["event_id"], week, clubs)
        for key, d in done.items():
            games = [g for g in due if g["event_id"] not in d]
            plays_ = [e for g in games for e in entries[g["event_id"]]]
            if not plays_:
                continue
            _record_plays(week, plays_, ref=refs[key])
            out[str(week)] = max(out.get(str(week), 0), len(games))
            d |= {g["event_id"] for g in games}
            db.update_league_state("final_plays_done", lambda cur, d=d: sorted(set(cur or []) | d), [], ref=refs[key])
    return out


def _week_payload(data: dict, ref: LeagueRef) -> dict:
    """A board with the league's live points laid on and its feed riding along, so one live tick refreshes both."""
    wk = data["week"]
    return {**live.overlay_week(data, _live_points(wk, ref), _live_games(wk, ref), _live_stats(wk, ref),
                                _scoring(ref=ref), _sigma()),
            "plays": _plays(data, FEED_ROWS, ref=ref)}


def _board(n: int | None, team: int | None, *, ref: LeagueRef, page: bool = False) -> dict:
    """My week's board, or with `team` the board of that team's game; each cached under its own key."""
    if team is None:
        return _serve("week:current" if n is None else f"week:{n}", lambda: espn_season.week_state(n, ref=ref), ref=ref, page=page)
    return _serve(f"week:{n or 'current'}:{team}", lambda: espn_season.week_state(n, team=team, ref=ref), ref=ref, page=page)


@app.get("/week")
def week_current(ref: LeagueRef = Depends(open_league)):
    return _week_payload(_board(None, None, ref=ref, page=True), ref)


@app.get("/plays")
def plays_(team: int | None = None, week: int | None = None, limit: int | None = Query(None, ge=1),
           ref: LeagueRef = Depends(open_league)):
    """Every feed row of one game's week, newest first (the /plays page): mine, or with `team` that team's;
    `week` (a finished week's board links its own) else the current one; `limit` the newest that many (the
    Matchup board's strip, refetched alone when a /live delta moves one of its players). `me`/`opp` name the two sides the
    way the board does; `current` says whether the week is the current one (the way back is then `/`)."""
    runner = _lane(ref)
    current = _board(None, None, ref=ref)
    if team is None:
        data = current if week in (None, current["week"]) else _board(week, None, ref=ref)
    else:
        data = _board(week or (runner.week if runner and runner.week else None), team, ref=ref)
    club = lambda s: {k: s.get(k) for k in ("team_id", "team", "abbrev")} if s else None  # noqa: E731
    return {"week": data["week"], "current": data["week"] == current["week"], "live": nfl.games_on(),
            "mine": data.get("mine", True),
            "game_on": live.game_on([data.get("me"), data.get("opp")], _live_games(data["week"], ref)),
            "me": club(data.get("me")), "opp": club(data.get("opp")), "plays": _plays(data, limit, ref=ref),
            "stale_since": data.get("stale_since")}


@app.get("/week/{n}")
def week(n: int, team: int | None = None, ref: LeagueRef = Depends(open_league)):
    """My week's board, or with `team` the board of that team's game (a League scoreboard tile)."""
    return _week_payload(_board(n, team, ref=ref, page=True), ref)


@app.get("/team/{team_id}")
def team(team_id: int, ref: LeagueRef = Depends(open_league)):
    """Any fantasy team's roster for the current week (the team page), the league's live points laid on."""
    data = _serve(f"team:{team_id}", lambda: espn_season.team_state(team_id, ref=ref), ref=ref, page=True)
    wk = data["week"]
    side = live.overlay_side(data["side"], _live_points(wk, ref), _live_games(wk, ref), _live_stats(wk, ref),
                             _scoring(ref=ref))
    # attached on every request, outside the cached build, as /roster does
    entries = outlook.load(wk, [r["player_id"] for g in ("lineup", "bench", "ir") for r in side[g]])
    return {**data, "side": {**side, **{g: outlook.attach_plain(side[g], entries) for g in ("lineup", "bench", "ir")}}}


@app.get("/trade")
def trade(team: int, give: list[int] = Query(default=[]), get: list[int] = Query(default=[]),
          ref: LeagueRef = Depends(open_league)):
    """Both rosters of a trade with `team`, and with players picked, what it does to each side's lineups. Writes nothing."""
    # under team:, so whatever drops the team page (a move, a refresh) drops this too
    data = _serve(f"team:{team}:trade", lambda: espn_season.trade_rosters(team, ref=ref), ref=ref, page=True)
    if team == espn_season.my_team_id(None, ref) or not data["me"] or not data["them"]:
        raise HTTPException(404, "no such team to trade with")
    if not {*give} <= {p["player_id"] for p in data["me"]} or not {*get} <= {p["player_id"] for p in data["them"]}:
        raise HTTPException(400, "a picked player is not on that roster")
    week, byes = data["ros_week"], data["byes"]
    # read here, not in the cached build: a failed fetch must not stick for as long as the team page does
    market = fantasycalc.values(data["market_format"])

    def rows(side: list[dict]) -> list[dict]:
        out = [{**{k: p.get(k) for k in ("player_id", "name", "pos", "team", "injury", "return_week")},
                "ros_adj": season.ros_adj(p, week), "bye_week": byes.get(p["team"]), "market": market.get(p["player_id"])}
               for p in side]
        return sorted(out, key=lambda r: -r["ros_adj"])
    price = None
    if give or get:
        price = {**season.trade_delta(data["me"], data["them"], give, get, data["settings"], byes, week),
                 "market": fantasycalc.totals(give, get, market)}
    return {"ros_week": week, "stale_since": data["stale_since"], "me": rows(data["me"]), "them": rows(data["them"]),
            "price": price}


@app.get("/trades")
def trades(ref: LeagueRef = Depends(open_league)):
    """My pending trade offers, sent and received (the Roster page's cards). An unreadable ESPN is a 502, never "none"."""
    try:
        return {"offers": espn_season.trade_offers(ref=ref)}
    except espn_write.WriteError as e:
        log.warning("trade offers not read: %s", e)  # the page shows only e.message
        raise HTTPException(502, e.message) from e


class TradeAnswerIn(BaseModel):
    accept: bool


@app.post("/trades/{trade_id}/answer")
def answer_trade(trade_id: str, body: TradeAnswerIn, ref: LeagueRef = Depends(open_league)):
    """Accept or decline an offer to my team on ESPN, after a fresh read says it is still open and not my own; the
    answer is recorded as a decision. Answers ESPN's status for it."""
    c = cache_for(ref)
    lock = _lock("trade", ref)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "a trade answer is already running")
    try:
        try:
            offer = next((o for o in espn_season.trade_offers(0, ref=ref) if o["id"] == trade_id), None)
            _, period = espn_write.pending_state(JUST_READ_S, ref=ref)  # the same read: ESPN's week, what its body wants
        except espn_write.WriteError as e:
            raise _espn_error(e)
        if offer is None or not offer["incoming"]:
            raise HTTPException(409, {"error": "That offer is no longer open on ESPN — reload"})
        week = period or espn_season.fresh_league(ref).current_week
        try:
            status = espn_write.answer_trade(trade_id, body.accept, week, ref=ref)
        except espn_write.WriteError as e:
            raise _espn_error(e)
        except requests.RequestException:  # ESPN may have taken it before the connection died: recorded all the same
            status = "NO ANSWER"
        entry = season.trade_entry(offer, body.accept, status, week)
        dec = _record(_mark_fake(entry), ref=ref) if _records(ref=ref) else None
        if body.accept or status == "NO ANSWER":  # both rosters may have changed (or will, after review)
            c.drop_prefixes(("roster", "team:"))
        if status == "NO ANSWER":
            raise HTTPException(502, {"source": "espn", "error": "ESPN did not answer — the trade may have gone through; check ESPN"})
        return {"status": status, "decision": dec}
    finally:
        lock.release()


def _nfl_board(week: int, *, ref: LeagueRef) -> dict | None:
    """My Matchup board in the open league for `week`, live points laid on, for the NFL pages. The board failing
    (ESPN fantasy down) answers None: the pages go unmarked, never unserved."""
    try:
        data = _week_payload(_board(None, None, ref=ref), ref)
        if data["week"] != week:
            data = _week_payload(_board(week, None, ref=ref), ref)
    except HTTPException as e:
        log.warning("nfl marks off, no board for week %s: %s", week, e.detail)
        return None
    except (SystemExit, espn_auth.NoConnection) as e:  # no settings, or nobody's cookies read it: NFL pages need none
        log.warning("nfl marks off, no league config for week %s: %s", week, e)
        return None
    return data


def _nfl_sides(week: int, *, ref: LeagueRef) -> tuple[list[dict], list[dict]] | None:
    """My starters and my opponent's for `week` (the Matchup board's), for the NFL pages' marks. None when the
    board failed, and the game page says so rather than reading as "none of mine played"."""
    data = _nfl_board(week, ref=ref)
    if data is None:
        return None
    return (data.get("me") or {}).get("lineup", []), (data.get("opp") or {}).get("lineup", [])


def _nfl_teams(week: int, *, ref: LeagueRef) -> dict | None:
    """The two fantasy teams of my game in `week` (id, name, owner, mark, record), heading the game page's In this game table;
    `opp` None on a bye, the whole None when the board failed."""
    data = _nfl_board(week, ref=ref)
    if data is None:
        return None
    keys = ("team_id", "team", "owner", "abbrev", "logo", "wins", "losses", "ties")
    club = lambda s: {k: s.get(k) for k in keys} if s else None  # noqa: E731
    return {"me": club(data.get("me")), "opp": club(data.get("opp"))}


def _nfl_starters(week: int, *, ref: LeagueRef) -> tuple[list[dict], list[dict]]:
    """My starters and my opponent's for the scoreboard's per-club counts, which need only each one's club. The
    Matchup board's week reads its cached board; any other week reads the box scores' starters (league_starters,
    about a second cold) rather than pricing that week's board, which is 7-10 s cold. Failing, the scoreboard
    goes unmarked, never unserved."""
    try:
        if _board(None, None, ref=ref)["week"] == week:
            return _nfl_sides(week, ref=ref) or ([], [])
        me = espn_season.my_team_id(espn_season.fresh_league(ref), ref)
        for game in espn_season.league_starters(week, ref=ref)["games"]:
            if any(s["team_id"] == me for s in game):
                return (next(s["lineup"] for s in game if s["team_id"] == me),
                        next((s["lineup"] for s in game if s["team_id"] != me), []))
        return [], []
    except HTTPException as e:
        log.warning("nfl marks off, no board for week %s: %s", week, e.detail)
    except (Exception, SystemExit) as e:  # noqa: BLE001 — ESPN fantasy down, or no league config
        log.warning("nfl marks off, no starters for week %s: %s", week, e)
    return [], []


def _nfl_scoreboard(week: int | None) -> tuple[dict, str | None]:
    try:
        return nfl.scoreboard(week)
    except Exception as e:  # noqa: BLE001 — a cold outage, nothing cached to serve
        raise HTTPException(502, {"source": "espn-nfl", "error": str(e)})



NFL_WEEKS = 18  # the NFL tab's week picker: the league's regular season is 18 games, not the fantasy 14


def _by_club(players: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for p in players:
        out[p["team"]] = out.get(p["team"], 0) + 1
    return out


@app.get("/nfl")
def nfl_scoreboard(week: int | None = None, ref: LeagueRef = Depends(open_league)):
    """Every NFL game of the week, live first then by kickoff window, my games first in each (the NFL tab)."""
    sb, stale = _nfl_scoreboard(week)
    if week is None:
        current = sb["week"]
    else:
        try:
            current = _nfl_scoreboard(None)[0]["week"]
        except HTTPException:  # the picker's "this week" mark is not worth failing the requested week
            current = sb["week"]
    # ESPN's page names its week; when it does not, the week asked for. With neither, no week is known and the
    # live gate would pass anything for None, so the feed's clocks stay off (another week's must not land on these
    # games) and so do the marks.
    wk = sb["week"] or week
    games = nfl.overlay(sb["games"], _live_games(wk, ref)) if wk is not None else sb["games"]
    mine, opp = _nfl_starters(wk, ref=ref) if wk is not None else ([], [])
    return {"week": wk, "current": current, "weeks": NFL_WEEKS, "playoff_weeks": _playoff_weeks(ref=ref),
            "live": any(nfl.is_live(g) for g in games),
            "sections": nfl.board(games, _by_club(mine), _by_club(opp)), "byes": sb["byes"], "stale_since": stale}


@app.get("/nfl/{week}/{team}")
def nfl_game(week: int, team: str, ref: LeagueRef = Depends(open_league)):
    """One game, by either club: its header, the starters of mine and my opponent's in it, its scoring plays and
    every drive, plays marked for those starters. 404 for an unknown club or a bye."""
    abbr = nfl.club(team)
    if abbr not in nfl.CLUBS:
        raise HTTPException(404, f"no club {team}")
    sb, stale = _nfl_scoreboard(week)
    game = next((g for g in sb["games"] if abbr in (g["away"]["abbr"], g["home"]["abbr"])), None)
    if game is None:
        raise HTTPException(404, f"no game for {abbr} in week {week}")
    game = nfl.overlay([game], _live_games(week, ref))[0]
    clubs = (game["away"]["abbr"], game["home"]["abbr"])
    ids = {game["away"]["id"]: clubs[0], game["home"]["id"]: clubs[1]}
    try:
        drives, stale2 = nfl.drives(game["event_id"], game["status"], ids)
    except Exception as e:  # noqa: BLE001 — cold outage on this game's feed
        raise HTTPException(502, {"source": "espn-nfl", "error": str(e)})
    runner = getattr(app.state, "runner", None)
    # another week, or no starters read yet, waits for the tick: this page polls every 15 s. Every league the
    # runner scores that week gets the plays.
    lanes = [ln for ln in (runner.lanes if runner is not None else []) if ln.store is not None and ln.week == week and ln.roster]
    if lanes:
        entries = playbook.from_drives(drives, game["event_id"], week, clubs)
        for ln in lanes:
            try:
                ln.store.record(entries, ln.roster, ln.table)
            except Exception as e:  # noqa: BLE001 — the page never fails on the play store
                log.warning("plays of %s not recorded for %s: %s", game["event_id"], ln.key, e)
    sides = _nfl_sides(week, ref=ref)
    mine, opp = ([p for p in side if p.get("team") in clubs] for side in (sides or ([], [])))
    named = lambda ps: {p["player_id"]: p["name"] for p in ps if p["player_id"] > 0}  # noqa: E731
    dst = lambda ps: {p["team"]: p["name"] for p in ps if p["player_id"] < 0}  # noqa: E731
    marked = nfl.mark(drives, named(mine), named(opp), dst(mine), dst(opp), clubs)
    return {"week": week, "live": nfl.is_live(game),
            "game": {**game, "mine": len(mine), "opp": len(opp)},
            "marked": sides is not None,  # False: the Matchup board failed, so no play could be marked
            "starters": {"me": mine, "opp": opp},  # whole board players: a tap opens the Matchup breakdown
            "teams": _nfl_teams(week, ref=ref),
            "scoring": nfl.scoring_plays(marked), "drives": marked, "stale_since": stale or stale2}


PLAYER_TTL = 600.0  # a game log moves once a week; the live week rides on the feed, not this cache


@app.get("/player/{player_id}")
def player(player_id: int, ref: LeagueRef = Depends(open_league)):
    """One player's game log, this season and last (the season modal), the live week from the feed."""
    data = _serve(f"player:{player_id}", lambda: espn_season.player_card(player_id, ref=ref), PLAYER_TTL, ref=ref)
    wk = data["current_week"]
    row, scoring = _live_stats(wk, ref).get(player_id), _scoring(ref=ref)
    if row and scoring:
        data = player_card.with_live(data, wk, row, scoring, _live_games(wk, ref).get(data["team"]))
    return data


@app.get("/live")
def live_stream(request: Request, league: str | None = Query(None), moves: bool = Query(False)):
    """Server-sent events: whenever the ?league= league's live points change (none: the user's default; a league
    they are not in, or none at all, ticks moves only) the JSON `live.delta` of what changed since this stream last
    sent (`data: <version>` while the league has no scored week), `data: m<n>` when any league's move was logged
    (its pages already rebuilt), and a comment every 15 s so the proxy keeps the connection open. A live page lays
    a delta on (web/lib/overlay.ts) or refetches its GET; Transactions and Players refresh on a move only, and
    ask with `moves=1` for nothing else. Never a 404: an EventSource would retry it every 3 s for good."""
    try:
        ref = None if moves else open_league(request, league)
    except HTTPException:
        ref = None
    key = ref.key if ref else None
    # read once per stream: the league's scoring and the win meter's spread change weekly at most, and a page
    # reopens its stream far more often than that
    scoring, sigma = (_scoring(ref=ref), _sigma()) if ref else (None, {})

    def gen():
        seen = live.STATE.tick(key)
        sent = live.opened(live.STATE.view(key)) if key else None
        yield live.stream_open(seen)
        while True:
            cur = live.STATE.wait_for_tick(key, seen, timeout=15.0)
            body = None
            if key and cur[0] != seen[0]:
                body, sent = live.delta(sent, live.STATE.view(key), scoring, sigma)
            lines = live.stream_lines(seen, cur, body)
            seen = cur
            yield from lines or [": keepalive\n\n"]
    return StreamingResponse(gen(), media_type="text/event-stream",
                             # no-transform: Next's compression would otherwise gzip the stream and hold it in a
                             # buffer the browser never sees a byte of
                             headers={"cache-control": "no-cache, no-transform", "x-accel-buffering": "no"})


@app.get("/live/status")
def live_status():
    return live.STATE.snapshot()


@app.get("/sources/status")
def sources_status():
    """Each projection source's health: last success, rows per position, the error while failing
    (this process's view over the last one saved, so a fresh restart still shows yesterday's)."""
    return sources.on_only({**(db.get_state("source_status", {}) or {}), **sources.status_snapshot()})


_PRESETS = threading.Lock()  # one preset write at a time: each reads the store, changes it, writes it back


def _player_presets(*, ref: LeagueRef) -> dict:
    """The member's Players table views: every league's (0024), whichever league the page is open on."""
    return player_views.load(db.get_state("player_presets", user_id=ref.user_id))


@app.get("/players")
def players(pos: Literal["QB", "RB", "WR", "TE", "D/ST", "K", "FLEX", "ALL"] | None = None, q: str | None = None,
            fa: bool | None = None, preset: str | None = None, cols: str | None = None, sort: str | None = None,
            f: list[str] | None = Query(None), ref: LeagueRef = Depends(open_league)):
    # The view (ffl-8iz): a saved preset (the default when none is named, or one since deleted) with
    # the URL's overrides laid over. Free agents by default; fa=0 adds every rostered player. A search
    # spans every position and both halves and ignores the filters: a lookup must not miss a man.
    q = (q or "").strip() or None
    store = _player_presets(ref=ref)
    try:
        view = player_views.resolve(store, preset, player_views.parse_params(pos=pos, fa=fa, cols=cols, f=f, sort=sort))
    except ValueError as e:
        raise HTTPException(422, {"error": str(e)}) from e
    data = _serve("waivers", lambda: espn_season.free_agent_pool(None, ref=ref), ref=ref, page=True)
    rostered = data.get("rostered", {})  # absent from a pool cached before it existed
    capped = False
    if q:
        found = [r for half in (data["positions"], rostered) for rows in half.values() for r in rows
                 if season.name_matches(r, q)]
    else:
        # an Availability filter naming theirs or mine can only match the rostered half
        wants_rostered = any(f["field"] == "avail" and {"theirs", "mine"} & set(f["value"]) for f in view["filters"])
        halves = (data["positions"],) if view["fa"] and not wants_rostered else (data["positions"], rostered)
        spans = player_views.covers(view["pos"])
        found = [r for half in halves for p, rows in half.items() if p in spans for r in rows]
    # read on every request, as /roster attaches its outlooks: a finished write shows on the next load
    written = outlook.written(data["week"], [r["player_id"] for r in found])
    rows = [{"owner": None, "mine": False, **r, "has_outlook": r["player_id"] in written}
            for r in season.rank_players(found)]
    if not q:
        rows = player_views.filter_players(rows, view["filters"])
        if view["pos"] in player_views.GROUPS and not view["filters"]:
            rows, capped = player_views.cap(rows, view["sort"])
    return {"week": data["week"], "pos": None if q else view["pos"], "q": q, "fa": view["fa"], "rows": rows,
            "view": view, "capped": capped, "presets": store["presets"], "default": store["default"],
            "roster": data.get("roster", []),  # my players, for the row's comparison dropdown
            # the week ROS starts from, and whether this week's games are all played (no week term)
            "ros_week": data.get("ros_week", data["week"]), "week_over": data.get("week_over", False),
            "ros_source": data.get("ros_source", "season"), "stale_since": data["stale_since"]}


def _preset_write(change: Callable[[dict], dict], *, ref: LeagueRef) -> dict:
    """Read the presets, change them, write them back, under the lock. ValueError → 422, KeyError → 404."""
    with _PRESETS:
        try:  # read and write in one locked transaction (update_state): another process's write is not lost either
            return db.update_state("player_presets", lambda raw: change(player_views.load(raw)), user_id=ref.user_id)
        except ValueError as e:
            raise HTTPException(422, {"error": str(e)}) from e
        except KeyError as e:
            raise HTTPException(404, {"error": f"no preset {e.args[0]!r}"}) from e


@app.get("/players/presets")
def player_presets(ref: LeagueRef = Depends(open_league)):
    return _player_presets(ref=ref)


@app.post("/players/presets")
def player_preset_create(body: dict, ref: LeagueRef = Depends(open_league)):
    pid = uuid.uuid4().hex[:8]
    return {**_preset_write(lambda s: player_views.create(s, body, pid), ref=ref), "id": pid}


@app.post("/players/presets/default")
def player_preset_default(body: dict, ref: LeagueRef = Depends(open_league)):
    return _preset_write(lambda s: player_views.set_default(s, body.get("id")), ref=ref)


@app.post("/players/presets/{pid}")
def player_preset_update(pid: str, body: dict, ref: LeagueRef = Depends(open_league)):
    return _preset_write(lambda s: player_views.update(s, pid, body), ref=ref)


@app.post("/players/presets/{pid}/delete")
def player_preset_delete(pid: str, ref: LeagueRef = Depends(open_league)):
    return _preset_write(lambda s: player_views.delete(s, pid), ref=ref)


@app.get("/league")
def league_(week: int | None = None, ref: LeagueRef = Depends(open_league)):
    data = _serve(f"league:{week or 'current'}", lambda: espn_season.league_state(week, ref=ref), ref=ref, page=True)
    return live.overlay_league(data, _live_points(data["week"], ref), _live_games(data["week"], ref), _sigma())


LOGO_TTL = 24 * 3600.0


@app.get("/logo/{team_id}")
def logo(team_id: int, ref: LeagueRef = Depends(open_league)):
    """A fantasy team's logo, fetched with the league cookies (ESPN refuses an owner's upload
    without them) and held for a day. A missing or failed logo is a 404; the UI shows its tile."""
    try:
        body, ctype = cache_for(ref).get_or_build(f"logo:{team_id}", lambda: espn_season.team_logo(team_id, ref=ref), ttl=LOGO_TTL)[0]
    except Exception as e:  # noqa: BLE001 — any failure means "no logo", never a traceback
        raise HTTPException(status_code=404, detail={"source": "espn", "error": str(e)})
    return Response(content=body, media_type=ctype, headers={"cache-control": f"private, max-age={int(LOGO_TTL)}"})


@app.get("/transactions")
def transactions(ref: LeagueRef = Depends(open_league)):
    """The league's adds, drops and trades as moves (an add beside the drop it made room with)."""
    return _serve("transactions", lambda: espn_season.transactions_state(ref=ref), ref=ref, page=True)


@app.get("/decisions")
def decisions_(week: int | None = None, kind: str | None = None, open_: bool = Query(False, alias="open"),
               ref: LeagueRef = Depends(open_league)):
    """The decision journal, newest first: the app's moves and what sessions recorded, filtered for the page."""
    rows = db.decisions(ref=ref)
    weeks = sorted({r["week"] for r in rows if r["week"] is not None}, reverse=True)
    rows = [r for r in rows if (week is None or r["week"] == week) and (kind is None or r["kind"] == kind)
            and (not open_ or r["rationale"] is None or r["outcome"] is None)]
    return {"decisions": rows, "weeks": weeks}


@app.get("/decisions/presets")
def decision_presets():
    return {k: [{"key": key, "label": label} for key, label in v] for k, v in decisions_mod.PRESETS.items()}


@app.get("/decisions/prefs")
def decision_prefs(ref: LeagueRef = Depends(open_league)):
    return _decision_prefs(ref=ref)


@app.post("/decisions/prefs")
def decision_prefs_set(body: dict, ref: LeagueRef = Depends(open_league)):
    """Settings: `log` off stops the app recording its moves (and asking why); `page` off hides the Decisions page."""
    try:
        return db.update_league_state("decision_prefs", lambda cur: decisions_mod.merge_prefs(cur or {}, body), {},
                                      ref=ref)
    except ValueError as e:
        raise HTTPException(422, {"error": str(e)}) from e


class DecisionEdit(BaseModel):
    rationale: list[str] | None = None
    note: str | None = None
    outcome: str | None = None


@app.post("/decisions/{decision_id:int}")
def decision_edit(decision_id: int, body: DecisionEdit, ref: LeagueRef = Depends(open_league)):
    """Give a decision its reason (presets, or Other with a note) and, later, its outcome. Only the fields sent change."""
    row = db.decision(decision_id, ref=ref)
    if row is None:
        raise HTTPException(404, f"no decision {decision_id}")
    sent = body.model_fields_set
    fields = {}
    if "rationale" in sent or "note" in sent:
        keys = body.rationale if "rationale" in sent else row["rationale"]
        note = body.note if "note" in sent else row["rationale_note"]
        reason = {"rationale": keys or None, "rationale_note": (note or "").strip() or None}
        # the form sends the reason back with an outcome; one already stored stands as it is (imported rows hold
        # Other with no note, which today's rule refuses), so only a changed reason is checked and written
        if reason != {k: row[k] for k in reason}:
            if err := decisions_mod.validate_rationale(row["kind"], keys, note):
                raise HTTPException(422, {"error": err})
            fields |= reason
    if "outcome" in sent:
        text = (body.outcome or "").strip() or None
        fields |= {"outcome": text, "outcome_at": decisions_mod.now_iso() if text else None}
    return db.update_decision(decision_id, fields, ref=ref) if fields else row


@app.get("/player/{player_id}/transactions")
def player_transactions(player_id: int, ref: LeagueRef = Depends(open_league)):
    """One player's moves this season (the season modal's Transactions section), off the cached
    /transactions payload: no ESPN call of its own."""
    data = _serve("transactions", lambda: espn_season.transactions_state(ref=ref), ref=ref)
    history = season.player_transactions(data["moves"], player_id)
    try:  # the draft row is the oldest; a draft that cannot be read leaves the moves standing
        picks = cache_for(ref).get_or_build("draft_picks", lambda: {"picks": espn_season.draft_picks(ref=ref)}, DRAFT_TTL)[0]["picks"]
        pick = season.draft_entry(picks, player_id, {c["team_id"]: c for c in data.get("teams", [])})
    except Exception as e:  # noqa: BLE001 — HTTPException from the cache included
        print(f"draft pick unavailable for {player_id}: {e}")
        pick = None
    try:  # a section, like the draft row: a journal that cannot be read leaves the moves standing
        mine = [d for d in db.decisions(ref=ref) if player_id in (d["player_ids"] or [])]
    except db.DBError as e:
        log.warning("decisions unavailable for %s: %s", player_id, e)
        mine = []
    return {"history": history + ([pick] if pick else []), "decisions": mine, "stale_since": data["stale_since"]}


DRAFT_TTL = 24 * 3600.0  # the draft is over; the record does not move


@app.get("/roster")
def roster_(ref: LeagueRef = Depends(open_league)):
    data = _serve("roster", lambda: espn_season.roster_state(None, ref=ref), ref=ref, page=True)
    # gated on the payload's week, as /week is: after the rollover the feed still holds last week's
    wk = data["week"]
    data = live.overlay_roster(data, _live_points(wk, ref), _live_games(wk, ref), _live_stats(wk, ref), _scoring(ref=ref))
    # attach on every request, not inside the cached build: a finished generation run must show
    # on the next load, not after the TTL
    return {**data, "cards": outlook.attach(data["cards"], outlook.load(wk, [c["player_id"] for c in data["cards"]]))}


@app.get("/outlook/{player_id:int}")
def card_outlook(player_id: int, week: int = Query(...), user: dict = Depends(auth.current_user)):
    """Any player's stored outlook for the page's week (outlooks are every league's; nothing writes here)."""
    e = outlook.load(week, [player_id]).get(player_id)
    ok = isinstance(e, dict) and isinstance(e.get("bullets"), list)
    return {"bullets": e["bullets"] if ok else None, "at": e.get("generated_at") if ok else None}


@app.post("/outlook/refresh", status_code=202)
def outlook_refresh():
    """The hourly run (the jobs container's cron, deploy/crontab; the job token only: auth.JOB_ONLY): every joined league's players in one run, each league's read when the
    run reaches it (a failure is that league's line in last()["errors"]). The only outlook write."""
    jobs = [lambda r=r: espn_season.outlook_cards(ref=r) for r in leagues.joined()]
    try:
        outlook.start_all(jobs, run=outlook.run_batch, single=outlook.run_claude)
    except outlook.Busy as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"started": True}


def sync_all(*, ref: LeagueRef) -> dict:
    # espn_api caches current_week and the records in League.__init__; a months-old League would
    # make sync_results upsert stale scores for the weeks it still knows about.
    espn_season.refresh_league()
    lg = espn_season.fresh_league(ref)
    settings = load(ref)
    sync_transactions(lg, ref=ref)
    sync_results(lg, settings, ref=ref)
    return {"transactions": True, "results": True}


def _sync_league(ref: LeagueRef) -> int:
    lg = espn_season.fresh_league(ref)
    new = sync_transactions(lg, ref=ref)
    sync_results(lg, load(ref), ref=ref)
    return len(new)  # new rows already dropped the Transactions page (journal.ON_NEW_ROWS)


@app.post("/transactions/sync")
def transactions_sync(request: Request, league: str | None = Query(None)):
    """The hourly tick (launchd/com.jonulak.ffl-transactions): ESPN's activity feed into
    the DB's transactions table, so the record keeps up with no page open, and the weekly results into
    `results` (the nav's Refresh did that until it went). Concurrent syncs are safe: the table's
    (season, id) key dedupes. With ?league= (or a signed-in user's request, their default) that league alone, its
    failure the 502; a job naming none syncs every league, each answer under `leagues` by key, and 502s (after every
    league ran: curl's non-zero exit is the log line) when any failed."""
    if league is not None or (request.scope.get("state") or {}).get("user") is not None:
        ref = open_league(request, league)
        try:
            return {"new": _sync_league(ref)}
        except Exception as e:  # noqa: BLE001 — a source failure is a 502, not a bare traceback
            raise HTTPException(status_code=502, detail={"source": "espn", "error": str(e)})
    out: dict = {}
    for r in leagues.joined():
        try:
            out[r.key] = {"new": _sync_league(r)}
        except Exception as e:  # noqa: BLE001 — one league's outage is its own line
            out[r.key] = {"error": str(e)}
    if any("error" in v for v in out.values()):
        raise HTTPException(status_code=502, detail={"source": "espn", "leagues": out})
    return {"leagues": out}


# --- push notifications (ffl/notify.py): the 15-minute tick, the device subscriptions, the Settings page ---

_NOTIFY = threading.Lock()  # one tick at a time: two would read the same unsent notices and push them twice


class SubscriptionIn(BaseModel):
    endpoint: str
    keys: dict[str, str]
    ua: str = ""


class EndpointIn(BaseModel):
    endpoint: str


@app.get("/notify/config")
def notify_config(ref: LeagueRef = Depends(open_league)):
    """The member's devices and quiet hours (every league's) and their switches in the open league."""
    return {"public_key": appconf.get(appconf.VAPID_PUBLIC), "enabled": notify.sender() is not None,
            "prefs": notify.prefs(ref=ref), "devices": len(db.subscriptions(user_id=ref.user_id))}


@app.post("/notify/subscribe")
def notify_subscribe(body: SubscriptionIn, user: dict = Depends(auth.current_user)):
    db.put_subscription(body.endpoint, body.keys, body.ua, user_id=user["id"])
    return {"ok": True}


@app.post("/notify/unsubscribe")
def notify_unsubscribe(body: EndpointIn, user: dict = Depends(auth.current_user)):
    db.drop_subscription(body.endpoint, user_id=user["id"])
    return {"ok": True}


@app.post("/notify/prefs")
def notify_prefs(body: dict, ref: LeagueRef = Depends(open_league)):
    try:
        return notify.put_prefs(body, ref=ref)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@app.post("/notify/test")
def notify_test(user: dict = Depends(auth.current_user)):
    out = notify.send_test(user["id"])
    if out.get("disabled"):
        raise HTTPException(status_code=503, detail="notifications are off on this API (FFL_NOTIFY=0 or no push keys)")
    return out


class TraceIn(BaseModel):
    event: str
    fields: dict = {}


@app.post("/trace")
def trace(body: TraceIn):
    """On-device trace of the push tap path (ffl-e9x.10): the worker and the page beacon each step here, and the
    server stamps the time, since uvicorn's access log carries none. One row per event in the `traces` table
    (`db.trace_rows()` reads them back as the old trace.jsonl lines)."""
    try:
        db.add_trace(datetime.now().astimezone().isoformat(timespec="milliseconds"), {"event": body.event, **body.fields})
    except db.DBError as e:  # a debug beacon: nothing retries it, so say so in the log and answer
        log.warning("trace %s not saved: %s", body.event, e)
        return {"ok": False}
    return {"ok": True}


@app.get("/notify/recent")
def notify_recent(ref: LeagueRef = Depends(open_league)):
    return {"notices": db.recent_notices(ref=ref)}


class NoticeRow(BaseModel):
    league: str
    key: str


class NoticeRowsIn(BaseModel):
    rows: list[NoticeRow] = Field(max_length=1000)


class NoticesReadIn(BaseModel):
    rows: list[NoticeRow] | None = Field(default=None, max_length=1000)
    all: bool = False


class NoticeSeenIn(BaseModel):
    tag: str


def _unread(user_id: int) -> dict:
    return {"unread": notify.inbox(user_id, limit=0)["unread"]}


@app.get("/notifications")
def notifications(limit: int = Query(50, ge=0, le=200), user: dict = Depends(auth.current_user)):
    """The user's in-app list across their leagues, and the unread count (the bell and the Home Screen badge)."""
    return notify.inbox(user["id"], limit=limit)


@app.post("/notifications/read")
def notifications_read(body: NoticesReadIn, user: dict = Depends(auth.current_user)):
    if body.all:
        notify.read_all(user_id=user["id"])
    elif body.rows is not None:
        notify.read([r.model_dump() for r in body.rows], user_id=user["id"])
    else:
        raise HTTPException(status_code=422, detail="name the rows, or all")
    return _unread(user["id"])


@app.post("/notifications/seen")
def notifications_seen(body: NoticeSeenIn, ref: LeagueRef = Depends(open_league)):
    """A push was tapped: its URL's `seen` tag, in the league the URL names."""
    notify.read_pushed(body.tag, ref=ref)
    return _unread(ref.user_id)


@app.post("/notifications/delete")
def notifications_delete(body: NoticeRowsIn, user: dict = Depends(auth.current_user)):
    notify.delete([r.model_dump() for r in body.rows], user_id=user["id"])
    return _unread(user["id"])


@app.post("/notify/tick")
def notify_tick():
    """launchd/com.jonulak.ffl-notify every 15 minutes: sync, detect, flush (notify.tick), then the pre-game pull."""
    if not _NOTIFY.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a notify tick is already running")
    try:
        out = notify.tick()
        # every league's own steps under `leagues`, then the global ones once: the NFL's plays, the session sweep
        for r in leagues.joined():
            _tick_steps(out.setdefault("leagues", {}).setdefault(r.key, {}),
                        ((n, functools.partial(fn, ref=r)) for n, fn in
                         (("rollover", rollover_pass), ("corrections", correction_pass), ("watch", watch_members),
                          ("pregame", pregame_pull))))
        _tick_steps(out, (("final_plays", final_plays), ("sessions", db.sweep_sessions),
                         ("pairings", db.sweep_pairings)))
    finally:
        _NOTIFY.release()
    return out


def rollover_pass(*, ref: LeagueRef) -> dict:
    """ESPN rolled the league's week (Tuesday) since the last tick: drop its pages and the cached Leagues and rebuild
    them behind, as a move does. Expired by their TTL instead, every page's first open showed last week once while it
    rebuilt. The first read (nothing stored) takes a baseline only."""
    _, period = espn_write.pending_state(60, ref=ref)
    seen = db.get_league_state("espn_week", ref=ref)
    if period is None or period == seen:
        return {"week": period}
    db.put_league_state("espn_week", period, ref=ref)
    if seen is None:
        return {"week": period}
    espn_season.refresh_league()
    on_new_rows([], ref=ref)
    return {"week": period, "rolled_from": seen, "held": held_notices(espn_season.league_period(period, ref=ref), ref=ref)}


def held_notices(week: int, *, ref: LeagueRef) -> int:
    """At the rollover: a push to each member whose last submit held claims (their drops were locked), now that ESPN
    takes them. The plan is last week's until it is saved again (_load_plan)."""
    n = 0
    for m in leagues.members(ref.key):
        plan = db.claim_plan(week, ref=m) or db.claim_plan(week - 1, ref=m)
        held = plan and plan["groups"] and plan["submits"] and plan["submits"][-1].get("held")
        if held:
            n += db.add_notices([{"key": f"held:{week}", "kind": "waivers", "title": "Held claims can go now",
                                  "body": f"The week rolled over: submit your claims to send the {len(held)} held to ESPN.",
                                  "url": "/players", "created_at": notify.now()}], ref=m)
    return n


def _tick_steps(out: dict, steps) -> None:
    """Each (name, step) into `out`; one that raises is reported in the answer like a tick step and never fails the
    tick."""
    for name, fn in steps:
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001 — reported in the answer like a tick step, never fails the tick
            out[name] = {"error": str(e)}


# --- the news desk (ffl/newsdesk/pipeline.py): launchd/com.jonulak.ffl-news every 10 minutes ---

_NEWS = threading.Lock()  # one run at a time: two would poll, tag and write the same items twice
_NEWS_THREAD: list[threading.Thread] = []  # the last run's thread (tests join it)


def _news_run() -> None:
    try:
        pipeline.run()
    finally:
        _NEWS.release()
    # its pushes go now rather than at the next tick; a tick holding the lock flushes them itself
    if _NOTIFY.acquire(blocking=False):
        try:
            notify.flush()
        except db.DBError as e:
            log.warning("news: flush failed: %s", e)
        finally:
            _NOTIFY.release()


@app.post("/news/run", status_code=202)
def news_run():
    """Collect, tag and write the news, queue its pushes and flush them, on a thread: a run takes minutes."""
    if not _NEWS.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a news run is already running")
    t = threading.Thread(target=_news_run, daemon=True, name="news-run")
    _NEWS_THREAD[:] = [t]
    t.start()
    return {"started": True}


def _news_context(ref: LeagueRef) -> dict:
    """What the feed is dressed with: the open league's owners (read now, never stored; a failure serves the feed
    untagged with `owners_error`), the player index (names; a failure leaves them as ids with `index_error`) and the
    sources. The stories are every league's; only whose they are is the league's."""
    ctx: dict = {"owners": {}, "me": -1, "extra": {}, "index": news_players.Index()}
    try:
        ctx["owners"], ctx["me"] = pipeline.owners(ref=ref)
    except (Exception, SystemExit) as e:  # noqa: BLE001 — no league config exits; the feed still reads
        ctx["extra"]["owners_error"] = str(e) or type(e).__name__
    try:
        ctx["index"] = news_players.fetch_index()
    except (Exception, SystemExit) as e:  # noqa: BLE001
        ctx["extra"]["index_error"] = str(e) or type(e).__name__
    ctx["sources"] = {s["id"]: s for s in db.news_sources(active_only=False)}
    return ctx


def _news_page(ctx: dict, limit: int, before: str | None, *, filter: str = "all", player: int | None = None,
               since: str | None = None) -> dict:
    """Read pages until `limit` stories pass the filter or the table ends (next_before None). Only the stories that
    move somebody (a ▲/▼ row) count, so a page fills with them rather than thinning."""
    kept: list[dict] = []
    while True:
        raw = db.news_feed(before, limit, player_id=player, since=since)
        for s in news_feed.shape(raw, ctx["owners"], ctx["me"], ctx["index"], ctx["sources"], player):
            if news_feed.moves(s) and news_feed.keep(s, filter):
                kept.append(s)
                if len(kept) == limit:
                    return {"stories": kept, "next_before": f"{s['at']}|{s['id']}"}
        if len(raw) < limit:
            return {"stories": kept, "next_before": None}
        before = f"{raw[-1]['latest_at']}|{raw[-1]['id']}"


@app.get("/news")
def news_get(filter: Literal["all", "mine", "fa", "others"] = "all", before: str | None = None,
             limit: int = Query(30, ge=1, le=100), ref: LeagueRef = Depends(open_league)):
    """The feed: the stories that move somebody; one in which every player is ● (no change) never shows."""
    ctx = _news_context(ref)
    return {**_news_page(ctx, limit, before, filter=filter), **ctx["extra"]}


@app.get("/news/story/{story_id}")
def news_story(story_id: int, ref: LeagueRef = Depends(open_league)):
    """One written story, shaped as the feed shapes it: a push's target, which the feed may hide (it moves nobody) or have paged past."""
    ctx = _news_context(ref)
    raw = db.story(story_id)
    if raw is None or not raw.get("written_rev"):
        raise HTTPException(404, f"no story {story_id}")
    return {**news_feed.shape([raw], ctx["owners"], ctx["me"], ctx["index"], ctx["sources"])[0], **ctx["extra"]}


@app.get("/news/player/{player_id}")
def news_player(player_id: int, days: int = Query(30, ge=1, le=366), before: str | None = None,
                limit: int = Query(30, ge=1, le=100), ref: LeagueRef = Depends(open_league)):
    ctx = _news_context(ref)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    muted = player_id in {int(p) for p in db.get_state("news_mutes", [], user_id=ref.user_id) or []}
    return {"player": news_feed.player_head(player_id, ctx["owners"], ctx["me"], ctx["index"]), "muted": muted,
            **_news_page(ctx, limit, before, player=player_id, since=since), **ctx["extra"]}


@app.get("/news/search")
def news_search(q: str = ""):
    """Players by name, and the last 30 days' written stories: a headline containing `q`, then the nearest by meaning."""
    if not q.strip():
        return {"players": [], "stories": []}
    try:
        index = news_players.fetch_index()
    except (Exception, SystemExit) as e:  # noqa: BLE001
        raise HTTPException(502, {"source": "espn", "error": f"player index: {str(e) or type(e).__name__}"}) from e
    try:
        qvec = embed.query(q)
    except Exception as e:  # noqa: BLE001 — no model: the headline match still answers
        log.warning("news search: embedding failed, headline match only: %s: %s", type(e).__name__, e)
        qvec = None
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
    stories = [{"id": s["id"], "headline": s["headline"], "overview": s["overview"], "latest_at": s["latest_at"],
                "status": s["status"], "kind": s["kind"], "player_ids": [p["player_id"] for p in s["players"]],
                "match": s["match"]}
               for s in db.search_stories(qvec, q, since)]
    return {"players": news_feed.search(index, q), "stories": stories}


class MuteIn(BaseModel):
    muted: bool


@app.post("/news/mute/{player_id}")
def news_mute(player_id: int, body: MuteIn, user: dict = Depends(auth.current_user)):
    def change(cur):
        muted = {int(p) for p in cur or []}
        return sorted(muted | {player_id} if body.muted else muted - {player_id})
    db.update_state("news_mutes", change, [], user_id=user["id"])
    return {"muted": body.muted}


@app.get("/news/status")
def news_status():
    cols = ("id", "name", "kind", "active", "ok_at", "error", "failing_since")
    return {"sources": [{k: s[k] for k in cols} for s in db.news_sources(active_only=False)],
            "last_run": db.get_state("news_last_run")}  # the writer's cost is /llm/usage


@app.get("/llm/usage")
def llm_usage(days: int = Query(7, ge=1, le=366), user: dict = Depends(auth.require_admin)):
    """What `claude -p` cost over the last `days` UTC days (today included): one row per (day, kind) off llm_calls.
    The app's own spend: admins only, 403 `not_admin` for anyone else."""
    return {"days": days, "rows": db.llm_usage(days)}


class TokenIn(BaseModel):
    token: str


def ping(token: str) -> None:
    """One `claude -p` call under `token` alone; its failure (RuntimeError) says why the token does not work."""
    claude_cli.run("Reply with ok.", model="haiku",
                   schema={"type": "object", "properties": {"ok": {"type": "string"}}, "required": ["ok"]},
                   tools="", cwd=claude_cli.neutral_cwd("ping"), timeout=60, kind="ping", token=token)


@app.get("/llm/token")
def llm_token(user: dict = Depends(auth.require_admin)):
    """Whether the CLI has a login (Settings › Claude); never the value."""
    stored = bool(claude_cli._stored_token())
    return {"set": stored, "source": "db" if stored else None}


@app.post("/llm/token")
def llm_token_set(body: TokenIn, user: dict = Depends(auth.require_admin)):
    """Test the token with one ping, then store it sealed; a failed ping stores nothing (502 with the CLI's reason)."""
    token = body.token.strip()
    if not token:  # blank would fall through to the stored token in the ping, and store ""
        return JSONResponse({"error": "no_token"}, status_code=422)
    try:
        ping(token)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:  # timeout and exec failure are not RuntimeErrors
        return JSONResponse({"error": "claude_failed", "message": str(e).replace(token, "…")}, status_code=502)
    db.put_secret(claude_cli.TOKEN_KEY, token)
    claude_cli.forget_token()
    return {"set": True}


@app.post("/llm/token/delete")
def llm_token_delete(user: dict = Depends(auth.require_admin)):
    db.del_secret(claude_cli.TOKEN_KEY)
    claude_cli.forget_token()
    return {"set": False}


class AppSettingsIn(BaseModel):
    """Settings › App: a field left out is unchanged; an empty string clears it."""
    app_url: str | None = None
    push_contact: str | None = None
    youtube_key: str | None = None
    transcribe_podcasts: bool | None = None


def _app_settings() -> dict:
    """The install's settings (never a key's value: only whether it is set)."""
    return {"app_url": appconf.get(appconf.APP_URL), "push_contact": appconf.get(appconf.PUSH_CONTACT),
            "youtube_key_set": bool(appconf.get(appconf.YOUTUBE_KEY)),
            "transcribe_podcasts": appconf.get(appconf.TRANSCRIBE) == "1"}


@app.get("/app/settings")
def app_settings(user: dict = Depends(auth.require_admin)):
    return _app_settings()


@app.post("/app/settings")
def app_settings_set(body: AppSettingsIn, user: dict = Depends(auth.require_admin)):
    url, contact, key = (None if v is None else v.strip() for v in (body.app_url, body.push_contact, body.youtube_key))
    if url and not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", url):
        return JSONResponse({"error": "bad_url", "message": "The app URL starts with https:// (or http://)."}, status_code=422)
    if contact and not re.fullmatch(r"[^\s@:]+@[^\s@]+\.[^\s@]+", contact.removeprefix("mailto:")):
        return JSONResponse({"error": "bad_contact", "message": "That isn't an email address."}, status_code=422)
    for k, v in ((appconf.APP_URL, url and url.rstrip("/")), (appconf.PUSH_CONTACT, contact and contact.removeprefix("mailto:")),
                 (appconf.YOUTUBE_KEY, key)):
        if v is not None:
            appconf.put(k, v)
    if body.transcribe_podcasts is not None:
        appconf.put(appconf.TRANSCRIBE, "1" if body.transcribe_podcasts else None)
    return _app_settings()


RELEASE_TTL_S = 900
_RELEASE: dict = {}  # the last good answer: {"sha", "at"}


def _release_commit() -> str | None:
    """The commit of the `release` tag images.yml moves; None when GitHub cannot say (not worth failing Settings over)."""
    if _RELEASE and time.monotonic() - _RELEASE["at"] < RELEASE_TTL_S:
        return _RELEASE["sha"]
    try:
        r = requests.get("https://api.github.com/repos/jonulak/FFL/git/ref/tags/release", timeout=5)
        r.raise_for_status()
        _RELEASE.update(sha=r.json()["object"]["sha"], at=time.monotonic())
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None
    return _RELEASE["sha"]


@app.get("/app/version")
def app_version(user: dict = Depends(auth.require_admin)):
    """What this install runs against the latest release. A dev build has no commit; a pinned install asks nothing."""
    commit = os.environ.get("FFL_COMMIT") or None
    pinned = os.environ.get("FFL_VERSION", "latest")
    pinned = None if pinned in ("", "latest") else pinned
    latest = None if pinned else _release_commit()
    return {"commit": commit, "latest": latest, "behind": bool(commit and latest and commit != latest), "pinned": pinned}


@app.get("/upgrade/hold")
def upgrade_hold():
    """Whether install.sh --auto should wait: a game is in progress. Only a connected feed counts: a dropped one's last
    word is stale, and a stale "in" would hold upgrades forever."""
    s = live.STATE
    return {"hold": s.connected and any(g.get("status") == "in" for g in s.games.values())}


def correction_pass(*, ref: LeagueRef) -> dict:
    """The tick's stat-correction step for a league (espn_season.correct_boxes): a
    starter's corrected points go to his week's play feed (the runner's store when that is the week it holds, so
    the board sees it without a restart), and every page built on a changed week rebuilds behind its next request."""
    out = espn_season.correct_boxes(espn_season.fresh_league(ref), ref=ref)
    plays = out.pop("plays")
    runner = _lane(ref)
    members = caches_for_league(ref)  # every member's pages are built on the changed weeks
    for w in sorted({p["week"] for p in plays}):
        rows = [p for p in plays if p["week"] == w]
        try:
            if runner and runner.store is not None and runner.week == w:
                runner.store.add(rows)
            else:
                db.add_plays(rows, ref=ref)
        except db.DBError as e:
            log.warning("stat correction plays for week %s not saved: %s", w, e)
            out.setdefault("errors", []).append(f"plays week {w}: {e}")
    for cache_ in members:
        for w in out["changed"]:
            for key in (f"week:{w}", f"league:{w}"):
                cache_.expire(key)
        if out["changed"]:
            for key in ("roster", "waivers", "player", "team"):  # form rows and add read earlier weeks' points
                cache_.expire(key)
    return out


def expire_everything(*, ref: LeagueRef) -> None:
    """Every page of the league and every projection/injury cache refetches on its next
    read. Expire, not clear: a pull while ESPN is down must still leave the stale payloads behind for the fallback
    to serve, flagged. The NFL-wide caches are expired whichever league asks."""
    for c in caches_for_league(ref):
        c.expire_all()
    espn_season._SL.clear()
    espn_season._SEASON_CACHE.clear()
    espn_season.forget_current_boxes(ref=ref)  # finished weeks stay: they change only through the correction pass
    if espn_season._INJ:  # expire, not clear: _INJ is the last-good store the outage fallback serves
        espn_season._INJ[0] = 0.0
    sources.expire_all()  # same reason: the last good scrape stays for an outage
    nfl.expire_all()  # the NFL tab's scoreboard and feeds


def pregame_pull(now: datetime | None = None, *, ref: LeagueRef) -> list[str]:
    """Once per kickoff time, inside season.PREGAME_PULL_MIN of it (the inactives are out): expire everything of the
    league and rebuild its pages on a thread behind the tick. Answers the kickoffs pulled
    for."""
    kicks = [k for ks in espn_season.kickoffs_by_week(espn_season.fresh_league(ref)).values() for k in ks]
    pulled = set(db.get_league_state("pregame_pulls", [], ref=ref) or [])
    due = season.pregame_due(kicks, now or datetime.now(timezone.utc), pulled)
    if not due:
        return []
    expire_everything(ref=ref)
    for c in caches_for_league(ref):
        t = threading.Thread(target=c.rebuild_expired, daemon=True, name="cache-pregame")
        with c._lock:
            c._threads["pregame"] = t
        t.start()
    new = {k.isoformat() for k in due}
    db.update_league_state("pregame_pulls", lambda cur: sorted(set(cur or []) | new)[-40:], [], ref=ref)  # a season's kickoffs
    return [k.isoformat() for k in due]


WATCH_EVERY = timedelta(hours=1)


def watch_members(*, ref: LeagueRef) -> dict:
    """The tick's watch step for a league: each member's own pass (their watchlist, pool, pushes), by user id; one
    member's failure is their own line."""
    out: dict = {}
    _tick_steps(out, ((str(m.user_id), functools.partial(watch_pass, ref=m)) for m in leagues.members(ref.key)))
    return out


def watch_pass(*, ref: LeagueRef) -> dict:
    """The tick's watchlist step, at most once an hour: every detector over every watched player (whoever holds
    him), the new signals stored, and one push a day for a free agent with something new (`available` included:
    it fires only once he is free). A player on another roster is never pushed. `watch_state` holds what the
    detectors compare against: who has stood ahead of him, his last worth to my roster, his last owner; it is kept
    only for the watched ids. Prices and signals come off the cached pool (up to an hour old); the pushes are gated
    on a fresh owners read, and a failed one queues nothing. Nobody watched: no pool build at all. One league's
    pass: its watchlist, pool, owners and pushes."""
    st = db.get_league_state("watch_state", {}, ref=ref) or {}
    at = notify.now()
    t = datetime.fromisoformat(at)
    if st.get("last_pass") and t - datetime.fromisoformat(st["last_pass"]) < WATCH_EVERY:
        return {"skipped": "hourly"}
    if not db.watched_ids(ref=ref):
        return {"skipped": "none watched"}
    day = at[:10]
    data = _serve("waivers", lambda: espn_season.free_agent_pool(None, ref=ref), ref=ref)
    chart = news.fetch_depth()
    # ESPN's feed by club and position (norm name -> status, and -> its name for the chip), laid over Sleeper's
    feed: dict[tuple, dict[str, str | None]] = {}
    names: dict[tuple, dict[str, str]] = {}
    for row in espn_season.fetch_injuries().values():
        if row.get("team") and row.get("pos") and row.get("name"):
            n = news.norm_name(row["name"])
            feed.setdefault((row["team"], row["pos"]), {})[n] = row.get("status")
            names.setdefault((row["team"], row["pos"]), {})[n] = row["name"]
    seen, bench, owner = st.get("above", {}) or {}, st.get("bench", {}) or {}, st.get("owner", {}) or {}
    found, rows = [], {}
    for p in _watched(data, ref=ref):
        pid, k, club = p["player_id"], str(p["player_id"]), (p.get("team"), p["pos"])
        rows[pid] = p
        ahead, above = watch.ahead_signals(p, chart.get(p.get("team"), []), feed.get(club, {}),
                                           set(seen.get(k, [])), at, names.get(club, {}))
        found += ahead
        weakest = watch.weakest_at(data.get("roster", []), p["pos"])
        priced = p.get("delta_roster") is not None  # a row priced without a worth to me has nothing to cross
        found += [s for s in (watch.usage_signal(p, at),
                              priced and watch.bench_signal(p, bench.get(k), weakest, data.get("ros_week", data["week"]), at),
                              watch.available_signal(p, owner.get(k), day, at)) if s]
        seen[k], bench[k] = sorted(above), p.get("delta_roster")
        owner[k] = (p.get("owner") or {}).get("team_id")
    new = db.add_watch_signals(found, ref=ref)
    by_player: dict[int, list[dict]] = {}
    for s in new:
        by_player.setdefault(s["player_id"], []).append(s)
    out: dict = {"signals": len(new)}
    notices = []
    if by_player:
        try:
            fresh, me = pipeline.owners(ref=ref)  # the pool's owners can be an hour old: one just added must not be pushed
        except (Exception, SystemExit) as e:  # noqa: BLE001 — never fall back to the stale owner; the signals stand
            log.warning("watch pass: owners read failed, nothing queued: %s", e)
            out["owners"] = str(e)
            fresh = None
        for pid, sigs in by_player.items() if fresh is not None else ():
            holder = (fresh.get(pid) or {}).get("team_id")
            if holder is not None and holder == me:
                db.put_watch(pid, False, ref=ref)  # mine now, like `_watched`
            elif pid not in fresh and rows[pid].get("owner") is None:
                notices.append(watch.notice_for(rows[pid], sigs, day, at))
    out["queued"] = db.add_notices(notices, ref=ref)
    _prune_watch_state(set(db.watched_ids(ref=ref)), {"last_pass": at, "above": seen, "bench": bench, "owner": owner},
                       ref=ref)
    return out


@app.post("/refresh")
def refresh(request: Request, league: str | None = Query(None)):
    """A forced pull by hand (curl; the nav button is gone, the notify tick's pregame_pull runs one before games).
    Waits for every page to rebuild. With ?league= (or a signed-in user's request, their default) that league; a job
    naming none refreshes every league, each answer under `leagues` by key."""
    if league is None and (request.scope.get("state") or {}).get("user") is None:
        out = {}
        for r in leagues.joined():
            try:
                out[r.key] = _refresh(r)
            except HTTPException as e:  # one league's ESPN failure is its own line
                out[r.key] = {"error": e.detail}
        return {"leagues": out}
    return _refresh(open_league(request, league))


def _refresh(ref: LeagueRef) -> dict:
    expire_everything(ref=ref)
    try:
        synced = sync_all(ref=ref)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — an ESPN failure is a 502, not a bare traceback
        raise HTTPException(status_code=502, detail={"source": "espn", "error": str(e)})
    cache_for(ref).rebuild_expired()
    return {"synced": synced, "at": datetime.now().strftime("%H:%M")}
