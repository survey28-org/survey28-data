"""Western Australian 1:100,000 geological series: surface units and structural traces."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime
import hashlib
from io import StringIO
from math import ceil, floor
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
import pyogrio
from pyproj import Geod, Transformer
import requests
import shapely

from ingest.sources import catalog


_DASC = 'https://dasc.dmirs.wa.gov.au/'
_HEADERS = {'User-Agent': 'Survey28-geology/1.0'}
# Reviewed February 2026 DASC file IDs, not ordinal sheet positions. Some file
# format labels are reversed (the link marked TAB actually supplies the SHP).
# Require a numbered GDA2020 surface/linear pair, readable geometries in WA and
# a unique surface legend interpretation for >=95% of mapped area per sheet.
_FILES = (
    2072, 2078, 2082, 2086, 2090, 2098, 2102, 2108, 2112, 2116, 2120, 2124, 2128, 2132, 2136, 2140,
    2144, 2148, 2152, 2156, 2160, 2166, 2171, 2183, 2186, 2191, 2195, 2198, 2202, 2206, 2211, 2214,
    2218, 2222, 2226, 2232, 2238, 2242, 2246, 2250, 2254, 2261, 2266, 2270, 2274, 2278, 2283, 2286,
    2290, 2294, 2304, 2308, 2320, 2324, 2328, 2333, 2336, 2340, 2348, 2356, 2360, 2364, 2374, 2378,
    2384, 2388, 2392, 2397, 2400, 2405, 2408, 2412, 2417, 2420, 2426, 2430, 2434, 2438, 2442, 2449,
    2457, 2460, 2466, 2482, 2486, 2490, 2495, 2500, 2504, 2509, 2513, 2516, 2520, 2525, 2528, 2534,
    2538, 2545, 2548, 2552, 2556, 2560, 2564, 2573, 2577, 2580, 2586, 2591, 2594, 2600, 2604, 2608,
    2614, 2619, 2622, 2626, 2630, 2634, 2640, 2648, 2656, 2660, 2664, 2668, 2674, 2680, 2688, 2692,
    2696, 2701, 2704, 2708, 2712, 2716, 2721, 2724, 2728, 2732, 2736, 2740, 2744, 2748, 2752, 2756,
    2761, 2764, 2768, 2773, 2776, 2784, 2788, 2792, 2796, 2802, 2809, 2816, 2820, 2824, 2829, 2833,
    2841, 2844, 2850, 2859, 2863, 2866, 2870, 2874, 2878, 2882, 2886, 2898, 2908, 2912, 2917, 2920,
    2924, 2930, 2938, 2942, 2946, 2956, 2960, 2964, 2968, 2972, 2976, 2980, 2988, 2994, 2998, 3003,
    3006, 5028,
)
# SHA-256 over the binary archive digests in the order above, checked before GDAL reads any file.
_EDITION = 'c3b3652fe9dd6aa673ce37b21935ae7c4c855deb679b7ea2912a07782a986907'
_ALBERS = Transformer.from_crs(7844, 9473, always_xy=True)
_GEOD = Geod(ellps='GRS80')

# The older maps have narrative legends, not a common lithology taxonomy.
# Match word stems, including meta- forms, rather than interpreting map symbols.
_TERMS = {
    'ultramafic': 'ultramafic ultrabasic komatiit peridotit serpentinit dunit harzburgit pyroxenit',
    'mafic': 'mafic basalt dolerit gabbro norit amphibolit',
    'granitoid': 'granit granodiorit monzogranit syenogranit tonalit adamellit trondhjemit',
    'pegmatite': 'pegmatit',
    'carbonate': 'carbonate dolomit limestone marble',
    'siliciclastic': 'siliciclastic sandstone siltstone mudstone shale conglomerat arenit wacke',
    'iron_formation': 'bif iron-formation itabirit',
    'ferricrete': 'ferricret laterit',
    'surficial': 'alluv colluv sheetwash dune sandplain calcret silcret',
}
_PATTERN = {
    name: re.compile(r'\b(?:meta[ -]?)?(?:' + '|'.join(words.split()).replace('-', '[ -]') + r')\w*', re.I)
    for name, words in _TERMS.items()
}


def _fields():
    def field(description, unit=None):
        return {'description': description, 'unit': unit}

    return {
        'mapped_km2': field('Sum of clipped surface polygon areas, including unmatched units.', 'km²'),
        'described_km2': field('Mapped area with a single usable description for the unit code.', 'km²'),
        'unit_count': field('Distinct described surface codes with positive area.', 'units'),
        'dominant_code': field('Largest described unit by area; codes are local to the sheet legend.'),
        'dominant_km2': field('Summed area of that unit across all its polygons.', 'km²'),
        'fault_shear_km': field('Mapped fault or shear traces, including interpreted structures.', 'km'),
        'concealed_km': field('Subset explicitly labelled concealed, including partly concealed traces.', 'km'),
        **{f'{key}_km2': field(f'Area of units mentioning any of these word stems: {words}.', 'km²')
           for key, words in _TERMS.items()},
    }


def _name(text):
    # DASC sometimes omits the edition suffix, but sheet numbers must also agree.
    return re.sub('[^A-Z0-9]', '', re.sub(r' ed\d+\b', '', text, flags=re.I).upper())


def _index():
    portal = next(p for p in catalog._FEEDS if getattr(p, 'root', '') == 'https://catalogue.data.wa.gov.au')
    with requests.Session() as session:
        session.headers.update(_HEADERS)
        response = session.get(portal.root + '/api/3/action/package_search', params={
            'fq': portal.query, 'q': 'title:"1:100,000 Geological series map"', 'rows': 300, 'sort': 'id asc',
        }, timeout=(15, 60))
        response.raise_for_status()
        result = response.json()['result']
        if result['count'] != len(result['results']):
            raise ValueError('Incomplete WA geological series catalogue')
        by_name = {}
        for item in result['results']:
            if item['access_level'] != 'open' or not any(
                r['state'] == 'active' and r['access_level'] == 'open'
                and r['url'].startswith(_DASC + 'home?productAlias=100K') for r in item['resources']
            ):
                continue
            meta = catalog._package(portal, item)
            if meta:
                name = _name(meta['title'].split(' - ', 1)[1].split(' (')[0])
                if name in by_name:
                    raise ValueError(f'Ambiguous WA catalogue name: {name}')
                by_name[name] = meta

        # Public JSON tree backing the GDA2020 tab on the linked DASC pages.
        # Use the group, not the scale string: several product titles contain typos.
        response = session.get(_DASC + 'Home/GetHierarchy', params={
            'mapsheetNumber': '', 'productAlias': '', 'parentFolderId': 729, 'filterString': ',000',
        }, timeout=(15, 60))
        response.raise_for_status()
        group, = (g for s in response.json() for g in s['Children'] if g['Name'] == '1:100,000 geological series maps')
    index = {}
    for product in group['Children']:
        for branch in product['Children']:
            for link in branch['Children']:
                number = link['Id']
                if number not in _FILES:
                    continue
                name = _name(product['Name'].split(' - [')[0].rsplit(' ', 1)[0])
                meta = by_name[name]
                sheets = set(re.findall(r'\d{4}', meta['title']))
                if (number in index or link['Path'] != f'Download/File/{number}' or not sheets
                        or sheets != set(re.findall(r'\d{4}', product['MetadataXml'].split('_GDA')[0]))):
                    raise ValueError(f'Conflicting DASC product: {number}')
                updated = datetime.strptime(link['UpdatedDate'], '%d/%m/%Y').date().isoformat()
                index[number] = (meta, sheets, updated)
    if len({meta['id'] for meta, _, _ in index.values()}) != len(_FILES):
        raise ValueError('Missing or duplicate WA series products')
    return index


def _archive(number, work, temp):
    # A pre-staged survey batch must pass the same edition check as fresh downloads.
    path = work / 'sheets' / f'{number}.zip'
    if not path.exists():
        path = temp / path.name
        with requests.get(f'{_DASC}Download/File/{number}', headers=_HEADERS, stream=True,
                          timeout=(20, 120)) as response:
            response.raise_for_status()
            with path.open('wb') as output:
                for block in response.iter_content(1024 * 1024):
                    output.write(block)
    with path.open('rb') as source:
        return path, hashlib.file_digest(source, 'sha256').digest()


def _legend(archive, prefix, name):
    if name.lower().endswith('.dbf'):
        table = pyogrio.read_dataframe(prefix + name, read_geometry=False)
        rows = table.fillna('').to_dict('records')
    else:
        data = archive.read(name)
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = data.decode('cp1252')
        rows = csv.DictReader(StringIO(text))
    descriptions = defaultdict(set)
    for row in rows:
        row = {key.upper(): str(value or '').strip() for key, value in row.items()}
        code = row['CODE']
        text = ' '.join(row.get(k, '') for k in (
            'DESCRIPTN', 'NARRATIVE', 'LITHNAME1', 'LITHNAME2', 'ROCKTYPE1', 'ROCKTYPE2', 'REGOLITH', 'NAME_DESC',
        )).strip()
        if code and text:
            descriptions[code].add(text)
    return {code: text for code, texts in descriptions.items() if len(texts) == 1
            for text in texts if not catalog._OMIT.search(text)}


def _layers(path, sheets):
    # Some archives also contain another sheet or a simplified regional layer.
    prefix = f'/vsizip/{path.resolve()}/'
    with ZipFile(path) as archive:
        names = {n.rsplit('/', 1)[-1].lower(): n for n in archive.namelist()}
        sheet, = (s for s in sheets if f'geology_surface_{s}.shp' in names)
        legend_name, = (n for key, n in names.items() if re.fullmatch(
            rf'(?:100k_)?geology_surface_{sheet}_lut\.(?:csv|dbf)', key))
        descriptions = _legend(archive, prefix, legend_name)
    surface = pyogrio.read_dataframe(prefix + names[f'geology_surface_{sheet}.shp'], columns=['CODE'])
    linear = pyogrio.read_dataframe(prefix + names[f'linear_{sheet}.shp'], columns=['FEATURE', 'TYPE'])
    if surface.crs.to_epsg() != 7844 or linear.crs.to_epsg() != 7844:
        raise ValueError(f'Expected GDA2020 on {path.name}')
    faults = linear[linear.FEATURE.str.contains(r'^(?:fault|shear)\b', case=False, na=False)]
    return surface, faults, descriptions


def _clip(geometries, cells):
    cell, feature = shapely.STRtree(geometries).query(cells)
    pieces = geometries[feature]
    boundary = ~shapely.covers(cells[cell], pieces)
    pieces[boundary] = shapely.intersection(pieces[boundary], cells[cell[boundary]])
    return cell, feature, pieces


def _area(geometries):
    projected = shapely.transform(geometries, _ALBERS.transform, interleaved=False)
    return shapely.area(projected) / 1e6


def _regional(path, sheets):
    surface, faults, descriptions = _layers(path, sheets)
    west, south, east, north = surface.total_bounds
    if not (112 < west < east < 130 and -36 < south < north < -12):
        raise ValueError(f'Invalid WA surface bounds: {path.name}')
    grid = [(x, y) for x in range(floor(west * 4), ceil(east * 4))
            for y in range(floor(south * 4), ceil(north * 4))]
    cells = np.array([shapely.box(x / 4, y / 4, (x + 1) / 4, (y + 1) / 4) for x, y in grid])
    shapely.prepare(cells)
    codes, unit = np.unique(surface.CODE.str.strip().to_numpy(), return_inverse=True)
    texts = [descriptions.get(code, '') for code in codes]
    described = np.array([bool(text) for text in texts])
    polygons = surface.geometry.to_numpy(copy=True)
    invalid = ~shapely.is_valid(polygons)
    polygons[invalid] = shapely.make_valid(polygons[invalid])
    owner, feature, parts = _clip(polygons, cells)
    area = np.bincount(owner * len(codes) + unit[feature], weights=_area(parts),
                       minlength=len(grid) * len(codes)).reshape(len(grid), len(codes))
    totals = area.sum(axis=1)
    matched = area[:, described].sum(axis=1)
    if matched.sum() < 0.95 * totals.sum():
        raise ValueError(f'Insufficient surface legend support: {path.name}')
    mentions = {name: area[:, [bool(pattern.search(t)) for t in texts]].sum(axis=1)
                for name, pattern in _PATTERN.items()}

    owner, feature, traces = _clip(faults.geometry.to_numpy(), cells)
    lengths = np.fromiter((_GEOD.geometry_length(line) / 1000 for line in traces), float, count=len(traces))
    hidden = (faults.FEATURE + ' ' + faults.TYPE.fillna('')).str.contains(r'\bconcealed\b', case=False)
    total_km = np.bincount(owner, weights=lengths, minlength=len(grid))
    concealed = np.bincount(owner, weights=lengths * hidden.to_numpy(dtype=bool)[feature], minlength=len(grid))
    rows = []
    for i in np.flatnonzero(totals >= 0.01 * _area(cells)):
        x, y = grid[i]
        supported = np.flatnonzero(described & (area[i] > 0))
        leading = supported[area[i, supported].argmax()] if len(supported) else None
        props = {
            'mapped_km2': round(float(totals[i]), 3), 'described_km2': round(float(matched[i]), 3),
            'unit_count': len(supported), 'dominant_code': codes[leading] if leading is not None else None,
            'dominant_km2': round(float(area[i, leading]), 3) if leading is not None else None,
            'fault_shear_km': round(float(total_km[i]), 3), 'concealed_km': round(float(concealed[i]), 3),
            **{f'{key}_km2': round(float(values[i]), 3) for key, values in mentions.items()},
        }
        rows.append({'id': f'wa-{x}-{abs(y)}', 'west': x / 4, 'south': y / 4,
                     'east': (x + 1) / 4, 'north': (y + 1) / 4, 'properties': props})
    return rows


def build(work: Path):
    index = _index()
    with TemporaryDirectory(dir=work) as tmp, ThreadPoolExecutor(max_workers=4) as pool:
        archives = list(pool.map(lambda n: _archive(n, work, Path(tmp)), _FILES))
        if hashlib.sha256(b''.join(digest for _, digest in archives)).hexdigest() != _EDITION:
            raise ValueError('WA geological series differs from the reviewed DASC edition')

        def process(number, archive):
            meta, sheets, updated = index[number]
            path, digest = archive
            rows = _regional(path, sheets)
            methodology = (
                '© State of Western Australia (Department of Mines, Petroleum and Exploration) 2026. '
                'Attribution: Based on Department of Mines, Petroleum and Exploration material. '
                f'DASC SHP archive updated {updated} (not map publication): {_DASC}Download/File/{number} '
                f'SHA-256 {digest.hex()}. '
                'Survey 28 clipped the numbered surface polygons and linear traces to 0.25° GDA2020 cells '
                '(approximate WGS 84). Repair invalid polygons before clipping. Sum polygon areas in Australian '
                'Albers (EPSG:9473); omit edge cells with less than 1% mapped area. Match surface CODE exactly '
                'to the sheet legend. Count only unambiguous, screened descriptions for unit statistics; '
                'dominant-unit ties use code order. Word stems include meta- forms; iron formation accepts '
                'a space or hyphen. A mention counts the entire unit area once per category, even for minor '
                'constituents. Categories overlap and include surficial cover; not bedrock proportions or grades. '
                'Sum GRS80 geodesic lengths where FEATURE starts with Fault or Shear; check FEATURE and TYPE '
                'for concealed traces. Zero means no matching mapped evidence, not geological absence. '
                'Mapping age, terminology, exposure and interpretation vary between sheets.'
            )
            return {**meta, 'region': 'Western Australia, Australia', 'topic': 'Geology',
                    'description': ('Regional mapped-unit areas and fault or shear lengths. ' + meta['description']),
                    'methodology': methodology, 'fields': _fields(), 'rows': rows}

        yield from pool.map(process, _FILES, archives)
