"""Asian geological maps: clipped unit areas, mapped structures and subsurface contours."""
from collections import defaultdict
import csv
from datetime import datetime
from hashlib import sha256
from math import ceil, floor, isclose
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile

import numpy as np
import pyogrio
from pyproj import Geod, Transformer
import requests
import shapely

from ingest.sources import catalog


_EQUAL_AREA = Transformer.from_crs(4326, 6933, always_xy=True)
_GEOD = Geod(ellps='WGS84')
_GRID = ('Survey 28 clipped the original vectors to 0.25° cells. Only positive mapped support is shown; '
         'missing cells are not evidence of absence. Regional comparisons only. ')
_POLYGONS = ('Repair invalid polygons and sum clipped areas in equal-area EPSG:6933. One row per distinct '
             'map class per cell; rank by decreasing area, ties by class tuple text. Areas are sums, not unions '
             'or proportions of exposed rock. ')
_LINES = ('Sum WGS 84 geodesic lengths along clipped traces, not distances between endpoints. '
          'Line density depends on mapping scale and generalization. ')
_CC = ('Creative Commons Attribution 4.0 International', 'https://creativecommons.org/licenses/by/4.0/')
_USGS = ('U.S. public domain (USGS compilation)',
         'https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits')


def _field(description, unit=None):
    return {'description': description, 'unit': unit}


_AREA = {
    'area_km2': _field('Area of this mapped class in the cell.', 'km²'),
    'area_pct': _field('Share of summed included polygon area in the cell, not share of the entire cell.', '%'),
    'area_rank': _field('Area rank among mapped classes in the cell; 1 is largest.'),
}
_LENGTH = {'trace_km': _field('Summed length of these mapped lines within the cell.', 'km')}


def _fetch(session, url, path, digest, size=None):
    if urlsplit(url).scheme != 'https':
        raise ValueError(f'Expected HTTPS for {path.name}')
    with session.get(url, timeout=(20, 120), stream=True) as r:
        r.raise_for_status()
        with path.open('wb') as out:
            for block in r.iter_content(1024 * 1024):
                digest.update(block)
                out.write(block)
    if size is not None and path.stat().st_size != size:
        raise ValueError(f'Incomplete download: {path.name}')


def _archive(session, tmp, url, expected):
    path = tmp / url.removesuffix('/content').rsplit('/', 1)[1]
    # Figshare serves the ZIP under a bare numeric file ID. GDAL uses the
    # extension to separate the archive path from the internal shapefile.
    if not path.suffix:
        path = path.with_suffix('.zip')
    digest = sha256()
    _fetch(session, url, path, digest)
    if digest.hexdigest() != expected:
        raise ValueError(f'Unreviewed edition of {path.name}')
    return path


def _split(geom, bounds, step, area):
    # Keep edges on parallels and meridians even in the cylindrical projection.
    w, s, e, n = bounds
    x, y = np.meshgrid(np.arange(floor(w * 4 / step) * step, ceil(e * 4), step),
                       np.arange(floor(s * 4 / step) * step, ceil(n * 4), step))
    x, y = x.ravel(), y.ravel()
    cells = shapely.box(x / 4, y / 4, (x + step) / 4, (y + step) / 4)
    if area:
        cells = shapely.transform(cells, _EQUAL_AREA.transform, interleaved=False)
    src, dst = shapely.STRtree(cells).query(geom)
    parts = geom[src]
    cut = ~shapely.covers(cells[dst], parts)
    parts[cut] = shapely.intersection(parts[cut], cells[dst[cut]])
    keep = ~shapely.is_empty(parts)
    return parts[keep], src[keep], dst[keep], list(zip(x.tolist(), y.tolist()))


