"""Norway: NGU marine-limit observations and Quaternary deposit and landform maps."""
from collections import defaultdict
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from statistics import median, quantiles
from time import monotonic

import requests


_API = 'https://geo.ngu.no/api/features'
_NLOD = 'https://data.norge.no/nlod/en/2.0/'
_CRS84 = 'http://www.opengis.net/def/crs/OGC/1.3/CRS84'
_REGISTRY = 'https://register.geonorge.no/sosi-kodelister/geologi/l%C3%B8smasse/'
_CREDIT = (
    'Inneholder data under norsk lisens for offentlige data (NLOD) tilgjengeliggjort av Norges geologiske '
    'undersøkelse (NGU). © NGU, https://www.ngu.no/. Survey 28 selected, grouped and summarised these data. '
)
_PAGE = 5000


@dataclass(frozen=True)
class _Layer:
    key: str
    title: str
    field: str
    codes: dict[str, str]
    extra: dict[str, str]


# NGU SOSI classifications. Request only the named geological classes and numeric
# properties. Grain-size and surface-character symbols are cartographic placements,
# not observations at those positions. The separate national marine layer supersedes
# the marine-limit symbols repeated on the three Quaternary maps.
_MARINE = _Layer('maringrensepkt', 'MarinGrensePkt', 'marinGrenseRegType',
                 {'601': 'Observed marine limit'}, {'inklModellering': 'boolean', 'høyde': 'integer'})
_DEPOSITS = _Layer('losmassetypepkt', 'LøsmasseTypePkt', 'løsmassetype', {
    '10': 'Till, unspecified', '11': 'Continuous till cover', '12': 'Thin or discontinuous till',
    '13': 'Clayey till', '14': 'Ablation till', '15': 'Marginal moraine', '16': 'Drumlin',
    '17': 'Rogen moraine', '20': 'Glaciofluvial sediment', '21': 'Glaciofluvial and fluvial sediment',
    '22': 'Esker', '23': 'Kame', '30': 'Glaciolacustrine sediment',
    '31': 'Glaciofluvial and glaciolacustrine sediment', '35': 'Lake sediment',
    '36': 'Glaciolacustrine and lake sediment', '37': 'Lake or glacial lake beach deposit',
    '40': 'Marine or fjord sediment', '41': 'Continuous marine or fjord sediment',
    '42': 'Continuous marine beach deposit', '43': 'Thin or discontinuous marine or beach sediment',
    '50': 'Fluvial sediment', '51': 'Continuous fluvial cover', '52': 'Thin or discontinuous fluvial cover',
    '53': 'Glacial lake outburst sediment', '54': 'Continuous glacial lake outburst sediment',
    '55': 'Thin or discontinuous glacial lake outburst sediment', '56': 'Flood deposit',
    '57': 'Thin or discontinuous flood deposit', '60': 'Windblown sediment',
    '70': 'Weathered material, thickness unspecified', '71': 'Weathered material',
    '72': 'Thin or discontinuous weathered material', '73': 'Blockfield',
}, {})
_FORMS = _Layer('losmasseoverflateformpkt', 'LøsmasseOverflateformPkt', 'kvFormPunkttype', {
    '201': 'Drumlin', '202': 'Drumlinoid ridge', '203': 'Parallel ridges and grooves',
    '204': 'Rogen moraine', '205': 'Murtoo', '211': 'Glacial striae, directed',
    '212': 'Glacial striae, two possible directions', '213': 'Glacial striae, relative age unknown',
    '231': 'Crescentic fracture', '232': 'Parabolic crack', '233': 'Roche moutonnée',
    '234': 'Kame', '241': 'Kettle hole', '243': 'Iceberg pit', '244': 'Meltwater gorge',
    '246': 'Flood or meltwater channel', '303': 'Small aeolian dune', '304': 'Dunes',
    '305': 'Hummocky or ridged surface', '311': 'Bedrock P-form', '312': 'Pothole',
    '321': 'Earth hummocks', '322': 'Palsa', '323': 'Polygonal ground',
    '324': 'Solifluction lobe', '325': 'Pingo',
}, {'geolHorisontalverdi': 'integer'})
_STRIAE = {'211', '212', '213'}


