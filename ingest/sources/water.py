"""Regional summaries of approved USGS field measurements of depth to water."""

import gzip
import json
from collections import defaultdict
from collections.abc import Iterable, Iterator
from itertools import combinations
from math import floor, isfinite
from pathlib import Path
from statistics import median, quantiles
from typing import NamedTuple
from urllib.parse import urlencode

import requests


_COLLECTION = "https://api.waterdata.usgs.gov/ogcapi/v1/collections/field-measurements"
_ITEMS = _COLLECTION + "/items?"
_YEARS = (2015, 2020, 2025)
_MIN_WELLS = 5
_QUERY = {
    "f": "json",
    "parameter_code": "72019",
    "country_code": "US",
    "site_type_code": "GW",
    "agency_code": "USGS",
    "measuring_agency": "USGS",
    "approval_status": "Approved",
    "limit": 25000,
    "properties": (
        "monitoring_location_id,parameter_code,reading_type,value,unit_of_measure,"
        "qualifier,approval_status,measuring_agency,year,month"
    ),
}


class _Well(NamedTuple):
    months: dict[int, float]  # Calendar month -> median depth in feet
    readings: int


_Cell = tuple[int, int]
_Survey = dict[_Cell, dict[str, _Well]]


def _measurements(session: requests.Session, raw: Path, year: int) -> Iterator[dict]:
    url = _ITEMS + urlencode({**_QUERY, "year": year})
    seen = set()
    while url:
        if not url.startswith(_ITEMS) or url in seen:
            raise ValueError(f"Invalid USGS continuation for {year}")
        seen.add(url)
        # Keep the publisher's complete page, including the query links and timestamp.
        path = raw / f"usgs-72019-{year}-{len(seen):04d}.geojson.gz"
        with session.get(url, stream=True, timeout=(15, 120)) as response:
            response.raise_for_status()
            with gzip.open(path, "wb", compresslevel=3) as archive:
                for chunk in response.iter_content(256 * 1024):
                    archive.write(chunk)
        with gzip.open(path, "rb") as archive:
            page = json.load(archive)
        if page["type"] != "FeatureCollection" or page["numberReturned"] != len(page["features"]):
            raise ValueError(f"Invalid USGS field measurements page for {year}")
        yield from page["features"]
        url = next((link["href"] for link in page["links"] if link["rel"] == "next"), None)
        del page


def _survey(features: Iterable[dict], year: int) -> _Survey:
    samples = defaultdict(lambda: defaultdict(list))
    for feature in features:
        p = feature["properties"]
        if (p["parameter_code"] != "72019" or p["year"] != year
                or p["measuring_agency"] != "USGS" or p["approval_status"] != "Approved"):
            raise ValueError(f"USGS returned measurements outside the requested filters for {year}")
        if (p["reading_type"] != "ReferencePrimary" or p["qualifier"] != ["Static"]
                or p["unit_of_measure"] != "ft" or p["month"] not in range(1, 13)
                or p["value"] is None or not p["monitoring_location_id"]):
            continue
        try:
            depth = float(p["value"])
        except ValueError:
            continue
        geometry = feature["geometry"]
        if not isfinite(depth) or not geometry or geometry["type"] != "Point":
            continue
        lon, lat = geometry["coordinates"]
        if not (-180 <= lon < 180 and -90 <= lat < 90):
            continue
        cell = (floor(lon * 2), floor(lat * 2))
        samples[cell, p["monitoring_location_id"]][p["month"]].append(depth)

    survey = defaultdict(dict)
    for (cell, site), months in samples.items():
        survey[cell][site] = _Well(
            {month: median(values) for month, values in months.items()},
            sum(map(len, months.values())),
        )
    return {cell: wells for cell, wells in survey.items() if len(wells) >= _MIN_WELLS}


def _row(cell: _Cell, period: str, metric: str, values: list[float], **properties: int | float) -> dict:
    x, y = cell
    properties["wells"] = len(values)
    # Convert only after reducing the unrounded, equally weighted well values.
    for percentile, value in zip((25, 50, 75), quantiles(values, n=4, method="inclusive")):
        properties[f"{metric}_p{percentile}_m"] = round(value * 0.3048, 3)
    return {
        "id": f"{period}-{x + 360:03d}-{y + 180:03d}",
        "west": x / 2, "south": y / 2, "east": (x + 1) / 2, "north": (y + 1) / 2,
        "properties": properties,
    }


def _depths(surveys: dict[int, _Survey]) -> Iterator[dict]:
    for year, survey in surveys.items():
        for cell in sorted(survey):
            wells = survey[cell].values()
            yield _row(
                cell, str(year), "depth", [median(w.months.values()) for w in wells],
                year=year,
                readings=sum(w.readings for w in wells),
                well_months=sum(len(w.months) for w in wells),
                single_month_wells=sum(len(w.months) == 1 for w in wells),
            )


