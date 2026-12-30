"""National Canadian geological maps and provincial/territorial fault compilations."""
import hashlib
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pyogrio
from pyproj import Geod, Proj, Transformer
import rasterio
import requests
import shapely

from ingest.sources import canada, catalog


_GSC = 'Geological Survey of Canada, Natural Resources Canada'
_BASE = 'https://ftp.maps.canada.ca/pub/nrcan_rncan/Geology_Geologie/'
_CGMC = _BASE + 'geologic_map_compilation-compilation_cartes_geologiques/'
_YK = 'https://map-data.service.yukon.ca/GeoYukon/Geological/Faults/'
_BC = 'c94e0c13-5385-49c1-9922-822e10135fc6'
# In a cylindrical equal-area projection the meridians and parallels of the
# reporting grid are straight. Area depends on latitude but not longitude.
_EQUAL_AREA = Transformer.from_crs(4326, 6933, always_xy=True)
_GEOD = Geod(ellps='GRS80')
_AREA_METHOD = (
    'Survey 28 reports 0.25° cells with at least 1% mapped area. Rank known map units by summed area, '
    'breaking ties by code; a missing rank is null. Areas describe entire mapped units, not pure rock '
    'fractions, mineral occurrences or grades. A zero is not geological absence. '
)
_POLYGON_METHOD = (
    'Subdivide Canada Atlas Lambert edges to at most 5 km, project to equal-area EPSG:6933, repair invalid '
    'polygons and sum areas clipped to WGS 84 grid boundaries. Generalized 1:5,000,000 map; small features '
    'may be missing and boundaries are approximate. '
)


def _field(description, unit=None):
    return {'description': description, 'unit': unit}


_AREA_FIELDS = {
    'cell_km2': _field('Area of the full reporting cell.', 'km²'),
    'mapped_km2': _field('Area represented by the map, including explicit unknown units.', 'km²'),
    'unit_count': _field('Distinct ranked map units with positive area.', 'units'),
    **{key: field for rank in ('dominant', 'secondary') for key, field in (
        (f'{rank}_unit', _field(f'Code of the {rank} unit by mapped area.')),
        (f'{rank}_km2', _field(f'Summed area of the {rank} unit.', 'km²')),
    )},
}
# Exact publisher attributes, not interpretations of abbreviations in UNIT.
_BEDROCK = {
    'precambrian': ('ERA', 'Precambrian'),
    'paleozoic': ('ERA', 'Paleozoic'),
    'mesozoic': ('ERA', 'Mesozoic'),
    'cenozoic': ('ERA', 'Cenozoic'),
    'mixed_era': ('ERA', 'Precambrian-Paleozoic', 'Precambrian-Mesozoic', 'Paleozoic-Mesozoic', 'Mesozoic-Cenozoic'),
    'unknown_era': ('ERA', 'unknown'),
    'archean': ('PERIOD', 'Archean', 'Paleoarchean', 'Mesoarchean', 'Neoarchean',
                'Paleoarchean-Neoarchean', 'Mesoarchean-Neoarchean'),
    'proterozoic': ('PERIOD', 'Paleoproterozoic', 'Mesoproterozoic', 'Neoproterozoic',
                    'Paleoproterozoic-Mesoproterozoic', 'Mesoproterozoic-Neoproterozoic'),
    'intrusive': ('RXTP', 'intrusive rocks'),
    'volcanic': ('RXTP', 'volcanic rocks'),
    'metamorphic': ('RXTP', 'metamorphic rocks'),
    'sedimentary': ('RXTP', 'sedimentary rocks'),
    'sedimentary_volcanic': ('RXTP', 'sedimentary and volcanic rocks'),
    'unknown_rock': ('RXTP', 'unknown'),
    'granulite': ('METGRADE', 'granulite'),
    'upper_amphibolite': ('METGRADE', 'upper amphibolite'),
}
_COVER = {
    'A': 'alluvial', 'C': 'colluvial', 'Cv': 'colluvial_veneer', 'E': 'eolian', 'GFc': 'ice_contact',
    'GFp': 'outwash_plain', 'GLn': 'glaciolacustrine_nearshore', 'GLo': 'glaciolacustrine_offshore',
    'GMn': 'glaciomarine_nearshore', 'GMo': 'glaciomarine_offshore', 'GMv': 'glaciomarine_veneer',
    'I': 'glacier_ice', 'Ln': 'lacustrine_nearshore', 'Lo': 'lacustrine_offshore',
    'Mn': 'marine_nearshore', 'Mo': 'marine_offshore', 'O': 'organic', 'R': 'bedrock',
    'Tb': 'till_blanket', 'Th': 'hummocky_till', 'Tm': 'moraine_complex', 'Tv': 'till_veneer',
    'V': 'quaternary_volcanic', 'W': 'regolith', 'Wv': 'regolith_veneer',
}
# compil_geologic_map_en.qml: value 26 has no legend entry or raster support.
_LITHOLOGY = {
    1: 'mixed_volcanic', 2: 'alkalic_volcanic', 3: 'felsic_volcanic', 4: 'intermediate_volcanic',
    5: 'mafic_volcanic', 6: 'unknown_intrusive', 7: 'alkalic_intrusive', 8: 'anorthosite',
    9: 'felsic_intrusive', 10: 'pegmatite', 11: 'intermediate_intrusive', 12: 'mafic_intrusive',
    13: 'ultramafic_intrusive', 14: 'amphibolite', 15: 'charnockite', 16: 'eclogite', 17: 'gneiss',
    18: 'orthogneiss', 19: 'paragneiss', 20: 'granulite', 21: 'marble', 22: 'migmatite',
    23: 'quartzite', 24: 'schist', 25: 'fault', 27: 'melange', 28: 'unconsolidated', 29: 'unknown',
    30: 'other_chemical', 31: 'carbonate', 32: 'evaporite', 33: 'mixed_siliciclastic',
    34: 'coarse_siliciclastic', 35: 'fine_siliciclastic',
}


