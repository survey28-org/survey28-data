"""Regional counts of open-file reports, not report polygons, attachments or work sites."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import floor
from pathlib import Path
import re
from statistics import median

import pyproj
import requests
import shapely
from shapely.geometry import shape


_WA_ID = 'c2f966a2-22c4-415e-81e8-0d997d160c43'
_WA = 'https://public-services.slip.wa.gov.au/public/rest/services/SLIP_Public_Services/Industry_and_Mining/MapServer/22'
_QLD = 'https://spatial-gis.information.qld.gov.au/arcgis/rest/services/GeoscientificInformation/ReportIndex/MapServer/0'
_QLD_ITEM = 'https://spatial.information.qld.gov.au/arcgis/sharing/rest/content/items/c1d4c8fb0e654d059f5727e59303a168'
_TAS = 'https://data.stategrowth.tas.gov.au/ags/rest/services/MRT/Mineral_Resources_Tasmania_OGC/MapServer/15'
_NZ = 'https://gis.nzpam.govt.nz/server/rest/services/Public/GeodataCatalogue_Layers/MapServer'
_CC = ('Creative Commons Attribution 4.0 International', 'https://creativecommons.org/licenses/by/4.0/')
_NZ_CREDIT = 'Crown Copyright: New Zealand Petroleum and Minerals, Ministry of Business, Innovation and Employment 2019.'

# Only catalogue terms are counted. No title, abstract, permit, report key or individual
# geometry leaves the build. A hit in any indexed subject field excludes the whole report.
_OMIT = re.compile(
    r'uranium|\b(?:uranin\w*|uraniferous|uranyl|pitchblende|yellowcake|carnotite|thorium|radon|radium|'
    r'plutonium|radioactiv\w*|radionuclide\w*|radiometr\w*|nuclear|gamma[ -]?ray\w*|u3o8|uo2|'
    r'(?:23[458][ -]?)?u|u[ -]?23[458]|military|munition\w*|weapon\w*|naval|army|air force|defence|'
    r'archaeolog\w*|archeolog\w*|heritage|sacred|burial\w*|indigenous|aboriginal|tribal|w[āa]hi tapu|'
    r'endangered|threatened species|nesting|habitat|protected species|sensitive sites?|'
    r'confidential|private property|access instructions|withdrawn|retracted|superseded)\b', re.I,
)


@dataclass(frozen=True)
class _Index:
    key: str
    title: str
    region: str
    publisher: str
    source: str
    layer: str
    where: str
    report: str
    subjects: tuple[str, ...]
    terms: dict[str, dict[str, str]]
    description: str
    method: str
    licence: tuple[str, str] = _CC
    published: str | None = None


def _metadata(url, **params):
    response = requests.get(url, params=params, timeout=(15, 60))
    response.raise_for_status()
    data = response.json()
    if 'error' in data:
        raise ValueError(f'Publisher query failed for {url}: {data["error"]}')
    return data


def _indexes(today):
    wa = _metadata('https://catalogue.data.wa.gov.au/api/3/action/package_show', id=_WA_ID)['result']
    if wa['license_url'] != _CC[1] or not any(r['url'] == _WA for r in wa['resources']):
        raise ValueError('WAMEX service or licence changed')
    yield _Index(
        'ckan-' + _WA_ID, wa['title'], 'Western Australia, Australia', wa['organization']['title'],
        'https://catalogue.data.wa.gov.au/dataset/' + _WA_ID, _WA, '1=1', 'anumber',
        ('title', 'abstract', 'project', 'operator', 'author_company', 'keywords', 'target_commodity', 'report_type'),
        {'report_type': {'annual': 'Annual', 'partial_surrender': 'Partial Surrender', 'final_surrender': 'Final Surrender',
                         'non_statutory': 'Non-statutory', 'cofunded_drilling': 'Co-Funded Drilling',
                         'core_library_drilling': 'Core Library Drilling', 'cofunded_geophysics': 'Co-Funded Geophysics'},
         'keywords': {'drilling': 'Drilling', 'rc_drilling': 'RC drilling', 'diamond_drilling': 'Diamond drilling',
                      'geochemistry': 'Geochemistry', 'geophysics': 'Geophysics', 'mapping': 'Geological mapping',
                      'rock_chips': 'Rock chip sampling', 'soil_sampling': 'Soil sampling', 'review': 'Literature review'},
         'target_commodity': {name.lower(): name for name in ('GOLD', 'NICKEL', 'COPPER', 'LITHIUM', 'IRON',
                                                               'COBALT', 'ZINC', 'LEAD', 'DIAMOND', 'MANGANESE')}},
        'Western Australian open-file mineral exploration reports by report type, indexed work and target commodities. '
        'Compare the years reports cover with their report years and later public releases.',
        'Data WA DMIRS-033, SLIP Industry and Mining layer 22. The publication date is for the index. '
        'WAMEX date_from and date_to denote report coverage; report_year and date_released are separate. '
        'Type and semicolon-separated tags use whole entries; keywords and targets can be truncated. '
        'A digital_file flag does not establish that every attachment is downloadable.',
        published='2019-07-18',
    )
    qld = _metadata(_QLD_ITEM, f='json')
    if _CC[1] not in qld['licenseInfo'] or qld['url'] + '/0' != _QLD or qld['access'] != 'public':
        raise ValueError('Queensland index service or licence changed')
    yield _Index(
        'gsq-coal-mineral-permit-reports', 'GSQ Open Data Portal reports index — coal and mineral permits',
        'Queensland, Australia', 'State of Queensland, Geological Survey of Queensland', _QLD, _QLD,
        "type LIKE 'Coal or Mineral Permit Report%'", 'pid', ('title', 'type', 'projectname', 'commodity', 'datacategory'),
        {'type': {'activity': 'Activity Report', 'partial_relinquishment': 'Partial Relinquishment',
                  'final': 'Final', 'surrender': 'Surrender', 'other': 'Other'}},
        'Open-file coal and mineral permit reports, including activity, relinquishment and final reports. '
        'Permit classes and links to survey or site records describe the archive, not deposit occurrences.',
        f'{qld["accessInformation"]}. GSQ spatial report index, only the Coal or Mineral Permit Report family. '
        'Spatial outlines depend on tenure and time metadata; reports without outlines are absent. '
        'Report startdate and enddate may coincide. Type phrases and permit prefixes are counted, not inferred commodities.',
    )
    yield _Index(
        'mrt-tasexplor-reports', 'TasExplor open reports — TIGER DocumentIndex', 'Tasmania, Australia',
        'Mineral Resources Tasmania', _TAS, _TAS, "DATASOURCE='TASXREPT' AND STATUS='Open'", 'REPORT_ID', ('TITLE',),
        {'TITLE': {t.lower(): t for t in ('Annual', 'Progress', 'Final', 'Relinquishment', 'Drilling', 'Survey',
                                          'Geochemical', 'Geophysical', 'Mapping')},
         'DATE_PRECN': {'day_precision': 'D', 'month_precision': 'M', 'year_precision': 'Y'}},
        'Open TasExplor documents indexed by report year, date precision and terms in the title. '
        'Repeated document footprints are consolidated before counting.',
        'DocumentIndex from Mineral Resources Tasmania ©State of Tasmania. Only open TASXREPT records, not DomInfo. '
        'REPT_DATE uses the layer’s fixed UTC+10 time base. DATE_PRECN distinguishes day, month and year precision. '
        'Title words are literal mentions, not verified report classifications or field activities.',
        ('Creative Commons Attribution 3.0 Australia', 'https://creativecommons.org/licenses/by/3.0/au/'),
    )
    terms_url = _NZ + '/info/iteminfo?f=pjson'
    terms = _metadata(terms_url)['licenseInfo']
    if _NZ_CREDIT not in terms or 'may be passed onto another party' not in terms:
        raise ValueError('NZP&M spatial index reuse terms changed')
    for layer, series, name in [(3, 'MR', 'Mineral'), (1, 'CR', 'Coal'), (5, 'PR', 'Petroleum')]:
        types = ['Geological', 'Geochemical', 'Geophysical', 'Discussion', 'Relinquishment']
        if series == 'PR':
            types += ['Seismic', 'Well Report', 'Completion', 'Test', 'Gravity', 'Magnetic']
        else:
            types += ['Drilling', 'Literature Review', 'Resource Estimate', 'Feasibility', 'Geotechnical']
        tags = {'Type': {t.lower().replace(' ', '_'): t for t in types}}
        if series == 'MR':
            tags['Commodity'] = {'gold': 'Gold', 'silver': 'Silver', 'battery_metals': 'Battery Metals',
                                 'all_metallics': 'All Metallics', 'rare_earths': 'Rare Earth Elements',
                                 'industrial': 'Industrial/Agricultural Minerals', 'aggregate': 'Aggregate'}
        url = f'{_NZ}/{layer}'
        yield _Index(
            'nzpam-' + name.lower() + '-reports', f'NZP&M Geodata Catalogue — {name} Reports ({series} series)',
            'New Zealand', 'New Zealand Petroleum and Minerals, Ministry of Business, Innovation and Employment',
            url, url, "Open_File='Yes'", 'Report_ID', ('Title', 'Summary', 'Operator', 'Type', 'Commodity'), tags,
            f'Open-file {name.lower()} reports in the {series} series by catalogue period and technical report type.'
            + (' Commodity tags include broad groups as well as individual metals.' if series == 'MR' else ''),
            f'{_NZ_CREDIT} Acquired {today.isoformat()}; information may now be out of date. '
            f'GeodataCatalogue_Layers {layer}, {series} series. Start_Date and End_Date are catalogue coverage dates. '
            'Whole phrases in catalogue classifications can overlap. Outlines may only refer to an area. '
            'Crown rights remain; pass on the service metadata with the data. Report files may require registration.',
            ('NZP&M Geodata Catalogue spatial data — Crown copyright, attribution required', terms_url),
        )


def _pages(index, directory, digest):
    """Bound page memory and verify membership, including features without polygons."""
    url = index.layer + '/query'
    params = dict(f='json', where=index.where)
    snapshot = _metadata(url, **params, returnIdsOnly='true')
    ids = sorted(snapshot['objectIds'])
    oid = snapshot['objectIdFieldName']
    if not ids or len(set(ids)) != len(ids) or len(ids) != _metadata(url, **params, returnCountOnly='true')['count']:
        raise ValueError(f'Incomplete ID inventory for {index.key}')
    extra = {
        _WA: ('report_year', 'date_from', 'date_to', 'date_released', 'digital_file', 'extract_date'),
        _QLD: ('startdate', 'enddate', 'permit', 'surveypid', 'sitepid'),
        _TAS: ('REPT_DATE', 'DATE_PRECN'),
    }.get(index.layer, ('Start_Date', 'End_Date'))
    fields = ','.join((oid, index.report, *index.subjects, *extra))
    size = 1500
    directory.mkdir(exist_ok=True)
    # A later series may fail after this one has completed. Reuse a complete
    # snapshot only after verifying its digest and membership, never mix pages.
    checksum = directory / 'sha256'
    expected = checksum.read_text().strip() if checksum.exists() else None

    def fetch(offset):
        block = ids[offset:offset + size]
        path = directory / f'{offset:06}.geojson'
        if expected is not None:
            return path.read_bytes(), block
        where = f'({index.where}) AND {oid} BETWEEN {block[0]} AND {block[-1]}'
        response = requests.get(url, params=dict(
            f='geojson', where=where, outFields=fields, outSR=4326, returnZ='false',
            returnGeometry='true', orderByFields=oid, resultRecordCount=size, geometryPrecision=6,
        ), timeout=(20, 120))
        response.raise_for_status()
        path.write_bytes(response.content)
        return response.content, block

    with ThreadPoolExecutor(max_workers=2) as pool:
        for start in range(0, len(ids), 2 * size):
            for data, block in pool.map(fetch, range(start, min(len(ids), start + 2 * size), size)):
                digest.update(data)
                page = json.loads(data)
                del data
                if page.get('error') or [f['properties'][oid] for f in page['features']] != block:
                    raise ValueError(f'Unexpected {index.key} page at {block[0]}: {page.get("error")}')
                yield from page['features']
                del page
    if sorted(_metadata(url, **params, returnIdsOnly='true')['objectIds']) != ids:
        raise ValueError(f'{index.key} changed during download')
    if expected is None:
        checksum.write_text(digest.hexdigest())
    elif digest.hexdigest() != expected:
        raise ValueError(f'Corrupt snapshot for {index.key}')


# One local equal-area plane for all six series, including NZ outlines near 180°.
_PLANE = pyproj.Transformer.from_crs(4326, '+proj=laea +lat_0=-35 +lon_0=150 +datum=WGS84', always_xy=True)


def _anchor(geometry):
    if not geometry:
        return None
    if geometry['type'] not in ('Polygon', 'MultiPolygon'):
        raise ValueError('Expected report polygons')
    geom = shapely.transform(shape(geometry), _PLANE.transform, interleaved=False)
    if not geom.is_valid:
        geom = shapely.make_valid(geom, method='structure', keep_collapsed=False)
    if geom.is_empty:
        return None
    if geom.geom_type == 'MultiPolygon':
        parts = shapely.get_parts(geom)
        geom = parts[shapely.area(parts).argmax()]
    point = geom.representative_point()
    x, y = _PLANE.transform(point.x, point.y, direction='INVERSE')
    if not (100 <= x < 180 or -180 <= x <= -170) or not -60 <= y <= -8 or not geom.area > 0:
        raise ValueError('Invalid report outline or spatial reference')
    return geom.area / 1_000_000, x, y


def _field(description, unit='reports'):
    return {'description': description, 'unit': unit}


def _fields(index):
    dated = index.layer in (_WA, _TAS)
    basis = 'report year' if dated else 'catalogue end year'
    suffix = 'report_year' if dated else 'period_end_year'
    fields = {
        'reports': _field('Distinct open-file report identifiers assigned to this cell.'),
        'positions': _field('Distinct representative positions after rounding to 0.001°.', 'positions'),
        'median_component_km2': _field('Median area of the largest mapped polygon per report, not surveyed area.', 'km²'),
        'dated_reports': _field(f'Reports with a usable {basis}.'),
        'first_' + suffix: _field(f'Earliest {basis}.', 'year'),
        'last_' + suffix: _field(f'Latest {basis}.', 'year'),
        'distinct_years': _field(f'Number of distinct values of {basis}.', 'years'),
        'before_1970': _field(f'Reports with {basis} before 1970.'),
        'in_1970_1989': _field(f'Reports with {basis} from 1970 through 1989.'),
        'in_1990_2009': _field(f'Reports with {basis} from 1990 through 2009.'),
        'since_2010': _field(f'Reports with {basis} in or after 2010.'),
    }
    if index.layer != _TAS:
        fields.update(
            complete_periods=_field('Reports with a valid, ordered start and end date.'),
            same_date=_field('Complete periods with identical dates; not evidence of one day of work.'),
            earliest_start_year=_field('Earliest start year among complete reporting periods.', 'year'),
            latest_end_year=_field('Latest end year among complete reporting periods.', 'year'),
        )
    if index.layer == _WA:
        fields.update(
            digital_file=_field('Reports with WAMEX digital_file = 1.'),
            release_dated=_field('Reports with a usable date_released.'),
            first_release_year=_field('Earliest recorded release year.', 'year'),
            last_release_year=_field('Latest recorded release year.', 'year'),
            release_pairs=_field('Reports with both years and release year at least the report year.'),
            median_release_gap=_field('Median release year minus report year among release pairs.', 'years'),
        )
    if index.layer == _QLD:
        fields.update(
            mineral_permit=_field('Permit field contains an exploration permit for minerals (EPM).'),
            coal_permit=_field('Permit field contains an exploration permit for coal (EPC).'),
            development_licence=_field('Permit field contains a mineral development licence (MDL).'),
            survey_link=_field('A survey PID is supplied, regardless of survey count.'),
            site_link=_field('A site PID is supplied, regardless of site count.'),
        )
    for source, tags in index.terms.items():
        for label, term in tags.items():
            fields[label] = _field(f'Reports with “{term}” in {source}.')
    return fields


def _day(value, today, zone=timezone.utc):
    if value is not None:
        day = datetime.fromtimestamp(value / 1000, zone).date()
        if 1800 <= day.year and day <= today:
            return day
    return None


def _add(cell, index, props, point, matchers, today):
    area, x, y = point
    cell['areas'].append(area)
    cell['positions'].append((round(x, 3), round(y, 3)))
    counts = cell['counts']
    for field, patterns in matchers.items():
        value = props[field] or ''
        for name, pattern in patterns.items():
            if pattern.search(value):
                counts[name] += 1
    if index.layer == _TAS:
        report = _day(props['REPT_DATE'], today, timezone(timedelta(hours=10)))
        year = report.year if report else None
    else:
        start, end = {_WA: ('date_from', 'date_to'), _QLD: ('startdate', 'enddate')}.get(index.layer, ('Start_Date', 'End_Date'))
        start, end = _day(props[start], today), _day(props[end], today)
        if start and end:
            if end < start:
                end = None
            else:
                cell['starts'].append(start.year)
                cell['ends'].append(end.year)
                counts['same_date'] += start == end
        year = end.year if end else None
    if index.layer == _WA:
        year = props['report_year']
        if year is not None and not 1900 <= year <= today.year:
            year = None
        release = _day(props['date_released'], today)
        if release:
            cell['releases'].append(release.year)
            if year and year <= release.year:
                cell['gaps'].append(release.year - year)
        counts['digital_file'] += props['digital_file'] == 1
    if index.layer == _QLD:
        permits = set(re.findall(r'\b(EPC|EPM|MDL)\s*\d', props['permit'] or ''))
        counts['mineral_permit'] += 'EPM' in permits
        counts['coal_permit'] += 'EPC' in permits
        counts['development_licence'] += 'MDL' in permits
        counts['survey_link'] += bool(props['surveypid'])
        counts['site_link'] += bool(props['sitepid'])
    if year:
        cell['years'].append(year)
        counts['before_1970' if year < 1970 else 'in_1970_1989' if year < 1990 else
               'in_1990_2009' if year < 2010 else 'since_2010'] += 1


def _rows(cells, fields):
    suffix = 'report_year' if 'first_report_year' in fields else 'period_end_year'
    for (i, j), cell in cells.items():
        positions = len(set(cell['positions']))
        if positions < 5:
            continue
        props = dict.fromkeys(fields, 0)
        props.update(cell['counts'])
        years = cell['years']
        props.update(reports=len(cell['areas']), positions=positions, median_component_km2=median(cell['areas']),
                     dated_reports=len(years), distinct_years=len(set(years)))
        props['first_' + suffix] = min(years, default=None)
        props['last_' + suffix] = max(years, default=None)
        if 'complete_periods' in fields:
            props.update(complete_periods=len(cell['starts']), earliest_start_year=min(cell['starts'], default=None),
                         latest_end_year=max(cell['ends'], default=None))
        if 'release_dated' in fields:
            props.update(release_dated=len(cell['releases']), first_release_year=min(cell['releases'], default=None),
                         last_release_year=max(cell['releases'], default=None), release_pairs=len(cell['gaps']),
                         median_release_gap=float(median(cell['gaps'])) if cell['gaps'] else None)
        yield dict(id=f'cell-{i + 360}-{j + 180}', west=i / 2, south=j / 2, east=(i + 1) / 2,
                   north=(j + 1) / 2, properties=props)


def _summarize(index, work, today):
    matchers = {}
    for field, terms in index.terms.items():
        pattern = r'(?:^|;)\s*{}\s*(?:;|$)' if index.layer == _WA else r'\b{}\b'
        matchers[field] = {key: re.compile(pattern.format(re.escape(term)), re.I) for key, term in terms.items()}
    cells = defaultdict(lambda: defaultdict(list, counts=Counter()))
    digest = hashlib.sha256()
    # The same Queensland PID or TasExplor report can have several spatial records.
    # Consolidate *before* binning; disagreements are not separate reports.
    repeated = index.layer in (_QLD, _TAS)
    grouped = {}
    seen = set()
    extracts = set()
    features = excluded = mapped = 0

    def count(props, anchor):
        nonlocal mapped
        if anchor:
            mapped += 1
            _, x, y = anchor
            _add(cells[floor(2 * x), floor(2 * y)], index, props, anchor, matchers, today)

    for feature in _pages(index, work / index.key, digest):
        features += 1
        props = feature['properties']
        key = props[index.report]
        if not key or (not repeated and key in seen):
            raise ValueError(f'Invalid report identity for {index.key}')
        if index.layer == _WA:
            extracts.add(_day(props['extract_date'], today))
        if key not in seen:
            seen.add(key)
            if any(_OMIT.search(props[field] or '') for field in index.subjects):
                excluded += 1
                if repeated:
                    grouped[key] = None
                continue
        if repeated:
            if key in grouped and grouped[key] is None:
                continue
            props.pop('GID' if index.layer == _TAS else 'objectid')
            anchor = _anchor(feature['geometry'])
            if key in grouped:
                previous, best = grouped[key]
                if props != previous:
                    raise ValueError(f'Conflicting report attributes for {index.key}')
                if not anchor or (best and best >= anchor):
                    continue
            grouped[key] = props, anchor
        else:
            count(props, _anchor(feature['geometry']))
    for record in grouped.values():
        if record:
            count(*record)
    fields = _fields(index)
    rows = list(_rows(cells, fields))
    retained = sum(row['properties']['reports'] for row in rows)
    if not retained:
        raise ValueError(f'No publishable cells for {index.key}')
    method = index.method
    if index.layer == _WA:
        if len(extracts) != 1 or None in extracts:
            raise ValueError('Missing or mixed WAMEX extract dates')
        method += f' Extract: {extracts.pop().isoformat()}. Report years before 1900 omitted.'
    method += (
        f' {features:,} spatial records; {len(seen):,} unique {index.report} values. '
        f'Screened out {excluded:,} by sensitive or restricted topic in index text; '
        f'{len(seen) - excluded - mapped:,} more lacked usable geometry. Retained {retained:,} reports. '
        'Each contributes once, at a point on its largest polygon (WGS84 Lambert azimuthal equal area, '
        '35°S 150°E; invalid outlines repaired). Half-degree cells need five distinct rounded positions. '
        'Dates use UTC unless noted. Dates before 1800 or after retrieval are omitted; reversed periods do not supply end years. '
        'These are not lodgement, discovery or confirmed work dates. Tags can overlap; zero means no matching entry. '
        'Only the spatial index is adapted, not rights to report contents. '
        f'SHA-256 of ordered GeoJSON responses: {digest.hexdigest()}.'
    )
    return dict(id=index.key, title=index.title, region=index.region, topic='Exploration reports',
                publisher=index.publisher, source=index.source, description=index.description,
                published=index.published, license=index.licence[0], license_url=index.licence[1],
                methodology=method, fields=fields, rows=rows)


def build(work: Path):
    today = datetime.now(timezone.utc).date()
    for index in _indexes(today):
        yield _summarize(index, work, today)
