"""African geological maps: continental units and provinces, Reclus and Afar."""
import hashlib
from math import ceil, floor
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pyogrio
from pyproj import Geod, Transformer
import requests
import shapely

from ingest.sources.catalog import _OMIT


_EQUAL_AREA = Transformer.from_crs(4326, 6933, always_xy=True)
_GEOD = Geod(ellps='WGS84')
_SCIENCEBASE = 'https://www.sciencebase.gov/catalog/file/get/'
_CC_BY = 'https://creativecommons.org/licenses/by/4.0/'
_RECLUS = 'https://download.pangaea.de/dataset/937401/files/Reclus_East_Africa_DataSet_S1.zip'
_AFAR = 'https://zenodo.org/api/records/7410073/files/Shapefiles.zip/content'
_METHOD = (
    'Survey 28 clipped mapped features to 0.25° WGS 84 cells. Densify polygon edges to at most 0.02°, '
    'project to equal-area EPSG:6933, repair invalid rings and sum clipped areas. Omit cells with less '
    'than 1% primary map support. Dominance uses summed area, ties in label or code order. '
    'Zeros mean no matching mapped evidence, not geological absence. Cell bounds are not feature boundaries. '
)
_LINES = 'Lengths sum WGS 84 geodesic segments after clipping traces in longitude and latitude. '
_USGS = (
    'Map services and data are available from the Maps showing geology, oil and gas fields and geological '
    'provinces of Africa dataset provided by the U.S. Geological Survey via https://doi.org/10.3133/ofr97470A. '
    'Persits et al., USGS Open-File Report 97-470-A, version 2.0. Publication date refers to the ScienceBase '
    'posting, not the age of the mapping. Only the separate USGS polygon release is used, not the proprietary '
    'basemap or any field locations. '
)


def _archive(work, name, url, expected):
    path = work / (name + '.zip')
    if not path.exists():
        with requests.get(url, stream=True, timeout=(20, 120)) as response:
            response.raise_for_status()
            with path.open('wb') as target:
                for block in response.iter_content(1024 * 1024):
                    target.write(block)
    # ScienceBase builds a new ZIP wrapper per request. Pin the actual shapefile.
    if url.startswith(_SCIENCEBASE):
        digest = hashlib.sha256()
        with ZipFile(path) as archive:
            for ext in ('dbf', 'prj', 'shp', 'shx'):
                with archive.open(f'{name}/{name}.{ext}') as source:
                    while block := source.read(1024 * 1024):
                        digest.update(block)
    else:
        with path.open('rb') as source:
            digest = hashlib.file_digest(source, 'sha256')
    if digest.hexdigest() != expected:
        raise ValueError(f'Unreviewed geological map edition: {name}')
    return f'/vsizip/{path.resolve()}/'


def _layer(prefix, name, columns=None):
    frame = pyogrio.read_dataframe(prefix + name + '.shp', columns=columns)
    if frame.crs.to_epsg() != 4326 or frame.geometry.isna().any() or frame.is_empty.any():
        raise ValueError(f'Invalid African map geometry: {name}')
    # Check narratives and references as well as the fields used in the summaries.
    if columns is None:
        text = frame.select_dtypes('object').fillna('').agg(' '.join, axis=1)
        frame = frame.loc[~text.str.contains(_OMIT)]
    return frame


def _project(geometry):
    return shapely.transform(geometry, _EQUAL_AREA.transform, interleaved=False)


def _cut(shapes, cells):
    feature, cell = shapely.STRtree(cells).query(shapes, predicate='intersects')
    return feature, cell, shapely.intersection(shapes[feature], cells[cell])


class _Grid:
    def __init__(self, frame):
        w, s, e, n = frame.total_bounds
        x = np.arange(floor(w * 4), ceil(e * 4)) / 4
        y = np.arange(floor(s * 4), ceil(n * 4)) / 4
        self.x, self.y = np.repeat(x, len(y)), np.tile(y, len(x))
        self.boxes = shapely.box(self.x, self.y, self.x + 0.25, self.y + 0.25)
        self.projected = _project(self.boxes)
        self.area = shapely.area(self.projected) / 1e6
        self.fields, self.values = {}, {}
        self.add('cell_km2', self.area, 'Entire regional cell including any unmapped areas.')

    def add(self, name, values, description, unit='km²'):
        self.fields[name] = {'description': description, 'unit': unit}
        self.values[name] = values.round(3) if values.dtype.kind == 'f' else values

    def rows(self, primary):
        for i in np.flatnonzero(primary >= self.area * 0.01):
            x, y = float(self.x[i]), float(self.y[i])
            props = {k: v.item(i) for k, v in self.values.items()}
            yield {'id': f'af-{int(4 * (180 + x))}-{int(4 * (90 + y))}', 'west': x, 'south': y,
                   'east': x + 0.25, 'north': y + 0.25, 'properties': props}


