"""GNS Science geological maps: regional summaries of measured structural inclination."""
from collections import defaultdict
from hashlib import sha256
from html import unescape
import json
from math import floor
from pathlib import Path
import re
from statistics import median, quantiles
from time import monotonic
from typing import NamedTuple

from pyproj import Transformer
import requests


_ROOT = 'https://data.gns.cri.nz/gis/rest/services'
_CC = 'https://creativecommons.org/licenses/by/4.0/'
_ID = re.compile(r'gns-nz-gm[1-9][0-9]{0,2}[a-z]?-structure')
_CLASSES = ('bedding', 'foliation', 'lineation')
_FILTER = ("typeclass IN ('bedding','foliation','lineation') AND inclinat >= 0 AND inclinat <= 90 "
           "AND represent = 'typical' AND variabil = 'low to moderate' AND obsmethod = ")
_COLUMNS = {
    'objectid': ('OID', 'OBJECTID'), 'typeclass': ('String', 'structureTypeClass'),
    'inclinat': ('SmallInteger', 'inclination_degrees'), 'posacc_m': ('Integer', 'positionalAccuracy'),
    'obsmethod': ('String', 'observationMethod'), 'represent': ('String', 'representativeness'),
    'variabil': ('String', 'variability'),
}
_FIELDS = {
    'structure': ('GNS structure class. Bedding and foliation are planes; lineation is linear.', None),
    'measurements': ('Qualifying inclination records, including repeats at a position.', 'measurements'),
    'positions': ('Distinct rounded positions for this structure class.', 'positions'),
    'inclination_p25': ('Lower quartile of position median inclinations.', 'degrees'),
    'inclination_median': ('Median of position median inclinations.', 'degrees'),
    'inclination_p75': ('Upper quartile of position median inclinations.', 'degrees'),
    'accuracy_median': ('Median of the largest reported positional uncertainty at each position.', 'm'),
}


class _Edition(NamedTuple):
    area: str
    path: str
    count: int  # Independent ArcGIS grouped census after the documented filters.
    rights: str
    description: str


# One service per publication, never both cartographic and all-data views, older
# editions, or the distinct topographic, resource and infrastructure layers.
_EDITIONS = {
    '1': _Edition('New Zealand mainland',
                  'NZL_GNS_250K_Geology_2023/NZL_GNS_250K_geology_FeatureService_NZ/FeatureServer/13', 148655,
                  '8841b79f8314f2559198a809600fbe3b3bc31f018d4685a31e31181eefe01fb6',
                  'd0f3cefe460019cf6d97ecee6d646797cb18a8eb4a65e63be9d3902e4d40cab2'),
    '4': _Edition('Tongariro', 'NZL_GNS_GM4_Geology_of_Tongariro_National_Park_Area_2020/'
                  'NZL_GNS_GM4_geology_FeatureService/FeatureServer/1', 106,
                  'f6490a2e9aae82c756bb4a8da7bde36c27f05850e16bebceb7c810cf1749d96c',
                  '5939396a145a2f2df7307411180de06f3a437fcc92a27a16b050e03442597ca1'),
    '5': _Edition('Middlemarch',
                  'NZL_GNS_GM5_Geology_of_the_Middlemarch_area/NZL_GNS_GM5_geology_FeatureService/FeatureServer/5', 2148,
                  '67bc6c2d2a394325ae3fa42d9146badef29fd7ca4f86e7d8adcb8ca6e6eaa79d',
                  '5b6109688ee1ab95c3a858ae3d422e85d6f60575a47bc05f04bce5b400f3a273'),
    '6': _Edition('Victoria Range', 'NZL_GNS_GM6_Geology_of_the_Victoria_Range_area/'
                  'NZL_GNS_GM6_geology_FeatureService_AllData/FeatureServer/2', 391,
                  'b13098f0bdeeba7553a0a55fe4bd4f12b97d13348854fbdcfbf8b278802d8e93',
                  'be6ba8f2798e211bd2345908bc9f5947f0d319a9dff8172e25c7ec02f72e307d'),
    '7a': _Edition('Napier–Hastings', 'NZL_GNS_GM7_Napier_Hastings_urban_area/'
                   'NZL_GNS_GM7a_geology_FeatureService_AllData/FeatureServer/0', 87,
                   'de2505be6973bba530891ff0ce4f809ddb2067b36b81dbfebd75549b6d2bab1e',
                   '39a360c72cce55fcf039d395a213d219ccc2b16c1efa42c9dd894b98d9850350'),
}


