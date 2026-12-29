"""Regional counts from USGS and Geoscience Australia mineral inventories."""
import csv
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
import hashlib
from io import TextIOWrapper
from math import floor, isfinite
from pathlib import Path
import re
from tempfile import TemporaryFile
from zipfile import ZipFile

import requests


_POINT = tuple[float, float, set[str]]
_WFS = 'https://services.ga.gov.au/gis/earthresource/wfs'
_SCIENCEBASE = 'https://www.sciencebase.gov/catalog'
_ARDF = '619803edd34eb622f692ef06'
_PORPHYRY = '67210ae5d34ed0f827eaa791'
_USGS = {
    'publisher': 'U.S. Geological Survey',
    'license': 'CC0 1.0 Universal',
    'license_url': 'https://creativecommons.org/publicdomain/zero/1.0/',
}

# Drop the whole record, including any other commodities it lists. Do not
# confuse U-Pb geochronology in the global dataset's METHOD with a commodity.
_EXCLUDE = re.compile(
    r'uranium|uranin|uranyl|uraniferous|pitchblende|carnotite|thorium|radioactiv|'
    r'\b(?:u(?!\.s\.)|th|uo2|uo3|u3o8|tho2|radium|radon|sacred|burial|archaeological|'
    r'confidential|restricted access|sensitive sites?)\b', re.I,
)
_SYMBOLS = {
    'Au': 'gold', 'Ag': 'silver', 'Cu': 'copper', 'Pb': 'lead', 'Zn': 'zinc',
    'Ni': 'nickel', 'Co': 'cobalt', 'Li': 'lithium', 'Fe': 'iron', 'Mn': 'manganese',
    'Mo': 'molybdenum', 'W': 'tungsten', 'Sn': 'tin', 'Sb': 'antimony',
}
_GA_CODES = {
    **_SYMBOLS, 'FeOre': 'iron', 'MnOre': 'manganese', 'Li2O': 'lithium',
    'WO3': 'tungsten', 'SnO2': 'tin',
}


def _metal_fields(codes: dict[str, str]) -> dict[str, str]:
    fields = {}
    for metal in _SYMBOLS.values():
        labels = ' or '.join(code for code, name in codes.items() if name == metal)
        fields[metal] = f'Records listing {metal} ({labels}), counted once per record.'
    fields['multiple_metals'] = 'Records listing at least two of the selected metals.'
    return fields


def _metals(text: str, codes: dict[str, str]) -> set[str]:
    # A comma-separated group can be enclosed in a single pair of parentheses.
    metals = {codes[token] for part in text.split(',') if (token := part.strip(' ()')) in codes}
    if len(metals) > 1:
        metals.add('multiple_metals')
    return metals


def _grid(points: Iterable[_POINT], step: float, measures: dict[str, str], method: str) -> dict:
    cells = defaultdict(lambda: (Counter(), set()))
    eligible = 0
    for lon, lat, labels in points:
        if not (-180 <= lon < 180 and -90 <= lat < 90):
            continue
        i, j = floor((lon + 180) / step), floor((lat + 90) / step)
        counts, locations = cells[i, j]
        counts['records'] += 1
        counts.update(labels)
        eligible += 1
        # Duplicate positions cannot satisfy the publication threshold. Stop
        # keeping point coordinates as soon as we know the cell qualifies.
        if locations is not None:
            locations.add((lon, lat))
            if len(locations) == 5:
                cells[i, j] = (counts, None)

    fields = {'records': 'All included source records in this cell.', **measures}
    rows = []
    retained = 0
    for (i, j), (counts, locations) in sorted(cells.items()):
        if locations is not None:
            continue
        west, south = i * step - 180, j * step - 90
        retained += counts['records']
        rows.append({
            'id': f'{i:04d}-{j:04d}', 'west': west, 'south': south,
            'east': west + step, 'north': south + step,
            'properties': {key: counts[key] for key in fields},
        })
    return {
        'topic': 'Mining',
        'methodology': (
            f'{method} Survey 28 excludes records flagged for radioactive commodities or sensitive sites. '
            f'Group valid positions into {step:g}° WGS84 cells including west and south edges. '
            f'Keep cells with at least five distinct positions ({retained:,} of {eligible:,} qualifying '
            'records retained). Counts can overlap. They reflect survey and reporting coverage, not '
            'unique deposits, reserves or the absence of mineralization in other areas.'
        ),
        'fields': {key: {'description': text, 'unit': 'records'} for key, text in fields.items()},
        'rows': rows,
    }


