"""Thin GitHub REST client (plan §4).

Wraps httpx with installation-token auth and the headers GitHub expects. Only the calls the
control plane actually needs live here; GraphQL (for batch cross-repo reads) is layered on
later. Used by the reconciliation loop to replay runs the webhooks may have missed.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import logging
import math
import re
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode, urlparse

import httpx

from actionsplane.config import get_settings
from actionsplane.github.recorder import install_recorder

log = logging.getLogger(__name__)

_ACCEPT = "application/vnd.github+json"
_API_VERSION = "2022-11-28"
# Ceiling on a fetched workflow file's decoded size (review §4). A real workflow is a few KB; a
# multi-MB "file" is hostile or wrong, and parsing it wastes memory downstream. 2 MiB is generous.
_MAX_FILE_BYTES = 2 * 1024 * 1024

# RFC 5988 Link header: <https://api.github.com/...?page=2>; rel="next", <...>; rel="last"
_NEXT_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')

# GitHub owner/repo names are limited to this charset. We interpolate them straight into URL paths
# (unlike ``path``/``ref``, which are ``quote``d), so validate them defensively — a crafted value
# with ``/`` or ``?`` could otherwise reshape the request path (review §4 L-4). Sources are
# effectively trusted (synced repo rows), so this is belt-and-suspenders.
_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _check_owner_repo(owner: str, repo: str) -> None:
    for seg, kind in ((owner, "owner"), (repo, "repo")):
        if not _OWNER_REPO_RE.match(seg) or seg in (".", ".."):
            raise ValueError(f"invalid {kind} segment {seg!r}")


@dataclass(frozen=True, slots=True)
class RateBudget:
    """Last-observed primary rate-limit budget for one token (Phase 5.5).

    Parsed from the ``X-RateLimit-*`` response headers GitHub sends on every call, so tracking
    it costs no extra requests. ``remaining`` is None until the first response is seen (or when
    GitHub omits the headers, e.g. some proxies) — callers must treat unknown as "don't pause".
    """

    remaining: int | None = None
    limit: int | None = None
    reset_at: datetime | None = None

    def below(self, floor: int) -> bool:
        """True when the observed budget has dropped under ``floor`` (unknown → False)."""
        return floor > 0 and self.remaining is not None and self.remaining < floor


@dataclass(slots=True)
class InstallationCache:
    """Per-installation state shared across the short-lived clients concurrent sweeps spin up.

    The factory hands one of these to every ``GitHubClient`` it builds for a given installation,
    so the conditional-request ETag cache and last-observed rate budget survive across sweeps
    (steady-state sweeps re-validate with cheap 304s; the rate gate keeps a per-install view).
    Crucially it holds **no httpx transport** — each worker job owns its own client + transport,
    so one job closing its transport can never break another mid-request (review 4, NEW-1).

    The ETag cache is a real **LRU bounded by both entry count and total bytes** (review 4, NEW-7).
    Now that clients are long-lived, a naive 1k-entry FIFO of parsed run pages (each up to ~100
    run objects) could hold hundreds of MB resident *per installation*; the byte cap is the true
    guard, the entry cap a cheap backstop. Eviction is genuinely least-recently-used: a cache hit
    moves the key to the most-recent end, so a hot URL survives a flood of one-off pages.
    """

    etag_cache: OrderedDict[str, tuple[str, object, int]] = field(default_factory=OrderedDict)
    rate_budget: RateBudget = field(default_factory=RateBudget)
    cap: int = 1000  # max entries (backstop)
    max_bytes: int = 64 * 1024 * 1024  # ~64 MiB of cached bodies per installation
    _bytes: int = 0  # running sum of cached body sizes, kept in step with etag_cache

    def get(self, key: str) -> tuple[str, object] | None:
        """LRU read: return ``(etag, body)`` and mark the entry most-recently-used, or None."""
        entry = self.etag_cache.get(key)
        if entry is None:
            return None
        self.etag_cache.move_to_end(key)
        return entry[0], entry[1]

    def store(self, key: str, etag: str, body: object, size: int) -> None:
        """Insert/replace an entry, then evict LRU until under both the entry and byte caps.

        A body larger than ``max_bytes`` on its own is added then immediately evicted (the cache
        stays empty rather than blowing the budget) — it simply won't 304 next time, which is safe.
        """
        old = self.etag_cache.pop(key, None)
        if old is not None:
            self._bytes -= old[2]
        self.etag_cache[key] = (etag, body, size)
        self._bytes += size
        while self.etag_cache and (len(self.etag_cache) > self.cap or self._bytes > self.max_bytes):
            _, evicted = self.etag_cache.popitem(last=False)  # oldest = least-recently-used
            self._bytes -= evicted[2]


def _retry_after_delay(raw: str) -> float:
    """Seconds to sleep for a ``Retry-After`` header, hardened against hostile/garbled values.

    GitHub sends an integer seconds count, but a compromised or GHES endpoint (reachable via
    ``ACTIONSPLANE_GITHUB_API_URL``) could send anything. Non-numeric, ``nan`` or infinite values
    → 0 (retry immediately) rather than crashing the sweep or — for ``nan`` — parking the task
    forever, since ``min(nan, 60)`` is ``nan`` and ``asyncio.sleep(nan)`` never wakes. Clamp the
    rest to ``[0, 60]`` so no single header can stall a worker slot (review 4, NEW-2). The RFC
    HTTP-date form is not used by GitHub; it parses to 0 here, which is safe (immediate retry).
    """
    try:
        delay = float(raw)
    except (ValueError, TypeError):
        return 0.0
    if not math.isfinite(delay):
        return 0.0
    return max(0.0, min(delay, 60.0))


# Longest a rate limit may hold work back. GitHub's own window is an hour.
_MAX_RATE_LIMIT_WAIT = timedelta(hours=1)
# What GitHub asks for when it reports a secondary limit without saying how long to wait.
_DEFAULT_RATE_LIMIT_WAIT = timedelta(minutes=1)


class RateLimitLowError(Exception):
    """The installation's hourly requests are nearly used up; ``until`` is when they refill."""

    def __init__(self, until: datetime) -> None:
        super().__init__("GitHub's hourly limit is nearly used up")
        self.until = until


