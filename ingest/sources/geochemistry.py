"""Regional, matched-depth soil chemistry from USGS Data Series 801."""

import csv
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator
from io import TextIOWrapper
from pathlib import Path
from statistics import median
from typing import NamedTuple
from urllib.request import Request, urlopen


_SOURCE = "https://pubs.usgs.gov/ds/801/"
_MIN_PAIRS = 5


class _Element(NamedTuple):
    symbol: str
    name: str
    method: str
    limit: float


# Appendix 5: only measurements with a common method and mg/kg limit at both depths.
_ELEMENTS = (
    _Element("Cd", "Cadmium", "ICP-MS", 0.1),
    _Element("Co", "Cobalt", "ICP-MS", 0.1),
    _Element("Cr", "Chromium", "ICP-AES", 1.0),
    _Element("Cu", "Copper", "ICP-AES", 0.5),
    _Element("La", "Lanthanum", "ICP-MS", 0.5),
    _Element("Li", "Lithium", "ICP-AES", 1.0),
    _Element("Mn", "Manganese", "ICP-AES", 5.0),
    _Element("Mo", "Molybdenum", "ICP-MS", 0.05),
    _Element("Nb", "Niobium", "ICP-MS", 0.1),
    _Element("Ni", "Nickel", "ICP-AES", 0.5),
    _Element("P", "Phosphorus", "ICP-AES", 50.0),
    _Element("Pb", "Lead", "ICP-MS", 0.5),
    _Element("Sb", "Antimony", "ICP-MS", 0.05),
    _Element("Sc", "Scandium", "ICP-MS", 0.1),
    _Element("Sn", "Tin", "ICP-MS", 0.1),
    _Element("V", "Vanadium", "ICP-AES", 1.0),
    _Element("W", "Tungsten", "ICP-MS", 0.1),
    _Element("Zn", "Zinc", "ICP-AES", 1.0),
)

_FIELDS = {
    "element": ("Element name.", None),
    "symbol": ("Chemical symbol.", None),
    "method": ("USGS analytical method after near-total four-acid digestion.", None),
    "limit": ("Lower limit of determination at both depths.", "mg/kg"),
    "sites": ("Survey sites in this cell, including missing samples.", "sites"),
    "pairs": ("Sites with this element assayed at both depths, including below-limit results.", "sites"),
    "surface_below": ("Paired sites below the limit in the surface sample.", "sites"),
    "deep_below": ("Paired sites below the limit in the deep sample.", "sites"),
    "surface_median_low": ("Lower bound on the median at 0–5 cm.", "mg/kg"),
    "surface_median_high": ("Upper bound on the median at 0–5 cm.", "mg/kg"),
    "deep_median_low": ("Lower bound on the median in the deep sample.", "mg/kg"),
    "deep_median_high": ("Upper bound on the median in the deep sample.", "mg/kg"),
    "difference_median_low": ("Lower bound on the median within-site surface minus deep difference.", "mg/kg"),
    "difference_median_high": ("Upper bound on the median within-site surface minus deep difference.", "mg/kg"),
    "other_cells": ("Other published cells for this element across the conterminous US.", "cells"),
    "lower_cells": ("Other cells whose upper surface median bound is below this cell’s lower bound.", "cells"),
    "higher_cells": ("Other cells whose lower surface median bound is above this cell’s upper bound.", "cells"),
}


class _Bounds(NamedTuple):
    low: float
    high: float


class _Site(NamedTuple):
    cell: tuple[int, int]
    assays: tuple[_Bounds | None, ...]


def _assay(text: str, element: _Element) -> _Bounds | None:
    text = text.strip()
    if text in ("", "N.S.", "INS"):
        return None
    if text == "N.D.":
        return _Bounds(0.0, element.limit)
    if text.startswith("<"):
        if float(text[1:]) != element.limit:
            raise ValueError(f"Unexpected USGS determination limit for {element.symbol}")
        return _Bounds(0.0, element.limit)
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"Invalid USGS concentration for {element.symbol}")
    return _Bounds(value, value)


def _table(lines: Iterable[str], prefix: str) -> dict[int, _Site]:
    reader = csv.reader(lines, delimiter="\t")
    header = next((row for row in reader if "SiteID" in row), None)
    if not header:
        raise ValueError(f"Missing USGS {prefix} table header")
    units = next(reader)
    columns = [header.index(f"{prefix}_{e.symbol}") for e in _ELEMENTS]
    if any(units[i].strip() != "mg/kg" for i in columns):
        raise ValueError(f"Unexpected USGS {prefix} assay units")
    key, lon, lat = map(header.index, ("SiteID", "Longitude", "Latitude"))
    sites = {}
    for row in reader:
        if not any(row):  # The spreadsheets end with empty tab-delimited rows.
            continue
        site_id = int(row[key])
        if site_id in sites:
            raise ValueError(f"Duplicate USGS {prefix} site")
        x, y = float(row[lon]), float(row[lat])
        if not (-125 <= x <= -66 and 24 <= y <= 50):
            raise ValueError(f"USGS {prefix} site outside the survey extent")
        cell = (2 * math.floor(x / 2), 2 * math.floor(y / 2))
        assays = tuple(_assay(row[i], e) for i, e in zip(columns, _ELEMENTS, strict=True))
        sites[site_id] = _Site(cell, assays)
    return sites