def _accumulate(totals, frame, columns, *, area):
    if frame.empty:
        return
    bounds = frame.total_bounds
    w, s, e, n = bounds
    if frame.crs.to_epsg() not in (4326, 4612) or not (45 < w < e < 155 and 5 < s < n < 55):
        raise ValueError(f'Unexpected Asian map extent or datum: {bounds} {frame.crs}')
    geom = frame.geometry.to_numpy()
    if np.any(shapely.is_missing(geom) | shapely.is_empty(geom)):
        raise ValueError('Missing source geometry')
    if area:
        geom = shapely.transform(geom, _EQUAL_AREA.transform, interleaved=False)
        invalid = ~shapely.is_valid(geom)
        geom[invalid] = shapely.make_valid(geom[invalid])
    # Split at two degrees first so large, convoluted units are not overlaid in
    # full for every quarter-degree cell within their bounding rectangles.
    tiles, feature, _, _ = _split(geom, bounds, 8, area)
    parts, tile, cell, keys = _split(tiles, bounds, 1, area)
    if area:
        weights = shapely.area(parts) / 1e6
        if not isclose(weights.sum(), shapely.area(geom).sum() / 1e6, rel_tol=1e-8):
            raise ValueError('Map area not conserved across grid boundaries')
    else:
        weights = np.fromiter((_GEOD.geometry_length(p) / 1000 for p in parts), float, count=len(parts))
    if not np.isfinite(weights).all() or weights.sum() <= 0:
        raise ValueError('Invalid mapped support')
    labels = list(frame[columns].itertuples(index=False, name=None))
    for i, j, weight in zip(cell, feature[tile], weights.tolist()):
        if weight > 0:
            totals[keys[i]][labels[j]] += weight


def _totals():
    return defaultdict(lambda: defaultdict(float))


def _row(key, suffix, props):
    x, y = key
    return {'id': f'{x}-{y}-{suffix}', 'west': x / 4, 'south': y / 4,
            'east': (x + 1) / 4, 'north': (y + 1) / 4, 'properties': props}


def _rows(totals, attributes, *, area):
    for key, classes in totals.items():
        total = sum(classes.values())
        ordered = sorted(classes, key=lambda c: (-classes[c], str(c)))
        for rank, label in enumerate(ordered, 1):
            value = classes[label]
            if not round(value, 6):
                continue
            if area:
                props = {'area_km2': round(value, 6), 'area_pct': round(value / total * 100, 6), 'area_rank': rank}
            else:
                props = {'trace_km': round(value, 6)}
            yield _row(key, ('a' if area else 'l') + str(rank), {**props, **attributes(*label)})


def _product(identifier, source, title, publisher, region, published, license, description, method, fields, rows):
    return {'id': identifier, 'title': title, 'publisher': publisher, 'region': region, 'topic': 'Geology',
            'source': source, 'published': published, 'license': license[0], 'license_url': license[1],
            'description': description, 'methodology': method, 'fields': fields, 'rows': rows}


def _doi(doi):
    return catalog._doi_id(doi), 'https://doi.org/' + doi.lower()


# ScienceBase product, DOI suffix, item ID, digest of the concatenated DBF,
# projection, geometry, index and FGDC XML files in bytewise filename order.
_MAPS = (
    ('geo8apg', 'P9YC1C8G', '60c3b89fd34e86b93897ef19',
     'f97699bc560656092a3a331f413cc6e5246f4a9c683934281c14c870b3638f3c'),
    ('glgafg', 'P9O13L2C', '60d3a6a2d34e12a1b009d0cc',
     'd23981677ab986a6fe09e1a4793aa81ac087921ec133582bbdc7d55fda26f0e9'),
    ('fltafg', 'P9SRVX9M', '60a81721d34ea221ce4e5b5c',
     'd42a5a5f44d5adc2e34786b539e136dfa5d512b3dd5d23262c0c15f53a258662'),
    ('prvafg', 'P9F49T41', '60b6a047d34e86b9388487ca',
     '43ef57ab6404ad5496aca056102ef66f8fe825e8eebce96b6b2cec2b0f83a454'),
    ('gregafg', 'P9KPTFSO', '60abffbed34ea221ce51f988',
     '398ca3b8fb1fe83bb983ba12d639f2ed8b6ecc2d85a9ff8a1a832f82d7a55668'),
    ('tzoneafg', 'P9ZXRHHH', '60b66041d34e86b938847345',
     'b9ed0bd8418d2202d528b99f16e69271af4f69b5b2385f621070fda4dae6cf50'),
    ('evapfacafg', 'P91IPQDS', '60b65f7fd34e86b9388472db',
     'afa0cefd0b5a988a66b0c616b7465e114826264214040c7bdcb242613e3d7da1'),
    ('evapisoafg', 'P99SDE1S', '60b65f97d34e86b9388472ea',
     'f7774c3c825c796ca0dade8250e71ec4c2fda47a7b1ba92588c835f67b95989d'),
    ('qezelisafg', 'P9P82NEZ', '60b65ff6d34e86b938847324',
     '143fc0f34e708190554943ae29001e2c7ecbcaf97107d833b772b9a201e191ec'),
    ('qezeldpafg', 'P9P8R3KZ', '60b65fced34e86b938847311',
     'b074943b04f449da9bf50b2ccfe272b9c0aa1a5c7d06de1b2cbe657f1943cf31'),
    ('ghorydpafg', 'P9JSC601', '60b65fb1d34e86b9388472fe',
     '1a3da935feaf03e35d65cbcd6c2ec650343676a04f8b247c71136268cc8fad7d'),
)
_RMS = {'gregafg': 5551, 'tzoneafg': 2226, 'evapfacafg': 2580, 'evapisoafg': 2580,
        'qezelisafg': 1700, 'qezeldpafg': 1410, 'ghorydpafg': 1630}


