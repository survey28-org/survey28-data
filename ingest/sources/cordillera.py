"""Regional geological evidence from SEGEMAR, SGC and USGS map databases.

One product per compilation, not per country, layer, legend entry or map tile.
Keep the complete unit mix and trace classifications, not just the largest unit.
Reject changed editions, inappropriate projections, missing legends, dropped
features and clipping errors. Never ingest point observations or field locations.
"""
from collections import defaultdict
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from zipfile import ZipFile

import numpy as np
import pyogrio
from pyproj import CRS, Geod, Transformer
import requests
import shapely


_SIGAM = 'https://sigam.segemar.gov.ar/geonetwork39/srv/api/records/'
_WFS = 'https://sigam.segemar.gov.ar/geoserver217/wfs'
_SCIENCEBASE = 'https://www.sciencebase.gov/catalog/item/'
_USGS = 'U.S. Geological Survey'
_BY = ('Creative Commons Attribution 4.0 International', 'https://creativecommons.org/licenses/by/4.0/')
_EXTENSIONS = ('.dbf', '.prj', '.shp', '.shx')
_GEOD = Geod(ellps='WGS84')
_EQUAL_AREA = Transformer.from_crs(4326, 6933, always_xy=True)
_LAMBERT = CRS.from_proj4('+proj=lcc +lat_0=17.5 +lon_0=-73.5 +lat_1=17.5 +lat_2=22.5 '
                          '+x_0=500000 +y_0=500000 +datum=WGS84 +units=m')


class _Map(NamedTuple):
    slug: str
    region: str
    title: str
    credit: str
    units: str
    source: str
    lines: str | None
    companion: str | None
    sha: str


