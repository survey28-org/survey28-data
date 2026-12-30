"""AGS historical lake bathymetry: one publication per lake, not per GIS layer.

https://ags.aer.ca/interactive-data-and-tools/lake-bathymetry-data
The two AGS vector services are compilations with explicit DIG foreign keys.
Use the contour publication's CKAN ID; its companion boundary supports the
measurements. Do not publish the boundary or DEM as another survey.
"""
from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from math import floor, fsum, isclose, isfinite
from pathlib import Path
import re

from pyproj import Geod, Transformer
import requests
from requests.adapters import HTTPAdapter
import shapely
from shapely.geometry import shape
from urllib3.util import Retry

from ingest.release import canonical
from ingest.sources import catalog


_PORTAL = catalog._Portal(
    'Canada', 'https://open.canada.ca/data', '/en/dataset/',
    'organization:ab AND type:dataset AND license_id:ab-ogla AND res_format:ZIP AND text:bathymetry',
)
_ARCHIVE = re.compile(r'https://static\.ags\.aer\.ca/files/document/DIG/DIG_2008_(\d{4})\.zip')
_ROOT = 'https://services2.arcgis.com/jQV6VMr2Loovu7GU/arcgis/rest/services/'
_CONTOURS = _ROOT + 'Alberta_Lake_Bathymetry/FeatureServer/0'
_BOUNDARIES = _ROOT + 'Lake_Boundary/FeatureServer/0'
# These CKAN publications are absent from both AGS compilations. Never infer
# their bathymetry from catalogue extents or silently lose another lake.
_ABSENT = {'DIG 2008-0537', 'DIG 2008-0601', 'DIG 2008-0602'}
_GEOD = Geod(ellps='WGS84')
_WEB_MERCATOR = Transformer.from_crs(4326, 3857, always_xy=True)

_FIELDS = {
    'lake_area': ('Mapped water area in the cell, excluding islands.', 'km²'),
    'shoreline': ('Mapped shoreline, including island shores but not artificial cell edges.', 'km'),
    'contour_length': ('Length of retained bathymetric contours inside the mapped water boundary.', 'km'),
    'outside_length': ('Contour length outside the companion boundary, excluded from depth statistics.', 'km'),
    'contours': ('Distinct source lines with positive retained length here; not additive across cells.', None),
    'depth_levels': ('Distinct mapped depths on retained lines in the cell.', None),
    'depth_min': ('Shallowest retained contour below the reference water surface.', 'm'),
    'depth_mean': ('Mean mapped depth weighted by retained contour length, not water area.', 'm'),
    'depth_median': ('Smallest depth at which cumulative retained contour length reaches 50%.', 'm'),
    'depth_max': ('Deepest retained contour, not the maximum depth of the lake.', 'm'),
    'elevation_min': ('Lowest retained contour elevation above sea level.', 'm'),
    'elevation_max': ('Highest retained contour elevation above sea level.', 'm'),
}


def _registry(session):
    """Reconcile both 169-product runs with the active, licensed Canadian registry."""
    lines, shores = {}, {}
    for item in catalog._packages(session, _PORTAL):
        lake, _, kind = item['title_translated']['en'].partition(', Alberta - ')
        if kind not in ('Bathymetry (GIS data, line features)', 'Boundary (GIS data, polygon features)'):
            continue
        if (item['organization']['name'] != 'ab' or item['private'] or item['state'] != 'active'
                or item['restrictions'] != 'unrestricted' or item['license_id'] != 'ab-ogla'
                or item['license_url'] != 'https://open.alberta.ca/licence'):
            raise ValueError(f'Ineligible AGS product {item["id"]}')
        number, = (m[1] for r in item['resources'] if r['state'] == 'active' and r['format'] == 'ZIP'
                   and (m := _ARCHIVE.fullmatch(r['url'])))
        dig = f'DIG 2008-{number}'
        if dig in lines or dig in shores:
            raise ValueError(f'Duplicate publication {dig}')
        if kind.startswith('Boundary'):
            shores[dig] = lake.casefold()
        else:
            record = catalog._package(_PORTAL, item)
            if not record or record['topic'] != 'Bathymetry':
                raise ValueError(f'Unapproved CKAN publication {dig}')
            lines[dig] = (lake, record)
    for group, start in ((lines, 535), (shores, 704)):
        if group.keys() != {f'DIG 2008-{i:04}' for i in range(start, start + 169)}:
            raise ValueError(f'Incomplete AGS catalogue series starting at DIG 2008-{start:04}')
    return lines, shores


def _get(session, url, **params):
    response = session.get(url, params=params, timeout=(10, 90))
    response.raise_for_status()
    data = response.json()
    if 'error' in data:
        raise RuntimeError(f'AGS service error at {url}: {data["error"]}')
    return data