def _class_fields(legend):
    return {f'{name}_km2': _field(f'Mapped area of {code}: {name.replace("_", " ")}.', 'km²')
            for code, name in legend.items()}


def _source(session, work, uid, url, edition, licence='ca-ogl-lgo', publisher=_GSC):
    package = canada._json(session, canada._CANADA + '/api/3/action/package_show', id=uid)['result']
    if (package['id'] != uid or package['private'] or package['state'] != 'active'
            or package['type'] != 'dataset' or package['restrictions'] != 'unrestricted'
            or package['license_id'] != licence or not any(
                r['state'] == 'active' and r['url'] == (_YK if licence == 'yk-oglyk' else url)
                for r in package['resources'])):
        raise ValueError(f'Review licence and resources for {uid}')
    path = work / url.rsplit('/', 1)[1]
    if path.exists():
        with path.open('rb') as src:
            sha = hashlib.file_digest(src, 'sha256').hexdigest()
    else:
        sha = canada._download(session, url, path)
    if licence == 'yk-oglyk':
        # GeoYukon repackages weekly. Pin the actual geometry, index, CRS,
        # encoding and attributes, excluding only the DBF version/date header.
        digest = hashlib.sha256()
        with ZipFile(path) as archive:
            for ext in ('shp', 'shx', 'prj', 'cpg', 'dbf'):
                data = archive.read('Faults.' + ext)
                digest.update(memoryview(data)[4:] if ext == 'dbf' else data)
        reviewed = digest.hexdigest()
        terms = canada._LICENCES[licence][0]
    else:
        reviewed = sha
        terms = catalog._CANADIAN_LICENCES[licence]
    if reviewed != edition:
        raise ValueError(f'Review new edition of {url}')
    return path, {
        'id': f'ckan-{uid}', 'source': f'{canada._CANADA}/en/dataset/{uid}', 'publisher': publisher,
        'region': 'Canada', 'topic': 'Geology', 'published': catalog._day(package['date_published']),
        'license': terms, 'license_url': package['license_url'],
        'methodology': f'Contains information licensed under the {terms}. {url} SHA-256 {sha}. ',
    }


def _cell(x, y, props):
    return {'id': f'ca-{int(-x)}-{int(y)}', 'west': x / 4, 'south': y / 4,
            'east': (x + 1) / 4, 'north': (y + 1) / 4, 'properties': props}


def _grid(bounds, *, projected=False):
    west, south, east, north = bounds
    if not (-142 <= west < east <= -40 and 40 <= south < north <= 85):
        raise ValueError('Unexpected Canadian map extent')
    x, y = np.mgrid[int(np.floor(west*4)):int(np.ceil(east*4)), int(np.floor(south*4)):int(np.ceil(north*4))]
    x, y = x.ravel(), y.ravel()
    w, s, e, n = x/4, y/4, (x+1)/4, (y+1)/4
    if projected:
        w, s = _EQUAL_AREA.transform(w, s)
        e, n = _EQUAL_AREA.transform(e, n)
    return x, y, shapely.box(w, s, e, n)