class _Support:
    """Sparse feature-to-cell contributions; keep source indices through subdivision."""
    def __init__(self, grid, frame, *, lines=False):
        self.size = len(grid.boxes)
        geometry = frame.geometry.to_numpy()
        if lines:
            feature, cell, parts = _cut(geometry, grid.boxes)
            weights = np.fromiter((_GEOD.geometry_length(g) / 1000 for g in parts), float, count=len(parts))
        else:
            geometry = _project(shapely.segmentize(geometry, 0.02))
            bad = ~shapely.is_valid(geometry)
            geometry[bad] = shapely.make_valid(geometry[bad], method='structure', keep_collapsed=False)
            # Subdivide continental polygons first, rather than repeatedly intersecting
            # hundreds of thousands of distant vertices with each small cell.
            if shapely.get_num_coordinates(geometry).max() > 5000:
                x, y = np.meshgrid(np.arange(floor(grid.x.min()), grid.x.max() + 0.25, 2),
                                   np.arange(floor(grid.y.min()), grid.y.max() + 0.25, 2))
                tiles = _project(shapely.box(x, y, x + 2, y + 2).ravel())
                source, _, pieces = _cut(geometry, tiles)
                tile, cell, parts = _cut(pieces, grid.projected)
                feature = source[tile]
            else:
                feature, cell, parts = _cut(geometry, grid.projected)
            weights = shapely.area(parts) / 1e6
            if not np.isclose(weights.sum(), shapely.area(geometry).sum() / 1e6, rtol=1e-8):
                raise ValueError('Clipped areas do not conserve source polygon support')
        positive = weights > 0
        self.feature, self.cell, self.weights = feature[positive], cell[positive], weights[positive]
        self.total = np.bincount(self.cell, self.weights, minlength=self.size)

    def sum(self, mask):
        hits = np.asarray(mask)[self.feature]
        return np.bincount(self.cell[hits], self.weights[hits], minlength=self.size)

    def leading(self, codes):
        labels, index = np.unique(codes, return_inverse=True)
        areas = np.bincount(self.cell * len(labels) + index[self.feature], self.weights,
                            minlength=self.size * len(labels)).reshape(self.size, len(labels))
        first = labels[areas.argmax(axis=1)].astype(object)
        first[self.total == 0] = None
        return first, areas.max(axis=1), np.count_nonzero(areas, axis=1)


# ScienceBase FGDC age legend. The .dbf uses lowercase l for Lower Jurassic
# and Lower Cretaceous. The map's broad and cross-era units are not dated samples.
_GLG = {
    'Q': 'Quaternary undivided', 'Qe': 'Holocene', 'Qp': 'Pleistocene', 'QT': 'Cenozoic', 'T': 'Tertiary',
    'Mz': 'Mesozoic', 'TK': 'Tertiary–Cretaceous', 'K': 'Cretaceous', 'Kl': 'Lower Cretaceous',
    'KJ': 'Cretaceous–Jurassic', 'J': 'Jurassic', 'Jl': 'Lower Jurassic', 'JTr': 'Jurassic–Triassic',
    'Tr': 'Triassic', 'Trl': 'Lower Triassic', 'MzPz': 'Mesozoic–Paleozoic', 'KC': 'Cretaceous–Carboniferous',
    'JC': 'Jurassic–Carboniferous', 'Pz': 'Paleozoic', 'P': 'Permian', 'TrP': 'Triassic–Permian',
    'PC': 'Permian–Carboniferous', 'C': 'Carboniferous', 'CD': 'Carboniferous–Devonian', 'D': 'Devonian',
    'Du': 'Upper/Middle Devonian', 'DS': 'Devonian–Silurian', 'S': 'Silurian', 'SO': 'Silurian–Ordovician',
    'O': 'Ordovician', 'OCm': 'Ordovician–Cambrian', 'Cm': 'Cambrian', 'pCm': 'Precambrian',
    'PzpC': 'Paleozoic–Precambrian', 'Qv': 'Quaternary igneous', 'Ti': 'Tertiary igneous',
    'Mi': 'Mesozoic igneous', 'MiPi': 'Mesozoic–Paleozoic igneous', 'Pi': 'Paleozoic igneous',
    'Kimb': 'Kimberlites', 'S_d': 'Salt domes',
}
_AGES = {
    'precambrian': 'pCm', 'paleozoic': 'Pz P PC C CD D Du DS S SO O OCm Cm Pi',
    'mesozoic': 'Mz K Kl KJ J Jl JTr Tr Trl Mi', 'cenozoic': 'Q Qe Qp QT T Qv Ti',
    'cross_era': 'TK MzPz KC JC TrP PzpC MiPi', 'age_unspecified': 'Kimb S_d',
}


