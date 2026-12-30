"""Regional whole-rock and ore chemistry, without sample names or locations."""

import csv
import hashlib
import math
import re
from collections import Counter, defaultdict
from io import TextIOWrapper
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryFile

import requests


_ZENODO = "https://zenodo.org/records/3359791"
_SCIENCEBASE = "https://www.sciencebase.gov/catalog/file/get/"
# Immutable inputs for Gard et al. v1.1.0 and the two USGS releases. In
# particular, do not apply a reviewed dictionary to a revised assay table.
_GARD = {
    "reference": "a36aaf931456d4cb28e42e43e3700eec78823b252974c5399f7d37159386ba6a",
    "rockgroup": "f0246c8b20ba482177e07ed0f59f036c44628bd586c00c3911e49fb535b8231c",
    "sample": "6d6a94f773e02bd231fe68bfe2fc1c2e6ab9372f64b558bd4b9e0199ab18134a",
    "trace": "b7d3ce8c64bf9e14037a2313f600c41c300035af4bc0143ff5f96e449eeaca22",
}
_CMDB = (
    _SCIENCEBASE + "5e616381e4b01d509255c7b6?name=CMDB_Data.csv",
    "c15f52c4f86c40607e6129c98060c60b96980b0caa4fc2b7d2dddcb15b51328f",
)
_CMMI = (
    _SCIENCEBASE + "686ecb93d4be020e5c0a6c07?f=__disk__ac%2F23%2F93%2Fac2393c974e1bf194e9538ddcbd1d84c16e5d99b",
    "0c55369eb7290cf67fd9433add3a61af73dfdc120adb5c470a983ff504991d5d",
)
_ELEMENTS = {
    "Ag": "Silver", "As": "Arsenic", "Ba": "Barium", "Bi": "Bismuth", "Cd": "Cadmium",
    "Ce": "Cerium", "Co": "Cobalt", "Cr": "Chromium", "Cu": "Copper", "Dy": "Dysprosium",
    "Ga": "Gallium", "Ge": "Germanium", "In": "Indium", "La": "Lanthanum", "Li": "Lithium",
    "Mo": "Molybdenum", "Nb": "Niobium", "Nd": "Neodymium", "Ni": "Nickel", "Pb": "Lead",
    "Rb": "Rubidium", "Sb": "Antimony", "Sc": "Scandium", "Se": "Selenium", "Sn": "Tin",
    "Sr": "Strontium", "Ta": "Tantalum", "Te": "Tellurium", "V": "Vanadium", "W": "Tungsten",
    "Y": "Yttrium", "Zn": "Zinc", "Zr": "Zirconium",
}
# The compilation includes physically impossible ppm values for Ag and Se.
_ROCK_SYMBOLS = tuple(s for s in _ELEMENTS if s not in ("Ag", "Se"))
_SENSITIVE = re.compile(
    r"uranium|uraninite|pitchblende|thorium|radioacti|radium|nuclear|military|ordnance|weapons?|"
    r"missile|proving ground|restricted|confidential|\b(?:nure|u|th|uo2|u3o8|th[o0]2)\b", re.I
)
_NONROCK = re.compile(
    r"concentrate|separate|inclusion|xenolith|glass|tailing|slag|regolith|soil|stream sediment|"
    r"standard reference|reference material|fraction\b|waste|duplicate|replicate", re.I
)
_COMMON = {
    "symbol": ("Element symbol.", None),
    "element": ("Element name.", None),
    "positions": ("Distinct reported positions contributing to the distribution.", "positions"),
    "samples": ("Sample results contributing before aggregation by position.", "samples"),
}
_ROCK_FIELDS = {
    "study": ("Reference ID in the compilation’s reference.csv; use to check the original study.", None),
    "study_year": ("Year in the reference table, where supplied; not a collection date.", "year"),
    "origin": ("Rock origin reported by the compilation, within the igneous or metamorphic group.", None),
    "missing": ("Screened samples with no reported value for this element.", "samples"),
    "nonpositive": ("Zero or negative entries excluded because censoring is not uniform.", "samples"),
    "p25": ("Lower quartile of position medians of positive reported values.", "mg/kg"),
    "median": ("Median of position medians of positive reported values.", "mg/kg"),
    "p75": ("Upper quartile of position medians of positive reported values.", "mg/kg"),
}
_ORE_FIELDS = {
    "country": ("Country reported for the samples, not the whole cell.", None),
    "medium": ("Sample material and collection context.", None),
    "method": ("USGS analytical package code from the source column suffix.", None),
    "below": ("Results reported below a lower detection limit.", "samples"),
    "above": ("Results reported above an upper determination limit.", "samples"),
    **{
        f"{stat}_{side}": (f"{bound} bound on the {name} of position medians.", "mg/kg")
        for stat, name in (("p25", "lower quartile"), ("median", "median"), ("p75", "upper quartile"))
        for side, bound in (("low", "Lower"), ("high", "Upper"))
    },
}