def _ranks(owner, codes, area, size):
    """Sparse sums avoid a national cells × hundreds of local units matrix."""
    labels, unit = np.unique(codes, return_inverse=True)
    keys, group = np.unique(owner * len(labels) + unit, return_inverse=True)
    sums = np.bincount(group, weights=area)
    cell, code = np.divmod(keys, len(labels))
    order = np.lexsort((code, -sums, cell))
    counts = np.bincount(cell, minlength=size)
    starts = counts.cumsum() - counts
    ranks = []
    for k in (0, 1):
        rows = np.flatnonzero(counts > k)
        index = order[starts[rows] + k]
        ranks.append({i: (labels[c], round(float(a), 3)) for i, c, a in zip(rows, code[index], sums[index])})
    return counts, ranks


def _polygons(path, bedrock):
    if bedrock:
        # OpenFileGDB needs the filter columns in the projection as well.
        frame = pyogrio.read_dataframe(path, layer='Roxcan', where="COUNTRY='Canada' AND DOMAIN='onshore'",
                                      columns=['COUNTRY', 'DOMAIN', 'UNIT', 'ERA', 'PERIOD', 'RXTP',
                                               'METGRADE', 'GEOLPROV'])
        if len(frame) != 12238 or not (frame.COUNTRY.eq('Canada') & frame.DOMAIN.eq('onshore')).all():
            raise ValueError('Incomplete or unexpected onshore bedrock selection')
        labels = frame.UNIT.to_numpy()
        legend = frame[['UNIT', 'PERIOD', 'RXTP']].drop_duplicates().set_index('UNIT', verify_integrity=True)
        groups = {key: frame[col].isin(values).to_numpy() for key, (col, *values) in _BEDROCK.items()}
    else:
        frame = pyogrio.read_dataframe(path, layer='geology', columns=['label'])
        labels = frame.label.to_numpy()
        if set(labels) != _COVER.keys():
            raise ValueError('Unexpected surficial map units')
        groups = {name: labels == key for key, name in _COVER.items()}
    if frame.crs.to_epsg() != 3978:
        raise ValueError('Expected Canada Atlas Lambert')
    polygons = frame.geometry.segmentize(5000).to_crs(6933).to_numpy()
    invalid = ~shapely.is_valid(polygons)
    polygons[invalid] = shapely.make_valid(polygons[invalid])
    bounds = _EQUAL_AREA.transform_bounds(*shapely.total_bounds(polygons), direction='INVERSE')
    x, y, cells = _grid(bounds, projected=True)
    cell_area = shapely.area(cells) / 1e6
    shapely.prepare(polygons)
    feature, owner = shapely.STRtree(cells).query(polygons, predicate='intersects')
    # Many cells lie entirely within a complex polygon; only overlay the edges.
    area = cell_area[owner]
    edge = ~shapely.covers(polygons[feature], cells[owner])
    area[edge] = shapely.area(shapely.intersection(polygons[feature[edge]], cells[owner[edge]])) / 1e6
    keep = area > 0
    feature, owner, area = feature[keep], owner[keep], area[keep]
    totals = np.bincount(owner, weights=area, minlength=len(cells))
    if not np.isclose(area.sum(), shapely.area(polygons).sum()/1e6, rtol=1e-7):
        raise ValueError('Polygon area lost during regional clipping')
    areas = {}
    for key, mask in groups.items():
        selected = mask[feature]
        areas[key] = np.bincount(owner[selected], weights=area[selected], minlength=len(cells))
    known = labels[feature] != 'unknown'
    counts, ranks = _ranks(owner[known], labels[feature[known]], area[known], len(cells))
    if bedrock:
        provinces = frame.GEOLPROV.str.strip().replace({'Churchill': 'Churchill Province',
                                                       'Province de Grenville': 'Grenville Province'}).to_numpy()[feature]
        named = provinces != ''
        _, province = _ranks(owner[named], provinces[named], area[named], len(cells))
    for i in np.flatnonzero(totals >= cell_area * 0.01):
        props = {'mapped_km2': round(float(totals[i]), 3), 'cell_km2': round(float(cell_area[i]), 3),
                 'unit_count': int(counts[i]), **{f'{key}_km2': round(float(v[i]), 3) for key, v in areas.items()}}
        for rank, results in zip(('dominant', 'secondary'), ranks):
            code, km2 = results.get(i, (None, None))
            props[f'{rank}_unit'], props[f'{rank}_km2'] = code, km2
            if bedrock:
                props[f'{rank}_period'] = legend.at[code, 'PERIOD'] if code else None
                props[f'{rank}_rock'] = legend.at[code, 'RXTP'] if code else None
        if bedrock:
            props['province'], props['province_km2'] = province[0].get(i, (None, None))
        yield _cell(x[i], y[i], props)