def _sciencebase(session, tmp, stem, doi, item, expected):
    r = session.get(f'https://www.sciencebase.gov/catalog/item/{item}?format=json', timeout=(15, 45))
    r.raise_for_status()
    record = r.json()
    files = {f['name']: f for f in [*record.get('files', []),
                                    *(f for facet in record['facets'] for f in facet.get('files', []))]}
    xml = ('geo8ag' if stem == 'geo8apg' else stem) + '.xml'
    digest = sha256()
    for name in sorted([xml, *(f'{stem}.{ext}' for ext in ('shp', 'shx', 'dbf', 'prj'))]):
        entry = files[name]
        url = entry['downloadUri']
        if urlsplit(url).hostname not in ('www.sciencebase.gov', 'sciencebase.usgs.gov'):
            raise ValueError(f'Unexpected ScienceBase host for {name}')
        _fetch(session, url, tmp / name, digest, entry['size'])
    if digest.hexdigest() != expected:
        raise ValueError(f'Unreviewed ScienceBase edition: {stem}')
    metadata = ElementTree.parse(tmp / xml)
    citation = metadata.find('idinfo/citation/citeinfo')
    if citation.findtext('onlink') != 'https://doi.org/10.5066/' + doi:
        raise ValueError(f'DOI mismatch for {stem}')
    legends = {a.findtext('attrlabl'): {e.findtext('edomv'): e.findtext('edomvd') for e in a.iter('edom')}
               for a in metadata.iter('attr')}
    return citation, legends


def _afghan_age(number, symbol, age, rock, start, end):
    if start is None or end is None:
        status = 'missing'
    elif float(start) <= float(end):
        status = 'reversed' if float(start) < float(end) else 'equal'
    else:
        status = 'ordered'
    return {'unit_number': number, 'unit_code': symbol, 'age': age, 'lithology': rock,
            'begin_ma': float(start) if status == 'ordered' else None,
            'end_ma': float(end) if status == 'ordered' else None, 'age_bounds': status}