# GeoNetwork records for the actual WFS products. The source maps can postdate
# the creation of the service record; do not use that timestamp as a map date.
_MAPS = (
    _Map('south-america-metallogenic', 'South America',
         'South America, 1:5,000,000 — tectonostratigraphic units and fault network',
         'Zappettini (2007), Mapa Metalogenético de América del Sur, Anales XLIV–XLV. SEGEMAR, CGMW, '
         'UNESCO and ASGMI. Only the geological framework. Faults concentrate in the west. Q retains '
         'its age without an inferred tectonic class; AMCE has neither class nor age in this service.',
         'e5M.AMS.UTect', '2be64c22939978456a8e266b33b445f310140da7',
         'e5M.AMS.Fallas', 'f3efb3d19d982110da52618b1686f9d216334c08',
         '3153c801a8b55ada617db96a6d4ff54ddfa451c662f5fbba96047e47810d5f68'),
    _Map('argentina-geotectonic', 'Argentina', 'Argentina, 1:2,500,000 — geotectonic framework',
         'Zappettini (1998), Mapa Metalogenético de la República Argentina, Anales XXXII. '
         'Geotectónico layer only; tectonic setting and orogenic cycle, not deposits.',
         'e2.5M.Geotectonico', '2ca35219129072e2854e197161dae9d5bbe575c5', None, None,
         '0b0b6b231e26ae747e3eed27d4a23299f242f50f13a40bd40a5cd63f2e2d0e9a'),
    _Map('argentina-geology', 'Argentina', 'Argentina, 1:2,500,000 — geological units and faults',
         'Lizuain Fuentes and Panza (2018), Mapa Geológico del Sector Continental e Insular Americano '
         'de la República Argentina. Regional legends can reuse a symbol with different lithologies. '
         'Laterite cover (NQLat) overlaps mapped volcanic rocks in the northeast. Both are retained; '
         'their areas are not mutually exclusive.',
         'e2.5M.UnidadesGeologicas', '9987cbd01e1bca5a6979257c7618524b5d8c5ce0',
         'e2.5M.Estructuras', 'e350c6fc247c3a84b37970c837ce737d43c984c7',
         'd3e35583b5e09399d261cd261db335f2bef1b77e872599b0efaaf348a8c0924e'),
    _Map('argentina-geological-series', 'Argentina', 'Argentina, 1:250,000 — geological sheet series',
         'Programa Nacional de Cartas Geológicas y Temáticas, Banco Nacional de Información Geológica. '
         'Partial national coverage. Retained units span 119 of 120 source sheets; fault coverage differs. '
         'Map code joins the sheet number and local cod_ulito. Use the mapped rock descriptions and ages, '
         'not unit names. Omit unnamed polygons and lines with no fault type. Seams can overlap.',
         'e250K_UnidadGeologica', 'd0d696adc2a98d06496a3e9a0c35ab00769a880f',
         'e250K.Fallas', '85f5e6142dc86b5459c5f26fd150333c25e8540b',
         'fc8f422377fa5a660c64a82f6d9249087ec26a9a17d2296a87969acc24b76642'),
    _Map('andes-northwest', 'Northwestern Argentina', 'Northern Andean border region — geology and faults',
         'Zappettini et al. (2001), Mapa Metalogénico de la Región Fronteriza entre Argentina, Bolivia, '
         'Chile y Perú, 1:1,000,000. SIGAM NOA coverage only, not the full multinational extent.',
         'e1M.NOA.Geol', '2f0fd8feb6199174b636b23af8d96268c587f597',
         'e1M.NOA.Fallas', 'd93337dca82f62f24c725b63ac1f43c4ed689247',
         '1952293c09941e64061c00da7449183afe16f7db41b75b8d3b385aa9bb2a8695'),
    _Map('andes-argentina-chile', 'Argentina–Chile border', 'Central Andes, 1:500,000 — geology and faults',
         'Programa Nacional de Cartas Geológicas y Temáticas, Banco Nacional de Información Geológica. '
         'Frontera Argentina–Chile, approximately 28–34°S. PC lacks a rock description and age. '
         'Omit untyped lines and faults marked no representada.',
         'e500K.Front.ArCh.Geol', '7be26d674991077f1a8e79fb2f3449d7bc049fac',
         'e500K.Front.ArCh.Fallas', '315c11ef1cd653cfe174ca3165279b09458cc2ed',
         '8a9cd5d6c8f8c4aa7113938c7c4e5ad05c080562a5f85ddaee4e0734fd06b68c'),
    _Map('parana-sh21', 'Paraná and Uruguay river basins',
         'Concordia–Uruguayana–Arapey, 1:1,000,000 — geological units and faults',
         'CGMW and ASGMI (2009), Mapa Geológico y de Recursos Minerales de América del Sur, SH21. '
         'SEGEMAR, CPRM and DINAMIGE. SIGAM coverage only. First listed lithotype and class; '
         'period labels as published, including historical use of Neogene.',
         'e1M.SH21.Geol', 'b75c5e757db5373fb6a0db1320dc6c968474ea9c',
         'e1M.SH21.Fallas', '829f4bdf4d91ee102c1b695a2b36454fc84ce0d2',
         '5adca257aee6890730c8b01911257a21573443d4a259506ccd7ee5f63b3f2f52'),
    _Map('south-atlantic-islands', 'Falkland Islands (Islas Malvinas)',
         'Falkland Islands (Islas Malvinas), 1:500,000 — geological units and faults',
         'Anselmi et al. (2022), Mapa Geológico de las Islas Malvinas. Names imply no position on sovereignty.',
         'e500K.IslasMalvinasGeol', '3e82b95f8dc9383bb7e8171d20e08f1ceae5096c',
         'e500K.IslasMalvinasEstruc', '654885833de26cf1c622a28b708e304fc31ba5df',
         '72aff225845e3f23f87300c26d98aba6027ee3fea19e970ffa5e1269447f8238'),
    _Map('chaco', 'Chaco, Argentina', 'Geological map of Chaco — units and faults',
         'Miró et al. (2016), Mapa Geológico de la Provincia del Chaco.',
         'e750K.ProvChacoUGeol', '5f6cf30870189cd9301d329a991747d08dfcfcfb',
         'e750K.ProvChacoEstr', '95fa4c22c8c88e5ea6f9966d0114937cfdf09748',
         '2b77106fdd8ea75b356471c6e2f05f7838e37fc67757a2cf31630cbbe53d4fcf'),
    _Map('chubut', 'Chubut, Argentina', 'Geological map of Chubut — units and faults',
         'Ardolino et al. (2022), Mapa Geológico de la Provincia del Chubut.',
         'e750K.ProvChubutGeol', '36f6770fcc65bf15bf581b1746c3d900e2d93ed5',
         'e750K.ProvChubutEstruct', '7ee8c9139f74b04774bb9e7c1258cb9c3dda4747',
         'b9246b7f84df62593dd8dcac97a55a63ed8be7a7b82c544f38c47d50a427c8ad'),
    _Map('jujuy', 'Jujuy, Argentina', 'Geological map of Jujuy — units and faults',
         'Coira, Zappettini and Ferpozzi (2008), Mapa Geológico de la Provincia de Jujuy.',
         'e750K.ProvJujuyGeol', '0bd47832377c74a62d95861da281b7cab9542fd6',
         'e750K.ProvJujuyEstruct', '781f23a04f4f6761a71063c0977c2fef8a463212',
         '7f9652fae5f9a70b5ab7e10c39bad6e3bd79199af16fa2087eacb8111df8d9f2'),
    _Map('mendoza', 'Mendoza, Argentina', 'Geological map of Mendoza — units and faults',
         'Lavandaio, Marengo and Rosas (2023), Mapa Geológico de la Provincia de Mendoza. '
         'Original citation gives 1:500,000; service labelled 1:750,000.',
         'e750K.ProvMendozaGeol', '2b8a0e8291007acff5107e99932fee521761e2b5',
         'e750K.ProvMendozaEstr', '02857901e2b1e0fbc7559254842b3ae675e0f2f0',
         'ba7ea9637f8381189b8fd7dd402134612c76b966b86808396dc7207f10e09409'),
    _Map('santa-fe', 'Santa Fe, Argentina', 'Geological map of Santa Fe — units and faults',
         'Marengo and Candiani (2016), Mapa Geológico de la Provincia de Santa Fe.',
         'e750K.ProvSantaFeGeol', '001499a21ecb4e6852c4480959b6fb4795ee5651',
         'e750K.ProvSantaFeEstr', '76c809cefc18ded1efe1d30154d701f08b704d6c',
         'a760468ef5e09a3212f87508c51666820432373ba341f46d78d40919244119de'),
    _Map('tucuman', 'Tucumán, Argentina', 'Geological map of Tucumán — units and faults',
         'Panza et al. (2017), Mapa Geológico de la Provincia de Tucumán.',
         'e750K.ProvTucumanGeol', '7da8af81c88574e6c45034e57fa5e8ae28828194',
         'e750K.ProvTucumanEstr', 'adc43675d00289a794e131e5de43b7ee42ea54ab',
         'f754ef68b6e15f5ff43f1a130a9fc7f1fbefc7eaedb64908d75018275fa1aa7a'),
)