def _lithology(path):
    # Project only valid centres. Lambert conformal area distortion depends on
    # latitude alone; interpolate its inverse rather than assuming 0.04 km².
    west, south, east, north = -142, 40, -40, 85
    height = (north - south) * 4
    x, y, cells = _grid((west, south, east, north), projected=True)
    cell_area = shapely.area(cells) / 1e6
    areas = np.zeros((len(x), 36))
    counts = np.zeros(len(x), dtype=np.int64)
    with rasterio.Env(GDAL_CACHEMAX=32*1024**2), rasterio.open(path) as src:
        if src.crs.to_epsg() != 3978 or src.nodata != 0 or src.res != (200, 200) or src.count != 1:
            raise ValueError('Unrecognized CGMC lithology grid')
        latitudes = np.linspace(40, 85, 4501)
        scale = Proj(src.crs).get_factors(np.full_like(latitudes, -95), latitudes).areal_scale
        weights = 0.04 / scale
        to_geo = Transformer.from_crs(src.crs, 4326, always_xy=True)
        for start in range(0, src.height, 128):
            block = src.read(1, window=((start, start + 128), (0, src.width)))
            row, col = np.nonzero(block)
            code = block[row, col]
            u, v = src.transform * (col + 0.5, row + start + 0.5)
            lon, lat = to_geo.transform(u, v)
            if np.any(lon < west) or np.any(lon >= east) or np.any(lat < south) or np.any(lat >= north):
                raise ValueError('CGMC data outside the Canadian grid')
            owner = (np.floor(lon*4).astype(int) - west*4)*height + np.floor(lat*4).astype(int) - south*4
            counts += np.bincount(owner, minlength=len(x))
            np.add.at(areas, (owner, code), np.interp(lat, latitudes, weights))
    if areas[:, 26].any() or counts.sum() != 238015113:
        raise ValueError('Incomplete or unrecognized CGMC class coverage')
    totals = areas.sum(axis=1)
    for i in np.flatnonzero(totals >= cell_area * 0.01):
        values = areas[i]
        props = {'mapped_km2': round(float(totals[i]), 3), 'cell_km2': round(float(cell_area[i]), 3),
                 'pixels': int(counts[i]), **{f'{name}_km2': round(float(values[k]), 3) for k, name in _LITHOLOGY.items()}}
        ranked = sorted((k for k in _LITHOLOGY if k != 29 and values[k]), key=lambda k: -values[k])
        props['unit_count'] = len(ranked)
        for j, rank in enumerate(('dominant', 'secondary')):
            code = ranked[j] if j < len(ranked) else None
            props[f'{rank}_unit'] = code
            props[f'{rank}_lithology'] = _LITHOLOGY[code].replace('_', ' ') if code else None
            props[f'{rank}_km2'] = round(float(values[code]), 3) if code else None
        yield _cell(x[i], y[i], props)


_FAULT_TYPES = {
    'thrust': ('Thrust fault', 'thrust'), 'reverse': ('Reverse fault', 'reverse'),
    'normal': ('Normal fault', 'normal'), 'extension': ('Extension fault',),
    'strike_slip': ('Strike-slip fault', 'Sinistral fault', 'Dextral fault', 'strike slip'),
    'steep': ('Steeply dipping fault', 'High-angle fault'), 'unspecified': ('Fault', 'unknown'),
}
_CONFIDENCE = ('defined', 'approximate', 'inferred', 'covered', 'unreported')