def _us_classes(stem, d, legend):
    # Use only published legends, not guesses from letter codes. Several codes
    # differ between the distributed DBFs, XML and printed maps.
    if stem == 'geo8apg':
        good = d.GLG.notna() & ~d.GLG.isin(['H20', 'H2O', 'I'])
        return (d[good], ['GLG'], {'unit_code': _field('GLG symbol from the South Asia polygon layer.'),
                'unit_description': _field('Exact FGDC legend description, null for undocumented symbols.')},
                lambda code: dict(unit_code=code, unit_description=legend['GLG'].get(code)),
                'Regional stratigraphic, age and rock-type units in Afghanistan, Bangladesh, Bhutan, India, '
                'Myanmar, Nepal, Pakistan and Sri Lanka.',
                'Preliminary USGS generalization of UNESCO maps at 1:5,000,000 and 1:10,000,000; not for use '
                'at scales larger than 1:5,000,000. Use geo8apg polygons only: omit blanks, water and outside '
                'areas (I, H2O, H20). Preserve symbols absent from the XML without assigning a description. '
                'The arc layer does not use the documented fault codes and is not interpreted.')
    if stem == 'glgafg':
        return (d[d.UNIT_SYMBO != 'w'], ['NUMBER', 'UNIT_SYMBO', 'TIME_NAME', 'LITHOLOGY', 'TIME_BEGIN', 'TIME_END'], {
            'unit_number': _field('Source NUMBER, not necessarily unique to one lithology.'),
            'unit_code': _field('USGS age and lithology symbol (UNIT_SYMBO).'),
            'age': _field('Source period of emplacement or deposition (TIME_NAME).'),
            'lithology': _field('Mapped rock or deposit description (LITHOLOGY).'),
            'begin_ma': _field('Older bound of a strictly ordered source interval (TIME_BEGIN).', 'Ma'),
            'end_ma': _field('Younger bound of a strictly ordered source interval (TIME_END).', 'Ma'),
            'age_bounds': _field('Source age interval check: ordered, equal, reversed or missing.'),
        }, _afghan_age, 'Mapped outcrop and surficial units with rock descriptions, age names and age intervals.',
            'Group by all six unit attributes, not by map number alone. Exclude water (w); wet playa Q4lac '
            'has no age or lithology in the DBF. Withhold missing, equal or reversed numeric bounds; retain '
            'reported age names and the original geological timescale. These intervals are not measured dates.')
    if stem == 'fltafg':
        return (d, ['TYPE'], {'fault_type': _field('Mapped normal or thrust fault.'),
                'confidence': _field('Source qualification: buried, inferred or proven.')},
                lambda label: dict(zip(('fault_type', 'confidence'), label.replace('trust', 'thrust').split(', ')[1:])),
                'Mapped lengths of normal and thrust faults by evidence class.',
                'Interpret DBF TYPE “trust” as “thrust” following the FGDC fault definitions. '
                'The qualifiers describe map interpretation, not present-day activity.')
    if stem == 'prvafg':
        return (d, ['PROVINCE'], {'province_code': _field('USGS World Energy Program province number.'),
                'province': _field('Basin name from the province legend.')},
                lambda code: dict(province_code=code, province=legend['PROVINCE'][str(code)]),
                'USGS geologic province areas for the Amu Darya and Afghan-Tajik basins.',
                'Assessment province outlines, not sediment thickness or resource estimates. Composite sources '
                'at different scales preclude a single estimate of positional accuracy.')
    if stem == 'gregafg':
        return (d, ['TYPE', 'NAME'], {'region_code': _field('Tectonic region type, including undocumented Flt.'),
                'region_type': _field('Relative structural setting from the source legend, where defined.'),
                'region_name': _field('Regional name as supplied; some names are truncated or missing.')},
                lambda code, name: dict(region_code=code, region_type=legend['TYPE'].get(code), region_name=name),
                'Structural highs and lows, areas of older basement and other regional tectonic domains.',
                'Highs and lows are relative to adjacent regions. The original source scale was 1:2,500,000.')
    if stem == 'tzoneafg':
        return (d, ['NUMBER', 'ZONE', 'SUBZONE'], {'zone_code': _field('Subzone code (NUMBER).'),
                'zone': _field('Tectonic zone.'), 'subzone': _field('Named tectonic subdivision.')},
                lambda code, zone, sub: dict(zone_code=code, zone=zone, subzone=sub),
                'Tectonic zones and subdivisions, including blocks, uplifts, depressions and folds.',
                'Use the published NUMBER, ZONE and SUBZONE rather than internal feature IDs.')
    if stem == 'evapfacafg':
        return (d, ['FACIES', 'DESC_', 'TAG'], {'facies_code': _field('USGS facies identifier.'),
                'facies': _field('FGDC description of evaporite and associated carbonate facies.'),
                'age_code': _field('Geologic age tag.'), 'age': _field('Age interval in the source legend.')},
                lambda code, desc, tag: dict(facies_code=code, facies=legend['DESC_'][desc],
                                              age_code=tag, age=legend['TAG'][tag]),
                'Jurassic Gaurdak Formation facies in the Afghan-Tajik and Amu Darya basins.',
                'Resolve truncated DBF descriptions using the FGDC legend. Compositions are facies descriptions, '
                'not assays or volumes. Retain original chronostratigraphic terminology.')
    if stem in ('evapisoafg', 'qezelisafg'):
        unit = 'Jurassic Gaurdak evaporites' if stem == 'evapisoafg' else 'Hauterivian Qezeltash Formation'
        return (d, ['THICK'], {'thickness_m': _field('Isopach value (THICK), including zero if mapped.', 'm')},
                lambda thickness: dict(thickness_m=thickness), f'{unit}: mapped isopachs by thickness.',
                'Each row represents the length of a thickness contour, not a cell-average thickness.')
    ghory = stem == 'ghorydpafg'
    unit = 'top of the Upper Campanian to Paleocene Ghory Formation' if ghory else 'Hauterivian Qezeltash Formation'
    fields = {'elevation_m': _field('Signed structural contour elevation relative to sea level (SPOT).', 'm')}
    if ghory:
        fields['questioned'] = _field('True for an unlabeled source contour flagged “?” by USGS.')
    return (d, ['SPOT', 'ERROR'] if ghory else ['SPOT'], fields,
            lambda spot, flag=None: dict(elevation_m=spot, **({'questioned': flag == '?'} if ghory else {})),
            f'Structural contour traces for the {unit}.',
            'Preserve signed elevations, including positives and zero. Values label contours; they are not '
            'surface elevations, depth below ground or interpolated values for an entire cell.')