def rate_limited_until(exc: Exception) -> datetime | None:
    """When to try again if a call ran into a rate limit; None for anything else.

    A 403 is also how GitHub refuses a missing permission, so one only counts as a rate limit when
    the response says so (its headers, or its message for a secondary limit).
    """
    if isinstance(exc, RateLimitLowError):
        return exc.until
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in (403, 429):
        return None
    headers, now = exc.response.headers, datetime.now(UTC)
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    text = exc.response.text.lower()
    named = "rate limit" in text or "abuse detection" in text
    if not (exc.response.status_code == 429 or "retry-after" in headers or exhausted or named):
        return None
    wait = _DEFAULT_RATE_LIMIT_WAIT
    try:
        if "retry-after" in headers:
            wait = timedelta(seconds=float(headers["retry-after"]))
        elif exhausted:
            wait = datetime.fromtimestamp(int(headers["x-ratelimit-reset"]), tz=UTC) - now
    except (KeyError, ValueError, OSError, OverflowError):
        pass  # garbled header: the default is what GitHub recommends anyway
    return now + min(max(wait, timedelta(seconds=1)), _MAX_RATE_LIMIT_WAIT)


def failure_reason(exc: Exception) -> str:
    """Why work on GitHub failed, in words a person can act on."""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            body = exc.response.json()
            message = body.get("message") or "no details"
            # "Validation Failed" on its own says nothing; the errors say what was wrong.
            errors = [
                text
                for e in body.get("errors") or []
                if (text := e.get("message") if isinstance(e, dict) else str(e))
            ]
        except (ValueError, AttributeError, TypeError):
            message, errors = "no details", []
        details = f" ({'; '.join(errors)})" if errors else ""
        return f"GitHub answered {exc.response.status_code}: {message}{details}"[:500]
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "GitHub took too long to answer"
    if isinstance(exc, httpx.HTTPError):
        return "couldn't reach GitHub"
    # Ours: raised with a message for people. Anything else is a bug or the database, and its text
    # can hold SQL or addresses.
    ours = (RuntimeError, ValueError, PermissionError, NotImplementedError, RateLimitLowError)
    if type(exc) in ours:
        return str(exc)[:500]
    return f"unexpected error ({type(exc).__name__}), see the worker's log"