def _faults(path, yukon):
    names = ['NAME', 'REFERENCE', 'COMMENTS'] if yukon else ['fault_name']
    kind, confidence = ('TYPE', 'CONFIDENCE') if yukon else ('fault_type', 'confidence')
    frame = pyogrio.read_dataframe(path, columns=[kind, confidence, *names])
    if frame.crs.to_epsg() != (3578 if yukon else 4269):
        raise ValueError('Unexpected fault CRS')
    for name in names:
        frame = frame[~frame[name].map(canada._unsafe) & ~frame[name].str.contains(catalog._SITE, na=False)]
    lines = frame.geometry.to_crs(4326)
    x, y, cells = _grid(lines.total_bounds)
    feature, owner = shapely.STRtree(cells).query(lines.to_numpy(), predicate='intersects')
    parts = shapely.intersection(lines.to_numpy()[feature], cells[owner])
    km = np.fromiter((_GEOD.geometry_length(part) / 1000 for part in parts), float, count=len(parts))
    total = np.bincount(owner, weights=km, minlength=len(cells))
    breakdown = {key: frame[kind].isin(values) for key, values in _FAULT_TYPES.items()}
    reported = frame[confidence].fillna('unreported')
    breakdown.update({key: reported == key for key in _CONFIDENCE})
    lengths = {}
    for key, mask in breakdown.items():
        keep = mask.to_numpy()[feature]
        lengths[key] = np.bincount(owner[keep], weights=km[keep], minlength=len(cells))
    for keys in (_FAULT_TYPES, _CONFIDENCE):
        if not np.allclose(total, sum(lengths[k] for k in keys)):
            raise ValueError('Unrecognized fault classification')
    for i in np.flatnonzero(total >= 0.001):
        yield _cell(x[i], y[i], {'fault_km': round(float(total[i]), 3),
                                **{f'{k}_km': round(float(v[i]), 3) for k, v in lengths.items()}})