def _continental(work, surface):
    if surface:
        name, item, doi = 'geo7_2ag', '60d0ff26d34e86b938aab404', 'P9RGTRMC'
        digest = 'b404b4ba100deb5aeae159083d517ac5394c6fd6cc8078aa1fa68b350551024d'
        title = 'Surficial geology of Africa — mapped ages and rock units'
        description = ('Continental age and igneous-unit areas at 1:5,000,000, including Madagascar and '
                       'nearby islands. Surficial units can conceal older bedrock.')
        method = ('USGS, June 2002, digitized from the 1990 CGMW map; estimated average positional accuracy '
                  'about 1 km. Exclude SEA, H2O and oth (outside Africa). Interpret GLG with the release legend '
                  '(Jl = Lower Jurassic). Keep historical terminology, mixed intervals and undated rock types; '
                  'do not assign numeric ages. Age categories partition mapped area; igneous area overlaps them. ')
    else:
        name, item, doi = 'prv7_2ag', '60d0ff40d34e86b938aab435', 'P9IFZKJW'
        digest = '4bfc14a0353fc2211a322a9a0e49b18d5f011e13ebc53521e405c2e65b2817f5'
        title = 'Geologic provinces of Africa, 2000 — basins, shields and belts'
        description = ('USGS province footprints onshore and offshore. These broad regions reflect shared '
                       'geologic history or structure and may include several related basins.')
        method = ('Osmonson, Persits, Steinshouer and Klett, 1997; World Petroleum Assessment 2000, '
                  '2002 compilation. Approximate mean scale 1:5,000,000; heterogeneous sources lack uniform '
                  'positional control. Assessment boundaries may reflect bathymetry or mapping conventions, '
                  'not physical contacts. Retain historical names, not resource estimates. ')
    prefix = _archive(work, name, _SCIENCEBASE + item, digest)
    frame = _layer(prefix, f'{name}/{name}', ['GLG'] if surface else ['CODE', 'NAME'])
    if surface:
        frame = frame[~frame.GLG.isin(['SEA', 'H2O', 'oth'])]
        labels, codes = _GLG, frame.GLG
    else:
        labels, codes = dict(zip(frame.CODE, frame.NAME)), frame.CODE
    grid = _Grid(frame)
    support = _Support(grid, frame)
    code, area, count = support.leading(codes)
    grid.add('mapped_km2', support.total, 'Summed area of map polygons retained in the cell.')
    grid.add('unit_count', count, 'Distinct mapped codes contributing positive area.', 'units')
    grid.add('dominant_code', code, 'Code with the largest total area.', None)
    grid.add('dominant_unit', np.array([labels.get(c) for c in code]), 'Legend label for the largest code.', None)
    grid.add('dominant_km2', area, 'Area of the dominant code.')
    if surface:
        if set(codes) != _GLG.keys():
            raise ValueError('Unrecognized USGS African geology legend')
        for key, symbols in _AGES.items():
            grid.add(f'{key}_km2', support.sum(codes.isin(symbols.split())), f'Area mapped as GLG codes: {symbols}.')
        grid.add('igneous_km2', support.sum(codes.isin(['Qv', 'Ti', 'Mi', 'MiPi', 'Pi', 'Kimb'])),
                 'Explicit igneous classes, including kimberlites; other units may also contain igneous rocks.')
    return {
        'id': 'doi-10-5066-' + doi.lower(), 'title': title, 'description': description,
        'publisher': 'U.S. Geological Survey', 'region': 'Africa', 'topic': 'Geology',
        'source': 'https://doi.org/10.5066/' + doi, 'published': '2021-06-21',
        'license': 'Public domain (USGS)',
        'license_url': 'https://www.arcgis.com/home/item.html?id=dba56bda419641ac8a8b67eafd295225',
        'methodology': _USGS + method + _METHOD + f'{name} SHA-256 (DBF, PRJ, SHP, SHX concatenated): {digest}.',
        'fields': grid.fields, 'rows': grid.rows(support.total),
    }