def _usgs(session, tmp, stem, doi, item, digest):
    citation, legend = _sciencebase(session, tmp, stem, doi, item, digest)
    frame = pyogrio.read_dataframe(tmp / f'{stem}.shp')
    area = frame.geom_type.iloc[0] == 'Polygon'
    data, columns, fields, attributes, description, notes = _us_classes(stem, frame, legend)
    totals = _totals()
    _accumulate(totals, data, columns, area=area)
    authors = '; '.join(dict.fromkeys(c.text for c in citation.findall('origin')))
    date = citation.findtext('pubdate')
    published = datetime.strptime(date, '%Y%m%d').date().isoformat() if len(date) == 8 else None
    region = 'Northern Afghanistan and adjacent Central Asia'
    if stem == 'geo8apg':
        region = 'South Asia and Myanmar'
    elif stem in ('fltafg', 'glgafg'):
        region = 'Afghanistan'
        notes += (' Based on Abdullah and Chmyriov (1977); horizontal accuracy varies with field coverage '
                  'and extrapolation. Do not use at scales larger than 1:250,000.')
    elif stem in _RMS:
        notes += (f' Source registration RMS {_RMS[stem]:,} m; USGS reports that positional accuracy standards '
                  'are not met. Do not use at scales larger than 1:1,000,000.')
    method = (f'Credit: U.S. Geological Survey, {authors} ({date[:4]}). ScienceBase {item}, {stem}; SHA-256 '
              f'{digest} over concatenated DBF, PRJ, SHP, SHX and FGDC XML in filename order. '
              + _GRID + (_POLYGONS if area else _LINES) + notes)
    return _product(*_doi('10.5066/' + doi), citation.findtext('title'), 'U.S. Geological Survey', region,
                    published, _USGS, description, method, {**(_AREA if area else _LENGTH), **fields},
                    _rows(totals, attributes, area=area))


