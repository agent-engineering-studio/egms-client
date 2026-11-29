"""Answers from the archive, in one call each: the tiles fetched, the facts returned.

Each function takes an :class:`~egms_client.client.EgmsArchive` and returns
plain data (JSON ready), so an assistant, a tool server or a web API exposes
it with a one-line call:

* :func:`find_files`: what the archive holds over a box, and its size, with
  nothing downloaded;
* :func:`velocity_at`: the L3 velocity of the 100 m cell at a point, as
  facts (:func:`egms_client.facts.velocity`);
* :func:`area_summary`: statistics of the L3 velocity over a box, and its
  fastest cells (:func:`egms_client.facts.area`);
* :func:`moving_points`: the cells of a box that move against the median of
  the box (:func:`egms_client.facts.moving_points`).

To check a text written from these answers, see
:func:`egms_client.check.check_answer`; the rules for wording them are
:data:`egms_client.facts.ANSWER_RULES`.

Downloads are bounded: a box touching more than ``max_tiles`` L3 tiles
(about 60 MB each) is refused with a :class:`ValueError` before anything
is downloaded. Tiles are kept in ``directory`` (default
:func:`~egms_client.client.default_directory`) for the next call. ``release``
defaults to the latest. What the archive refuses raises
:class:`~egms_client.errors.EgmsError`. The facts need the ``raster`` extra.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypedDict

from egms_client.archive import Component, Level, Query, tile_id, tiles_for_bounds
from egms_client.client import EgmsArchive, default_directory

#: L3 tiles a box may touch at most (~60 MB each) in :func:`tiles_over`.
MAX_TILES = 9

#: Files listed by :func:`find_files`; the totals always count them all.
MAX_LISTED = 50

#: Cells :func:`moving_points` returns at most.
MAX_MOVING = 50

Box = tuple[float, float, float, float]


class FileInfo(TypedDict):
    """One archive file found by :func:`find_files`."""

    filename: str
    size_mb: float
    level: str
    tile_id: str
    direction: str
    relative_orbit: str


class FilesFound(TypedDict):
    """What :func:`find_files` returns: the files over a box and their total size."""

    release: str
    levels: list[str]
    count: int
    total_gb: float
    files: list[FileInfo]
    truncated: bool


async def latest_release(archive: EgmsArchive, release: str | None = None) -> str:
    """``release`` when given, else the latest the archive publishes."""
    return release or (await archive.releases())[-1]


def check_box(box: Box) -> Box:
    """The box, if it is west, south, east, north with west < east and south < north.

    Raises :class:`ValueError` otherwise.
    """
    west, south, east, north = box
    if not (west < east and south < north):
        raise ValueError("the box is west, south, east, north, with west < east and south < north")
    return box


async def find_files(
    archive: EgmsArchive,
    box: Box,
    *,
    level: Level = "L3",
    release: str | None = None,
    max_listed: int = MAX_LISTED,
) -> FilesFound:
    """The files the EGMS archive holds over a box in degrees, and their size.

    Nothing is downloaded. L3 is the 100 m velocity grid (one file per
    100 km tile and component); L2A and L2B are measurement points, one file
    per Sentinel-1 burst, often several GB per box. At most ``max_listed``
    files are listed (``truncated`` says when more exist); ``count`` and
    ``total_gb`` always count them all.
    """
    chosen = await latest_release(archive, release)
    query = Query(levels=(level,), release=chosen, bbox=box)
    hits = [h for s in await archive.find(query) for h in s.hits]
    return FilesFound(
        release=chosen,
        levels=[level],
        count=len(hits),
        total_gb=round(sum(h.filesize for h in hits) / 1e9, 3),
        files=[
            FileInfo(
                filename=h.filename,
                size_mb=round(h.filesize / 1e6, 1),
                level=h.level or "L3",
                tile_id=h.tile_id,
                direction=h.direction,
                relative_orbit=h.relative_orbit,
            )
            for h in hits[:max_listed]
        ],
        truncated=len(hits) > max_listed,
    )


async def velocity_at(
    archive: EgmsArchive,
    lon: float,
    lat: float,
    *,
    component: Component = "U",
    release: str | None = None,
    directory: Path | None = None,
) -> dict[str, Any]:
    """The Ortho L3 velocity (mm/year) of the 100 m cell at a point in degrees, as facts.

    The facts of :func:`egms_client.facts.velocity` (``velocity_mm_per_year``
    is ``None`` where EGMS has no measurement: not measured, not zero), plus
    ``tile``, the id of the L3 tile read. Downloads the point's tile once
    (~60 MB).
    """
    from egms_client import facts

    folder = directory or default_directory()
    point = await archive.velocity_at(lon, lat, component, release, folder)
    answer = facts.velocity(
        [point.file] if point.file else [],
        lon,
        lat,
        component=component,
        release=point.release,
    )
    return answer | {"tile": tile_id(point.tile)}


async def tiles_over(
    archive: EgmsArchive,
    box: Box,
    *,
    component: Component,
    release: str,
    directory: Path | None = None,
    max_tiles: int = MAX_TILES,
) -> tuple[list[Path], list[str]]:
    """The L3 GeoTIFFs a box in degrees touches, fetched; and the ids of the tiles with no data.

    Raises :class:`ValueError`, before any download, when the box is not
    west < east, south < north, or touches more than ``max_tiles`` tiles.
    """
    from egms_client.mosaic import lonlat_to_laea

    tiles = tiles_for_bounds(*lonlat_to_laea(*check_box(box)))
    if len(tiles) > max_tiles:
        raise ValueError(
            f"the box touches {len(tiles)} L3 tiles (about {len(tiles) * 60} MB); "
            f"at most {max_tiles} are downloaded. Narrow the box."
        )
    folder = directory or default_directory()
    tiffs: list[Path] = []
    absent: list[str] = []
    for tile in tiles:
        tiff = await archive.fetch_tile(tile, component, release, folder)
        if tiff is None:
            absent.append(tile_id(tile))
        else:
            tiffs.append(tiff)
    return tiffs, absent


async def area_summary(
    archive: EgmsArchive,
    box: Box,
    *,
    component: Component = "U",
    release: str | None = None,
    stable_band: float = 2.0,
    directory: Path | None = None,
    max_tiles: int = MAX_TILES,
) -> dict[str, Any]:
    """Statistics of the Ortho L3 velocity (mm/year) over a box in degrees, as facts.

    The facts of :func:`egms_client.facts.area` (coverage, mean, median,
    percentiles, the share of cells below -``stable_band`` and above
    +``stable_band``, the 5 fastest cells), plus ``tiles_without_data``.
    Downloads the tiles the box touches once (see :func:`tiles_over`).
    """
    from egms_client import facts

    check_box(box)
    chosen = await latest_release(archive, release)
    tiffs, absent = await tiles_over(
        archive, box, component=component, release=chosen, directory=directory, max_tiles=max_tiles
    )
    answer = facts.area(tiffs, box, component=component, release=chosen, stable_band=stable_band)
    return answer | {"tiles_without_data": absent}


async def moving_points(
    archive: EgmsArchive,
    box: Box,
    *,
    component: Component = "U",
    release: str | None = None,
    threshold: float = 5.0,
    limit: int = 10,
    directory: Path | None = None,
    max_tiles: int = MAX_TILES,
) -> dict[str, Any]:
    """The cells of a box that move against the box's median, fastest first, as facts.

    The facts of :func:`egms_client.facts.moving_points` (a cell moves when
    it differs from the median of the box by ``threshold`` mm/year or more),
    plus ``tiles_without_data``. ``limit`` is kept between 1 and
    :data:`MAX_MOVING`. Same downloads and limits as :func:`area_summary`.
    """
    from egms_client import facts

    check_box(box)
    chosen = await latest_release(archive, release)
    tiffs, absent = await tiles_over(
        archive, box, component=component, release=chosen, directory=directory, max_tiles=max_tiles
    )
    answer = facts.moving_points(
        tiffs,
        box,
        component=component,
        release=chosen,
        threshold=threshold,
        limit=max(1, min(limit, MAX_MOVING)),
    )
    return answer | {"tiles_without_data": absent}


__all__ = [
    "MAX_LISTED",
    "MAX_MOVING",
    "MAX_TILES",
    "Box",
    "FileInfo",
    "FilesFound",
    "area_summary",
    "check_box",
    "find_files",
    "latest_release",
    "moving_points",
    "tiles_over",
    "velocity_at",
]