def _fetch(path, url):
    # A pre-staged publisher file must pass the same edition check as a fresh download.
    if not path.exists():
        tmp = path.with_suffix(path.suffix + '.part')
        with requests.get(url, stream=True, timeout=(20, 120)) as r, tmp.open('wb') as dst:
            r.raise_for_status()
            for block in r.iter_content(1024 * 1024):
                dst.write(block)
        tmp.replace(path)
    return path


def _digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').digest()


def _unpack(path, target):
    # GeoServer regenerates ZIP and DBF timestamps on request. Hash the actual
    # layer contents, not the container, and never extract an untrusted path.
    sig = hashlib.sha256()
    with ZipFile(path) as z:
        stem, = [n[:-4] for n in z.namelist() if n.endswith('.shp')]
        for ext in _EXTENSIONS:
            part = hashlib.sha256()
            with z.open(stem + ext) as src, target.with_suffix(ext).open('wb') as dst:
                if ext == '.dbf':
                    dst.write(src.read(4))
                while block := src.read(1024 * 1024):
                    dst.write(block)
                    part.update(block)
            sig.update(part.digest())
    return sig.digest()


def _sciencebase(work, item, names):
    if all((work / name).exists() for name in names):
        return
    r = requests.get(_SCIENCEBASE + item, params={'format': 'json'}, timeout=(15, 60))
    r.raise_for_status()
    doc = r.json()
    urls = {f['name']: f['url'] for group in (doc, *doc.get('facets', [])) for f in group.get('files', [])}
    for name in names:
        url = urls[name]
        if not url.startswith(f'https://www.sciencebase.gov/catalog/file/get/{item}?'):
            raise ValueError(f'Unexpected USGS file location for {name}')
        _fetch(work / name, url)