def _japan(session, tmp):
    root = 'https://gbank.gsj.jp/seamless/'
    digest = 'e2b31d0e062dd78c9f3a7030bb98f9e336b9c9b749ddb49802a5a1457006674f'
    archive = _archive(session, tmp, root + 'download/seamlessV2.zip', digest)
    area, lines = _totals(), _totals()
    with ZipFile(archive) as z:
        legend = {r['symbol']: r for r in csv.DictReader(z.read('legend.tsv').decode('utf-8-sig').splitlines(),
                                                        delimiter='\t')}
        for kind, column, count in [('poly', 'symbol', 162995), ('line', 'Legend_E', 546099)]:
            stem = f'seamlessV2_{kind}'
            for ext in ('dbf', 'prj', 'shx', 'shp'):
                z.extract(f'{stem}.{ext}', tmp)
            path = tmp / f'{stem}.shp'
            for offset in range(0, count, 8192):
                frame = pyogrio.read_dataframe(path, columns=[column], skip_features=offset, max_features=8192)
                if len(frame) != min(8192, count - offset):
                    raise ValueError(f'Incomplete GSJ {kind} layer')
                if kind == 'poly':
                    _accumulate(area, frame, [column], area=True)
                else:
                    traces = frame[frame.Legend_E.str.endswith((' fault', ' flexure'))]
                    _accumulate(lines, traces, [column], area=False)

    def unit(symbol):
        entry = legend[symbol]
        return dict(feature='unit', unit_code=symbol, age=entry['formationAge_en'], rock_group=entry['group_en'],
                    lithology=entry['lithology_en'], qualification=None, trace_km=None)

    def structure(label):
        status, feature = label.split()
        return dict(feature=feature, qualification=status, unit_code=None, age=None, rock_group=None,
                    lithology=None, area_km2=None, area_pct=None, area_rank=None)

    def rows():
        yield from _rows(area, unit, area=True)
        yield from _rows(lines, structure, area=False)

    return _product('gsj-japan-seamless-v2', root + 'use_en.html',
        'Seamless Digital Geological Map of Japan V2, 1:200,000', 'Geological Survey of Japan, AIST', 'Japan', None,
        ('Government of Japan Standard Terms of Use, Version 2.0', root + 'agreement_en.html'),
        'Surface units, formation ages, lithologies, fault traces and flexures from the nationwide unified legend.',
        'Adapted by Survey 28 from © Geological Survey of Japan, AIST, Seamless Digital Geological Map of Japan '
        'V2 1:200,000, Original Edition (geological map update date: May 10, 2026), https://gbank.gsj.jp/seamless/. '
        f'seamlessV2.zip SHA-256 {digest}. ' + _GRID + _POLYGONS + _LINES +
        'Treat JGD2000 as WGS 84 at regional scale. Join polygons to legend.tsv by symbol, not serial number. '
        'Unit rows carry area and English legend terms. Separate line rows carry length by Legend_E fault or '
        'flexure qualification, excluding other boundaries. These are mapped structures, not activity ratings.',
        {**_AREA, **_LENGTH, 'feature': _field('Unit polygon, fault or flexure.'),
         'unit_code': _field('GSJ unit symbol.'), 'age': _field('Formation age from the original legend.'),
         'rock_group': _field('GSJ broad group; Other denotes reclaimed land.'),
         'lithology': _field('GSJ lithology or deposit description.'),
         'qualification': _field('Confirmed, inferred or concealed for mapped traces.')}, rows())


def _northeast(session, tmp):
    digest = 'a153658d2bb932583fe2a5fcac117c6a846e013bf5a59381e61f1f111b516b2e'
    path = _archive(session, tmp, 'https://ndownloader.figshare.com/files/72712120', digest)
    frame = pyogrio.read_dataframe(f'/vsizip/{path}/Northeast_China_Lithology.shp')
    if frame.crs.to_epsg() != 2386 or len(frame) != 7475 or set(frame.LITH_CODE) != set(range(14)):
        raise ValueError('Unexpected Northeast China lithological map')
    totals = _totals()
    _accumulate(totals, frame[frame.LITH_CODE.between(1, 12)].to_crs(4326), ['LITH_CODE', 'LITH_GROUP'], area=True)
    return _product(*_doi('10.6084/m9.figshare.35367466'),
        'Lithological Map of Northeast China for Forest Ecological Assessment', 'Figshare', 'Northeast China',
        '2026-12-17', _CC, 'Twelve mapped rock and surficial deposit groups from a 1:1,500,000 compilation.',
        f'Adapted from Kai Liu (2026), Figshare v1, file 72712120, SHA-256 {digest}. ' + _GRID + _POLYGONS +
        'Use source polygons before forest masking or ecological sampling. Transform Xian 1980 Gauss–Krüger '
        '(EPSG:2386) to approximate WGS 84. Omit water (13) and unassigned areas (0).',
        {**_AREA, 'unit_code': _field('Source LITH_CODE.'), 'rock_group': _field('English LITH_GROUP.')},
        _rows(totals, lambda code, group: dict(unit_code=code, rock_group=group), area=True))


