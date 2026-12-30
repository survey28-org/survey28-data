"""BGR's separately catalogued GÜK200 geological maps, Germany and adjoining areas."""
from collections import Counter, defaultdict
import hashlib
import json
from math import isclose
from pathlib import Path
import re
from xml.etree import ElementTree
from zipfile import ZipFile

import numpy as np
import pyogrio
import requests
import shapely

from ingest.sources import tethys


_CSW = 'https://geoportal.bgr.de/smartfindersdi-csw/api'
_PORTAL = 'https://geoportal.bgr.de/mapapps/resources/apps/geoportal/index.html?lang=de#/datasets/portal/'
_DOWNLOAD = 'https://download.bgr.de/bgr/Geologie/GUEK200/{0}/shp/guek{0}.zip'
_BGR = 'Bundesanstalt für Geowissenschaften und Rohstoffe (BGR)'
# Hash the selected citation fields, not the order or timestamp of a CSW response.
_CITATIONS = 'ef00c03edd5afec49762f0a1675b21b6e457cd599182c46d4c140e786bd88529'
# SHA-256 of the concatenated binary ZIP digests in CC number order.
_EDITION = '1b123ce5f30a9a46189662716514d3e00f8e7a0fc3b57bddaac8f58aa8934c6d'


def _sheets(http):
    # Match individual map records, not the umbrella series, its WMS, or the
    # INSPIRE North Sea derivative. The web index misnumbers several sheets.
    response = http.get(_CSW, params={
        'SERVICE': 'CSW', 'VERSION': '2.0.2', 'REQUEST': 'GetRecords', 'TYPENAMES': 'gmd:MD_Metadata',
        'NAMESPACE': 'xmlns(gmd=http://www.isotc211.org/2005/gmd)', 'RESULTTYPE': 'results',
        'ELEMENTSETNAME': 'full', 'OUTPUTSCHEMA': 'http://www.isotc211.org/2005/gmd', 'MAXRECORDS': 75,
        'CONSTRAINTLANGUAGE': 'CQL_TEXT', 'CONSTRAINT_LANGUAGE_VERSION': '1.1.0',
        'CONSTRAINT': "Title LIKE '%GÜK200%'",
    }, timeout=(15, 60))
    response.raise_for_status()
    results = ElementTree.fromstring(response.content).find('{*}SearchResults')
    if results is None or len(results) != int(results.attrib['numberOfRecordsMatched']):
        raise ValueError('Incomplete BGR catalogue response')
    sheets = []
    for entry in results.findall('{*}MD_Metadata'):
        citation = entry.find('.//{*}citation/{*}CI_Citation')
        title = citation.findtext('{*}title/{*}CharacterString')
        match = re.search(r'\(GÜK200\) - CC ((\d{4}) .+)$', title)
        if not match:
            continue
        name, number = match.groups()
        rights = (json.loads(x.text) for x in entry.findall('.//{*}otherConstraints/{*}CharacterString')
                  if x.text.startswith('{'))
        if not any(r.get('id') == 'geoNutz/20130319' and r.get('quelle') == _BGR for r in rights):
            raise ValueError(f'Unreviewed reuse conditions for CC {number}')
        if _DOWNLOAD.format(number) not in {x.text for x in entry.findall('.//{*}URL')}:
            raise ValueError(f'No matching BGR Shapefile distribution for CC {number}')
        date = citation.find('{*}date/{*}CI_Date')
        sheets.append((number, name, date.findtext('{*}date/{*}Date'),
                       date.findtext('{*}dateType/{*}CI_DateTypeCode'),
                       entry.findtext('{*}fileIdentifier/{*}CharacterString'),
                       citation.findtext('{*}edition/{*}CharacterString')))
    sheets.sort()
    if hashlib.sha256(json.dumps(sheets).encode()).hexdigest() != _CITATIONS:
        raise ValueError('Expected the reviewed 55 distinct GÜK200 map citations')
    return sheets