class _Reader:
    def __init__(self, session, seconds):
        self.session = session
        session.trust_env = False
        session.headers.update({'User-Agent': 'Survey28/1.0 (+https://survey28.org)', 'Accept-Encoding': 'identity'})
        self.deadline = monotonic() + seconds
        self.remaining = 64 * 1024**2
        self.requests = 180

    def get(self, path='', **params):
        query = path.endswith('/query')
        cap = 8 * 1024**2 if query else 256 * 1024
        # Some ArcGIS query workers stall for a minute before issuing a 503.
        # Reissue only a headerless read timeout on an idempotent query, never
        # a partial body, licence failure, redirect or application error.
        for attempt in range(7):
            self.requests -= 1
            if self.requests < 0 or monotonic() >= self.deadline:
                raise TimeoutError('GNS acquisition budget exceeded')
            try:
                response = self.session.get(_ROOT + path, params={'f': 'json', **params}, stream=True,
                                            allow_redirects=False, timeout=(6, 9))
                break
            except requests.ReadTimeout:
                if not query or attempt == 6:
                    raise
        with response:
            response.raise_for_status()
            if response.status_code != 200 or response.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                raise ValueError('Unexpected GNS service response')
            data = bytearray()
            for chunk in response.iter_content(65536):
                self.remaining -= len(chunk)
                if self.remaining < 0 or len(data) + len(chunk) > cap or monotonic() >= self.deadline:
                    raise ValueError('GNS transfer budget exceeded')
                data.extend(chunk)
        result = json.loads(data)
        if 'error' in result:
            raise ValueError(f'ArcGIS query failed for {path}')
        return result


def _hash(text):
    return sha256(text.encode()).hexdigest()


def _method(number):
    # GM5 uses the older observation vocabulary.
    return 'outcrop observation' if number == '5' else 'outcrop observation measured values'


def _where(number):
    return _FILTER + repr(_method(number))


def _new_editions(reader, folders):
    # Admit additional regional publications only under the modern GM12b
    # template. Pin every legal clause except the year and formal citation;
    # verify those independently against the map number, service and layer.
    for folder in sorted(folders):
        match = re.fullmatch(r'NZL_GNS_GM([1-9][0-9]{0,2})_([A-Z][a-z]{2,30})', folder)
        if not match:
            continue
        base, area = match.groups()
        for service in reader.get('/' + folder)['services']:
            name = service['name']
            part = re.fullmatch(fr'{folder}/NZL_GNS_GM({base}[a-z]?)_{area}_Geology_FeatureService', name)
            if service['type'] != 'FeatureServer' or not part:
                continue
            number = part[1]
            path = name + '/FeatureServer'
            item = reader.get('/' + path + '/info/iteminfo')
            terms = item['licenseInfo']
            citation = re.search(r'citation is suggested: ([A-Za-z ,.-]{3,160} \(compilers\)\. (20[2-9][0-9])\. '
                                 fr'Geology of the {area} area \[digital data\]\. Lower Hutt \(NZ\): GNS Science\. '
                                 fr'\(GNS Science geological map; {number}\)\. )(https://doi.org/10\.21420/[A-Z0-9]{{4}}-'
                                 r'[A-Z0-9]{4}\.) The Institute', terms)
            if not citation or item['accessInformation'] != 'GNS Science':
                continue
            ref, year, doi = citation.groups()
            template = terms.replace(ref + doi, 'CITATION').replace(f'Limited ({year})', 'Limited (YEAR)').replace(
                f'Science {year}.', 'Science YEAR.')
            if (_hash(template) != '4f54043d6ddb858e661bdff710b10a58cf1850060127bedbeae41e77b1f61193'
                    or ref not in item['description'] or doi not in item['description']):
                continue
            candidates = [layer['id'] for layer in reader.get('/' + path)['layers']
                          if layer['name'] == f'NZL_GNS_GM{number}_structural_data']
            if len(candidates) != 1 or type(candidates[0]) is not int:
                continue
            path += '/' + str(candidates[0])
            layer = reader.get('/' + path)
            if (ref not in layer['description'] or doi not in layer['description'] or
                    layer['copyrightText'] != 'GNS Science, Lower Hutt, New Zealand'):
                continue
            count = reader.get('/' + path + '/query', where=_where(number), returnCountOnly='true')['count']
            if 5 <= count <= 30000:
                yield number, _Edition(area, path, count, _hash(terms), _hash(layer['description'])), item, layer


