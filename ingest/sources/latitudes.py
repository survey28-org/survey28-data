"""USGS Skaergaard surveys: airborne total field, gravity and ground vertical field."""
from collections import defaultdict
import csv
import hashlib
from io import StringIO
from math import floor
from pathlib import Path
from statistics import median, quantiles
from xml.etree import ElementTree

from pyproj import Transformer

from ingest import rr2


_DOI = '10.5066/p91ovg7g'
_ITEM = '6137c579d34e40dd9c0cdd57'
_BASE = 'https://www.sciencebase.gov/catalog/'
_TITLE = 'Aeromagnetic and gravity surveys of the Skaergaard intrusion in East Greenland, 1971'
_PUBLISHER = 'U.S. Geological Survey'
_PUBLISHED = '2025-08-20'
_CC0 = 'https://creativecommons.org/publicdomain/zero/1.0/'
_FGDC = 'Skaergaard_aeromag_and_gravity_survey_metadata.xml'
_DICTIONARY = 'Skaergaard_data_dictionary.csv'
_SHA = {
    _FGDC: '46b0d76766c2c02619975c636a6693998133401b1328e77faf673852df88abd3',
    _DICTIONARY: '258b8b790dbdc9c49e793a658a434a9ce4dc1f7a72c9d64105ecf8b9bf7f234c',
    'Aeromag_points.csv': 'f29d19fac849a7e4ecb16d24f898cb76415b81272fc9f01c8095ccb88b2eeba4',
    'Gravity_points.csv': '07b338b8654e7488194fff4b4a7b9a11a2b80ca52bf93789e91090e42cc7a8ca',
    'GroundProfile.csv': '4344683015bd66f786e8c2ede14d8cdc499aaca615026f7728a0e314f3331a85',
}
# The dictionary uses different file labels from the published CSVs.
_TABLES = {
    'air': ('Aeromag_points.csv', 'Aeromag_points .csv, .gdb, and .shp', 'Id'),
    'gravity': ('Gravity_points.csv', 'Gravity_points .csv, .gdb, and .shp', 'ID_new'),
    'ground': ('GroundProfile.csv', 'Ground_profile.csv', 'Station'),
}
_CHANNELS = {
    'air': {'blue': ('air', 'corrected airborne total field relative to 53,000 nT', 'nT')},
    'gravity': {
        'FAA': ('freeair', 'free-air gravity anomaly', 'mGal'),
        'CBA267': ('bouguer_267', 'complete Bouguer anomaly at 2.67 g/cm³', 'mGal'),
        'CBA277': ('bouguer_277', 'complete Bouguer anomaly at 2.77 g/cm³', 'mGal'),
        'VBGA': ('bouguer_variable', 'variable-density Bouguer anomaly', 'mGal'),
    },
    'ground': {'Magnetic_reading_corrected_nT': ('ground', 'drift-corrected ground vertical field', 'nT')},
}
_STATS = {'p25': 'Lower quartile', 'median': 'Median', 'p75': 'Upper quartile'}
_FIELDS = {
    'air_positions': ('Distinct airborne positions passing the correction check.', 'positions'),
    'air_lines': ('Distinct Flight_lin labels contributing readings, not independent surveys.', 'labels'),
    'gravity_positions': ('Distinct positions supporting all four gravity reductions.', 'positions'),
    'ground_positions': ('Distinct positions on the ground magnetic traverse.', 'positions'),
    'ground_readings': ('Ground magnetic readings before combining reoccupations.', 'readings'),
    **{f'{prefix}_{stat}': (f'{label} of {description} ({column}) across positions.', unit)
       for channels in _CHANNELS.values() for column, (prefix, description, unit) in channels.items()
       for stat, label in _STATS.items()},
}


def _get(client, url):
    response = client.get(url, allow_redirects=False, timeout=(15, 90))
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError('Review changed Skaergaard distribution endpoint')
    return response