def _archive(http, work, number):
    path = work / f'guek{number}.zip'
    if not path.exists():
        tmp = path.with_suffix('.part')
        with http.get(_DOWNLOAD.format(number), stream=True, timeout=(15, 90)) as r, tmp.open('wb') as f:
            r.raise_for_status()
            for block in r.iter_content(1 << 20):
                f.write(block)
        tmp.replace(path)
    with path.open('rb') as f:
        return path, hashlib.file_digest(f, 'sha256').digest()


# GEO_LINE / Linientyp pairs in the reviewed edition. Keep the original
# confidence and cover labels; a tectonic boundary need not be an active fault.
_LINES = {
    10: 'geological contact', 11: 'geological contact',
    19: 'tectonic boundary', 20: 'tectonic boundary', 21: 'tectonic boundary',
    22: 'tectonic boundary', 23: 'tectonic boundary', 24: 'thrust', 25: 'thrust',
    27: 'main nappe boundary', 28: 'nappe boundary', 33: 'flexure',
    50: 'quartz vein', 51: 'quartz vein', 86: 'compression zone',
    200: 'contact aureole', 202: 'metamorphic facies boundary',
}


def _fields():
    field = tethys._field
    fields = {
        'kind': field('Unit polygon or mapped line class, translated from the German legend.'),
        'map_code': field('Sheet-local GEO for polygons or GEO_LINE for lines.'),
        'unit_key': field('BGR KOMBI attribute key. Use together with sheet and GEO to identify a unit.'),
        'line_type': field('Original Linientyp, including qualifications such as vermutet (inferred).'),
        'features': field('Source features contributing positive area or length; not additive across cells.'),
        **tethys._AREA, **tethys._LENGTH,
    }
    for prefix, layer in [('', 'Upper'), ('lower_', 'Second'), ('basal_', 'Third')]:
        for key, text, unit in [
            ('stratigraphy', 'stratigraphic designation and notes.', None),
            ('system', 'system or system range as mapped, including historical terms.', None),
            ('age', 'chronostratigraphic hierarchy from group to zone, omitting gaps and repeated terms.', None),
            ('genesis', 'origin or depositional setting and notes.', None),
            ('lithology', 'petrography and notes; thicknesses describe the legend, not cell measurements.', None),
            ('start_ma', 'older age limit where provided; not a measured date.', 'Ma'),
            ('end_ma', 'younger age limit where provided; zero denotes the present.', 'Ma'),
        ]:
            # No petrography is populated for third layers in this edition.
            if prefix != 'basal_' or key != 'lithology':
                fields[prefix + key] = field(f'{layer} layer: {text}', unit)
    return fields


def _join(*parts):
    return '; '.join(dict.fromkeys(' '.join(p.split()) for p in parts if p)) or None


def _legend(record):
    attributes = {'kind': 'unit', 'map_code': int(record['geo']), 'unit_key': int(record['kombi'])}
    for index, prefix in enumerate(('', 'lower_', 'basal_'), 1):
        def value(key):
            return record.get(f't{index}_{key}')

        if not value('kuerzel'):
            break
        attributes[prefix + 'stratigraphy'] = _join(value('matbez'), value('s_beson'))
        attributes[prefix + 'system'] = value('system')
        attributes[prefix + 'age'] = _join(*(value(k) for k in ('gruppe', 'system', 'serie', 'stufe', 'ustufe', 'zone')))
        attributes[prefix + 'genesis'] = _join(value('gentxt'), value('g_beson'))
        if index < 3:
            attributes[prefix + 'lithology'] = _join(value('pethtxt'), value('ph_beso'))
        if value('startjm') is not None:
            # Some of the lower-layer DBFs use decimal-comma text instead of numeric columns.
            start, end = (float(str(value(k)).replace(',', '.')) for k in ('startjm', 'endjmio'))
            if not 0 <= end < start <= 4600:
                raise ValueError(f'Invalid age range for {attributes}')
            attributes[prefix + 'start_ma'], attributes[prefix + 'end_ma'] = start, end
    return attributes