class _Feed:
    def __init__(self, client, seconds):
        client.trust_env = False
        client.headers['User-Agent'] = 'Survey28Data/1.0 (+https://survey28.org)'
        self.client = client
        self.deadline = monotonic() + seconds
        self.calls = 500
        self.remaining = 128 * 1024**2

    def read(self, url, **params):
        # All callers construct URLs from the fixed authority and checked slugs;
        # neither catalogue links nor server-supplied pagination URLs are followed.
        if not self.calls or monotonic() >= self.deadline:
            raise ValueError('NGU request budget exceeded')
        self.calls -= 1
        with self.client.get(url, params={'f': 'json', **params}, stream=True,
                             timeout=(8, 25), allow_redirects=False) as response:
            items = url.endswith('/items')
            expected = 'application/schema+json' if url.endswith('/queryables') else 'application/json'
            mime = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
            if response.status_code != 200 or mime != ('application/geo+json' if items else expected):
                raise ValueError(f'Unexpected NGU response ({response.status_code}, {mime}) for {url}')
            if items and response.headers.get('Content-Crs') != f'<{_CRS84}>':
                raise ValueError('NGU observations must be WGS84 longitude, latitude')
            body = bytearray()
            for chunk in response.iter_content(65536):
                self.remaining -= len(chunk)
                if self.remaining < 0 or len(body) + len(chunk) > 3 * 1024**2 or monotonic() >= self.deadline:
                    raise ValueError('NGU response budget exceeded')
                body.extend(chunk)
            return json.loads(body)


def _licensed(doc):
    return ([link['href'] for link in doc['links'] if link['rel'] == 'license'] == [_NLOD]
            and doc['attribution'] == '&copy; NGU, <a href="https://www.ngu.no/" class="link0" target="_blank">www.ngu.no</a>')


def _catalogue(feed):
    root = feed.read(_API)
    if root['catalogUri'] != _API or root['title'] != 'Norges geologiske undersøkelse - OGC API Features':
        raise ValueError('Changed NGU catalogue')
    products = {}
    for item in root['apis']:
        slug = item['id']
        if slug == 'maringrense':
            title = 'Marin grense'
        else:
            # Additional map scales can join this family. A new edition of an
            # existing product is a refresh, never a new dataset per observation date.
            match = re.fullmatch(r'losmasse(detaljert|lokalt|regionalt|oversikt|nasjonalt|n[0-9]{1,5})', slug)
            if not match:
                continue
            title = 'Løsmasse ' + match[1]
        key = 'ngu-' + slug
        if (item['isDataset'] is not True or item['landingPageUri'] != _API + '/' + slug
                or item['title'].casefold() != 'løsmasser: ' + title.replace('Løsmasse ', 'Løsmasser ').casefold()):
            raise ValueError('Unexpected NGU product metadata')
        products[key] = title
    if not 1 <= len(products) <= 40:
        raise ValueError('Review NGU catalogue size')
    return products


def _page(feed, url, layer, offset, limit):
    codes = ','.join(f"'{code}'" for code in layer.codes)
    fields = ['objid', 'posisjon', 'kvalitet.nøyaktighet', layer.field, *layer.extra]
    page = feed.read(url + '/items', profile='rfc7946', properties=','.join(fields),
                     filter=f'{layer.field} IN ({codes})', offset=offset, limit=limit)
    count, points = page['numberMatched'], page['features']
    if (page['type'] != 'FeatureCollection' or type(count) is not int or count < 5
            or page['numberReturned'] != len(points) or not 0 < len(points) <= min(limit, count - offset)):
        raise ValueError(f'Incomplete NGU page for {layer.key}')
    return count, points


def _inspect(feed, url, layer):
    meta = feed.read(url)
    if (not _licensed(meta) or meta['id'] != layer.key or meta['title'] != layer.title
            or meta['itemType'] != 'feature' or _CRS84 not in meta['crs'] or not any(
                link['rel'] == 'items' and link['href'] == url + '/items?f=json&profile=rfc7946'
                for link in meta['links'])):
        raise ValueError(f'Check NGU collection or NLOD terms: {layer.key}')
    schema = feed.read(url + '/queryables')
    props = schema['properties']
    types = {'objid': 'integer', 'kvalitet.nøyaktighet': 'integer', layer.field: 'string', **layer.extra}
    if (schema['title'] != layer.title or props['posisjon']['format'] != 'geometry-point'
            or props['objid']['x-ogc-role'] != 'id' or 'Oppgitt i cm' not in props['kvalitet.nøyaktighet']['description']
            or any(props[name]['type'] != kind for name, kind in types.items())
            or (layer is _FORMS and '0-360°' not in props['geolHorisontalverdi']['description'])):
        raise ValueError(f'Check NGU observation fields and units: {layer.key}')
    # Cached itemCount can lag live OGC data; page against numberMatched only.
    count, _ = _page(feed, url, layer, 0, 1)
    return count