def _layer(session, url):
    """Check every page against an independent ID census, not just the transfer flag."""
    spec = _get(session, url, f='json')
    aliases = {f['name']: f['alias'] for f in spec['fields']}
    fields = ['OBJECTID', 'BATHYMETRY_DIG_NUM', 'LAKE_NAME']
    if url == _CONTOURS:
        if aliases['CONTOUR'] != 'Contour (m asl)' or aliases['CALC_DEP_M'] != 'Depth Below Surface (m)':
            raise ValueError('Unrecognized AGS bathymetry units')
        fields.extend(('CALC_DEP_M', 'CONTOUR', 'Shape__Length'))
    else:
        if spec['extent']['spatialReference']['latestWkid'] != 3857:
            raise ValueError('Unexpected native boundary projection')
        fields.extend(('BOUNDARY_DIG_NUM', 'Shape__Area'))
    query = url + '/query'
    ids = sorted(_get(session, query, f='json', where='1=1', returnIdsOnly='true')['objectIds'])
    if not ids or len(ids) != len(set(ids)):
        raise ValueError(f'Invalid feature census at {url}')
    groups = defaultdict(list)
    size = 350
    for start in range(0, len(ids), size):
        page = _get(session, query, f='geojson', where='1=1', outSR=4326, orderByFields='OBJECTID',
                    resultOffset=start, resultRecordCount=size, outFields=','.join(fields))
        if (page['crs']['properties']['name'] != 'EPSG:4326'
                or [f['properties']['OBJECTID'] for f in page['features']] != ids[start:start + size]
                or (start + size >= len(ids) and page.get('properties', {}).get('exceededTransferLimit'))):
            raise ValueError(f'Incomplete or misprojected AGS page at {url} offset {start}')
        for feature in page['features']:
            attrs = feature['properties']
            geom = shape(feature['geometry'])
            w, s, e, n = geom.bounds
            if not (-121 <= w <= e <= -109 and 48 <= s <= n <= 61):
                raise ValueError(f'Invalid bounds at {url} object {attrs["OBJECTID"]}')
            groups[attrs['BATHYMETRY_DIG_NUM']].append((attrs, geom))
    if _get(session, url, f='json')['editingInfo'] != spec['editingInfo']:
        raise RuntimeError(f'Layer changed during harvest: {url}')
    edited = datetime.fromtimestamp(spec['editingInfo']['dataLastEditDate'] / 1000, timezone.utc)
    return groups, edited.date().isoformat()


def _water(attrs, geom):
    # GeoJSON can deliver islands as nested polygon shells. Use even-odd
    # linework repair, then verify the result against the publisher's area
    # in its native CRS. Web Mercator area is NOT the reported measurement.
    water = geom if geom.is_valid else shapely.make_valid(geom)
    if water.geom_type not in ('Polygon', 'MultiPolygon') or water.is_empty or not water.is_valid:
        raise ValueError(f'Invalid shore for {attrs["BOUNDARY_DIG_NUM"]}')
    native = shapely.transform(water, _WEB_MERCATOR.transform, interleaved=False)
    if not isclose(native.area, attrs['Shape__Area'], rel_tol=1e-6):
        raise ValueError(f'Boundary area mismatch for {attrs["BOUNDARY_DIG_NUM"]}')
    return water


def _parts(geom):
    """Clip in geographic coordinates; a feature can contribute to several bins."""
    w, s, e, n = (floor(4 * v) for v in geom.bounds)
    if w == e and s == n:
        yield (w, s), geom
        return
    for x in range(w, e + 1):
        for y in range(s, n + 1):
            clipped = geom.intersection(shapely.box(x / 4, y / 4, (x + 1) / 4, (y + 1) / 4))
            if not clipped.is_empty:
                yield (x, y), clipped


def _measure(samples):
    samples.sort()
    length = fsum(m for _, _, m in samples)
    properties = dict(contour_length=round(length / 1000, 6), contours=len(samples),
                      depth_levels=len({d for d, _, _ in samples}), depth_min=None, depth_max=None,
                      depth_median=None, depth_mean=None, elevation_min=None, elevation_max=None)
    if samples:
        cumulative = 0
        for depth, _, m in samples:
            cumulative += m
            if cumulative >= length / 2:
                properties['depth_median'] = depth
                break
        properties.update(depth_min=samples[0][0], depth_max=samples[-1][0],
                          depth_mean=round(fsum(d * m for d, _, m in samples) / length, 2),
                          elevation_min=min(z for _, z, _ in samples),
                          elevation_max=max(z for _, z, _ in samples))
    return properties