def _table(work, url, sha256, encoding="latin1"):
    # Verify all bytes before parsing; never retain the site-level inputs.
    with TemporaryFile(dir=work) as raw:
        digest = hashlib.sha256()
        with requests.get(url, stream=True, timeout=(20, 90),
                          headers={"User-Agent": "Survey28Data/1.0 (+https://survey28.org)"}) as response:
            response.raise_for_status()
            for chunk in response.iter_content(1 << 20):
                digest.update(chunk)
                raw.write(chunk)
        if digest.hexdigest() != sha256:
            raise ValueError(f"Assay table changed or incomplete: {url}")
        raw.seek(0)
        with TextIOWrapper(raw, encoding=encoding, newline="") as text:
            yield from csv.reader(text)


def _gard(work, name):
    rows = _table(work, f"{_ZENODO}/files/{name}.csv?download=1", _GARD[name])
    header = next(rows)
    for row in rows:
        yield dict(zip(header, row, strict=True))


def _cell(point, size):
    x, y = point
    if not (-180 <= x < 180 and -90 <= y < 90) or point == (0, 0):
        raise ValueError("Invalid assay coordinates")
    return math.floor(x / size) * size, math.floor(y / size) * size


def _row(cell, size, key, symbol, positions, samples, **properties):
    west, south = cell
    return {
        "id": f"{key}-{symbol.lower()}-{west + 180:03d}-{south + 90:03d}",
        "west": west, "south": south, "east": west + size, "north": south + size,
        "properties": {"symbol": symbol, "element": _ELEMENTS[symbol], "positions": positions,
                       "samples": samples, **properties},
    }


def _rock_rows(work):
    # Select titled literature references, not the other databases represented
    # in this compilation. No element-specific methods are supplied here.
    studies = {
        r["ref_id"]: int(r["year"]) if r["year"] else None for r in _gard(work, "reference")
        if not r["data_source"] and r["title"].strip() and not _SENSITIVE.search(r["title"])
    }
    origins = {
        r["rgroup_id"]: r["rock_origin"] for r in _gard(work, "rockgroup")
        if (r["rock_group"] == "igneous" and r["rock_origin"] in ("plutonic", "volcanic")) or
           (r["rock_group"] == "metamorphic" and r["rock_origin"].startswith("meta"))
    }
    groups = defaultdict(list)
    names, profiles = Counter(), Counter()
    for r in _gard(work, "sample"):
        study, origin = r["ref_id"], origins.get(r["rgroup_id"])
        if study not in studies or not origin or r["material"] or not r["longitude"] or not r["latitude"]:
            continue
        name = r["sample_name"].strip().casefold()
        context = " ".join((name, r["rock_name"], r["sample_description"], r["comments"]))
        if not name or _SENSITIVE.search(context) or _NONROCK.search(context):
            continue
        point = float(r["longitude"]), float(r["latitude"])
        trace = r["trace_id"]
        names[study, name] += 1
        profiles[study, trace] += 1
        groups[study, origin, _cell(point, 2)].append((point, name, trace))

    # A trace key can occur at several coordinates. Neither duplicate labels
    # nor reused profiles should manufacture independent geographic support.
    wanted = {trace for (_, trace), count in profiles.items() if count == 1}
    rows = _table(work, f"{_ZENODO}/files/trace.csv?download=1", _GARD["trace"])
    header = next(rows)
    key = header.index("trace_id")
    columns = [header.index(s.lower() + "_ppm") for s in _ROCK_SYMBOLS]
    traces = {r[key]: tuple(float(r[i]) if r[i] else None for i in columns) for r in rows if r[key] in wanted}
    if len(traces) != len(wanted):
        raise ValueError("Incomplete whole-rock assay join")
    for (study, origin, cell), records in groups.items():
        samples = [(p, traces[t]) for p, name, t in records if names[study, name] == profiles[study, t] == 1]
        if len({p for p, _ in samples}) < 5:
            continue
        for index, symbol in enumerate(_ROCK_SYMBOLS):
            sites = defaultdict(list)
            missing = nonpositive = 0
            for point, results in samples:
                value = results[index]
                if value is None:
                    missing += 1
                elif value <= 0:
                    nonpositive += 1
                elif value <= 1_000_000:
                    sites[point].append(value)
                else:
                    raise ValueError(f"Invalid whole-rock {symbol} concentration")
            if len(sites) >= 5:
                q1, q2, q3 = quantiles((median(v) for v in sites.values()), method="inclusive")
                yield _row(cell, 2, f"{study}-{origin}", symbol, len(sites), len(samples) - missing - nonpositive,
                           study=int(study), study_year=studies[study], origin=origin, missing=missing,
                           nonpositive=nonpositive, p25=q1, median=q2, p75=q3)