def _catalog(reader):
    folders = set(reader.get()['folders'])
    products = {}
    for number, edition in _EDITIONS.items():
        folder, service, _, _ = edition.path.split('/')
        if folder not in folders:
            raise ValueError('GNS geological map withdrawn: GM' + number)
        item = reader.get(f'/{folder}/{service}/FeatureServer/info/iteminfo')
        layer = reader.get('/' + edition.path)
        products[number] = edition, item, layer
    for number, edition, item, layer in _new_editions(reader, folders):
        if number in products or len(products) >= 40:
            raise ValueError('Ambiguous or excessive GNS geological map inventory')
        products[number] = edition, item, layer
    catalog = {}
    for number, (edition, item, layer) in products.items():
        _, service, _, index = edition.path.split('/')
        prefix = '250K' if number == '1' else 'GM' + number
        suffix = 'measurement' if number == '5' else 'data'
        fields = {f['name']: (f['type'].removeprefix('esriFieldType'), f['alias']) for f in layer['fields']}
        terms = item['licenseInfo']
        if (item['name'] != service or _hash(terms) != edition.rights or not item['accessInformation'].startswith('GNS Science')
                or _hash(layer['description']) != edition.description or not layer['copyrightText'].startswith('GNS Science')
                or layer['name'] != f'NZL_GNS_{prefix}_structural_{suffix}' or layer['id'] != int(index)
                or layer['type'] != 'Feature Layer' or layer['geometryType'] != 'esriGeometryPoint'
                or layer['objectIdField'] != 'objectid' or layer['extent']['spatialReference']['wkid'] != 2193
                or not layer['advancedQueryCapabilities']['supportsOrderBy'] or layer['maxRecordCount'] < 1000
                or not _COLUMNS.items() <= fields.items()):
            raise ValueError('Review GNS licence, provenance or measurement schema: GM' + number)
        text = unescape(re.sub('<[^>]*>', '', terms))
        citation = text.split('citation is suggested: ')[1].split('The Institute')[0].split('Topographic data')[0].strip()
        credit = text.split('following manner: ')[1].split(' Where reference')[0]
        catalog[f'gns-nz-gm{number}-structure'] = (number, edition, layer, credit + ' ' + citation)
    return catalog


def _reserved(catalog):
    # The mainland compilation incorporates earlier local mapping. Keep the
    # same conservative exclusions even if a scheduler selects only GM1.
    transform = Transformer.from_crs(2193, 4326, always_xy=True)
    cells = set()
    for number, _, layer, _ in catalog.values():
        if number == '1':
            continue
        extent = layer['extent']
        w, s, e, n = transform.transform_bounds(*(extent[k] for k in ('xmin', 'ymin', 'xmax', 'ymax')), errcheck=True)
        if not (165 < w < e < 180 and -48 < s < n < -33):
            raise ValueError('Invalid GNS regional map extent')
        cells.update((x, y) for x in range(floor(w*4), floor(e*4)+1) for y in range(floor(s*4), floor(n*4)+1))
    return cells


def _measurements(reader, number, edition, layer, reserved):
    cells = defaultdict(dict)
    last = total = 0
    page_size = min(layer['maxRecordCount'], 25000)
    while total < edition.count:
        page = reader.get('/' + edition.path + '/query', where=f'{_where(number)} AND objectid > {last}',
                          outFields='objectid,typeclass,inclinat,posacc_m', orderByFields='objectid',
                          resultRecordCount=page_size, returnGeometry='true', outSR=4326, geometryPrecision=5)
        records = page['features']
        total += len(records)
        if (page['objectIdFieldName'] != 'objectid' or page['geometryType'] != 'esriGeometryPoint'
                or page['spatialReference']['wkid'] != 4326 or not 0 < len(records) <= page_size
                or total > edition.count or bool(page.get('exceededTransferLimit')) != (total < edition.count)):
            raise ValueError('Incomplete or changed GNS structure census: GM' + number)
        for record in records:
            point, row = record['geometry'], record['attributes']
            lon, lat = point['x'], point['y']
            kind, dip, accuracy = row['typeclass'], row['inclinat'], row['posacc_m']
            if (not 165 < lon < 180 or not -48 < lat < -33 or kind not in _CLASSES
                    or type(dip) is not int or not 0 <= dip <= 90 or accuracy not in (10, 100, 250)
                    or type(row['objectid']) is not int or row['objectid'] <= last):
                raise ValueError('Invalid or repeated GNS structural measurement: GM' + number)
            last = row['objectid']
            x, y = floor(lon*4), floor(lat*4)
            if (x, y) in reserved:
                continue
            positions = cells[x, y, kind]
            key = round(lon, 3), round(lat, 3)
            if key not in positions:
                positions[key] = ([dip], accuracy)
            else:
                values, previous = positions[key]
                values.append(dip)
                positions[key] = values, max(previous, accuracy)
    return cells