class _Key(NamedTuple):
    kind: str
    map_code: str | None
    unit: str | None
    age: str | None
    classification: str | None


class _Grid:
    def __init__(self):
        self.legend = {}
        self.values = defaultdict(float)

    def _add(self, x, y, keys, measure):
        if not np.isfinite(measure).all():
            raise ValueError('Non-finite geological measurement')
        for i in np.flatnonzero(measure > 0):
            self.values[int(x[i]), int(y[i]), int(keys[i])] += float(measure[i])

    def include(self, frame, keys, *, lines=False):
        codes = np.fromiter((self.legend.setdefault(k, len(self.legend)) if k else -1 for k in keys),
                            dtype=np.int64, count=len(frame))
        selected = frame.geometry[codes >= 0]
        codes = codes[codes >= 0]
        if selected.empty:
            return
        if selected.isna().any() or selected.is_empty.any():
            raise ValueError('Missing mapped geometry')
        if selected.crs.to_epsg() != 4326:
            selected = selected.to_crs(4326)
        w, s, e, n = selected.total_bounds
        if not (-94 < w < e < -33 and -57 < s < n < 30):
            raise ValueError(f'Unexpected map extent: {w}, {s}, {e}, {n}')
        parts, owner = shapely.get_parts(selected.to_numpy(), return_index=True)
        keys = codes[owner]
        if lines:
            self._lines(parts, keys)
            return
        bad = ~shapely.is_valid(parts)
        parts[bad] = shapely.make_valid(parts[bad], method='structure', keep_collapsed=False)
        keep = ~shapely.is_empty(parts)
        # Break up the largest polygons before quarter-degree overlay. This also
        # bounds peak memory when an entire map class is a single MultiPolygon.
        if not keep.all():
            parts, keys = parts[keep], keys[keep]
        groups = shapely.get_num_coordinates(parts).cumsum() // 500000
        for ix in np.split(np.arange(len(parts)), np.flatnonzero(np.diff(groups)) + 1):
            coarse, owners, _, _ = _overlay(parts[ix], keys[ix], 2)
            pieces, labels, x, y = _overlay(coarse, owners, 0.25)
            projected = shapely.transform(pieces, _EQUAL_AREA.transform, interleaved=False)
            self._add(x, y, labels, shapely.area(projected) / 1e6)

    def _lines(self, parts, keys):
        # Split each source segment at the grid meridians and parallels. A
        # segment on a boundary belongs only to the cell to its north or east.
        coords, owner = shapely.get_coordinates(parts, return_index=True)
        start = np.flatnonzero(owner[1:] == owner[:-1])
        a, b = coords[start] * 4, coords[start + 1] * 4
        cuts = [np.arange(len(a), dtype=float)]
        for axis in (0, 1):
            lo = np.floor(np.minimum(a[:, axis], b[:, axis])) + 1
            hi = np.ceil(np.maximum(a[:, axis], b[:, axis]))
            source, offset = _expand(np.maximum(hi - lo, 0).astype(int))
            cuts.append(source + (lo[source] + offset - a[source, axis]) /
                        (b[source, axis] - a[source, axis]))
        cuts = np.unique(np.concatenate((*cuts, [len(a)])))
        ix = cuts[:-1].astype(int)
        delta = b[ix] - a[ix]
        p = a[ix] + (cuts[:-1] - ix)[:, None] * delta
        q = a[ix] + (cuts[1:] - ix)[:, None] * delta
        x, y = np.floor((p + q) / 2).astype(int).T
        _, _, length = _GEOD.inv(*(p / 4).T, *(q / 4).T)
        self._add(x, y, keys[owner[start[ix]]], length / 1000)

    def rows(self, fields):
        keys = [{f: getattr(key, f, None) for f in fields} for key in self.legend]
        for (x, y, k), value in self.values.items():
            rounded = round(value, 6)
            if not rounded:
                continue
            props = keys[k].copy()
            props['mapped_km2' if props['kind'] == 'unit' else 'trace_km'] = rounded
            yield {'id': f'g{abs(x)}-{y + 360}-{k}', 'west': x / 4, 'south': y / 4,
                   'east': (x + 1) / 4, 'north': (y + 1) / 4, 'properties': props}