def _lengths(parts):
    # Vectorize geodesic distance without joining separate paths of a clipped feature.
    lines, feature = shapely.get_parts(parts, return_index=True)
    if not np.isin(shapely.get_type_id(lines), [0, 1]).all():
        raise ValueError('Unexpected clipped line geometry')
    xy, owner = shapely.get_coordinates(lines, return_index=True)
    start = np.flatnonzero(owner[1:] == owner[:-1])
    _, _, metres = tethys._GEOD.inv(*xy[start].T, *xy[start + 1].T)
    return np.bincount(feature[owner[start]], weights=metres, minlength=len(parts)) / 1000


def _measure(frame, area):
    if frame.empty or frame.crs.to_epsg() != 31467:
        raise ValueError('Expected populated DHDN / Gauss-Krüger zone 3 layer')
    frame = frame.to_crs(4326)
    w, s, e, n = frame.total_bounds
    if not (4 < w < e < 17 and 46 < s < n < 56):
        raise ValueError(f'Unexpected map extent {frame.total_bounds}')
    geom = frame.geometry.to_numpy()
    if np.any(shapely.is_missing(geom) | shapely.is_empty(geom)):
        raise ValueError('Missing BGR geometry')
    if area:
        geom = shapely.transform(geom, tethys._EQUAL_AREA.transform, interleaved=False)
        invalid = ~shapely.is_valid(geom)
        geom[invalid] = shapely.make_valid(geom[invalid], method='structure', keep_collapsed=False)
    else:
        # Some arcs double back over the same vertices. Intersection dissolves
        # these retracings only on cut features; node them consistently first.
        tangled = ~shapely.is_simple(geom)
        geom[tangled] = shapely.node(geom[tangled])
    pieces, feature, cell, cells = tethys._split(geom, (w, s, e, n), 1, area)
    # Check in the clipping coordinate space, before converting lines to geodesic lengths.
    measure = shapely.area if area else shapely.length
    support = measure(pieces)
    total = support.sum()
    if total <= 0 or not isclose(total, measure(geom).sum(), rel_tol=1e-8):
        raise ValueError('Map support not conserved across cell boundaries')
    weights = support / 1e6 if area else _lengths(pieces)
    if not np.isfinite(weights).all():
        raise ValueError('Non-finite BGR measurement')
    return cells, cell, feature, weights


def _layer(frame, *, area):
    frame.columns = frame.columns.str.lower()
    if area:
        # Unlabelled areas, water and glacier fills lack a top-layer code.
        frame = frame[frame.t1_kuerzel.notna() & (frame.t1_gentxt != 'Abgrabung')]
        keys = ['geo', 'kombi']
    else:
        frame = frame[frame.geo_line.isin(_LINES)]
        keys = ['geo_line']
    # The same KOMBI can have multiple map codes. In two sheets a single
    # GEO/KOMBI has variant printed shorthand but identical geological text.
    code = frame.groupby(keys, sort=False).ngroup().to_numpy()
    legend = []
    for record in frame.drop_duplicates(keys).drop(columns='geometry').to_dict('records'):
        if area:
            legend.append(_legend(record))
        else:
            number = int(record['geo_line'])
            legend.append({'kind': _LINES[number], 'map_code': number, 'line_type': record['linientyp']})
    cells, cell, feature, weights = _measure(frame, area)
    totals = defaultdict(Counter)
    counts = Counter()
    for c, k, weight in zip(cell.tolist(), code[feature].tolist(), weights.tolist()):
        if weight > 0:
            totals[c][k] += weight
            counts[c, k] += 1
    for c, classes in totals.items():
        total = sum(classes.values())
        for rank, (k, amount) in enumerate(classes.most_common(), 1):
            if not round(amount, 6):
                continue
            props = dict(legend[k], features=counts[c, k])
            if area:
                props.update(area_km2=round(amount, 6), area_pct=round(100 * amount / total, 6), area_rank=rank)
                suffix = f"u{props['map_code']}-{props['unit_key']}"
            else:
                props.update(trace_km=round(amount, 6))
                suffix = f"l{props['map_code']}"
            yield tethys._row(cells[c], suffix, props)