def _rows(cells):
    for (x, y, kind), positions in cells.items():
        if len(positions) < 5:
            continue
        p25, center, p75 = quantiles((median(values) for values, _ in positions.values()), method='inclusive')
        props = dict(structure=kind, measurements=sum(len(v) for v, _ in positions.values()),
                     positions=len(positions), inclination_p25=p25, inclination_median=center, inclination_p75=p75,
                     accuracy_median=median(acc for _, acc in positions.values()))
        yield dict(id=f'{kind}-{x}-{-y}', west=x/4, south=y/4, east=(x+1)/4, north=(y+1)/4, properties=props)


def discover():
    with requests.Session() as session:
        return list(_catalog(_Reader(session, 100)))


def build_selected(work: Path, ids):
    keys = list(ids)
    if (not 1 <= len(keys) <= 40 or len(set(keys)) != len(keys) or not all(_ID.fullmatch(k) for k in keys)):
        raise ValueError('Invalid GNS map selection')
    yield from _build(keys)


def build(work: Path):
    yield from _build(None)


def _build(keys):
    with requests.Session() as session:
        reader = _Reader(session, 440)
        catalog = _catalog(reader)
        if keys is not None and not set(keys) <= catalog.keys():
            raise ValueError('Unapproved GNS geological map')
        selected = catalog if keys is None else keys
        if sum(catalog[key][1].count for key in selected) > 250000:
            raise ValueError('GNS observation budget exceeded')
        for key in selected:
            number, edition, layer, credit = catalog[key]
            reserved = _reserved(catalog) if number == '1' else set()
            rows = list(_rows(_measurements(reader, number, edition, layer, reserved)))
            if not rows:
                raise ValueError('Insufficient support for GM' + number)
            excluded = (' Omit all mainland cells intersecting the bounding boxes of the regional structural layers '
                        'in this inventory to avoid repeating local mapping.' if reserved else '')
            source = _ROOT + '/' + edition.path
            yield dict(
                id=key, title=f'{edition.area}: structural inclinations, GNS geological map {number}',
                publisher='GNS Science', region='New Zealand', topic='Structural geology', source=source,
                published=None, license='Creative Commons Attribution 4.0 International', license_url=_CC,
                description=('Regional distributions of near-surface structural inclinations by mapped structure class. '
                             'These are selected geological observations, not estimates of the prevalence of structures.'),
                methodology=(
                    f'{credit} Survey 28 adaptation of the geological data only. Licence and disclaimer: '
                    f'{source.rsplit("/", 1)[0]}/info/iteminfo?f=json. No warranty of accuracy or fitness for purpose. '
                    f'GNS GM{number}: {edition.count:,} bedding, foliation or lineation records coded “{_method(number)}”, '
                    '“typical” and “low to moderate” variability. Use inclination, not azimuth. Retain 0–90 degrees; '
                    'omit missing and out-of-range angles, including 99. Representativeness and variability '
                    'are map attributes and may be inferred, not measured uncertainty.' + excluded +
                    ' Assign WGS84 points to 0.25° cells; group within each class by position rounded to 0.001°. '
                    'Require five distinct positions. Take the median inclination and largest posacc_m at each position, '
                    'then inclusive quartiles of inclinations and median positional accuracy across positions. '
                    'Counts can overlap across classes; mapping scale, observation density and generalisation vary.'),
                fields={name: dict(description=d, unit=u) for name, (d, u) in _FIELDS.items()}, rows=rows)