def _expand(counts):
    owner = np.repeat(np.arange(len(counts)), counts)
    return owner, np.arange(len(owner)) - (np.cumsum(counts) - counts)[owner]


def _overlay(polygons, keys, width):
    bounds = shapely.bounds(polygons) / width
    left, bottom = np.floor(bounds[:, :2]).astype(int).T
    right, top = np.ceil(bounds[:, 2:]).astype(int).T
    height = top - bottom
    counts = (right - left) * height
    owner, offset = _expand(counts)
    x = left[owner] + offset // height[owner]
    y = bottom[owner] + offset % height[owner]
    pieces = polygons[owner]
    crossing = counts[owner] > 1
    w, s = x[crossing] * width, y[crossing] * width
    pieces[crossing] = shapely.intersection(pieces[crossing], shapely.box(w, s, w + width, s + width))
    keep = shapely.area(pieces) > 0
    return pieces[keep], keys[owner[keep]], x[keep], y[keep]


_METHOD = (
    'Survey 28 transformed map features to WGS 84 and clipped to 0.25° cells. Sum areas in equal-area '
    'EPSG:6933 after separating multipart polygons and repairing invalid parts. Exclude water, ice and '
    'uncoded polygons. One row per cell and distinct legend tuple; repeated bounds are intentional. '
    'Summing mapped_km2 gives gross polygon area, not land area. Overlays or sheet seams can make totals '
    'exceed cell area. Do not pool overlapping maps. Mixed units count as a whole, not as proportions of '
    'constituent rocks. Null attributes mean unavailable or inapplicable. '
    'Source wording, ages, uncertainties and DBF truncation are retained. Omit totals rounding to zero '
    'at six decimal places (km² or km). Precision is computational; '
    'use at regional scale only. Gaps are not geological absence.'
)
_LINES = (
    ' Trace rows give summed WGS 84 geodesic kilometres between clipped vertices by mapped type, including '
    'inferred or concealed features as labelled. Boundary segments go north or east. Lines need not coincide '
    'with unit coverage. Do not infer present activity or treat line density as independent of map scale.'
)
_HASH = ('Layer SHA-256 hashes the concatenated binary SHA-256 digests of DBF (excluding first four header '
         'bytes), PRJ, SHP and SHX, in that order.')


def _record(grid, identifier, region, title, publisher, source, licence, published, description, method):
    def field(text, unit=None):
        return {'description': text, 'unit': unit}

    fields = {
        'kind': field('Mapped unit or type of linear geological evidence.'),
        'map_code': field('Source map symbol or legend key. Local to this map; codes alone can be ambiguous.'),
        'unit': field('Publisher unit name or description where supplied.'),
        'age': field('Geological age or range as mapped, not a sampling or publication date.'),
        'classification': field('Source lithology, tectonic setting or trace descriptor, including qualifications.'),
        'mapped_km2': field('Sum of clipped polygon areas for this legend entry in this cell.', 'km²'),
        'trace_km': field('Sum of mapped trace lengths for this class in this cell.', 'km'),
    }
    lines = any(k.kind != 'unit' for k in grid.legend)
    if not lines:
        del fields['trace_km']
    for attr in ('unit', 'age', 'classification'):
        if not any(getattr(k, attr) for k in grid.legend):
            del fields[attr]
    if not grid.values or not any(k.kind == 'unit' for k in grid.legend):
        raise ValueError(f'Empty map: {identifier}')
    return dict(id=identifier, title=title, description=description, publisher=publisher, source=source,
                license=licence[0], license_url=licence[1], published=published, region=region, topic='Geology',
                methodology=f'{method} {_METHOD}' + (_LINES if lines else ''), fields=fields, rows=grid.rows(fields))