def _features(session: requests.Session, layer: str, page_size: int = 10000) -> Iterator[dict]:
    attrs = ('CLASS,OCCURRENCE_NAME,PROJECT,OCCURRENCE_LOCATION' if layer == 'MineralOccurrences'
             else 'OPERATING_STATUS,DEPOSIT_TYPE,DEPOSIT_NAME,SYNONYMS,DEPOSIT_MODEL,DEPOSIT_LOCATION')
    params = {
        'service': 'WFS', 'version': '2.0.0', 'request': 'GetFeature', 'typeNames': f'ama:{layer}',
        'outputFormat': 'application/json', 'srsName': 'EPSG:4326', 'sortBy': 'ENO', 'count': page_size,
        'propertyName': 'ENO,COMMODITY_CODES,COMMODITY_NAMES,ACCURACY_M,' + attrs,
    }
    offset, total, previous = 0, None, None
    while total is None or offset < total:
        with session.get(_WFS, params={**params, 'startIndex': offset}, timeout=(15, 120)) as response:
            response.raise_for_status()
            page = response.json()
        if total is None:
            total = page['numberMatched']
        features = page['features']
        if (page['numberMatched'] != total or page['numberReturned'] != len(features)
                or not features or offset + len(features) > total):
            raise ValueError(f'Incomplete or changing {layer} at offset {offset}')
        if page['crs']['properties']['name'] != 'urn:ogc:def:crs:EPSG::4326':
            raise ValueError(f'Unexpected {layer} coordinate reference system')
        for feature in features:
            key = feature['properties']['ENO']
            if previous is not None and key <= previous:
                raise ValueError(f'Overlapping or unsorted {layer} pages')
            previous = key
            yield feature
        offset += len(features)


def _australian_points(features: Iterable[dict]) -> Iterator[_POINT]:
    for feature in features:
        p = feature['properties']
        codes = p['COMMODITY_CODES']
        if not codes or any(_EXCLUDE.search(value) for value in p.values() if isinstance(value, str)):
            continue
        labels = _metals(codes, _GA_CODES)
        geometry = feature['geometry']
        if not labels or not geometry:
            continue
        if geometry['type'] != 'Point':
            raise ValueError('Expected point geometry from the Australian mineral survey')
        lon, lat = geometry['coordinates'][:2]
        if not (90 <= lon <= 170 and -50 <= lat < 0):
            continue
        if 0 < (p['ACCURACY_M'] or 0) <= 1000:
            labels.add('accuracy_within_1km')
        status = (p.get('OPERATING_STATUS') or '').strip().lower()
        if status in ('operating mine', 'historic mine'):
            labels.add(status.replace(' ', '_'))
        if (p.get('CLASS') or '').strip().lower() == 'mineral deposit':
            labels.add('mineral_deposit')
        yield lon, lat, labels