def _products(feed, ids=None):
    catalog = _catalogue(feed)
    keys = catalog.keys() if ids is None else set(ids)
    if not keys or not keys <= catalog.keys():
        raise ValueError('Expected discoverable NGU products')
    for key in sorted(keys):
        url = _API + '/' + key.removeprefix('ngu-')
        landing = feed.read(url)
        if landing['title'] != catalog[key] or not _licensed(landing):
            raise ValueError(f'Check NGU source and licence: {key}')
        layers = (_MARINE,) if key == 'ngu-maringrense' else (_DEPOSITS, _FORMS)
        sources = []
        for layer in layers:
            collection = url + '/collections/' + layer.key
            count = _inspect(feed, collection, layer)
            sources.append((layer, collection, count))
        yield key, catalog[key], url, sources


def discover():
    """Sorted eligible products from the live NGU catalogue, with one-point census probes only."""
    with requests.Session() as client:
        return [key for key, _, _, _ in _products(_Feed(client, 90))]


def _observations(feed, layer, url, count):
    seen = set()
    while len(seen) < count:
        matched, page = _page(feed, url, layer, len(seen), min(_PAGE, count - len(seen)))
        if matched != count:
            raise ValueError(f'Changing NGU census: {layer.key}')
        for feature in page:
            key = feature['id']
            if type(key) is not int or key in seen:
                raise ValueError(f'Invalid or repeated NGU observation: {layer.key}')
            seen.add(key)
            yield feature


def _groups(layer, features, scale):
    groups = defaultdict(dict)
    allowed = {'kvalitet.nøyaktighet', layer.field, *layer.extra}
    for feature in features:
        geom, props = feature['geometry'], feature['properties']
        code = props[layer.field]
        if feature['type'] != 'Feature' or not props.keys() <= allowed or code not in layer.codes:
            raise ValueError(f'Unexpected NGU observation: {layer.key}')
        if geom is None:
            continue
        if geom['type'] != 'Point':
            raise ValueError('NGU non-point observation')
        lon, lat = geom['coordinates']
        if not (2 <= lon < 34 and 57 <= lat < 72):
            continue
        used = value = None
        if layer is _MARINE:
            used, value = props.get('inklModellering'), props.get('høyde')
            if type(used) is not bool or type(value) is not int or not 0 < value <= 300:
                continue
        elif layer is _FORMS and code in _STRIAE:
            angle = props.get('geolHorisontalverdi')
            if type(angle) is int and 0 < angle <= 360:
                value = angle % 180
        cm = props.get('kvalitet.nøyaktighet')
        if type(cm) is not int or cm <= 0:
            cm = None
        point = lon, lat
        positions = groups[math.floor(lon * scale), math.floor(lat * scale), code, used]
        if point in positions:
            old_cm, old_value = positions[point]
            cm = max(cm or 0, old_cm or 0) or None
            if value != old_value:
                value = None
        positions[point] = cm, value
    return groups


def _rows(layer, features):
    marine = layer is _MARINE
    scale = 1 if marine else 4
    for (x, y, code, used), positions in _groups(layer, features, scale).items():
        if len(positions) < 5:
            continue
        measurements = [v for _, v in positions.values() if v is not None]
        if marine and len(measurements) < 5:
            continue
        accuracy = [cm for cm, v in positions.values() if cm is not None and (not marine or v is not None)]
        props = dict(positions=len(measurements) if marine else len(positions),
                     accuracy_positions=len(accuracy) if len(accuracy) >= 5 else None,
                     median_horizontal_sd=median(accuracy) / 100 if len(accuracy) >= 5 else None)
        if marine:
            p25, mid, p75 = quantiles(measurements, method='inclusive')
            props.update(model_input=used, height_p25=p25, height_median=mid, height_p75=p75)
            group = 'in' if used else 'out'
        else:
            group = 'deposit' if layer is _DEPOSITS else 'landform'
            props.update(layer=group, code=code, feature=layer.codes[code], axis_positions=None,
                         axis_degrees=None, axis_concentration=None)
            if len(measurements) >= 5:
                # Opposite stria bearings define the same axis. Do not infer ice flow.
                a = math.fsum(math.cos(math.radians(2 * v)) for v in measurements)
                b = math.fsum(math.sin(math.radians(2 * v)) for v in measurements)
                r = round(math.hypot(a, b) / len(measurements), 6)
                props.update(axis_positions=len(measurements), axis_concentration=r)
                if r:
                    props['axis_degrees'] = round(math.degrees(math.atan2(b, a)) / 2, 1) % 180
        yield {'id': f'{group}-{code}-{x}-{y}', 'west': x / scale, 'south': y / scale,
               'east': (x + 1) / scale, 'north': (y + 1) / scale, 'properties': props}