def _join(*parts, sep='; '):
    return sep.join(dict.fromkeys(s.strip() for s in parts if s and s.strip())) or None


def _unit(r):
    if hasattr(r, 'nro_hoja'):
        if r.nombre in (None, 'Cuerpo de agua permanente', 'Cuerpo de agua no permanente', 'Glaciar o hielo'):
            return None
        code = f'{r.nro_hoja}:{int(r.cod_ulito)}'
        name, age, lith = None, _join(r.edad_inf, r.edad_sup, sep=' – '), r.descrip_li
    elif hasattr(r, 'tec_label'):
        code, name, age, lith = r.label, None, r.edad_, r.clasificac
    elif hasattr(r, 'clase1'):
        code, name = r.sigla_unid, r.nom_unidad
        age, lith = _join(r.period_max, r.period_min, sep=' – '), _join(r.clase1, r.litotipo1)
    elif hasattr(r, 'tipoderoca'):
        code, name, age, lith = r.unidad, None, r.edad, r.tipoderoca
    elif hasattr(r, 'litologÍa'):
        code, name, age, lith = r.sigla, None, r.edad, r.litologÍa
    else:
        code, age = r.sigla, _join(r.edad_inf, r.edad_sup, sep=' – ')
        if hasattr(r, 'clasif_tec'):
            name, lith = r.descrip_li, _join(r.clasif_tec, r.orogenia)
        else:
            name, lith = r.nombre, r.litologia if hasattr(r, 'litologia') else r.descrip_li
    if code and code.lower() not in {'agua', 'cagua', 'water', 'glac', 'hielo', 'ice', 'glaciar/glacier', 'laguna - lake'}:
        return _Key('unit', code, name, age, lith)


def _fault(r):
    label = r.tipo if hasattr(r, 'tipo') else r.tipo_estr
    if not label or 'no representada' in label:
        return None
    if label == 'Fractura':
        return _Key('fracture', None, None, None, label)
    if label.startswith(('Falla', 'Falha', 'Corrimiento')) or 'falla inversa' in label:
        return _Key('fault', None, None, None, _join(getattr(r, 'subtipo', None) or label,
                                                    getattr(r, 'certidumbr', None)))


def _sigam(work, m):
    grid = _Grid()
    names = [m.units, m.lines] if m.lines else [m.units]
    with TemporaryDirectory(dir=work) as temp:
        paths = []
        sig = hashlib.sha256()
        for name in names:
            url = f'{_WFS}?request=GetFeature&service=WFS&typename=sigam:{name}&outputFormat=SHAPE-ZIP&version=1.0.0'
            path = Path(temp) / f'layer{len(paths)}.shp'
            sig.update(_unpack(_fetch(work / f'{name}.zip', url), path))
            paths.append(path)
        if sig.hexdigest() != m.sha:
            raise ValueError(f'Changed SIGAM edition: {m.slug} ({sig.hexdigest()})')
        for name, path in zip(names, paths):
            lines = name == m.lines
            info = pyogrio.read_info(path)
            if info['crs'] != 'EPSG:4326':
                raise ValueError(f'Expected EPSG:4326 for {name}')
            # The 1:250,000 series is too large to materialise as one frame.
            total = info['features']
            batch, columns = total, None
            if name == 'e250K_UnidadGeologica':
                batch = 3500
                columns = ['nro_hoja', 'cod_ulito', 'nombre', 'descrip_li', 'edad_inf', 'edad_sup']
            for start in range(0, total, batch):
                frame = pyogrio.read_dataframe(path, encoding='ISO-8859-1', columns=columns,
                                               skip_features=start, max_features=batch)
                if len(frame) != min(total - start, batch):
                    raise ValueError(f'Incomplete {name} read at {start}')
                grid.include(frame, map(_fault if lines else _unit, frame.itertuples(index=False)), lines=lines)
                del frame
            if lines and not any(k.kind == 'fault' for k in grid.legend):
                raise ValueError(f'No mapped faults in {name}')
    credit = m.credit
    if m.units.startswith('e750K'):
        credit += ' SIGAM provincial series labelled 1:750,000.'
    method = f'Based on Servicio Geológico Minero Argentino (SEGEMAR), SIGAM: {", ".join(names)}.'
    if m.companion:
        method += f' Companion trace source: {_SIGAM}{m.companion}. Keep faults and explicit fractures only.'
    method += f' {_HASH} SHA-256 over the binary layer digests in listed order: {m.sha}.'
    return _record(grid, 'segemar-' + m.slug, m.region, m.title, 'Servicio Geológico Minero Argentino',
                   _SIGAM + m.source, _BY, None, credit, method)