def _reclus(work):
    digest = 'c1ce9d0ef659d27690a5e15e0b7a4d72c55276f292b0d782df1e62bbe5486ace'
    prefix = _archive(work, 'reclus', _RECLUS, digest) + 'Reclus_East_Africa_DataSet_S1/Reclus2021_'

    def layer(name):
        return _layer(prefix, name + '_EAfrica')

    crust = layer('Crustal_Facies')
    grid = _Grid(crust)
    facies = _Support(grid, crust)
    dynamics = layer('Geodynamics')
    for label, frame, support in [('crust', crust, facies), ('geodynamics', dynamics, _Support(grid, dynamics))]:
        code, area, _ = support.leading(frame.DESCRIPT)
        grid.add(f'{label}_km2', support.total, f'Gross polygon support for the {label} layer.')
        grid.add(f'{label}_class', code, f'Largest {label} class (DESCRIPT); null if unmapped.', None)
        grid.add(f'{label}_class_km2', area, 'Gross area attributed to that leading class.')
        grid.add(f'{label}_revision_km2', support.sum(frame.MAP_CONFID.str.startswith(('0', '1', '2'), na=False)),
                 'Area with mapping confidence 0–2: testing required or changes expected; excludes ungraded units.')

    igneous = layer('Igneous_Features')
    rocks = _Support(grid, igneous)
    grid.add('igneous_km2', rocks.total, 'Mapped intrusive and extrusive polygons including subcrop.')
    grid.add('intrusive_km2', rocks.sum(igneous.DESCRIPT == 'Intrusive feature'), 'Intrusive subset of igneous area.')
    grid.add('lithology_km2', rocks.sum(igneous.LITH_DESC.notna()), 'Igneous area with a lithology description.')
    grid.add('basalt_km2', rocks.sum(igneous.LITH_DESC.str.startswith('Basalt', na=False)),
             'Basalt including inferred, outcrop and subcrop classes.')
    grid.add('first_activity_km2', rocks.sum(igneous.FA_ACT_MA > 0), 'Igneous area with positive first-activity age.')
    grid.add('pre_cenozoic_km2', rocks.sum(igneous.FA_ACT_MA > 66),
             'Igneous area with first activity older than 66 Ma; not necessarily the age of all rocks present.')
    dykes = _Support(grid, layer('Igneous_Features_lines'), lines=True)
    grid.add('dyke_km', dykes.total, 'Mapped igneous dyke traces.', 'km')
    structures = layer('Structural_Elements')
    traces = _Support(grid, structures, lines=True)
    faults = structures.DESCRIPT.str.contains('fault', case=False)
    grid.add('fault_km', traces.sum(faults), 'All traces described as faults, including inferred faults.', 'km')
    grid.add('normal_fault_km', traces.sum(structures.DESCRIPT.str.startswith('Normal Fault')),
             'Normal fault subset.', 'km')
    grid.add('inferred_fault_km', traces.sum(faults & structures.DESCRIPT.str.contains('Inferred')),
             'Explicitly inferred fault subset.', 'km')
    grid.add('fold_km', traces.sum(structures.TYPE == 'Fold'), 'Mapped fold traces.', 'km')
    grid.add('fracture_zone_km', traces.sum(structures.DESCRIPT.str.contains('Fracture Zone')),
             'Fracture zone traces, separate from faults.', 'km')
    return {
        'id': 'doi-10-1594-pangaea-937401', 'title': 'Reclus Tectonics Databases: East Africa',
        'description': ('Crustal facies, geodynamic history, igneous rocks, faults, folds and dykes across '
                        'the East African margin and hinterland, including offshore interpretations.'),
        'publisher': 'PANGAEA', 'region': 'East Africa', 'topic': 'Geology',
        'source': 'https://doi.org/10.1594/PANGAEA.937401', 'published': '2021-10-15',
        'license': 'CC BY 4.0', 'license_url': _CC_BY,
        'methodology': (
            'Markwick, Paul J; Paton, Douglas A (2021): Reclus Tectonics Databases: East Africa [dataset]. '
            'PANGAEA, https://doi.org/10.1594/PANGAEA.937401. See Markwick, Paton and Mortimer (2021), '
            'https://doi.org/10.1029/2021GC009897. Interpretations from 2017–2021, not a uniform survey. '
            'Reported compilation scales range from 1:250,000 to 1:2,000,000 for crustal facies, 1:50,000 '
            'to 1:10,000,000 for geodynamics, 1:50,000 to 1:2,000,000 for igneous polygons, 1:100,000 to '
            '1:500,000 for dykes and 1:100,000 to 1:10,000,000 for structures; zero means unspecified. '
            'Screen out features with sensitive terms in source attributes. Use crustal facies as primary '
            'support. Layers are independent and include overlaps: gross areas can exceed cell area. '
            'Geodynamics describes the last interpreted process; activity labels are not hazard assessments. '
            'Use only positive FA_ACT_MA values; zero is ambiguous. Faults use DESCRIPT, including those '
            'with missing TYPE. ' + _METHOD + _LINES + f'Archive SHA-256: {digest}.'
        ),
        'fields': grid.fields, 'rows': grid.rows(facies.total),
    }


