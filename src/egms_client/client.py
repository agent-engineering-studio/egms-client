"""An async client over :mod:`egms_client.auth` and :mod:`egms_client.archive`.

Give it your ``httpx.AsyncClient`` and timeouts, proxies and pooling stay
yours; give it none and it opens (and closes) its own. Searches and downloads
are retried on network errors and on 429/502/503/504; other HTTP errors
propagate, and refusals the archive disguises as a 200 raise
:class:`~egms_client.errors.EgmsError`.

Downloads are streamed to a ``.part`` file and renamed when complete, so a
file that exists is whole, and memory stays flat however large the ZIP.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import time
import zipfile
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

import httpx
from limen_common.http import RetryPolicy, send
from limen_common.paths import data_dir, env_name

from egms_client.archive import (
    _CHUNK,
    ARCHIVE_URL,
    Component,
    Hit,
    Query,
    Search,
    Tile,
    _sub_release,
    check_download,
    download_url,
    extract,
    latest_hit,
    latest_hits,
    parse_names,
    parse_releases,
    parse_search,
    query_body,
    search_body,
    split_bbox,
    tile_for_point,
    tile_prefix,
)
from egms_client.auth import ServiceKey, Token, parse_token, token_request
from egms_client.errors import EgmsError

#: Renew the token this many seconds before it expires: a national download
#: lasts longer than the token's hour.
RENEW_MARGIN_S = 300

#: What to keep of each downloaded ZIP: the ZIP itself, the files inside
#: (``tiff`` for L3 only; ``csv`` and ``xml`` for all levels), or ``parquet``:
#: the CSV as GeoParquet (needs the ``tables`` extra).
Keep = Literal["zip", "tiff", "csv", "xml", "parquet"]
#: What :meth:`EgmsArchive.fetch_tile` can keep of a tile's ZIP. ``attributes``
#: is the CSV without its time series (``<stem>.attributes.csv``, about a twentieth of it).
TileKeep = Literal["tiff", "csv", "xml", "attributes"]

#: What the archive answers when busy. Not 500: the token endpoint answers a
#: malformed assertion with 500, and retrying it is pointless.
_RETRY_STATUS = frozenset({429, 502, 503, 504})

#: ``(hit, bytes received so far, bytes expected)``, as a download goes.
Progress = Callable[[Hit, int, int], None]

#: Downloads the archive allows at once per account: a third is answered
#: "HTTP 429: You have too many concurrent downloads. At most 2 downloads may
#: be performed simultaneously" (seen on 2026-11-03).
MAX_DOWNLOADS = 2

#: The folder of this library alone, the name every Limen library uses
#: (``<LIB>_DATA_DIR``, :func:`limen_common.paths.env_name`).
ENV_LIB_DATA_DIR = env_name("egms-client")
#: The old name of :data:`ENV_LIB_DATA_DIR`: still read after it, until a
#: future minor release.
ENV_DATA_DIR = "EGMS_DATA_DIR"
#: The root shared with Limen and the other libraries of agent-engineering-studio:
#: each keeps its data in ``$DATA_ROOT/<package>``.
ENV_DATA_ROOT = "DATA_ROOT"
#: The folder of this library under ``DATA_ROOT`` and under the user cache.
PACKAGE_DIR = "egms-client"


def default_directory() -> Path:
    """Where downloads go when no directory is given.

    The rule of :func:`limen_common.data_dir`: ``EGMS_CLIENT_DATA_DIR`` if
    set; else ``$DATA_ROOT/egms-client``. Two differences, kept for the
    callers of this library: the old ``EGMS_DATA_DIR`` is still read after
    ``EGMS_CLIENT_DATA_DIR``, and with no variable the folder is
    ``egms-client`` in the user cache (``$XDG_CACHE_HOME``, or ``~/.cache``),
    not ``./data/egms-client``.
    """
    environ = {k: v.strip() for k, v in os.environ.items()}
    if not environ.get(ENV_LIB_DATA_DIR) and environ.get(ENV_DATA_DIR):
        environ[ENV_LIB_DATA_DIR] = environ[ENV_DATA_DIR]
    if environ.get(ENV_LIB_DATA_DIR) or environ.get(ENV_DATA_ROOT):
        return data_dir(PACKAGE_DIR, environ=environ).expanduser()
    cache = os.environ.get("XDG_CACHE_HOME", "").strip() or "~/.cache"
    return Path(cache).expanduser() / PACKAGE_DIR


@dataclasses.dataclass(frozen=True, slots=True)
class PointVelocity:
    """The Ortho L3 velocity at one point, and where it comes from.

    ``velocity`` is in mm/year (``U``: positive up; ``E``: positive east), or
    ``None`` where EGMS has no measurement: no tile there (sea, outside
    coverage) or a cell without data. ``file`` is the GeoTIFF it was read
    from (``None`` without a tile); ``x``, ``y`` the point in EPSG:3035.
    """

    lon: float
    lat: float
    x: float
    y: float
    component: Component
    release: str
    tile: Tile
    velocity: float | None
    file: Path | None


class _CutShortError(Exception):
    """A download that ended before its ZIP did: retried, then :class:`EgmsError`."""


class _ExpiredError(EgmsError):
    """A download refused with 401: the search id expired."""


class EgmsArchive:
    """Releases, searches and downloads, with a token renewed as needed.

    ``key`` defaults to :meth:`ServiceKey.from_env`. Use it as an async
    context manager, or call :meth:`aclose`, when it opened its own client.
    """

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        key: ServiceKey | None = None,
        *,
        archive_url: str = ARCHIVE_URL,
        clock: Callable[[], float] = time.time,
        retries: int = 3,
        backoff_s: float = 2.0,
        max_downloads: int = MAX_DOWNLOADS,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._own = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(60, read=300), follow_redirects=True
        )
        self._key = key if key is not None else ServiceKey.from_env()
        self._archive = archive_url.rstrip("/")
        self._clock = clock
        self._retries = retries
        self._policy = RetryPolicy(retries=retries, backoff_s=backoff_s, statuses=_RETRY_STATUS)
        self._sleep = sleep
        self._token: Token | None = None
        self._bodies: dict[str, dict[str, Any]] = {}
        self._renewed: dict[str, str] = {}
        self._token_lock = asyncio.Lock()
        #: One lock per archive file: two calls for the same tile at the same
        #: time (a map and a card) must not write the same ``.part``.
        self._file_locks: dict[str, asyncio.Lock] = {}
        # One gate for every download of this archive: fetch, fetch_tile and
        # the caller's own parallel calls all count against the account.
        self._downloads = asyncio.Semaphore(max_downloads)

    async def __aenter__(self) -> EgmsArchive:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the HTTP client if this archive opened it."""
        if self._own:
            await self._client.aclose()

    async def token(self) -> Token:
        """A valid bearer token, asking for a new one when the current is about to expire.

        Concurrent callers share one request. A busy endpoint (429/502/503/504,
        or a network error) is retried; its 500 is a bad assertion, not retried.
        """
        async with self._token_lock:
            now = self._clock()
            if self._token is None or now > self._token.expires_at - RENEW_MARGIN_S:
                self._token = await self._new_token(now)
            return self._token

    async def _new_token(self, now: float) -> Token:
        response = await send(
            self._client,
            "POST",
            self._key.token_uri,
            policy=self._policy,
            sleep=self._sleep,
            data=token_request(self._key, now=int(now)),
            headers={"Accept": "application/json"},
        )
        return parse_token(response.status_code, response.content, now=now)

    async def releases(self) -> list[str]:
        """The published releases, oldest first (``["2020-2024", "2020-2025"]``)."""
        return parse_releases(await self._get("releases"))

    async def levels(self) -> list[str]:
        """The product levels (``["L2A", "L2B", "L3"]``)."""
        return parse_names(await self._get("levels"), "level list")

    async def bursts(self) -> list[str]:
        """The burst cycles, as ``Query.burst_cycle`` takes them (``"0171"``)."""
        return parse_names(await self._get("bursts"), "burst list")

    async def search(self, tile: Tile, component: Component, release: str) -> Search | None:
        """Search one Ortho L3 tile; ``None`` if the tile does not exist."""
        return await self._search(search_body(tile, component, release))

    async def find(self, query: Query) -> list[Search]:
        """Every file a query matches, the latest sub-release of each.

        A ``bbox`` larger than the archive accepts is searched in pieces; a
        file found by two pieces is listed once. Nothing is downloaded: sum
        ``hit.filesize`` to know what :meth:`fetch` would cost.
        """
        pieces = split_bbox(query.bbox) if query.bbox is not None else [None]
        seen: set[str] = set()
        searches = []
        for piece in pieces:
            part = query if piece is None else dataclasses.replace(query, bbox=piece)
            search = await self._search(query_body(part))
            if search is None:
                continue
            hits = [h for h in latest_hits(search.hits) if h.family not in seen]
            seen.update(h.family for h in hits)
            if hits:
                searches.append(Search(id=search.id, hits=hits))
        return searches

    async def fetch(
        self,
        query: Query,
        directory: Path | None = None,
        *,
        keep: Iterable[Keep] = ("zip",),
        concurrency: int = MAX_DOWNLOADS,
        max_bytes: int | None = None,
        on_file: Callable[[Hit, list[Path]], None] | None = None,
        on_progress: Progress | None = None,
        on_plan: Callable[[list[Hit]], None] | None = None,
    ) -> list[Path]:
        """Download what a query matches into ``directory``; the paths kept.

        ``directory`` defaults to :func:`default_directory`.

        Files already in ``directory`` are not downloaded again, so an
        interrupted run resumes where it stopped. At most :data:`MAX_DOWNLOADS`
        files stream at once per archive, whatever ``concurrency`` says: a
        higher one only overlaps extraction and conversion. ``keep`` picks what stays of
        each ZIP. With ``max_bytes`` set, a download larger than that raises
        :class:`EgmsError` before any byte is fetched.

        ``on_plan(hits)`` is called once with the files about to be downloaded;
        ``on_file(hit, paths)`` when each is done;
        ``on_progress(hit, received, total)`` as its bytes arrive (``received``
        starts again from 0 if a download is retried).
        """
        directory = directory or default_directory()
        kept = tuple(dict.fromkeys(keep))
        if not kept:
            raise ValueError("keep at least one of zip, tiff, csv, xml")
        done: list[Path] = []
        todo: list[tuple[str, Hit]] = []
        for search in await self.find(query):
            for hit in search.hits:
                _check_name(hit)
                outputs = _outputs(hit, kept, directory)
                if all(p.exists() for p in outputs):
                    done.extend(outputs)
                else:
                    todo.append((search.id, hit))
        size = sum(hit.filesize for _, hit in todo)
        if max_bytes is not None and size > max_bytes:
            raise EgmsError(
                f"{len(todo)} files, {size / 1e9:.1f} GB to download: more than "
                f"max_bytes ({max_bytes / 1e9:.1f} GB). Narrow the query or raise the limit."
            )
        directory.mkdir(parents=True, exist_ok=True)
        if on_plan is not None:
            on_plan([hit for _, hit in todo])
        gate = asyncio.Semaphore(concurrency)

        async def one(search_id: str, hit: Hit) -> list[Path]:
            async with gate, self._file_lock(hit.filename):
                outputs = _outputs(hit, kept, directory)
                if all(p.exists() for p in outputs):
                    # Another call fetched it while this one waited.
                    paths = outputs
                else:
                    paths = await self._fetch_hit(search_id, hit, kept, directory, on_progress)
            if on_file is not None:
                on_file(hit, paths)
            return paths

        for paths in await asyncio.gather(*(one(s, h) for s, h in todo)):
            done.extend(paths)
        return done

    async def fetch_tile(
        self,
        tile: Tile,
        component: Component,
        release: str,
        directory: Path | None = None,
        *,
        keep: Iterable[TileKeep] = ("tiff",),
        on_progress: Progress | None = None,
    ) -> Path | None:
        """The tile's mean-velocity GeoTIFF in ``directory``, downloaded if missing.

        ``directory`` defaults to :func:`default_directory`.

        ``None`` when the tile does not exist. Both outcomes are remembered in
        ``directory`` (the GeoTIFF, or an ``…absent`` marker), so running it
        again for a whole country asks the archive nothing.

        ``keep`` adds other files of the same ZIP (``"csv"``, ``"xml"``),
        written beside the GeoTIFF with its name and their suffix. A tile whose
        GeoTIFF is there and whose other kept files are not is downloaded
        again. The CSV of a tile is about 250 MB: ``"attributes"`` keeps it
        without the time series (``<stem>.attributes.csv``, about 13 MB, see
        :func:`egms_client.tables.csv_attributes`), enough for
        :func:`egms_client.cells.on_grid`.

        A search id that expired before the download (HTTP 401) is searched
        again, once. ``on_progress(hit, received, total)`` is called as the
        bytes of a download arrive (not for a tile already on the disk).
        """
        directory = directory or default_directory()
        others = tuple(dict.fromkeys(k for k in keep if k != "tiff"))
        prefix = tile_prefix(tile, component, release)

        def cached() -> Path | None:
            found = sorted(directory.glob(f"{prefix}*.tiff"), key=lambda p: _sub_release(p.stem))
            if found and all(_beside(found[-1], k).exists() for k in others):
                return found[-1]
            return None

        if (path := cached()) is not None:
            return path
        marker = directory / f"{prefix}absent"
        if marker.exists():
            return None
        directory.mkdir(parents=True, exist_ok=True)
        search, hit = await self._tile_hit(tile, component, release, prefix)
        if search is None or hit is None:
            marker.touch()
            return None
        async with self._file_lock(hit.filename):
            # Another call may have fetched it while this one waited.
            if (path := cached()) is not None:
                return path
            try:
                archive = await self._download(search.id, hit, directory, on_progress)
            except _ExpiredError:
                search, hit = await self._tile_hit(tile, component, release, prefix)
                if search is None or hit is None:
                    raise EgmsError(f"{prefix}: no longer in the archive") from None
                archive = await self._download(search.id, hit, directory, on_progress)
            if archive is None:
                marker.touch()
                return None
            members = [k for k in others if k != "attributes"]
            slim = "attributes" in others
            try:
                path, *_ = extract(
                    archive, ["tiff", *members, *(["csv"] if slim else [])], directory
                )
            finally:
                archive.unlink()
            if slim:
                from egms_client.tables import csv_attributes

                table = path.with_suffix(".csv")
                try:
                    await asyncio.to_thread(csv_attributes, table, _beside(path, "attributes"))
                finally:
                    if "csv" not in members:
                        table.unlink()
        return path

    async def _tile_hit(
        self, tile: Tile, component: Component, release: str, prefix: str
    ) -> tuple[Search | None, Hit | None]:
        search = await self.search(tile, component, release)
        hit = latest_hit(search) if search is not None else None
        if hit is not None:
            if not hit.stem.startswith(prefix):
                # A name the glob of `fetch_tile` cannot find again would mean
                # a ~60 MB download on every run.
                raise EgmsError(f"unexpected file name for {prefix}: {hit.filename!r}")
            _check_name(hit)
        return search, hit

    def _file_lock(self, name: str) -> asyncio.Lock:
        return self._file_locks.setdefault(name, asyncio.Lock())

    async def velocity_at(
        self,
        lon: float,
        lat: float,
        component: Component = "U",
        release: str | None = None,
        directory: Path | None = None,
    ) -> PointVelocity:
        """The L3 velocity of the 100 m cell containing a point in degrees.

        Only the point's tile is downloaded (about 60 MB, once: it stays in
        ``directory``, which defaults to :func:`default_directory`), so the
        next points of the same tile cost nothing. ``release`` defaults to
        the latest. Needs the ``raster`` extra.
        """
        from egms_client.mosaic import lonlat_to_xy, value_at

        if release is None:
            release = (await self.releases())[-1]
        x, y = lonlat_to_xy(lon, lat)
        tile = tile_for_point(x, y)
        tiff = await self.fetch_tile(tile, component, release, directory)
        return PointVelocity(
            lon=lon,
            lat=lat,
            x=x,
            y=y,
            component=component,
            release=release,
            tile=tile,
            velocity=value_at(tiff, x, y) if tiff is not None else None,
            file=tiff,
        )

    async def _fetch_hit(
        self,
        search_id: str,
        hit: Hit,
        keep: tuple[Keep, ...],
        directory: Path,
        progress: Progress | None = None,
    ) -> list[Path]:
        search_id = self._renewed.get(search_id, search_id)
        try:
            archive = await self._download(search_id, hit, directory, progress)
        except _ExpiredError:
            # Ids expire while a long queue waits: search again, once, and
            # let the rest of the queue use the new id.
            search = await self._search(self._bodies[search_id])
            if search is None or hit.family not in {h.family for h in search.hits}:
                raise EgmsError(f"{hit.filename} is no longer in the archive") from None
            self._renewed[search_id] = search.id
            archive = await self._download(search.id, hit, directory, progress)
        if archive is None:
            return []
        members = [k for k in keep if k not in ("zip", "parquet")]
        if "parquet" in keep and "csv" not in members:
            members.append("csv")
        try:
            paths = extract(archive, members, directory)
        finally:
            if "zip" not in keep:
                archive.unlink()
        if "parquet" in keep:
            from egms_client.tables import csv_to_geoparquet

            csv = directory / f"{hit.stem}.csv"
            try:
                paths.append(await asyncio.to_thread(csv_to_geoparquet, csv))
            finally:
                if "csv" not in keep:
                    csv.unlink()
                    paths.remove(csv)
        return [archive, *paths] if "zip" in keep else paths

    async def _download(
        self, search_id: str, hit: Hit, directory: Path, progress: Progress | None = None
    ) -> Path | None:
        """The ZIP streamed into ``directory``; ``None`` on 404."""
        path = directory / hit.filename
        partial = directory / f"{hit.filename}.part"
        url = download_url(self._archive, hit)
        for attempt in range(self._retries + 1):
            wait = self._policy.wait(attempt)
            try:
                async with (
                    self._downloads,
                    self._client.stream("GET", url, params={"id": search_id}) as response,
                ):
                    status = response.status_code
                    if status == 404:
                        return None
                    if status == 401:
                        text = (await response.aread())[:200].decode("utf-8", "replace")
                        raise _ExpiredError(
                            f"EGMS download refused (HTTP 401): {text}", status_code=401
                        )
                    if status == 200:
                        received = 0
                        with partial.open("wb") as out:
                            async for chunk in response.aiter_bytes(_CHUNK):
                                out.write(chunk)
                                received += len(chunk)
                                if progress is not None:
                                    progress(hit, received, hit.filesize)
                        if not zipfile.is_zipfile(partial):
                            # The archive closed the stream early (seen on
                            # 23 Nov 2026): a ZIP without its end is retried.
                            raise _CutShortError(
                                f"{hit.filename}: the download stopped at {received / 1e6:.1f} MB "
                                "and is not a whole ZIP"
                            )
                        partial.rename(path)
                        return path
                    if status not in _RETRY_STATUS or attempt == self._retries:
                        check_download(status, await response.aread())
                    if status == 429:
                        # Another process downloads with the same account:
                        # its files take minutes, so wait longer than for a 5xx.
                        wait = _retry_after(response) or max(wait, 30.0)
            except _CutShortError as exc:
                partial.unlink(missing_ok=True)
                if attempt == self._retries:
                    raise EgmsError(str(exc)) from None
            except httpx.TransportError:
                partial.unlink(missing_ok=True)
                if attempt == self._retries:
                    raise
            except BaseException:
                # Cancelled, or refused: a half-written file must not stay.
                partial.unlink(missing_ok=True)
                raise
            await self._sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _search(self, body: dict[str, Any]) -> Search | None:
        response = await self._authorized("POST", f"{self._archive}/search", json=body)
        search = parse_search(response.content)
        if search is not None:
            self._bodies[search.id] = body
        return search

    async def _get(self, path: str) -> bytes:
        response = await self._authorized("GET", f"{self._archive}/{path}")
        return response.content

    async def _authorized(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """A call with the token; once more with a new token if the archive says "log in".

        The archive sometimes answers a valid token with HTTP 200 and
        ``"Please log in"`` (seen on 2026-11-23, once in 15 calls of the
        weekly check, never again in 10 local ones). A new token is asked
        for, once: a second refusal is a real one and raises.
        """
        token = await self.token()
        response = await self._send(method, url, headers=token.headers(), **kwargs)
        if not _asks_to_log_in(response.content):
            return response
        async with self._token_lock:
            if self._token is token:
                self._token = await self._new_token(self._clock())
        token = await self.token()
        return await self._send(method, url, headers=token.headers(), **kwargs)

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        response = await send(
            self._client, method, url, policy=self._policy, sleep=self._sleep, **kwargs
        )
        response.raise_for_status()
        return response


def _beside(tiff: Path, kept: str) -> Path:
    """The file of a tile kept beside its GeoTIFF."""
    return tiff.with_suffix(".attributes.csv" if kept == "attributes" else f".{kept}")


def _outputs(hit: Hit, keep: tuple[Keep, ...], directory: Path) -> list[Path]:
    return [directory / (hit.filename if k == "zip" else f"{hit.stem}.{k}") for k in keep]


def _check_name(hit: Hit) -> None:
    # The name becomes a path: one with a separator would write elsewhere.
    if "/" in hit.filename or "\\" in hit.filename or hit.filename.startswith("."):
        raise EgmsError(f"unexpected file name: {hit.filename!r}")


def _retry_after(response: httpx.Response) -> float | None:
    """The ``Retry-After`` header in seconds, if the server sent one."""
    value = response.headers.get("Retry-After", "")
    return float(value) if value.strip().isdigit() else None


def _asks_to_log_in(content: bytes) -> bool:
    """The archive's "not logged in", disguised as a 200 (``"status": false``)."""
    if b"log in" not in content:
        return False
    try:
        data = json.loads(content)
    except ValueError:
        return False
    return (
        isinstance(data, dict)
        and data.get("status") is False
        and "log in" in str(data.get("message"))
    )