def _colombia(work):
    item = 'a300a452f8d04f3aa4d93ece9ee7bf2f'
    url = f'https://hub.arcgis.com/api/download/v1/items/{item}/shapefile?layers=0'
    sha = '5c5e1a13fad9e2d3f87c1755e5cb3a6bcb7a8fe91497f4d717c646551609c082'
    with TemporaryDirectory(dir=work) as temp:
        path = Path(temp) / 'atlas.shp'
        if _unpack(_fetch(work / 'sgc-atlas-2023.zip', url), path).hex() != sha:
            raise ValueError('Changed Colombian atlas edition')
        frame = pyogrio.read_dataframe(path, encoding='UTF-8', columns=['SimboloUC', 'Descripcio', 'Edad'])
    if frame.crs.to_epsg() != 3857 or len(frame) != 9892:
        raise ValueError('Unexpected Colombian atlas projection or coverage')
    grid = _Grid()
    grid.include(frame, (_Key('unit', r.SimboloUC, None, r.Edad, r.Descripcio)
                         if r.SimboloUC not in ('Embalse', 'Laguna') else None for r in frame.itertuples()))
    return _record(grid, 'sgc-atlas-geologico-colombia', 'Colombia',
                   'Atlas Geológico de Colombia, 2023 — chronostratigraphic units', 'Servicio Geológico Colombiano',
                   f'https://datos.sgc.gov.co/datasets/{item}_0/explore', _BY, None,
                   'Rock descriptions and mapped ages from the 1:500,000 national atlas, fourth edition. '
                   'The compilation draws on geological sheets published through 31 March 2022.',
                   'Adapted from Servicio Geológico Colombiano, Dirección Técnica de Geociencias Básicas, '
                   'Grupo de Cartografía Geológica. Unidades Cronoestratigráficas 2023: SimboloUC, Edad and '
                   f'Descripcio. Web Mercator export, not used for area. {_HASH} {sha}.')


def _caribbean(work):
    grid = _Grid()
    layers = (
        ('geo6bg', '60abf6aad34ea221ce51f5f1', 'a467cfffa3c47d2f9c70f7012c9d58e046669f9a47b473f533a55c3b5ce1d011'),
        ('flt6bg', '60a81702d34ea221ce4e5b49', '768b372ce2f7b7d880edfe59273dfaa635ff76721aef5a5982282598d8f3ad1d'),
    )
    for layer, item, sha in layers:
        names = [layer + ext for ext in _EXTENSIONS]
        _sciencebase(work, item, names)
        if hashlib.sha256(b''.join(_digest(work / n) for n in names)).hexdigest() != sha:
            raise ValueError(f'Changed USGS {layer} edition')
        frame = pyogrio.read_dataframe(work / f'{layer}.shp')
        if frame.crs.to_epsg() != 4326:
            raise ValueError(f'Unexpected {layer} projection')
        if layer == 'geo6bg':
            grid.include(frame, (_Key('unit', r.AGE, None, None, r.DESCRPTN) if r.AGE and r.AGE != 'W' else None
                                 for r in frame.itertuples()))
        else:
            grid.include(frame, (_Key('underthrust zone' if r.CODE == 'IZU' else 'fault', r.CODE, None,
                                      None, r.DESCRPTN) for r in frame.itertuples()), lines=True)
    return _record(grid, 'doi-10-5066-p938yebh', 'Caribbean and Central America',
                   'Surface geology and faults of the Caribbean region', _USGS, 'https://doi.org/10.5066/p938yebh',
                   ('Public domain (USGS)', 'https://data.usgs.gov/datacatalog/data/USGS%3A' + layers[0][1]), None,
                   'French and Schenk (2004), USGS Open-File Report 97-470-K. Regional outcrop units and '
                   'structural traces from the islands and adjacent mainland. Countries may be partly mapped.',
                   'USGS geo6bg and flt6bg (https://doi.org/10.5066/p9gvh21y; both public domain). Principal '
                   'source 1:2,500,000. AGE is a unit symbol, not a date; DESCRPTN combines rock and age. '
                   'Keep Und (undetermined), separate inferred underthrust zones. SHA-256 of concatenated '
                   f'binary DBF, PRJ, SHP and SHX digests: geo6bg {layers[0][2]}; flt6bg {layers[1][2]}.')