class GitHubClient:
    """Authenticated client for one installation token."""

    def __init__(
        self,
        token: str | None,
        *,
        client: httpx.AsyncClient,
        api_url: str | None = None,
        cache: InstallationCache | None = None,
        permissions: dict[str, str] | None = None,
    ) -> None:
        self._client = client
        self.permissions = permissions  # of the installation token; None = unknown
        # Live-validation cassette capture (runbook §6); no-op unless ACTIONSPLANE_RECORD_DIR set.
        record_dir = get_settings().record_dir
        if record_dir:
            install_recorder(client, record_dir)
        # token may be None in offline mode (unauthenticated public reads, lower rate limit).
        self._token = token
        self._base = (api_url or get_settings().github_api_url).rstrip("/")
        # Conditional-request ETag cache + last-observed rate budget. Shared per-installation by
        # the factory so both survive across sweeps (review 3, 4c); a standalone client (offline
        # reads, tests) gets its own. Holds no httpx transport, so concurrent sweeps that each own
        # their own client never race on a shared, closeable client object (review 4, NEW-1).
        self._cache = cache if cache is not None else InstallationCache()

    @property
    def rate_budget(self) -> RateBudget:
        """Immutable snapshot of the last-observed rate-limit budget for this client's token."""
        return self._cache.rate_budget

    def leave_reserve(self) -> None:
        """Raise ``RateLimitLowError`` if only the reserve for webhooks and sweeps is left."""
        budget = self.rate_budget
        if (
            budget.below(get_settings().rate_limit_floor)
            and budget.reset_at is not None
            and budget.reset_at > datetime.now(UTC)
        ):
            raise RateLimitLowError(budget.reset_at)

    def _note_rate_headers(self, headers: httpx.Headers) -> None:
        """Record the X-RateLimit-* headers, ignoring absent/garbled values."""
        raw = headers.get("x-ratelimit-remaining")
        if raw is None:
            return
        try:
            # Clamp negatives to 0 so a garbled value can't read as "budget available". A huge
            # reset overflows fromtimestamp (OverflowError/OSError) — treat any of these as garbled
            # and keep the previous snapshot rather than crashing the request.
            remaining = max(0, int(raw))
            limit = int(headers["x-ratelimit-limit"]) if "x-ratelimit-limit" in headers else None
            reset_at = (
                datetime.fromtimestamp(int(headers["x-ratelimit-reset"]), tz=UTC)
                if "x-ratelimit-reset" in headers
                else None
            )
        except (ValueError, OSError, OverflowError):
            return
        self._cache.rate_budget = RateBudget(remaining=remaining, limit=limit, reset_at=reset_at)

    @property
    def _headers(self) -> dict[str, str]:
        headers = {"Accept": _ACCEPT, "X-GitHub-Api-Version": _API_VERSION}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def get_repo_meta(self, owner: str, repo: str) -> dict[str, Any]:
        """Fetch a repo's metadata (id, default_branch, archived) — needed to upsert the row
        in offline mode where there's no installation webhook to supply it."""
        body = await self._get_json(f"{self._repo(owner, repo)}")
        return body if isinstance(body, dict) else {}

    def _repo(self, owner: str, repo: str) -> str:
        """Validated ``{base}/repos/{owner}/{repo}`` URL prefix (review §4 L-4).

        owner/repo interpolate straight into the path (unlike ``quote``d ``path``/``ref``), so
        every repo-scoped URL is built through here to reject a crafted segment centrally.
        """
        _check_owner_repo(owner, repo)
        prefix = f"{self._base}/repos"
        return f"{prefix}/{owner}/{repo}"

    @staticmethod
    def _cache_key(url: str, params: dict | None) -> str:
        """ETag cache key. Includes the query string so paginated pages don't collide on one URL."""
        if not params:
            return url
        return f"{url}?{urlencode(sorted(params.items()))}"

    async def _get_cached(
        self, url: str, *, params: dict | None = None
    ) -> tuple[object, httpx.Headers]:
        """GET with ETag caching + one Retry-After retry; returns (parsed-body, response-headers).

        Conditional-request 304 returns the previously-cached body (the live 304's headers still
        carry pagination Link). Secondary rate limits return 429/403 with a ``Retry-After`` header
        (seconds); we sleep and retry once. Primary rate limits are surfaced to the caller's pacing.
        """
        key = self._cache_key(url, params)
        cached = self._cache.get(key)  # (etag, body) | None — LRU-touches on hit
        headers = dict(self._headers)
        if cached is not None:
            headers["If-None-Match"] = cached[0]
        for attempt in (0, 1):
            resp = await self._client.get(url, headers=headers, params=params)
            self._note_rate_headers(resp.headers)
            if resp.status_code in (429, 403) and resp.headers.get("retry-after") and attempt == 0:
                await asyncio.sleep(_retry_after_delay(resp.headers["retry-after"]))
                continue
            break
        if resp.status_code == 304 and cached is not None:
            return cached[1], resp.headers
        resp.raise_for_status()
        body = resp.json()
        etag = resp.headers.get("etag")
        if etag:
            # len(resp.content) is a cheap, monotonic proxy for the body's memory footprint.
            self._cache.store(key, etag, body, len(resp.content))
        return body, resp.headers

    async def _get_json(self, url: str, *, params: dict | None = None) -> object:
        """GET a single resource (ETag-cached, Retry-After-aware)."""
        body, _ = await self._get_cached(url, params=params)
        return body

    @staticmethod
    def _norm_netloc(netloc: str) -> str:
        """Normalise a netloc for origin comparison: lowercase + drop an explicit ``:443`` default
        port. A GHES ``rel="next"`` that differs only cosmetically (uppercase host, ``:443``) must
        not be mistaken for a cross-origin hop and truncate pagination (review 4, NEW-10). Userinfo
        (``user@host``) is kept verbatim, so the ``api.github.com@evil.com`` bypass still fails.
        """
        netloc = netloc.lower()
        return netloc[:-4] if netloc.endswith(":443") else netloc

    def _same_origin(self, url: str) -> bool:
        """True if ``url`` is https and on the configured API host. The ``rel="next"`` Link comes
        from the response headers, so a hostile/compromised proxy could point it at an attacker
        origin — following it would leak the ``Authorization: Bearer <token>`` header there. We
        refuse to walk off the API host (review 3, N3)."""
        target = urlparse(url)
        return target.scheme == "https" and self._norm_netloc(target.netloc) == self._norm_netloc(
            urlparse(self._base).netloc
        )

    async def _get_paginated(
        self, url: str, *, params: dict | None = None, max_pages: int = 20
    ) -> AsyncIterator[object]:
        """Yield each page's parsed body, following the ``rel="next"`` Link header.

        Each page is ETag-cached independently (the next-link URL embeds its own ``page`` query).
        Bounded by ``max_pages`` so a pathological repo can't make a sweep walk unboundedly; the
        caller logs when it stops early. Harmless on non-paginated endpoints (one page, no Link).
        """
        next_url: str | None = url
        next_params = params
        pages = 0
        while next_url and pages < max_pages:
            body, resp_headers = await self._get_cached(next_url, params=next_params)
            yield body
            pages += 1
            match = _NEXT_LINK_RE.search(resp_headers.get("link", ""))
            next_url = match.group(1) if match else None
            if next_url and not self._same_origin(next_url):
                log.warning("ignoring cross-origin pagination Link %r (from %s)", next_url, url)
                next_url = None
            next_params = None  # the next-link URL already carries page/per_page
        if next_url:
            log.warning("pagination hit max_pages=%d for %s (more pages exist)", max_pages, url)

    async def list_workflow_runs(
        self,
        owner: str,
        repo: str,
        *,
        per_page: int = 100,
        max_runs: int = 500,
        created: str | None = None,
    ) -> list[dict[str, Any]]:
        """Recent workflow runs (newest first), walking pages up to ``max_runs``.

        ETag-cached + Retry-After-aware per page. ``max_runs`` bounds memory/time for a busy repo;
        runs come newest-first, so the cap keeps the most recent. Truncation is logged, not silent.
        ``created`` passes GitHub's server-side date filter (e.g. ``>=2026-07-01``) so a reconcile
        sweep fetches only recent runs instead of paging deep history every tick (review 3, 4b).
        """
        params: dict[str, Any] = {"per_page": min(per_page, 100)}
        if created:
            params["created"] = created
        runs: list[dict[str, Any]] = []
        async for page in self._get_paginated(
            f"{self._repo(owner, repo)}/actions/runs",
            params=params,
        ):
            if isinstance(page, dict):
                runs.extend(page.get("workflow_runs", []))
            if len(runs) >= max_runs:
                log.info("capping %s/%s runs at max_runs=%d", owner, repo, max_runs)
                return runs[:max_runs]
        return runs

    async def list_workflow_files(self, owner: str, repo: str) -> list[str]:
        """Paths of every workflow YAML. Paginated (Link-walked) + ETag-cached.

        The contents API returns up to 1,000 entries and historically does not page, but walking
        ``rel="next"`` is forward-safe and a no-op for the single-page case.
        """
        url = f"{self._repo(owner, repo)}/contents/.github/workflows"
        out: list[str] = []
        try:
            async for page in self._get_paginated(url):
                out.extend(
                    item["path"]
                    for item in (page if isinstance(page, list) else [])
                    if item.get("type") == "file" and item["name"].endswith((".yml", ".yaml"))
                )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            # 404 means either "no workflows dir" or "the App can no longer see this repo". Only the
            # first is an empty fleet member; reading the second as one would resolve every finding
            # of a repo we lost access to. The repo lookup 404s (and raises) in that case.
            await self.get_repo_meta(owner, repo)
            return []
        return out

    async def get_file_text(
        self, owner: str, repo: str, path: str, *, ref: str | None = None
    ) -> str:
        """Decoded text content of a file via the contents API (base64 payload).

        Routed through the ETag cache (review §5 H3): audit + drift sweeps re-read the same workflow
        bodies every tick, so on the second+ sweep this revalidates with a conditional request that
        GitHub answers 304 (no body transfer, and 304s don't count against the rate-limit budget)
        instead of re-downloading every file. The unchanged content comes back from the cache.

        ``ref`` pins the read to a commit/tag (the cache key includes it) — needed to read a
        consumed action's ``action.yml`` at exactly the ref a workflow pins (N4).
        """
        if ".." in path.split("/"):
            raise ValueError(f"refusing path traversal in {path!r}")
        safe_path = quote(path)  # keep "/" but encode the rest, preventing URL injection
        body = await self._get_json(
            f"{self._repo(owner, repo)}/contents/{safe_path}",
            params={"ref": ref} if ref else None,
        )
        if not isinstance(body, dict) or "content" not in body:
            raise ValueError(f"unexpected contents payload for {path!r}")
        # The API reports the byte size; reject an oversized file before decoding it into memory.
        if isinstance(body.get("size"), int) and body["size"] > _MAX_FILE_BYTES:
            raise ValueError(f"file {path!r} is {body['size']} bytes (> {_MAX_FILE_BYTES} cap)")
        decoded = base64.b64decode(body["content"])
        if len(decoded) > _MAX_FILE_BYTES:  # defensive: trust the bytes, not just the reported size
            raise ValueError(f"file {path!r} decoded to {len(decoded)} bytes (> cap)")
        return decoded.decode("utf-8")

    async def get_file(self, owner: str, repo: str, path: str, *, ref: str | None = None) -> dict:
        """Fetch a file's decoded text + blob sha (the sha is needed to update it via PUT)."""
        if ".." in path.split("/"):
            raise ValueError(f"refusing path traversal in {path!r}")
        params = {"ref": ref} if ref else None
        resp = await self._client.get(
            f"{self._repo(owner, repo)}/contents/{quote(path)}",
            headers=self._headers,
            params=params,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or "content" not in data:
            raise ValueError(f"unexpected contents payload for {path!r}")
        # Same decoded-size ceiling as get_file_text: reject an oversized (hostile/wrong) file
        # before it is decoded into memory and fed to the rewriter (review §4).
        if isinstance(data.get("size"), int) and data["size"] > _MAX_FILE_BYTES:
            raise ValueError(f"file {path!r} is {data['size']} bytes (> {_MAX_FILE_BYTES} cap)")
        decoded = base64.b64decode(data["content"])
        if len(decoded) > _MAX_FILE_BYTES:  # defensive: trust the bytes, not the reported size
            raise ValueError(f"file {path!r} decoded to {len(decoded)} bytes (> cap)")
        try:
            text = decoded.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{path} isn't UTF-8 text") from exc
        return {"text": text, "sha": data["sha"]}

    async def get_commit_sha(self, owner: str, repo: str, ref: str) -> str:
        """Resolve a tag/branch/ref to its full commit SHA (for pin-to-SHA)."""
        resp = await self._client.get(
            f"{self._repo(owner, repo)}/commits/{quote(ref)}",
            headers={**self._headers, "Accept": "application/vnd.github.sha"},
        )
        resp.raise_for_status()
        return resp.text.strip()

    async def is_immutable_release(
        self, owner: str, repo: str, tag: str, *, strict: bool = False
    ) -> bool:
        """True if ``tag`` is a GitHub *immutable release* (GA 2025-10) — a tamper-proof tag.

        Authoritative signal: the release object's ``immutable`` boolean (releases-by-tag endpoint).
        A tag with no release (404) is not immutable. Any other error is treated as "not proven
        immutable" so a transient failure never downgrades the audit into a false all-clear. The
        audit looks again in a few hours; a caller that doesn't can ask with ``strict`` to have a
        failure that may pass raised.
        """
        try:
            url = f"{self._repo(owner, repo)}/releases/tags/{quote(tag)}"
        except ValueError:  # a workflow can say anything; no repo has this name
            return False
        try:
            data = await self._get_json(url)
        except httpx.HTTPError as exc:  # incl. HTTPStatusError: 404 = no such release
            refused = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500
            if strict and (not refused or rate_limited_until(exc)):
                raise
            return False
        return isinstance(data, dict) and data.get("immutable") is True

    async def get_ref_sha(self, owner: str, repo: str, branch: str) -> str:
        """SHA the head of a branch points at (base for a new branch)."""
        resp = await self._client.get(
            f"{self._repo(owner, repo)}/git/ref/heads/{quote(branch)}",
            headers=self._headers,
        )
        resp.raise_for_status()
        return resp.json()["object"]["sha"]

    async def create_branch(self, owner: str, repo: str, branch: str, base_sha: str) -> None:
        """Create a new branch ref at base_sha."""
        resp = await self._client.post(
            f"{self._repo(owner, repo)}/git/refs",
            headers=self._headers,
            json={"ref": f"refs/heads/{branch}", "sha": base_sha},
        )
        resp.raise_for_status()

    async def put_file(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        text: str,
        message: str,
        branch: str,
        sha: str,
    ) -> None:
        """Commit a file change on a branch (PUT contents; sha = existing blob sha)."""
        resp = await self._client.put(
            f"{self._repo(owner, repo)}/contents/{quote(path)}",
            headers=self._headers,
            json={
                "message": message,
                "content": base64.b64encode(text.encode()).decode(),
                "branch": branch,
                "sha": sha,
            },
        )
        resp.raise_for_status()

    async def create_pull_request(
        self, owner: str, repo: str, *, head: str, base: str, title: str, body: str
    ) -> dict:
        """Open a PR; returns {"number", "html_url"}."""
        resp = await self._client.post(
            f"{self._repo(owner, repo)}/pulls",
            headers=self._headers,
            json={"head": head, "base": base, "title": title, "body": body},
        )
        resp.raise_for_status()
        data = resp.json()
        return {"number": data["number"], "html_url": data["html_url"]}

    async def find_pull_request(self, owner: str, repo: str, *, head: str) -> dict | None:
        """The newest PR from branch ``head``, open or not, or None if there never was one."""
        body = await self._get_json(
            f"{self._repo(owner, repo)}/pulls",
            params={"head": f"{owner}:{head}", "state": "all"},
        )
        return body[0] if isinstance(body, list) and body else None

    async def get_pull_request(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        """One PR's state (ETag-cached, so polling an unchanged PR costs no rate budget)."""
        body = await self._get_json(f"{self._repo(owner, repo)}/pulls/{int(number)}")
        return body if isinstance(body, dict) else {}

    async def list_open_pulls(self, owner: str, repo: str) -> list[dict[str, Any]]:
        """Every open PR (ETag-cached, so asking again when nothing changed costs no budget)."""
        out: list[dict[str, Any]] = []
        async for page in self._get_paginated(
            f"{self._repo(owner, repo)}/pulls", params={"state": "open", "per_page": 100}
        ):
            out.extend(p for p in page if isinstance(p, dict))
        return out

    async def get_merge_base(self, owner: str, repo: str, base: str, head: str) -> str | None:
        """The commit where ``head`` left ``base``, or None if they share no history."""
        resp = await self._client.get(
            f"{self._repo(owner, repo)}/compare/{quote(base, safe='')}...{quote(head, safe='')}",
            headers=self._headers,
            params={"per_page": 1},  # we don't need the commits
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()["merge_base_commit"]["sha"]

    async def list_workflow_blobs(self, owner: str, repo: str, ref: str) -> dict[str, str]:
        """``path -> content hash`` of every workflow file at a commit."""
        try:
            body = await self._get_json(
                f"{self._repo(owner, repo)}/contents/.github/workflows", params={"ref": ref}
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            # No workflows at that commit, or no such commit? The second one raises here.
            await self.get_commit_sha(owner, repo, ref)
            return {}
        return {
            item["path"]: item["sha"]
            for item in (body if isinstance(body, list) else [])
            if item.get("type") == "file" and item["name"].endswith((".yml", ".yaml"))
        }

    async def create_check_run(self, owner: str, repo: str, *, head_sha: str, **fields) -> int:
        """Post a check run on a commit; returns its id. Needs the ``checks: write`` permission."""
        resp = await self._client.post(
            f"{self._repo(owner, repo)}/check-runs",
            headers=self._headers,
            json={"head_sha": head_sha, **fields},
        )
        resp.raise_for_status()
        return resp.json()["id"]

    async def update_check_run(self, owner: str, repo: str, check_run_id: int, **fields) -> None:
        resp = await self._client.patch(
            f"{self._repo(owner, repo)}/check-runs/{int(check_run_id)}",
            headers=self._headers,
            json=fields,
        )
        resp.raise_for_status()

    async def rerun_run(self, owner: str, repo: str, run_id: int) -> None:
        """Re-run all jobs of a workflow run. Requires the ``actions: write`` permission.

        GitHub returns 201 with an empty body on success; we just surface a non-2xx as an error.
        """
        resp = await self._client.post(
            f"{self._repo(owner, repo)}/actions/runs/{run_id}/rerun",
            headers=self._headers,
        )
        resp.raise_for_status()

    async def create_required_check_ruleset(
        self, owner: str, repo: str, *, check: str, name: str | None = None
    ) -> dict:
        """Create a branch ruleset on the default branch requiring one status check (W7).

        Uses the **rulesets** API rather than the legacy branch-protection PUT, so it's additive —
        it never clobbers existing protection. Requires the App's ``administration: write``
        permission; a 403 surfaces cleanly if that (org-admin-level) grant wasn't given, which is
        why the feature is optional. Returns ``{"id", "name"}``.
        """
        resp = await self._client.post(
            f"{self._repo(owner, repo)}/rulesets",
            headers=self._headers,
            json={
                "name": name or f"actionsplane: require {check}",
                "target": "branch",
                "enforcement": "active",
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {
                            "required_status_checks": [{"context": check}],
                            "strict_required_status_checks_policy": False,
                        },
                    }
                ],
            },
        )
        resp.raise_for_status()
        data = resp.json()
        return {"id": data.get("id"), "name": data.get("name")}

    async def list_tags(
        self, owner: str, repo: str, *, per_page: int = 100, max_pages: int = 3
    ) -> list[dict[str, Any]]:
        """List an action repo's tags as ``{"name", "commit": {"sha"}}`` (W8 SHA→version).

        Paginated and bounded: popular actions have a long tail of patch tags, and the versions a
        deprecation entry cares about are recent, so walking every page would buy nothing.
        """
        out: list[dict[str, Any]] = []
        url = f"{self._repo(owner, repo)}/tags"
        async for page in self._get_paginated(
            url, params={"per_page": max(1, min(per_page, 100))}, max_pages=max_pages
        ):
            if isinstance(page, list):
                out.extend(t for t in page if isinstance(t, dict))
        return out

    async def get_action_metadata(
        self, owner: str, repo: str, ref: str, *, subpath: str | None = None
    ) -> str | None:
        """Fetch a consumed action's ``action.yml`` (or ``action.yaml``) at ``ref`` (N4).

        ``subpath`` is the directory of a nested action (``github/codeql-action/init`` ->
        ``init``): its metadata lives there, not at the repo root. Returns the file text, or None
        when the action defines neither (a repo that is only a reusable-workflow host, or one we
        can't read). Never raises — a single unreadable action must not fail a fleet runtime scan.
        """
        prefix = f"{subpath.strip('/')}/" if subpath else ""
        for name in (f"{prefix}action.yml", f"{prefix}action.yaml"):
            try:
                return await self.get_file_text(owner, repo, name, ref=ref)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    return None  # 403/410/… — stop trying, this repo isn't readable
            except Exception:
                return None
        return None

    async def get_branch(self, owner: str, repo: str, branch: str) -> dict[str, Any]:
        """Fetch one branch (W7 read). We want ``protected``, which is the only signal that covers
        **legacy** branch protection — the rules endpoint below reports rulesets only, so a repo
        protected the old way would otherwise read as wide open."""
        body = await self._get_json(f"{self._repo(owner, repo)}/branches/{quote(branch, safe='')}")
        return body if isinstance(body, dict) else {}

    async def get_branch_rules(self, owner: str, repo: str, branch: str) -> list[dict[str, Any]]:
        """All active ruleset rules that apply to ``branch`` (W7 read).

        Uses ``/rules/branches/{branch}``, which returns the *effective* rules — including ones
        inherited from org-level rulesets — so the rollup reflects what actually gates a push
        rather than only what this repo declares. Read-only; needs no admin grant, unlike the
        legacy protection endpoint.
        """
        url = f"{self._repo(owner, repo)}/rules/branches/{quote(branch, safe='')}"
        body = await self._get_json(url)
        return [r for r in body if isinstance(r, dict)] if isinstance(body, list) else []

    async def list_commits(
        self, owner: str, repo: str, *, sha: str | None = None, per_page: int = 30
    ) -> list[dict[str, Any]]:
        """Recent commits, newest first (optionally on a specific branch/ref). One page only —
        the direct-push scan deliberately samples rather than walking history."""
        params: dict[str, Any] = {"per_page": max(1, min(per_page, 100))}
        if sha:
            params["sha"] = sha
        body = await self._get_json(f"{self._repo(owner, repo)}/commits", params=params)
        return [c for c in body if isinstance(c, dict)] if isinstance(body, list) else []

    async def list_pulls_for_commit(self, owner: str, repo: str, sha: str) -> list[dict[str, Any]]:
        """Pull requests associated with a commit (W7 direct-push detection).

        This is GitHub's own commit→PR association, so it is correct across merge, squash **and**
        rebase strategies — a heuristic on commit messages or parent counts is not. An empty list
        means the commit reached the branch without ever being in a PR.
        """
        url = f"{self._repo(owner, repo)}/commits/{quote(sha, safe='')}/pulls"
        body = await self._get_json(url)
        return [p for p in body if isinstance(p, dict)] if isinstance(body, list) else []

    async def upload_sarif(
        self,
        owner: str,
        repo: str,
        sarif: dict,
        *,
        commit_sha: str,
        ref: str,
    ) -> dict:
        """Upload a SARIF document to Code Scanning. Requires ``security_events: write`` scope.

        GitHub expects the SARIF blob gzipped + base64-encoded under the ``sarif`` key. Returns
        ``{id, url}`` for the analysis upload, which the caller stores so a follow-up audit can
        update the same set of alerts via ``partialFingerprints``.
        """
        encoded = base64.b64encode(gzip.compress(json.dumps(sarif).encode())).decode()
        resp = await self._client.post(
            f"{self._repo(owner, repo)}/code-scanning/sarifs",
            headers=self._headers,
            json={
                "commit_sha": commit_sha,
                "ref": ref,
                "sarif": encoded,
                "tool_name": "actionsplane",
            },
        )
        resp.raise_for_status()
        return resp.json()