def build(work: Path):
    with requests.Session() as session:
        path, meta = _source(session, work, '4c9f59d6-667f-8285-a75d-25ac73d61e9b',
                             _BASE + 'bedrock_geology_geologie_du_socle/geological_map_canada_wheeler.gdb.zip',
                             '44aa20d1eb9cf0acd44c0681a241341f22d58be4986e94f12198dd24d15591a1')
        yield {**meta, 'title': 'Geological map of Canada, 1:5 000 000',
               'description': 'Onshore bedrock units, geological provinces, mapped age ranges, rock types and '
                              'metamorphic grades. This historical national map depicts interpreted geology, not exposure.',
               'methodology': meta['methodology'] + 'Wheeler et al. (1996), doi:10.4095/208175. Roxcan polygons '
                              'with COUNTRY Canada and DOMAIN onshore; exclude ice and offshore. ' + _POLYGON_METHOD +
                              _AREA_METHOD + 'Rank UNIT except unknown. PERIOD retains the map’s historical age '
                              'terminology, not measured dates. Archean and Proterozoic are subsets of Precambrian; '
                              'omit ranges crossing those boundaries from both subsets. Grade labels overlap rock '
                              'and age classes; unlabelled grade is not evidence of no metamorphism. Rank GEOLPROV '
                              'separately, merging Churchill and Grenville spelling variants and ignoring blanks.',
               'fields': {**_AREA_FIELDS,
                          'province': _field('Largest named geological province or orogen by area.'),
                          'province_km2': _field('Summed area of that geological province.', 'km²'),
                          **{f'{rank}_{key}': _field(f'{label} of the {rank} map unit.')
                             for rank in ('dominant', 'secondary')
                             for key, label in [('period', 'PERIOD age label'), ('rock', 'RXTP rock class')]},
                          **{f'{key}_km2': _field(f'Area with {col} equal to {" or ".join(values)}.', 'km²')
                             for key, (col, *values) in _BEDROCK.items()}}, 'rows': _polygons(path, True)}

        path, meta = _source(session, work, '317ebf06-e053-b10f-6092-bfe0c1af8703',
                             _BASE + 'surficial_geology_geologie_de_surface/gsc_surficial_geology.gdb.zip',
                             'd5f72006deb3334db9a1c942008cc17cc5aac11a86fa8335d716b2fed3d0378e')
        yield {**meta, 'title': 'Surficial geology map of Canada, 1:5 000 000',
               'description': 'Canadian glacial, weathered, fluvial and marine cover units. Compare till blankets, '
                              'veneers, outwash and bedrock-dominated terrain before interpreting regional geochemistry.',
               'methodology': meta['methodology'] + 'Geological Survey of Canada (2014), doi:10.4095/295462. '
                              'Conversion of Fulton (1995) with additional legacy mapping. Use geology layer label, '
                              'including mapped ice and submerged units retained in the digital data. Offshore and '
                              'nearshore denote depositional settings, not necessarily modern shorelines. R denotes '
                              'abundant outcrop (>75%); Tv is thin discontinuous till, Tb thick continuous till. '
                              'Not measured exposure or cover thickness. ' + _POLYGON_METHOD + _AREA_METHOD,
               'fields': {**_AREA_FIELDS, **_class_fields(_COVER)}, 'rows': _polygons(path, False)}

        for yukon in (False, True):
            if yukon:
                path, meta = _source(session, work, '0168e681-61f1-4a7d-8a3c-a076a093605b', _YK + 'Faults.shp.zip',
                                     '9afd6c787eac9fcdec3381b48dcdb99676ab017ac24f5e02f65082825a71954d',
                                     'yk-oglyk', 'Yukon Geological Survey, Government of Yukon')
                title = 'Yukon bedrock geology map – faults'
                origin = 'GeoYukon Faults layer, including traces extending beyond jurisdiction boundaries. '
            else:
                path, meta = _source(session, work, _BC, f'https://catalogue.data.gov.bc.ca/dataset/{_BC}/resource/'
                                     '7bd13434-31dd-405f-9e21-c7b2f2e01fc3/download/geologyfaults2018.zip',
                                     '6ba6f46e160c76e2466b12c3de5dbcc16c8dba80b344495653f47b7d0b7b5952',
                                     'bc-oglbc', 'British Columbia Geological Survey')
                title = 'British Columbia Digital Geology – faults'
                origin = 'Geology Faults 2018 archive (BC_faults_ll83), compilation scales 1:50,000 to 1:250,000. '
            yield {**meta, 'title': title,
                   'description': 'Mapped fault trace lengths by structural type and confidence. These are regional '
                                  'line summaries, not fault counts, current activity, hazard or mineralization estimates.',
                   'methodology': meta['methodology'] + origin + 'Publication date refers to the catalogue dataset, '
                                  'not the archive update. Omit screened names, notes and references. Clip traces to '
                                  '0.25° WGS 84 cells; sum GRS80 geodesic lengths. Retain cells with at least 1 m '
                                  'of traces. Type and confidence partition the same total separately. Strike-slip '
                                  'includes dextral and sinistral; steep includes high-angle. Mapping detail varies; '
                                  'a zero or missing cell does not prove absence. Do not add overlapping surveys.',
                   'fields': {'fault_km': _field('Total clipped length of retained fault traces.', 'km'),
                              **{f'{key}_km': _field(f'Length mapped as {" or ".join(values)}.', 'km')
                                 for key, values in _FAULT_TYPES.items()},
                              **{f'{key}_km': _field(f'Trace length with confidence {key}.', 'km')
                                 for key in _CONFIDENCE}}, 'rows': _faults(path, yukon)}

        path, meta = _source(session, work, 'd4f80bd3-17e3-a7e8-4bfe-d22a430678d5',
                             _CGMC + '2024_CGMC_Lithology_EPSG3978.tif',
                             '45b24a593977b550d2cc445cbb9ac0027df24a8ec676e29e635458c17fa6ca86')
        yield {**meta, 'title': 'Canada Geological Map Compilation',
               'description': 'Preferred 200 m lithology raster summarized by mapped area, including volcanic, '
                              'intrusive, metamorphic and sedimentary classes. Not independent of older national maps.',
               'methodology': meta['methodology'] + 'Lawley et al. (2024), doi:10.4095/pf995j5tgu. Critical Mineral '
                              'Geoscience and Data initiative, with provincial, territorial and other survey maps and '
                              'Orix Geoscience. Source scales 1:30,000–1:5,000,000 (1996–2023); interpretations and '
                              'reliability vary, with possible boundary artifacts. Use the preferred raster, not '
                              'overlapping polygons. Assign nonzero pixel centres to WGS 84 cells (west/south '
                              'inclusive). Estimate pixel area as 0.04 km² divided by EPSG:3978 areal scale, '
                              'interpolating inverse scale at 0.01° latitude intervals. Edge pixels can cause small '
                              'coverage excesses. Use compil_geologic_map_en.qml classes; exclude 29 (unknown) from '
                              'ranks. Class 25 is mapped area, not trace length. ' + _AREA_METHOD,
               'fields': {**_AREA_FIELDS, 'pixels': _field('Nonzero raster pixels, including unknown.', 'pixels'),
                          'dominant_lithology': _field('Name of the largest ranked lithology class.'),
                          'secondary_lithology': _field('Name of the second largest ranked lithology class.'),
                          **_class_fields(_LITHOLOGY)}, 'rows': _lithology(path)}