_COMMON = {
    'positions': ('Distinct mapped positions in this group.', 'positions'),
    'accuracy_positions': ('Positions supplying positive horizontal standard deviations, if at least five.', 'positions'),
    'median_horizontal_sd': ('Median reported horizontal position standard deviation, not height or angle uncertainty.', 'm'),
}
_HEIGHT = {
    'model_input': ('Whether NGU included these observations in marine-limit modelling.', None),
    'height_p25': ('Lower quartile of observed marine-limit elevation above sea level.', 'm'),
    'height_median': ('Median observed marine-limit elevation above sea level.', 'm'),
    'height_p75': ('Upper quartile of observed marine-limit elevation above sea level.', 'm'),
}
_MAP = {
    'layer': ('NGU small deposit or surface landform point layer.', None),
    'code': ('NGU SOSI classification within the layer.', None),
    'feature': ('Short English classification of the mapped geological feature.', None),
    'axis_positions': ('Striation positions with usable orientations, if at least five.', 'positions'),
    'axis_degrees': ('Axial mean of reported horizontal angles modulo 180; null if the resultant vanishes.', 'degrees'),
    'axis_concentration': ('Doubled-angle mean resultant length. Near one means aligned axes, not high accuracy.', None),
}


def _metadata(key, product, url, sources):
    if key == 'ngu-maringrense':
        title = 'Norway: observed postglacial marine-limit elevations'
        description = ('Regional elevation distributions for traces of the highest sea level during or after '
                       'deglaciation, separated by NGU model inclusion. These are not current sea levels.')
        method = (
            f'Use MarinGrensePkt, observed code 601 only ({_REGISTRY}maringrenseregtype). Omit theoretical '
            'values, absent model flags and heights outside (0, 300] m including ambiguous zeros. Keep model '
            'inputs separate from observations NGU excluded from modelling; the latter may be less representative. '
            'Drop conflicting heights at coincident positions within each group. Compute inclusive quartiles in '
            '1° cells. Spread reflects spatial variation and observation differences, not a confidence interval. '
        )
        fields = _HEIGHT
    else:
        title = f'Norway: Quaternary deposits, landforms and striae — NGU {product}'
        description = ('Small mapped deposits and landform observations by geological class, with orientation '
                       'summaries for glacial striae where supported. Counts are not deposit areas or densities.')
        method = (
            f'Select natural deposit and landform classes from {_REGISTRY}l%C3%B8smassetype and '
            f'{_REGISTRY}kvformpunkttype. Use point observations, not polygon centres or cartographic grain-size '
            'symbols. Count by layer and code in 0.25° cells. For striae codes 211, 212 and 213 separately, '
            'use horizontal angles in (0, 360] degrees; exclude ambiguous zero, missing and conflicting axes at '
            'coincident positions. This can underrepresent north-aligned marks. Average unit vectors of doubled '
            'angles, report length and half the direction modulo 180. Weak alignment makes this axis unstable. '
            'No flow direction or age is inferred. Map scales overlap and vary in detail, generalisation and '
            'field verification. Do not sum positions across layers, classes or map products. '
        )
        fields = _MAP
    census = ', '.join(f'{layer.title}: {count:,}' for layer, _, count in sources)
    return {
        'id': key, 'source': url, 'title': title, 'description': description,
        'publisher': 'Geological Survey of Norway (Norges geologiske undersøkelse, NGU)',
        'region': 'Norway', 'topic': 'Quaternary geology', 'published': None,
        'license': 'Norwegian Licence for Open Government Data (NLOD) 2.0', 'license_url': _NLOD.rstrip('/'),
        'methodology': (
            f'{_CREDIT}NGU {product}, {url}. Filtered source counts before aggregation: {census}. {method}'
            'Bin reported WGS84 point pairs by flooring within the mainland Norway region. Require at least '
            'five distinct positions per group and per statistic. For repeated positions use the largest '
            'available positive horizontal standard deviation, converted from cm. Null indicates insufficient '
            'support or a statistic that does not apply. Mapping is uneven; missing cells do not imply absence.'
        ),
        'fields': {name: {'description': text, 'unit': unit} for name, (text, unit) in (_COMMON | fields).items()},
    }


def build_selected(work: Path, ids):
    # Stream selected fields in memory; never write an original or cache to work.
    with requests.Session() as client:
        feed = _Feed(client, 370)
        products = list(_products(feed, ids))
        # Every point contributes to at most one row: <= 70,000 rows including
        # both map layers, before any geographic or support exclusions.
        if sum(count for _, _, _, sources in products for _, _, count in sources) > 350_000:
            raise ValueError('NGU observation budget exceeded')
        for key, product, url, sources in products:
            meta = _metadata(key, product, url, sources)
            rows = []
            for layer, collection, count in sources:
                rows.extend(_rows(layer, _observations(feed, layer, collection, count)))
            if not rows:
                raise ValueError(f'No supported NGU observations for {key}')
            yield {**meta, 'rows': rows}


def build(work: Path):
    yield from build_selected(work, None)