def _antilles(work):
    name = 'GAgeology_geodatabase.zip'
    sha = 'c6999576df8b1597353a08fc3a0d0657247e87cfabd9f06bb28c072ec0d275fa'
    _sciencebase(work, '68118124d4be0276ecc8c719', [name])
    if _digest(work / name).hex() != sha:
        raise ValueError('Changed Greater Antilles geodatabase')
    path = f'/vsizip/{work / name}/GAgeol_gdb/GAgeology.gdb'
    table = pyogrio.read_dataframe(path, layer='GA_SIM_descrip', read_geometry=False,
                                  columns=['GAclass', 'GA_label', 'Unit_name', 'Age_range', 'Lith_type', 'Sub_type'])
    legend = {r.GAclass: _Key('unit', r.GA_label, r.Unit_name, r.Age_range, _join(r.Lith_type, r.Sub_type))
              for r in table.itertuples()}
    if len(legend) != len(table) or legend[102].unit != 'Water':
        raise ValueError('Inconsistent Greater Antilles legend')
    grid = _Grid()
    for layer, expected in (('GAgeol_poly', 71438), ('GAgeol_arc', 84836), ('GAgeol_struc', 14)):
        lines = layer != 'GAgeol_poly'
        frame = pyogrio.read_dataframe(path, layer=layer, columns=['LINE_TYPE', 'ARC_CODE'] if lines else ['GACLASS'],
                                      where="LINE_TYPE ILIKE '%fault%' OR LINE_TYPE ILIKE '%shear%'"
                                      if lines else 'GACLASS <> 102')
        if frame.crs != _LAMBERT or len(frame) != expected:
            raise ValueError(f'Unexpected Caribbean Lambert projection or coverage: {layer}')
        if lines:
            grid.include(frame, (_Key('shear' if 'shear' in r.LINE_TYPE.lower() else 'fault', str(r.ARC_CODE),
                                      None, None, r.LINE_TYPE.strip()) for r in frame.itertuples()), lines=True)
        else:
            grid.include(frame, (legend[c] for c in frame.GACLASS))
        del frame
    return _record(grid, 'doi-10-5066-p13x7bhy', 'Greater Antilles and Virgin Islands',
                   'Geologic map of the Greater Antilles and Virgin Islands', _USGS, 'https://doi.org/10.5066/p13x7bhy',
                   ('CC0 1.0 Universal', 'https://creativecommons.org/publicdomain/zero/1.0/'), '2025-04-30',
                   'Wilson and Labay (2025), USGS SIM 3534 database. Mapped units, rock types and fault or shear '
                   'traces across Cuba, Hispaniola, Jamaica, the Cayman Islands, Puerto Rico and the Virgin Islands.',
                   'Version 1.0 with 31 July 2025 unit-name correction. Variable scales; overview 1:2,500,000. '
                   'Caribbean Lambert conformal conic. Join GAgeol_poly.GACLASS to GA_SIM_descrip.GAclass; '
                   'retain GA_label, Unit_name, Age_range, Lith_type and Sub_type. For GAgeol_arc and GAgeol_struc '
                   f'keep fault or shear LINE_TYPE and ARC_CODE. {name} SHA-256 {sha}.')


def build(work: Path):
    for product in _MAPS:
        yield _sigam(work, product)
    yield _colombia(work)
    yield _caribbean(work)
    yield _antilles(work)