def _product(sheet, path, digest, fields):
    number, name, date, date_type, identifier, edition = sheet
    with ZipFile(path) as archive:
        names = archive.namelist()

    def read(suffix):
        member, = [x for x in names if Path(x).name == f'gk{number}{suffix}.shp']
        return pyogrio.read_dataframe(f'/vsizip/{path.resolve()}/{member}')

    rows = list(_layer(read(''), area=True))
    coverage = Counter()
    for row in rows:
        props = row['properties']
        coverage[props['system']] += props['area_km2']
    leading = ', '.join(f'{key} ({area:,.0f} km²)' for key, area in coverage.most_common(3) if key and area >= 1)
    rows.extend(_layer(read('_arc'), area=False))
    # Only some sheets have numeric ages or multiple layers. Avoid advertising
    # fields absent from that particular map.
    populated = {k for row in rows for k, v in row['properties'].items() if v is not None}
    fields = {k: v for k, v in fields.items() if k in populated}
    for row in rows:
        row['properties'] = {k: row['properties'].get(k) for k in fields}
    return {
        'id': f'bgr-guek200-cc{number}', 'title': f'GÜK200 CC {name} — geological units and structures, 1:200,000',
        'publisher': _BGR, 'region': 'Germany and adjoining areas', 'topic': 'Geology',
        'source': _PORTAL + identifier, 'published': date if date_type == 'publication' else None,
        'license': 'German federal geodata terms (GeoNutzV, 19 March 2013)',
        'license_url': 'https://www.gesetze-im-internet.de/geonutzv/',
        'description': (
            f'Sheet CC {name} of the General Geological Map of Germany. Leading upper-layer systems by mapped '
            f'area: {leading}. Regional unit footprints, including surficial deposits and mapped underlying layers, '
            'with lengths by contact and structural line type. German legend terminology retained.'
        ),
        'methodology': (
            f'Data source: GÜK200 CC {name} © {_BGR}, Hannover, {date[:4]}; modified by Survey 28. '
            'Topographic basis: DTK200, BKG, Frankfurt a.M. GeoNutzV applies per BGR; general terms: '
            f'https://www.bgr.bund.de/agb_en. BGR multi-format catalogue {date_type} date: {date} '
            f'({edition}); not a fieldwork or digitisation date. Shapefile distribution '
            f'{_DOWNLOAD.format(number)} SHA-256 {digest.hex()}. '
            'Transform EPSG:31467 to WGS 84 and clip to 0.25° cells. Sum GEO/KOMBI polygon areas in equal-area '
            'EPSG:6933, repairing invalid rings. Exclude polygons without T1_Kuerzel and excavation fills. '
            'Each footprint counts once even with two or three superposed units. Area shares refer to the included '
            'part of this sheet in this cell, not the entire cell. Rank ties follow source order. Retain original '
            'age limits and stratigraphy, not recalibrated to modern time scales. Blank fields indicate unreported '
            'or inapplicable attributes. For geological contacts, tectonic boundaries, thrusts, nappe boundaries, '
            'flexures, compression zones, quartz veins, contact aureoles and metamorphic facies boundaries, sum '
            'WGS 84 geodesic segment lengths from the arc layer. Count coincident segments within an individual '
            'arc once; exclude contacts coded 12 (not depicted). Only positive '
            'support at six decimal places is shown. Map age, exposure, nomenclature and generalisation vary; '
            'sheet edges need not agree. Missing traces do not establish absence or fault inactivity.'
        ),
        'fields': fields, 'rows': rows,
    }


def build(work: Path):
    with requests.Session() as http:
        sheets = _sheets(http)
        archives = [_archive(http, work, sheet[0]) for sheet in sheets]
    if hashlib.sha256(b''.join(d for _, d in archives)).hexdigest() != _EDITION:
        raise ValueError('GÜK200 distributions differ from the reviewed edition')
    fields = _fields()
    for sheet, (path, digest) in zip(sheets, archives):
        yield _product(sheet, path, digest, fields)