def _interval(text):
    # CMDB's .11111 suffix is shortened to .1111 in the six-digit As
    # overrange code. The CMMI ICP61 table uses .1111 throughout.
    value = float(text)
    if not 0 < abs(value) <= 1_000_000:
        raise ValueError("Invalid ore assay concentration")
    if value < 0:
        return 0.0, -value
    if text.endswith((".1111", ".11111")):
        return math.floor(value), 1_000_000.0
    return value, value


def _ore_rows(work, *, archive):
    table = _table(work, *_CMDB) if archive else _table(work, *_CMMI, encoding="utf-8-sig")
    header = next(table)
    records = [dict(zip(header, row, strict=True)) for row in table]
    if archive:
        counts = Counter((r["COLLECTION"], r["COLLECTION_ID"]) for r in records)
    methods = ("AES_ST", "MS_ST") if archive else ("ICP61", "oICP61")
    columns = [(s, m, f"{s}_ppm_{m}") for s in _ELEMENTS for m in methods if f"{s}_ppm_{m}" in header]
    groups = defaultdict(lambda: defaultdict(list))
    seen = set()
    for r in records:
        if archive:
            if r["DATUM"] != "WGS84" or r["PRIMARY_CLASS"] != "rock" or counts[r["COLLECTION"], r["COLLECTION_ID"]] != 1:
                continue
            country, medium = r["COUNTRY"], "Archived ore and ore-related rock"
            point = float(r["LONGITUDE"]), float(r["LATITUDE"])
            description = r["SAMPLE_DESC"]
        else:
            if r["Datum"] != "WGS84" or r["Rock_Type"] != "ore" or r["Sample_Source"] not in (
                "drill core", "mine/quarry/prospect pit", "natural exposure/outcrop"
            ):
                continue
            # A repeated Lab_ID differs only in portable XRF columns, not ICP.
            if r["Lab_ID"] in seen:
                continue
            seen.add(r["Lab_ID"])
            country, medium = r["Country"], "Ore: " + r["Sample_Source"]
            point = float(r["Longitude_decimal"]), float(r["Latitude_decimal"])
            description = r["Sample_Comment"]
        if _SENSITIVE.search(" ".join(r.values())) or _NONROCK.search(description):
            continue
        cell = _cell(point, 5)
        for symbol, method, column in columns:
            if r[column]:
                groups[cell, country, medium, method, symbol][point].append(_interval(r[column]))

    for (cell, country, medium, method, symbol), sites in groups.items():
        if len(sites) < 5:
            continue
        stats = {}
        for i, side in enumerate(("low", "high")):
            values = (median(pair[i] for pair in pairs) for pairs in sites.values())
            quartiles = quantiles(values, method="inclusive")
            for name, value in zip(("p25", "median", "p75"), quartiles, strict=True):
                stats[f"{name}_{side}"] = value
        key = re.sub("[^a-z0-9]+", "-", f"{country}-{medium}-{method}".lower())
        yield _row(cell, 5, key, symbol, len(sites), sum(map(len, sites.values())),
                   country=country, medium=medium, method=method,
                   below=sum(lo == 0 for v in sites.values() for lo, hi in v),
                   above=sum(lo < hi == 1_000_000 for v in sites.values() for lo, hi in v), **stats)


def _fields(extra):
    return {key: {"description": d, "unit": u} for key, (d, u) in {**_COMMON, **extra}.items()}


_ORE_METHOD = (
    " Use only source ppm results (mg/kg); omit blanks. Bound negative results from zero to the absolute "
    "reported limit, and .1111 or .11111 overrange codes from the integer limit to the physical ceiling of "
    "1,000,000 mg/kg. The ceiling is not a measurement. Take medians within WGS84 positions, then inclusive "
    "quartiles across positions, separately for each endpoint. Require five positions per country, medium, "
    "method and element in a 5° cell. Bounds address censoring only, not sampling or analytical uncertainty. "
    "Coordinates may represent mines rather than sample sites. Selected specimens do not establish deposit "
    "grades, resources or background concentrations."
)