def _australia(session: requests.Session, layer: str) -> dict:
    fields = _metal_fields(_GA_CODES)
    fields['accuracy_within_1km'] = 'Records with a positive location accuracy estimate of at most 1,000 m.'
    if layer == 'MineralOccurrences':
        dataset = 'au-mineral-occurrences'
        title = 'Australian metal occurrences from state and territory surveys'
        description = (
            'Compare gold, copper, lithium and 11 other metals across 0.25° cells in MINLOC. '
            'Includes a count of records classified as mineral deposits.'
        )
        step = 0.25
        fields['mineral_deposit'] = 'Records with CLASS equal to mineral deposit.'
        scope = 'MINLOC periodically compiles state and territory inventories; coverage and classifications vary.'
    else:
        dataset = 'au-mineral-deposits'
        title = 'Australian mines and mineral deposits by metal'
        description = (
            'Regional counts of OZMIN mine and deposit records listing any of 14 metals, '
            'including nickel, cobalt and zinc. Compare historic and operating mine labels in 1° cells.'
        )
        step = 1
        fields['operating_mine'] = 'Records with OPERATING_STATUS equal to operating mine.'
        fields['historic_mine'] = 'Records with OPERATING_STATUS equal to historic mine.'
        scope = 'OZMIN operating status is a source label, not independent confirmation of current activity.'
    method = (
        'Adapted from © Commonwealth of Australia (Geoscience Australia), Australian Mineral Occurrences '
        f'Collection, GA 73131; Mineral Deposits and Mineral Resources WFS, ama:{layer}. {scope} '
        'Use the live service at retrieval, not the publication date of the service. Count one record per '
        'ENO with at least one selected COMMODITY_CODES entry, including parenthesized codes. Combine '
        'ore and oxide aliases as listed in the fields. Do not add the two Australian inventories together; '
        'their coverage overlaps.'
    )
    return {
        'id': dataset, 'title': title, 'description': description,
        'publisher': 'Geoscience Australia', 'region': 'Australia',
        'source': 'https://ecat.ga.gov.au/geonetwork/srv/api/records/fc230a09-cc25-4c12-8e65-1caba92401c0',
        'license': 'Creative Commons Attribution 4.0 International',
        'license_url': 'https://creativecommons.org/licenses/by/4.0/', 'published': None,
        **_grid(_australian_points(_features(session, layer)), step, fields, method),
    }


def _usgs_rows(session: requests.Session, work: Path, item: str, name: str, md5: str) -> Iterator[dict]:
    # Check ScienceBase's published file fingerprint before applying fixed-version
    # metadata. Site-level source material is temporary, not part of the archive.
    with TemporaryFile(dir=work) as data:
        digest = hashlib.md5(usedforsecurity=False)
        url = f'{_SCIENCEBASE}/file/get/{item}?name={name}'
        with session.get(url, stream=True, timeout=(15, 90)) as response:
            response.raise_for_status()
            for block in response.iter_content(128 * 1024):
                digest.update(block)
                data.write(block)
        if digest.hexdigest() != md5:
            raise ValueError(f'ScienceBase file changed: review {name} before publishing')
        data.seek(0)
        if name.endswith('.zip'):
            with ZipFile(data) as archive, archive.open('ardfcomp.csv') as source:
                yield from csv.DictReader(TextIOWrapper(source, encoding='utf-8-sig', newline=''))
        else:
            yield from csv.DictReader(TextIOWrapper(data, encoding='cp1252', newline=''))


def _alaska_points(rows: Iterable[dict]) -> Iterator[_POINT]:
    for row in rows:
        if any(_EXCLUDE.search(row[key]) for key in (
                'commodities_main', 'commodities_other', 'ore_minerals', 'deposit_model',
                'generic_deposit_model', 'site', 'location', 'additional_comments',
                'geologic_description', 'workings_exploration')):
            continue
        labels = _metals(row['commodities_main'], _SYMBOLS)
        lon, lat = row['longitude_for_GIS'].strip(), row['latitude'].strip()
        if not labels or not lon or not lat:
            continue
        kind = row['site_type'].strip().lower().removesuffix('s')
        if kind in ('mine', 'prospect', 'occurrence'):
            labels.add(kind)
        yield float(lon), float(lat), labels


_COVERAGE = {
    'CU_PERCENT': 'copper', 'MO_PERCENT': 'molybdenum', 'AU_GT': 'gold', 'AG_GT': 'silver',
}


def _positive_number(text: str) -> bool:
    try:
        value = float(text)
    except ValueError:
        return False
    return isfinite(value) and value > 0