def _files(client):
    landing = _BASE + 'item/' + _ITEM
    doi = _get(client, 'https://api.datacite.org/dois/' + _DOI).json()['data']
    a = doi['attributes']
    if (doi['relationships']['client']['data']['id'] != 'usgs.prod' or a['doi'] != _DOI
            or a['url'] != landing or not a['isActive'] or a['state'] != 'findable'
            or a['types']['resourceTypeGeneral'] != 'Dataset' or a['publisher'] != _PUBLISHER
            or a['titles'] != [{'title': _TITLE}] or a['rightsList'] != [{
                'rights': 'Creative Commons Zero v1.0 Universal', 'rightsUri': _CC0 + 'legalcode',
                'schemeUri': 'https://spdx.org/licenses/', 'rightsIdentifier': 'cc0-1.0',
                'rightsIdentifierScheme': 'SPDX'}]
            or any(r['relationType'] in ('IsPreviousVersionOf', 'IsObsoletedBy', 'IsReplacedBy')
                   for r in a['relatedIdentifiers'] + a['relatedItems'])
            or any(d['dateType'] == 'Withdrawn' for d in a['dates'])):
        raise ValueError('Review Skaergaard DOI, version or rights')
    item = _get(client, landing + '?format=json').json()
    if (item['id'] != _ITEM or item['title'] != _TITLE
            or [i['key'].lower() for i in item['identifiers'] if i['type'] == 'DOI'] != ['doi:' + _DOI]
            or [c['name'] for c in item['contacts'] if c['type'] == 'Publisher'] != [_PUBLISHER]
            or {d['type']: d['dateString'] for d in item['dates']} != {
                'Publication': _PUBLISHED, 'Start': '1971-07-01', 'End': '1971-08-31'}
            or item['rights'].strip() != f'This work is marked with Creative Commons Zero v1.0 Universal ({_CC0}).'):
        raise ValueError('Review ScienceBase citation or licence')
    files = {}
    for f in item['files']:
        name = f['name']
        if name not in _SHA:
            continue
        if name in files or not f['url'].startswith(_BASE + 'file/get/' + _ITEM + '?f='):
            raise ValueError('Ambiguous or changed Skaergaard attachment')
        files[name] = f['url']
    if files.keys() != _SHA.keys():
        raise ValueError('Missing Skaergaard attachment')
    return files


def _read(client, files, name):
    data = _get(client, files[name]).content
    if hashlib.sha256(data).hexdigest() != _SHA[name]:
        raise ValueError(f'Review changed or incomplete Skaergaard file: {name}')
    if name == _FGDC:
        return ElementTree.fromstring(data)
    return csv.DictReader(StringIO(data.decode('utf-8-sig'), newline=''))


def _groups(rows, survey, key, project):
    by_id = defaultdict(list)
    for r in rows:
        if survey == 'ground':
            if any(r[k] == 'NA' for k in (key, 'Longitude_WGS84', 'Latitude_WGS84', 'Drift_nT',
                                          'Magnetic_reading_nT', 'Magnetic_reading_corrected_nT')):
                continue
            if int(r['Magnetic_reading_nT']) - int(r['Drift_nT']) != int(r['Magnetic_reading_corrected_nT']):
                raise ValueError('Review ground magnetic drift correction')
            point = float(r['Longitude_WGS84']), float(r['Latitude_WGS84'])
        else:
            # The published blue field disagrees with the dictionary identity
            # in 39 rows. Do not silently choose or recompute a correction.
            if survey == 'air' and int(r['gray']) - int(r['red']) != int(r['blue']):
                continue
            point = project(float(r['X']), float(r['Y']), errcheck=True)
        if not r[key] or not (-32.5 <= point[0] < -31 and 68 <= point[1] < 68.5):
            raise ValueError('Check Skaergaard survey identifiers or projection')
        by_id[r[key]].append((point, r))

    groups = defaultdict(lambda: defaultdict(list))
    for records in by_id.values():
        point = records[0][0]
        # Both gravity and ground files have an identifier at two positions.
        # Discard all conflicting occurrences, not just the later record.
        if any(p != point for p, _ in records):
            continue
        cell = floor(point[0] * 4), floor(point[1] * 4)
        groups[cell][point].extend(r for _, r in records)
    return groups