def build(work: Path):
    yield {
        "id": "global-whole-rock-assays",
        "title": "Global whole-rock assays by study and rock origin",
        "description": (
            "Regional distributions of 31 elements in igneous and metamorphic rocks. Compare copper, zinc, "
            "lead, nickel, cobalt, lithium, rare earths and other trace elements within individual studies. "
            "Coverage follows published research, not a systematic survey."
        ),
        "publisher": "Matthew G. Gard, Derrick Hasterok and Jacqueline A. Halpin / Zenodo",
        "region": "Global", "topic": "Geochemistry", "source": _ZENODO,
        "license": "Creative Commons Attribution 4.0 International",
        "license_url": "https://creativecommons.org/licenses/by/4.0/", "published": "2019-03-15",
        "methodology": (
            "Adapted from Gard et al., Global whole-rock geochemical database compilation v1.1.0 "
            "(10.5281/zenodo.3359791; methods: 10.5194/essd-11-1553-2019). Use titled references with "
            "blank data_source, excluding named database imports. Join sample, rockgroup and trace by ID. "
            "Keep classified igneous and metamorphic origins without a separate material designation; screen "
            "descriptions for non-bulk material. Exclude missing names and repeated names or trace IDs within "
            "a reference. Report only positive ppm values (mg/kg), not zeros or signed codes. Detection limits, "
            "preparation and element-specific methods are not supplied consistently; the compilers sometimes "
            "merged analyses. Positive-only summaries may be biased high. Check original methods via study "
            "before comparing; do not treat compilations or studies as independent samples. Take medians per "
            "reported coordinate pair and inclusive quartiles across at least five such pairs per study, origin "
            "and element in 2° cells. Datums and precision are mostly unspecified; treat decimal degrees as "
            "approximate geographic coordinates. These are literature observations, not ore-grade estimates."
        ),
        "fields": _fields(_ROCK_FIELDS), "rows": _rock_rows(work),
    }
    common = {
        "region": "Global", "topic": "Geochemistry", "publisher": "U.S. Geological Survey",
        "fields": _fields(_ORE_FIELDS),
    }
    yield {
        **common, "id": "doi-10-5066-p9z3xl6d",
        "title": "Critical minerals in archived mine samples: ore and altered rock assays",
        "description": (
            "Regional ranges for median and quartile concentrations of copper, silver, zinc, lead, nickel, "
            "cobalt and other elements in historic ore collections. Includes both lower and upper lab limits."
        ),
        "source": "https://doi.org/10.5066/p9z3xl6d", "published": "2020-06-23",
        "license": "U.S. public domain",
        "license_url": "https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits",
        "methodology": (
            "Granitto et al. (2020), Global Geochemical Database for Critical Minerals in Archived Mine "
            "Samples. CMDB_Data and CMDB_DataDictionary: ICP-AES (AES_ST) or ICP-MS (MS_ST) after sodium "
            "peroxide sinter digestion, 2011–2017. Use preferred coordinates; exclude repeated collection "
            "identifiers within a collection and screen descriptions for non-rock fractions. Collection and "
            "preparation protocols vary. Most samples are from the United States." + _ORE_METHOD
        ),
        "rows": _ore_rows(work, archive=True),
    }
    yield {
        **common, "id": "doi-10-5066-p14wgq8v",
        "title": "Critical Minerals Mapping Initiative: ore assays by laboratory package",
        "description": (
            "Copper, zinc, lead, silver and other ore chemistry from the USGS domestic and international "
            "rock geochemistry release. Compare drill core, outcrop and mine specimens separately."
        ),
        "source": "https://doi.org/10.5066/p14wgq8v", "published": "2025-09-16",
        "license": "CC0 1.0 Universal", "license_url": "https://creativecommons.org/publicdomain/zero/1.0/",
        "methodology": (
            "Tharalson et al. (2025), CMMI Rock Geochemistry, 250827 data and dictionary. Ore only, "
            "screened for non-rock fractions. Standard preparation grinds a crushed split to <75 µm unless "
            "otherwise requested. Separate regular (ICP61) and ore-grade (oICP61) sodium peroxide fusion "
            "ICP-OES/MS packages. Count a lab ID once. Retain original ICP limits, not supplemental portable "
            "XRF results or duplicate readings. Exclude waste, unspecified sources and host rocks." + _ORE_METHOD
        ),
        "rows": _ore_rows(work, archive=False),
    }