def _rows(water, contours):
    samples = defaultdict(list)
    outside = defaultdict(float)
    shore = {key: _GEOD.geometry_length(g) for key, g in _parts(water.boundary)}
    shapely.prepare(water)
    for attrs, geom in contours:
        d, z = attrs['CALC_DEP_M'], attrs['CONTOUR']
        # AGS 10TM planar lengths should agree closely with ellipsoidal lengths.
        if (not isfinite(d) or d < 0 or not isfinite(z) or geom.geom_type != 'LineString'
                or not geom.is_valid or not geom.is_simple or attrs['Shape__Length'] <= 0
                or not isclose(_GEOD.geometry_length(geom), attrs['Shape__Length'], rel_tol=0.01)):
            raise ValueError(f'Invalid contour {attrs["OBJECTID"]}')
        for key, line in _parts(geom):
            if not water.covers(line):
                outside[key] += _GEOD.geometry_length(line.difference(water))
                line = line.intersection(water)
            m = _GEOD.geometry_length(line)
            if m > 0:
                samples[key].append((d, z, m))
    if not samples:
        raise ValueError('No supported bathymetry in mapped water')
    for key, part in _parts(water):
        area, _ = _GEOD.geometry_area_perimeter(shapely.orient_polygons(part))
        if area <= 0:
            continue
        x, y = key
        props = _measure(samples.pop(key, []))
        props.update(lake_area=round(area / 1e6, 6), shoreline=round(shore.get(key, 0) / 1000, 6),
                     outside_length=round(outside.pop(key, 0) / 1000, 6))
        yield dict(id=f'q{-x}-{y}', west=x / 4, south=y / 4, east=(x + 1) / 4, north=(y + 1) / 4,
                   properties=props)
    if samples or any(outside.values()):
        raise ValueError('Unaccounted contour length outside lake cells')


def build(work: Path):
    with requests.Session() as session:
        session.headers['User-Agent'] = 'Survey28/1.0 (+https://survey28.org)'
        retries = Retry(total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
        session.mount('https://', HTTPAdapter(max_retries=retries))
        registry, shores = _registry(session)
        lines, line_date = _layer(session, _CONTOURS)
        boundaries, shore_date = _layer(session, _BOUNDARIES)
    if lines.keys() != boundaries.keys() or lines.keys() != registry.keys() - _ABSENT:
        raise ValueError('AGS survey coverage differs from the reviewed 166-lake compilation')
    seen = set()
    for dig in sorted(lines):
        lake, record = registry[dig]
        (boundary, polygon), = boundaries[dig]
        shore = boundary['BOUNDARY_DIG_NUM']
        if (shore in seen or shores[shore] != lake.casefold() or boundary['LAKE_NAME'].casefold() != lake.casefold()
                or any(a['LAKE_NAME'].casefold() != lake.casefold() for a, _ in lines[dig])):
            raise ValueError(f'Ambiguous lake crosswalk for {dig}')
        seen.add(shore)
        water = _water(boundary, polygon)
        digest = sha256()
        unique = {}
        for attrs, geom in [*boundaries[dig], *lines[dig]]:
            digest.update(canonical(attrs))
            digest.update(shapely.to_wkb(geom, byte_order=1))
            if 'CONTOUR' in attrs:
                # Lower Kananaskis has one identical path at conflicting levels.
                # Neither interpretation is privileged; drop every copy.
                key = geom.normalize()
                unique[key] = None if key in unique else (attrs, geom)
        retained = [entry for entry in unique.values() if entry]
        omitted = len(lines[dig]) - len(retained)
        quality = '' if not omitted else f' Excluded {omitted} lines with duplicated geometry.'
        if not polygon.is_valid:
            quality += ' Repaired nested boundary rings by even-odd fill; checked against AGS area.'
        yield dict(record, region='Alberta, Canada', publisher='Alberta Energy Regulator / Alberta Geological Survey',
                   description=(f'Historical bathymetry of {lake}. AGS digitized hydrographic maps and checked '
                                'them against satellite imagery. Regional summaries pair mapped contour depths '
                                'and elevations with the companion shoreline. The CKAN publication date is not '
                                'a sounding date.'),
                   methodology=(
                       'Contains information licensed under the Open Government Licence – Alberta. '
                       f'AGS {dig} ({_CONTOURS}, data edited {line_date}); {shore} ({_BOUNDARIES}, '
                       f'data edited {shore_date}). Joined by BATHYMETRY_DIG_NUM and lake name. '
                       'Clip to 0.25° cells and mapped water; WGS84 ellipsoidal lengths and areas. '
                       'Depth uses CALC_DEP_M, elevation uses CONTOUR. Empty depth fields mean no supported '
                       'contours. Intervals and reference surfaces vary; line-weighted statistics are not '
                       'soundings, mean lake depth or volume. Not for navigation.' + quality +
                       ' Input SHA-256 (boundary then contours by OBJECTID, canonical attributes followed '
                       f'by little-endian WGS84 WKB): {digest.hexdigest()}.'),
                   fields={k: dict(description=d, unit=u) for k, (d, u) in _FIELDS.items()},
                   rows=_rows(water, retained))
