"""Answers from the archive (egms_client.answers), on a fake archive and a stand-in tile."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from egms_client import ANSWER_RULES, EgmsArchive, EgmsError, ServiceKey, answers, check_answer

rasterio = pytest.importorskip("rasterio")
pytest.importorskip("pyproj")

from pyproj import Transformer  # noqa: E402
from rasterio.transform import from_origin  # noqa: E402

from egms_client.facts import summarize  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
ARCHIVE = "https://a/archive"
STEM = "EGMS_L3_E47N19_100km_U_2020_2025_1"
TO_LONLAT = Transformer.from_crs("EPSG:3035", "EPSG:4326", always_xy=True)


def _lonlat(x: float, y: float) -> tuple[float, float]:
    lon, lat = TO_LONLAT.transform(x, y)
    return float(lon), float(lat)


def _box(minx: float, miny: float, maxx: float, maxy: float) -> answers.Box:
    """The box in degrees around a rectangle in EPSG:3035."""
    corners = [_lonlat(x, y) for x in (minx, maxx) for y in (miny, maxy)]
    lons, lats = zip(*corners, strict=True)
    return (min(lons), min(lats), max(lons), max(lats))


#: Rows 3-6, columns 3-6 of the stand-in tile: 16 cells, -17 to +16 mm/year.
INNER = _box(4_700_300, 1_999_300, 4_700_700, 1_999_700)


def _tile(directory: Path) -> Path:
    """A 10 x 10 stand-in for E47N19 at its top-left corner: value = 10 * row + col - 50."""
    values = np.arange(100, dtype="float32").reshape(10, 10) - 50
    path = directory / f"{STEM}.tiff"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=10,
        height=10,
        count=1,
        dtype="float32",
        crs="EPSG:3035",
        transform=from_origin(4_700_000, 2_000_000, 100, 100),
        nodata=-9999.0,
    ) as dst:
        dst.write(values, 1)
    return path


class Fake:
    """Releases; an L2B search for a box; every tile but E47N19 at sea."""

    def __init__(self, *, logged_in: bool = True) -> None:
        self.logged_in = logged_in

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("oauth2-token"):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if not self.logged_in:
            return httpx.Response(200, content=(FIXTURES / "not_logged_in.json").read_bytes())
        if path.endswith("/releases"):
            return httpx.Response(200, content=(FIXTURES / "releases.json").read_bytes())
        if path.endswith("/search"):
            body = json.loads(request.content)
            name = "search_bbox_L2B.json" if "bbox" in body else "search_E40N15_sea.json"
            return httpx.Response(200, content=(FIXTURES / name).read_bytes())
        raise AssertionError(path)


def _run[T](
    service_key: ServiceKey,
    call: Callable[[EgmsArchive], Awaitable[T]],
    *,
    fake: Fake | None = None,
) -> T:
    async def main() -> T:
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake or Fake()))
        async with EgmsArchive(client, service_key, archive_url=ARCHIVE) as archive:
            try:
                return await call(archive)
            finally:
                await client.aclose()

    return asyncio.run(main())


def test_the_answer_rules() -> None:
    assert "not a safety verdict" in ANSWER_RULES
    assert "check_answer" in ANSWER_RULES
    assert "Copernicus" in ANSWER_RULES


def test_latest_release(service_key: ServiceKey) -> None:
    assert _run(service_key, answers.latest_release) == "2020-2025"
    assert _run(service_key, lambda a: answers.latest_release(a, "2020-2024")) == "2020-2024"


def test_find_files_lists_sizes_and_downloads_nothing(
    service_key: ServiceKey, tmp_path: Path
) -> None:
    box = (14.4, 40.0, 15.7, 41.0)
    found = _run(service_key, lambda a: answers.find_files(a, box, level="L2B"))
    assert found["release"] == "2020-2025"
    assert found["count"] == len(found["files"]) > 0
    total_mb = sum(f["size_mb"] for f in found["files"])
    assert found["total_gb"] == pytest.approx(total_mb / 1000, abs=0.01)
    assert found["truncated"] is False
    assert list(tmp_path.iterdir()) == []


def test_find_files_truncates_the_list_not_the_totals(service_key: ServiceKey) -> None:
    box = (14.4, 40.0, 15.7, 41.0)
    found = _run(service_key, lambda a: answers.find_files(a, box, level="L2B", max_listed=1))
    assert len(found["files"]) == 1
    assert found["truncated"] is (found["count"] > 1)


def test_velocity_at_names_its_source(service_key: ServiceKey, tmp_path: Path) -> None:
    _tile(tmp_path)
    lon, lat = _lonlat(4_700_350, 1_999_850)
    point = _run(service_key, lambda a: answers.velocity_at(a, lon, lat, directory=tmp_path))
    assert point["velocity_mm_per_year"] == -37
    assert point["release"] == "2020-2025"
    assert (point["tile"], point["files"]) == ("E47N19", [f"{STEM}.tiff"])
    assert "positive up" in point["meaning"]
    assert point["window"]["first"] == "2020-12-09"
    assert point["reliability"]["coverage"] == 0.592  # the corner of the tile: no data beyond
    assert point["reliability"]["reliable"]
    assert "Copernicus" in point["licence"]


def test_velocity_at_sea_is_null(service_key: ServiceKey, tmp_path: Path) -> None:
    lon, lat = _lonlat(4_050_000, 1_550_000)
    point = _run(service_key, lambda a: answers.velocity_at(a, lon, lat, directory=tmp_path))
    assert (point["velocity_mm_per_year"], point["files"], point["measured"]) == (None, [], False)
    assert point["reliability"]["score"] == 0
    assert "not zero" in point["notes"][0]


def test_area_summary(service_key: ServiceKey, tmp_path: Path) -> None:
    _tile(tmp_path)
    area = _run(service_key, lambda a: answers.area_summary(a, INNER, directory=tmp_path))
    assert area["cells_with_data"] == 16
    assert area["coverage"] == 1.0
    assert (area["min"], area["max"], area["mean"], area["median"]) == (-17, 16, -0.5, -0.5)
    assert (area["share_below"], area["share_above"]) == (0.5, 0.5)
    assert area["fastest"][0]["velocity_mm_per_year"] == -17
    assert [abs(c["velocity_mm_per_year"]) for c in area["fastest"]] == [17, 16, 16, 15, 15]
    assert area["files"] == [f"{STEM}.tiff"]
    assert area["release"] == "2020-2025"
    assert area["tiles_without_data"] == []


def test_area_summary_with_no_data_at_all() -> None:
    box = _box(4_050_000, 1_550_000, 4_050_500, 1_550_500)
    stats = summarize([], box=box)
    assert stats["cells_with_data"] == 0
    assert stats["mean"] is None and stats["fastest"] == []


def test_area_summary_refuses_a_large_box(service_key: ServiceKey, tmp_path: Path) -> None:
    box = (10.0, 44.0, 12.0, 45.0)
    with pytest.raises(ValueError, match="Narrow the box"):
        _run(
            service_key,
            lambda a: answers.area_summary(a, box, directory=tmp_path, max_tiles=2),
        )
    assert list(tmp_path.iterdir()) == []


def test_area_summary_refuses_a_box_upside_down(service_key: ServiceKey, tmp_path: Path) -> None:
    box = (12.0, 44.0, 10.0, 45.0)
    with pytest.raises(ValueError, match="west < east"):
        _run(service_key, lambda a: answers.area_summary(a, box, directory=tmp_path))


def test_tiles_over_lists_the_tiles_without_data(service_key: ServiceKey, tmp_path: Path) -> None:
    box = _box(4_050_000, 1_550_000, 4_050_500, 1_550_500)
    tiffs, absent = _run(
        service_key,
        lambda a: answers.tiles_over(
            a, box, component="U", release="2020-2025", directory=tmp_path
        ),
    )
    assert (tiffs, absent) == ([], ["E40N15"])


def test_what_the_archive_refuses_is_an_egms_error(service_key: ServiceKey) -> None:
    with pytest.raises(EgmsError, match="log in"):
        _run(service_key, answers.latest_release, fake=Fake(logged_in=False))


def test_moving_points(service_key: ServiceKey, tmp_path: Path) -> None:
    _tile(tmp_path)

    def call(a: EgmsArchive) -> Awaitable[dict[str, Any]]:
        return answers.moving_points(a, INNER, threshold=15, limit=3, directory=tmp_path)

    found = _run(service_key, call)
    assert found["reference_median_mm_per_year"] == -0.5
    assert found["moving"] == 4  # -17, -16, +15, +16: 15 or more from the median
    assert [abs(c["relative_mm_per_year"]) for c in found["cells"]] == [16.5, 16.5, 15.5]
    assert found["files"] == [f"{STEM}.tiff"] and found["tiles_without_data"] == []


def test_moving_points_keeps_at_least_one_cell(service_key: ServiceKey, tmp_path: Path) -> None:
    _tile(tmp_path)

    def call(a: EgmsArchive) -> Awaitable[dict[str, Any]]:
        return answers.moving_points(a, INNER, threshold=15, limit=0, directory=tmp_path)

    assert len(_run(service_key, call)["cells"]) == 1


def test_check_answer() -> None:
    facts = {"answer": "velocity", "velocity_mm_per_year": -4.2, "release": "2020-2025"}
    good = check_answer("It sinks by 4.2 mm.", facts)
    assert good["ok"] is True
    bad = check_answer("It rises 4.2, not 5.", facts)
    assert bad["ok"] is False
    assert bad["numbers_not_in_facts"] == ["5"]
    assert len(bad["wrong_sign"]) == 1
    assert bad["wrong_fact"] == []