def _download(appendix: str, prefix: str) -> dict[int, _Site]:
    # Stream the mixed-content tables; don't archive site coordinates or unrelated assays.
    request = Request(
        f"{_SOURCE}downloads/Appendix_{appendix}_18Sept2013.txt",
        headers={"User-Agent": "Survey28Data/1.0 (+https://survey28.org)"},
    )
    with urlopen(request, timeout=60) as response, TextIOWrapper(response, encoding="cp1252", newline="") as lines:
        sites = _table(lines, prefix)
    if len(sites) != 4857:  # Appendix 5, point count (including uncollected samples).
        raise ValueError(f"Unexpected USGS {prefix} site count: {len(sites)}")
    return sites


def _median(values: Iterable[float]) -> float:
    # Inputs have at most two decimal places. Preserve the half-step of an
    # even-sized median without letting binary rounding break regional ties.
    return round(median(values), 3)


def _summary(pairs: list[tuple[_Bounds, _Bounds]]) -> dict:
    # The median is monotone in every input. For subtraction the opposite
    # endpoints give the extreme differences. No detection-limit substitution.
    return {
        "pairs": len(pairs),
        "surface_below": sum(s.low != s.high for s, _ in pairs),
        "deep_below": sum(d.low != d.high for _, d in pairs),
        "surface_median_low": _median(s.low for s, _ in pairs),
        "surface_median_high": _median(s.high for s, _ in pairs),
        "deep_median_low": _median(d.low for _, d in pairs),
        "deep_median_high": _median(d.high for _, d in pairs),
        "difference_median_low": _median(s.low - d.high for s, d in pairs),
        "difference_median_high": _median(s.high - d.low for s, d in pairs),
    }


def _rows(surface: dict[int, _Site], deep: dict[int, _Site]) -> Iterator[dict]:
    if surface.keys() != deep.keys():
        raise ValueError("USGS soil tables cover different sites")
    groups = defaultdict(list)
    for key, top in surface.items():
        bottom = deep[key]
        if top.cell != bottom.cell:
            raise ValueError("USGS sample depths disagree on the site’s grid cell")
        groups[top.cell].append((top.assays, bottom.assays))

    cells = sorted(groups.items())
    for i, element in enumerate(_ELEMENTS):
        summaries = {}
        for cell, sites in cells:
            pairs = [(s[i], d[i]) for s, d in sites if s[i] is not None and d[i] is not None]
            if len(pairs) >= _MIN_PAIRS:
                summaries[cell] = _summary(pairs)
        lows = sorted(row["surface_median_low"] for row in summaries.values())
        highs = sorted(row["surface_median_high"] for row in summaries.values())
        for (west, south), stats in summaries.items():
            yield {
                "id": f"{element.symbol.lower()}-{west + 180:03d}-{south + 90:03d}",
                "west": west,
                "south": south,
                "east": west + 2,
                "north": south + 2,
                "properties": {
                    "element": element.name,
                    "symbol": element.symbol,
                    "method": element.method,
                    "limit": element.limit,
                    "sites": len(groups[west, south]),
                    **stats,
                    "other_cells": len(summaries) - 1,
                    "lower_cells": bisect_left(highs, stats["surface_median_low"]),
                    "higher_cells": len(lows) - bisect_right(lows, stats["surface_median_high"]),
                },
            }


def build(work: Path) -> Iterator[dict]:
    surface = _download("2b_Top5", "Top5")
    deep = _download("4b_Chorizon", "C")
    yield {
        "id": "us-soil-geochemistry",
        "title": "US soil geochemistry: surface and deep samples",
        "description": (
            "Compare 18 elements across the conterminous United States and between depths at the same sites. "
            "Each record covers one element in a 2° cell. Includes copper, lithium, nickel, cobalt, zinc, "
            "manganese, chromium, vanadium, molybdenum, niobium, tungsten, tin, antimony, scandium, "
            "lanthanum, phosphorus, cadmium and lead."
        ),
        "publisher": "U.S. Geological Survey",
        "region": "United States",
        "topic": "Geochemistry",
        "source": _SOURCE,
        "license": "U.S. public domain",
        "license_url": "https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits",
        "published": "2013-10-25",
        "methodology": (
            "Smith et al. (2013), USGS Data Series 801, appendixes 2b, 4b and 5. Sampling and analysis "
            "spanned 2007–2013. The survey sampled "
            "roughly one site per 1,600 km². Compare 0–5 cm with the C horizon (about 80–100 cm if the "
            "C horizon starts below 1 m). Results are near-total concentrations in the <2 mm fraction. "
            "Match by SiteID; group WGS84 coordinates into 2° cells including west and south edges. "
            "Exclude pairs with either result missing or insufficient; require five paired sites per element. "
            "Bound each nondetect between zero and its determination limit. Take medians of the lower and "
            "upper endpoints, subtracting deep from surface within each pair before taking difference medians. "
            "Equal bounds identify a median; a positive lower difference means higher surface concentrations "
            "at the median. Bounds reflect censoring, not sampling or analytical uncertainty. Compare lower_cells "
            "and higher_cells with other_cells for the same element; ties and overlapping intervals count "
            "neither way. Cells have equal weight, not equal area. Soil parent material, weathering and "
            "land use can all affect contrasts. These are regional baselines, not deposit or exposure estimates."
        ),
        "fields": {name: {"description": description, "unit": unit} for name, (description, unit) in _FIELDS.items()},
        "rows": _rows(surface, deep),
    }