def _zenodo(session, tmp, number, name, digest):
    return _archive(session, tmp, f'https://zenodo.org/api/records/{number}/files/{name}/content', digest)


def _tien_shan(session, tmp):
    digest = 'b9054389af0d2b4cec12dc317d8781ea03fdabcd269667f979debb80566eed4e'
    path = _zenodo(session, tmp, 10659677, 'TienShanActiveFaultDatabase130224.gpkg', digest)
    totals = _totals()
    for level, column in enumerate(('Rup_type', 'Flt_actvty', 'Kinematics'), 1):
        frame = pyogrio.read_dataframe(path, layer=f'Level{level}_13022024', columns=[column])
        frame['level'] = level
        _accumulate(totals, frame, ['level', column], area=False)
    return _product(*_doi('10.5281/zenodo.10659677'), 'The Tien Shan Active Fault Database', 'Zenodo',
        'Tien Shan, Central Asia', '2024-02-14', _CC,
        'Scarps and historical ruptures, regional fault traces, and generalized seismic source structures.',
        'Adapted from King, T., Elliott, A., Grützner, C., Styron, R. and Walker, R. (2024), COMET, '
        f'v1.0 GeoPackage SHA-256 {digest}. ' + _GRID + _LINES +
        'Keep all three mapping levels separate; never add their lengths. Level 1 represents detailed scarps '
        'and ruptures (~1:10,000), level 2 regional geomorphic traces (~1:50,000), level 3 interpreted source '
        'faults generalized from level 2. Mapping and field coverage differ between levels.',
        {**_LENGTH, 'level': _field('Mapping level, 1 (detailed) to 3 (generalized).'),
         'trace_class': _field('Level 1 rupture type, level 2 activity class or level 3 kinematics.')},
        _rows(totals, lambda level, value: dict(level=level, trace_class=value), area=False))


def _central_asia(session, tmp):
    digest = '36172aeaf7b6aa506a5ac50f512be96160689428c03673d13956e996f9f20f30'
    root = 'https://datacatalogfiles.worldbank.org/ddh-published/0064168/2/DR0090885/'
    path = _archive(session, tmp, root + 'AFEAD_CA_OQ_Format_[TYPE].zip', digest)
    frame = pyogrio.read_dataframe(f'/vsizip/{path}/AFEAD_CA_OQ_Format_[TYPE]/AFEAD_CA_OQ_Format_mean.geojson',
                                   columns=['slip_type'])
    totals = _totals()
    _accumulate(totals, frame, ['slip_type'], area=False)
    return _product('world-bank-central-asia-seismic-faults',
        'https://datacatalog.worldbank.org/search/dataset/0064168/central-asia-seismic-fault-database',
        'Central Asia seismic fault database', 'World Bank', 'Central Asia', None, _CC,
        'Active fault traces by slip type in Kazakhstan, Kyrgyzstan, Tajikistan, Turkmenistan, Uzbekistan '
        'and a surrounding 300 km buffer.',
        'Adapted from the World Bank SFRARR Central Asia selection of AFEAD in GEM/OpenQuake format, '
        f'catalogue v2, resource DR0090885 updated 2023-02-21, SHA-256 {digest}. ' + _GRID + _LINES +
        'Use the mean scenario once: the plus and minus slip-rate scenarios repeat the same traces and slip '
        'classes. Do not infer measured rates or earthquake probabilities from the selected fault network.',
        {**_LENGTH, 'slip_type': _field('Mapped reverse, thrust, normal, dextral or sinistral motion.')},
        _rows(totals, lambda motion: dict(slip_type=motion), area=False))