def _changes(surveys: dict[int, _Survey]) -> Iterator[dict]:
    for start, end in combinations(surveys, 2):
        before, after = surveys[start], surveys[end]
        matched = False
        for cell in sorted(before.keys() & after.keys()):
            first, last = before[cell], after[cell]
            changes = []
            pairs = single = 0
            for site in first.keys() & last.keys():
                a, b = first[site].months, last[site].months
                months = a.keys() & b.keys()
                if months:
                    changes.append(median(b[m] - a[m] for m in months))
                    pairs += len(months)
                    single += len(months) == 1
            if len(changes) >= _MIN_WELLS:
                matched = True
                yield _row(
                    cell, f"{start}-{end}", "change", changes,
                    start_year=start, end_year=end, well_month_pairs=pairs, single_month_wells=single,
                )
        if not matched:
            raise ValueError(f"No qualifying USGS matched-well comparisons for {start}–{end}")


def _fields(metric: str, measure: str) -> dict:
    fields = {"wells": {"description": "Distinct contributing USGS well IDs.", "unit": "wells"}}
    for percentile, name in ((25, "25th percentile"), (50, "Median"), (75, "75th percentile")):
        fields[f"{metric}_p{percentile}_m"] = {
            "description": f"{name} of {measure} across wells.", "unit": "m",
        }
    return fields


_METHOD = (
    "USGS Water Data for the Nation, OGC API v1 field measurements. Select US well sites (GW) "
    "reported and measured by USGS in calendar years 2015, 2020 and 2025. Use approved primary "
    "readings of parameter 72019 (feet below land surface) with only the Static qualifier, a known "
    "month, a finite value and a point location. Negative depths indicate water above land surface. "
    "Take the median of readings per well and calendar month. Report only 0.5° WGS84 cells with "
    "at least five contributing wells per period. Quartiles use linear interpolation at (n−1)p; "
    "convert feet to metres (×0.3048) and round to 0.001 m, not a claim of measurement precision. "
    "The network is uneven, may mix aquifers and is subject to revisions. "
)


def build(work: Path) -> Iterator[dict]:
    raw = work / "raw"
    raw.mkdir(exist_ok=True)
    with requests.Session() as session:
        surveys = {year: _survey(_measurements(session, raw, year), year) for year in _YEARS}
    if not all(surveys.values()):
        raise ValueError("Missing USGS regional groundwater observations for a selected year")
    changes = list(_changes(surveys))
    source = {
        "publisher": "U.S. Geological Survey",
        "region": "United States",
        "topic": "Groundwater",
        "source": _COLLECTION + "?f=html",
        "license": "U.S. public domain (USGS)",
        "license_url": "https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits",
        "published": None,
    }
    yield {
        **source,
        "id": "us-groundwater-depth",
        "title": "U.S. groundwater depth in 2015, 2020 and 2025",
        "description": (
            "Depth below land surface at USGS wells, with regional quartiles and counts of wells, "
            "readings and sampled months. Each record covers one cell and calendar year."
        ),
        "methodology": _METHOD + (
            "For each well take the median across sampled months, then summarize across wells "
            "with equal weight. One sampled month suffices. Wells and seasons can differ between "
            "years; differences of regional medians do not measure change at the same wells."
        ),
        "fields": {
            **_fields("depth", "depth below land surface"),
            "year": {"description": "Calendar year of measurement.", "unit": None},
            "readings": {"description": "Accepted field readings.", "unit": "readings"},
            "well_months": {"description": "Distinct well and month combinations.", "unit": "well-months"},
            "single_month_wells": {"description": "Wells measured in only one month.", "unit": "wells"},
        },
        "rows": list(_depths(surveys)),
    }
    yield {
        **source,
        "id": "us-groundwater-change",
        "title": "U.S. groundwater depth change at matched wells, 2015–2025",
        "description": (
            "Regional changes at the same USGS wells in the same calendar months for 2015–2020, "
            "2015–2025 and 2020–2025. Positive values mean deeper water, not a rise in water level."
        ),
        "methodology": _METHOD + (
            "For each pair of years match well IDs within each cell. Subtract earlier from later "
            "monthly medians for months sampled in both years. Take the median difference per well, "
            "then summarize across wells with equal weight. One paired month suffices. Sampling "
            "dates can differ within a month. These are endpoint differences, not annual rates, "
            "fitted trends or estimates of groundwater storage."
        ),
        "fields": {
            **_fields("change", "change in depth (positive means deeper)"),
            "start_year": {"description": "Earlier calendar year.", "unit": None},
            "end_year": {"description": "Later calendar year.", "unit": None},
            "well_month_pairs": {"description": "Months paired across years, summed over wells.", "unit": "pairs"},
            "single_month_wells": {"description": "Wells with only one paired month.", "unit": "wells"},
        },
        "rows": changes,
    }