def _rows(client):
    files = _files(client)
    fgdc = _read(client, files, _FGDC)
    if [fgdc.findtext('.//' + k) for k in ('horizdn', 'utmzone', 'plandu')] != ['WGS_1984', '25', 'meters']:
        raise ValueError('Review Skaergaard coordinate system')
    project = Transformer.from_crs(32625, 4326, always_xy=True).transform
    columns = defaultdict(list)
    for entry in _read(client, files, _DICTIONARY):
        columns[entry['File_name']].append(entry['Column_heading'])

    cells = defaultdict(lambda: dict.fromkeys(_FIELDS))
    for survey, (name, label, key) in _TABLES.items():
        rows = _read(client, files, name)
        if rows.fieldnames != columns[label]:
            raise ValueError(f'Check {name} against the Skaergaard dictionary')
        for cell, positions in _groups(rows, survey, key, project).items():
            if len(positions) < 5:
                continue
            props = cells[cell]
            props[survey + '_positions'] = len(positions)
            if survey == 'air':
                props['air_lines'] = len({r['Flight_lin'] for group in positions.values() for r in group})
            elif survey == 'ground':
                props['ground_readings'] = sum(map(len, positions.values()))
            for column, (prefix, _, _) in _CHANNELS[survey].items():
                values = (median(float(r[column]) for r in group) for group in positions.values())
                for stat, value in zip(_STATS, quantiles(values, method='inclusive'), strict=True):
                    props[f'{prefix}_{stat}'] = round(value, 5)
    for (x, y), props in cells.items():
        yield dict(id=f'{x+720}-{y+360}', west=x/4, south=y/4, east=(x+1)/4, north=(y+1)/4, properties=props)


def build(work: Path):
    with rr2.client() as client:
        rows = list(_rows(client))
    yield dict(
        id='doi-10-5066-p91ovg7g', source='https://doi.org/' + _DOI, title=_TITLE, publisher=_PUBLISHER,
        published=_PUBLISHED, region='Greenland', topic='Geophysics', license='CC0 1.0 Universal', license_url=_CC0,
        description=('Regional distributions from the 1971 Skaergaard surveys. Compare airborne total field, '
                     'ground vertical field and free-air, constant-density and variable-density gravity anomalies. '
                     'These are distinct measurements and reductions, not estimates of mineral content.'),
        methodology=(
            f'Survey 28 aggregation of Gettings, M.E. (2025), {_TITLE}, U.S. Geological Survey data release. '
            'See https://doi.org/10.3133/ofr20251030. Use the published point tables, not interpolated grids. '
            'Transform WGS 84 UTM 25N (EPSG:32625) to longitude and latitude; ground profile already in WGS 84. '
            'Floor to 0.25° cells. Within each survey omit identifiers assigned conflicting positions. Take the '
            'median at each distinct coordinate pair, then inclusive quartiles over at least five positions per '
            'survey and cell. Null means absent or suppressed. Coverage is uneven and not necessarily coincident. '
            'Airborne proton precession at about 1.5 km barometric altitude and nominal 1 km spacing: retain '
            'blue only where equal to gray minus red (recorder-drift corrected minus diurnal correction); '
            'omit 39 discrepancies. The 53,000 nT reference is arbitrary. Ground fluxgate traverse: require '
            'coordinates, station, reading, drift and corrected reading; combine reoccupations. Do not compare '
            'the vertical component directly with airborne total field. Approximate horizontal accuracy: 250 m '
            'airborne, 50 m gravity and ground. Gravity uses two gravimeters on an arbitrary datum. Reductions '
            'reuse stations; altitude and terrain corrections are uncertain. VBGA accounts for variable rock '
            'density above sea level, not a residual after regional trend removal. USGS provides no warranty. '
            'ScienceBase SHA-256: ' + '; '.join(f'{name} {sha}' for name, sha in _SHA.items()) + '.'),
        fields={k: dict(description=d, unit=u) for k, (d, u) in _FIELDS.items()}, rows=rows)