def _sagaing(session, tmp):
    digest = '87c44cc1e15460f5f0ca581ffdac238c65d3dc7cbfdc67c234155df533e87e99'
    stem = 'Sagaing_Fault_Surface_Ruptures_v2'
    path = _zenodo(session, tmp, 15455738, stem + '.zip', digest)
    frame = pyogrio.read_dataframe(f'/vsizip/{path}/{stem}.shp', columns=['Type'])
    totals = _totals()
    _accumulate(totals, frame, ['Type'], area=False)
    return _product(*_doi('10.5281/zenodo.15455738'),
        'Surface Rupture Database of the 2025 M7.7 Mandalay Earthquake along the Sagaing Fault in Myanmar',
        'Zenodo', 'Myanmar', '2025-05-18', _CC,
        'Preliminary mapping of coseismic surface ruptures and fractures using imagery and field observations.',
        f'Adapted from Kaung Si Thu (2025), v2 shapefile SHA-256 {digest}. ' + _GRID + _LINES +
        'Preserve untyped lines separately. The event survey was geographically incomplete; traces do not '
        'represent the whole fault or its longer-term behavior.',
        {**_LENGTH, 'trace_class': _field('Rupture Trace or Fracture; null for an untyped trace.')},
        _rows(totals, lambda label: dict(trace_class=label), area=False))


def _collision(session, tmp):
    digest = '1702f0947a845a6d33d6e1726ae90c6aecc6deb0051bdd88843083f2c2547cc5'
    path = _zenodo(session, tmp, 7268805, 'cossatot/china_active_faults-v1.0_rc1.zip', digest)
    fields = {
        'net_slip_rate': _field('Model slip vector magnitude.', 'mm/yr'),
        'net_slip_rate_err': _field('Mean of source one-standard-deviation net rate uncertainties.', 'mm/yr'),
        'dextral_rate': _field('Model right-lateral slip rate; left-lateral negative.', 'mm/yr'),
        'extension_rate': _field('Model horizontal extension; contraction negative.', 'mm/yr'),
        'dip': _field('Average model fault dip, capped at 89° by the source.', 'degrees'),
    }
    file = f'/vsizip/{path}/cossatot-china_active_faults-ba2a2bb/results/chn_faults_out.geojson'
    frame = pyogrio.read_dataframe(file, columns=list(fields))
    totals = _totals()
    _accumulate(totals, frame, list(fields), area=False)

    def rows():
        for key, classes in totals.items():
            length = sum(classes.values())
            means = np.average(list(classes), axis=0, weights=list(classes.values()))
            yield _row(key, 'model', dict(trace_km=round(length, 6), **dict(zip(fields, means.round(5).tolist()))))

    return _product(*_doi('10.5281/zenodo.7268805'), 'China Active Faults — Indo-Asian collision model',
        'Zenodo', 'China and the Indo-Asian collision zone', '2022-10-31', _CC,
        'Modeled slip rates, fault dip and trace lengths from a joint geodetic and geologic block inversion.',
        f'Adapted from Richard H. Styron, Global Earthquake Model Foundation (2022), v1.0_rc1, SHA-256 {digest}. '
        + _GRID + _LINES + 'Use only results/chn_faults_out.geojson. Weight each rate, reported net rate '
        'uncertainty and dip by trace length within the cell. Signed components may cancel. Mean source '
        'uncertainty is not the uncertainty of a cell estimate. Release candidate model for HimaTibetMap '
        'v2.0, not direct measurements, present-day activity tests or a hazard forecast.',
        {**_LENGTH, **fields}, rows())


def build(work: Path):
    with TemporaryDirectory(dir=work) as folder, requests.Session() as session:
        session.headers.update({'User-Agent': 'Survey28-geology/1.0'})
        tmp = Path(folder)
        for edition in _MAPS:
            yield _usgs(session, tmp, *edition)
        for product in (_northeast, _central_asia, _tien_shan, _collision, _sagaing, _japan):
            yield product(session, tmp)