def _afar(work):
    digest = 'f174ce9ec48a2773ae3cc505671ccdbae52a78e92664001c773a7a182eb7ab7c'
    prefix = _archive(work, 'afar', _AFAR, digest) + 'Shapefiles/Geol_'
    geology = _layer(prefix, 'Afar_Lithology')
    bounds = shapely.box(*geology.total_bounds)
    geology = geology[~geology.Litho_V2.isin(['Arabia', 'Transp'])]
    grid = _Grid(geology)
    units = _Support(grid, geology)
    code, area, count = units.leading(geology.Litho_V2)
    grid.add('mapped_km2', units.total, 'Gross mapped lithological area, including uncertain assignments.')
    grid.add('unit_count', count, 'Distinct Litho_V2 codes, including uncertain variants.', 'units')
    grid.add('dominant_code', code, 'Largest Litho_V2 code; question marks retained.', None)
    grid.add('dominant_km2', area, 'Area assigned to the leading code.')
    grid.add('uncertain_km2', units.sum(geology.Litho_V2.str.endswith('?')), 'Area explicitly flagged with a question mark.')
    symbol = geology.Litho_V2.str.rstrip('?')
    for key, suffix in [('volcanic', 'v'), ('sedimentary', 's'), ('intrusive', 'i'), ('basement', 'B')]:
        grid.add(f'{key}_km2', units.sum(symbol.str.endswith(suffix)),
                 f'Area of {key} units (suffix {suffix}); includes uncertain assignments.')
    grid.add('quaternary_volcanic_km2', units.sum(geology.Litho_smpl == 'Qv'),
             'Quaternary volcanic subset from simplified class Qv.')
    for name, key, description in [('Afar_Faults', 'fault', 'Faults'), ('Afar_Dykes', 'dyke', 'Dykes'),
                                   ('Basement_lineament', 'basement_lineament', 'Basement lineaments')]:
        traces = _layer(prefix, name)
        traces.geometry = shapely.intersection(traces.geometry.to_numpy(), bounds)
        grid.add(f'{key}_km', _Support(grid, traces, lines=True).total, description + ' within map bounds.', 'km')
    return {
        'id': 'doi-10-5281-zenodo-7410073', 'title': 'Geological map of the Afar Depression',
        'description': ('Regional 1:1,000,000 geological mapping in the Horn of Africa: volcanic, sedimentary, '
                        'intrusive and basement units, faults, dykes and basement lineaments.'),
        'publisher': 'Zenodo', 'region': 'East Africa', 'topic': 'Geology',
        'source': 'https://doi.org/10.5281/zenodo.7410073', 'published': '2022-11-23',
        'license': 'CC BY 4.0', 'license_url': _CC_BY,
        'methodology': (
            'Rime, V., Foubert, A., Atnafu, B. & Kidane, T. (2022), Geological map of the Afar Depression. '
            'Zenodo, https://doi.org/10.5281/zenodo.7351643, version 1.01. See Rime, Foubert, Ruch & Kidane '
            '(2023), https://doi.org/10.1016/j.earscirev.2023.104519. Use the main Geol_Afar_Lithology '
            'layer, excluding Arabia and Transp; do not add overlapping cover or subsurface layers or dating '
            'points. Small polygon overlaps count in gross areas. Trim traces to the lithology map extent. '
            'Uncertainty varies from low to very high (Reliability_geol_map.pdf); even unflagged units may '
            'reflect extrapolation or conflicting ages. ' + _METHOD + _LINES + f'Shapefiles.zip SHA-256: {digest}.'
        ),
        'fields': grid.fields, 'rows': grid.rows(units.total),
    }


def build(work: Path):
    yield _continental(work, surface=True)
    yield _continental(work, surface=False)
    yield _reclus(work)
    yield _afar(work)