def _porphyry_points(rows: Iterable[dict]) -> Iterator[_POINT]:
    for row in rows:
        if any(_EXCLUDE.search(row[key]) for key in (
                'DEPOSIT', 'CMMI_DEPOSIT_TYPE', 'REPORTED_DEPOSIT_SUBTYPE', 'COMMENTS')):
            continue
        labels = {metal + '_grade_reported' for key, metal in _COVERAGE.items() if _positive_number(row[key])}
        if row['CMMI_DEPOSIT_GROUP'].strip().lower() == 'porphyry':
            labels.add('porphyry')
        if _positive_number(row['NUMERIC_AGE_MINER_MA']):
            labels.add('numeric_age')
        age_type = row['AGE_TYPE'].strip().lower()
        if age_type in ('direct', 'inferred'):
            labels.add(age_type + '_age')
        yield float(row['LONGITUDE']), float(row['LATITUDE']), labels


def build(work: Path) -> Iterator[dict]:
    with requests.Session() as session:
        yield _australia(session, 'MineralOccurrences')
        yield _australia(session, 'MineralDeposits')

        alaska = _usgs_rows(session, work, _ARDF, 'geology_ARDF_csv.zip', '7d3817691a5787cee25492fe198cc0b8')
        yield {
            'id': 'ak-ardf', 'title': 'Alaska mines, prospects and mineral occurrences',
            'description': (
                'Compare site types and 14 main metals, including gold, copper, tin and tungsten, in 0.5° '
                'cells from the Alaska Resource Data File (ARDF). Counts describe published records, '
                'not mining claims or active operations.'
            ),
            **_USGS, 'region': 'United States', 'published': '2018-03-01',
            'source': f'{_SCIENCEBASE}/item/{_ARDF}',
            **_grid(_alaska_points(alaska), 0.5, {
                **_metal_fields(_SYMBOLS),
                'mine': 'Records classified as Mine or Mines.',
                'prospect': 'Records classified as Prospect or Prospects.',
                'occurrence': 'Records classified as Occurrence or Occurrences.',
            }, (
                'U.S. Geological Survey, 1996, Alaska Resource Data File (ARDF), DOI 10.5066/P96MMRFD. '
                'ScienceBase publication date 2018-03-01; data from version 2.1, revised 2024-05-15. '
                'Count ardfcomp.csv rows with at least one selected symbol in commodities_main. Ignore '
                'question-marked symbols and minor commodities in the metal counts. Site type is the '
                'compiler’s classification; one record can describe multiple workings. Treat latitude and '
                'longitude_for_GIS as approximate: source positions mix NAD27 and NAD83 without per-row '
                'datum labels, so locations near grid edges can fall in an adjacent cell.'
            )),
        }

        copper = _usgs_rows(session, work, _PORPHYRY, 'Porphyry_datasheet.csv', '5fd77b7ea49325e7abfab0bb6f579323')
        yield {
            'id': 'global-porphyry-copper', 'title': 'Global porphyry copper deposits and prospects',
            'description': (
                'Compare deposit classification, age evidence and the availability of copper, gold, '
                'silver and molybdenum grade data in 5° cells. Includes associated deposit types. '
                'These are record counts, not reported grades or tonnages.'
            ),
            **_USGS, 'region': 'Global', 'published': '2025-03-04',
            'source': f'{_SCIENCEBASE}/item/{_PORPHYRY}',
            **_grid(_porphyry_points(copper), 5, {
                'porphyry': 'Records assigned to the Porphyry group in the CMMI classification.',
                'numeric_age': 'Records with a positive numeric mineralization age in NUMERIC_AGE_MINER_MA.',
                'direct_age': 'Records labeled Direct in AGE_TYPE, referring to mineralization.',
                'inferred_age': 'Records labeled Inferred in AGE_TYPE, based on other relationships.',
                **{metal + '_grade_reported': f'Records reporting a positive numeric {metal} grade in {key}.'
                   for key, metal in _COVERAGE.items()},
            }, (
                'Magnin, Graham, Huston and Eglington (2025), USGS, DOI 10.5066/P14CCESQ. Count rows in '
                'Porphyry_datasheet.csv, a literature compilation through spring 2024 including prospects '
                'and related mineralization. Use published WGS84 positions, not independently tested for '
                'accuracy. Age refers to geological time, not discovery. Count numeric ages separately '
                'from the authors’ direct or inferred age labels. Missing grade data do not imply zero grade.'
            )),
        }
