"""Regional summaries of publisher-classified or stretched mineral rasters, never site predictions."""
from collections import defaultdict
from contextlib import ExitStack
import hashlib
from math import floor
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
import rasterio
import requests


SCIENCEBASE = 'https://www.sciencebase.gov/catalog/file/get/'
DEA = 'https://dea-public-data.s3.ap-southeast-2.amazonaws.com/ASTER_Geoscience_Map_of_Australia/'


def _fetch(session, path, url):
    if path.exists():
        with path.open('rb') as f:
            return hashlib.file_digest(f, 'sha256').digest()
    digest = hashlib.sha256()
    tmp = path.with_suffix(path.suffix + '.part')
    with session.get(url, stream=True, timeout=(15, 120)) as response, tmp.open('wb') as f:
        response.raise_for_status()
        for chunk in response.iter_content(1024**2):
            digest.update(chunk)
            f.write(chunk)
    tmp.replace(path)
    return digest.digest()


def _runs(origin, step, length):
    # Assign native centres, not edges or pixels resampled onto a common map.
    bins = np.floor(4 * (origin + step * (np.arange(length) + 0.5))).astype(int)
    ends = np.flatnonzero(np.diff(bins)) + 1
    return [(int(bins[a]), (int(a), int(b))) for a, b in zip([0, *ends], [*ends, length])]


def _windows(src, epsg):
    t = src.transform
    if (src.crs.to_epsg() != epsg or src.dtypes != ('uint8',) or t.b or t.d or t.a <= 0 or t.e >= 0):
        raise ValueError(f'Unexpected satellite grid: {src.name}')
    columns = _runs(t.c, t.a, src.width)
    for y, rows in _runs(t.f, t.e, src.height):
        for x, cols in columns:
            yield (x, y), (rows, cols)


def _cell(x, y, properties, prefix=''):
    return {'id': f'{prefix}{x+720:04d}-{y+360:03d}', 'west': x/4, 'south': y/4,
            'east': (x+1)/4, 'north': (y+1)/4, 'properties': properties}


def _field(description, unit='pixels'):
    return {'description': description, 'unit': unit}


# MaterialID codes in the two USGS releases have different meanings. Keep the
# combinations intact: a mixed class is not multiple independent detections.
ASTER = {
    1: ('minor_ferric', 'Minor ferric iron'),
    2: ('major_ferric', 'Major ferric iron'),
    3: ('advanced_argillic', 'Advanced argillic with or without ferric iron'),
    4: ('argillic', 'Argillic (kandite clay, possibly sericite, smectite or minor advanced argillic)'),
    5: ('sericite_smectite', 'Sericite and/or smectite'),
    6: ('carbonate_propylitic', 'Carbonate-propylitic'),
    7: ('dolomite', 'Dolomite, possibly Mg/Fe-OH phyllosilicates or epidote'),
    8: ('jarosite_or_silica', 'Jarosite, possibly with sericite or smectite, or hydrous silica with ferric iron'),
    9: ('hydrous_silica', 'Hydrous silica'),
    10: ('sericite_chlorite', 'Sericite with chlorite or Fe/Mg sericite'),
    11: ('argillic_or_phyllic', 'Argillic with ferric iron or weathered phyllic, possibly minor advanced argillic'),
    12: ('sericite_smectite_ferric', 'Sericite and/or smectite with ferric iron; may include fresh phyllic'),
    13: ('carbonate_clay', 'Carbonate-propylitic with sericite and/or smectite'),
    15: ('carbonate_ferric', 'Carbonate-propylitic with ferric iron'),
    16: ('sericite_chlorite_ferric', 'Sericite with chlorite or Fe/Mg sericite, with ferric iron'),
    17: ('carbonate_clay_ferric', 'Carbonate-propylitic with sericite and/or smectite and ferric iron'),
    18: ('dolomite_ferric', 'Dolomite class with ferric iron; may include Mg/Fe-OH phyllosilicates or epidote'),
    19: ('carbonate_silica', 'Carbonate-propylitic with possible hydrous silica or dolomite'),
    20: ('carbonate_silica_ferric', 'As DN 19 with ferric iron'),
    21: ('ferrous_or_coarse', 'Ferrous or coarse ferric iron; may include ash, moist soils or blue/green rocks'),
    22: ('carbonate_ferrous', 'Carbonate-propylitic with ferrous or coarse ferric iron'),
    23: ('dolomite_ferrous', 'Dolomite class with ferrous or coarse ferric iron; may include phyllosilicates or epidote'),
}
ASTER_FLAGS = {
    0: ('unclassified', 'No assigned material or no input data'),
    14: ('vegetation', 'Green vegetation'),
    45: ('fallow_argillic', 'Dry vegetation in fallow fields mimicking DN 4'),
    46: ('fallow_ferric', 'Dry vegetation in fallow fields mimicking DN 11'),
    47: ('fallow_advanced', 'Dry vegetation in fallow fields mimicking DN 3'),
    48: ('obscured', 'No data: cloud, shadow, smoke, haze or errors'),
    49: ('band5_warning', 'Degraded SWIR band 5; argillic and advanced argillic classes unreliable'),
    50: ('band7_warning', 'Degraded SWIR band 7; dolomite, hydrous silica and jarosite unreliable'),
}
LANDSAT = {
    1: ('minor_ferric', 'Minor ferric iron; high redness, often hematite'),
    2: ('major_ferric', 'Major ferric iron'),
    3: ('ferric_mixed', 'Ferric iron with possible ferrous iron'),
    4: ('ferrous_or_coarse', 'Ferrous or coarse ferric iron; may include ash, moist soils or blue/green rocks'),
    5: ('clay_group', 'Clay, sulfate, mica and/or marble group'),
    6: ('clay_minor_ferric', 'Clay group with minor ferric iron'),
    7: ('clay_moderate_ferric', 'Clay group with moderate to major ferric iron'),
    8: ('clay_major_ferric', 'Clay group with major ferric iron'),
    9: ('possible_sulfate', 'Clay group and major ferric iron with possible iron sulfate and hydroxide'),
    10: ('clay_ferrous', 'Clay group with ferrous or coarse ferric iron'),
    12: ('possible_oxidation', 'Clay group and major ferric iron with possible oxidizing sulfides and major iron sulfate'),
    14: ('possible_oxidation_or_playa', 'Clay group with possible oxidizing sulfides and minor iron sulfate or amorphous iron in bright soils or playas'),
    17: ('possible_major_sulfate', 'Clay group and major ferric iron with possible major iron sulfate and hydroxide'),
    18: ('possible_moderate_sulfate', 'Clay group and major ferric iron with possible moderate to major iron sulfate and hydroxide'),
    19: ('possible_minor_sulfate', 'Clay group and ferrous or coarse ferric iron with possible minor iron sulfate'),
}
LANDSAT_FLAGS = {
    0: ('nodata', 'No data'),
    11: ('vegetation', 'Dense green vegetation'),
    13: ('sparse_vegetation', 'Sparse green vegetation with ferric iron'),
    15: ('obscured', 'No data: smoke, clouds or cloud shadow'),
    16: ('fallow_oxidation', 'Vegetation or agricultural confounder for DN 12'),
    20: ('fallow_major', 'Vegetation or agricultural confounder for DN 17'),
    21: ('fallow_moderate', 'Vegetation or agricultural confounder for DN 18'),
}

# ScienceBase item, full-resolution file(s) and their SHA-256; omit display pyramids.
ASTER_INPUTS = {
    'northwest': ('58dac530e4b0543bf7fdac21', {
        'aster_northwest_aa61_v2_6-11-13.img': '388dd41877a4b398630e0fa4e01e6109de078772e31e0aa62a14719b84a292c0',
        'aster_northwest_aa61_v2_6-11-13.ige': 'e8dc01adfb34781bc50163ae182f4b77667c12513d28fbbcccdcda1175fd3c4e',
    }),
    'southwest': ('58daaa60e4b0543bf7fdaafa', {
        'aster_southwest_aa61_v8_1-17-17.img': '9a99261042ea46cb7b05e0ce2cba5976f12128c49d011a84a1d3cb0d9e2af817',
        'aster_southwest_aa61_v8_1-17-17.ige': '5f79ab016834ee1c9c5b06749ef3bfbd3919a6e9984ded86932efe554b6a29fc',
    }),
}
LANDSAT_INPUTS = {
    'northwest': ('5fd90505d34e30b9123cbbf3', {
        'L8_US_Northwest.zip': '88551ee6d14f40b082f30a6fb0de246dab6ae1a70f47efe76f9cb6718d5910f1',
    }),
    'southwest': ('5fd90505d34e30b9123cbbf3', {
        'L8_US_Southwest.zip': 'c4b83a5cbc64dc577a9819b83f35d9eb8c42b950e35f6607185680d5c58dead2',
    }),
}


def _us_cells(work, session, inputs, minerals, flags):
    legend = minerals | flags
    for sheet, (item, files) in inputs.items():
        for name, sha in files.items():
            if _fetch(session, work/name, f'{SCIENCEBASE}{item}?name={name}').hex() != sha:
                raise ValueError(f'USGS checksum changed: {name}')
        path = work/next(iter(files))
        with ExitStack() as stack:
            if path.suffix == '.zip':
                tmp = Path(stack.enter_context(TemporaryDirectory(dir=work)))
                with ZipFile(path) as z:
                    image, = (s for s in z.namelist() if s.endswith('.img'))
                    for member in (image, image[:-4] + '.ige'):
                        with z.open(member) as src, (tmp/Path(member).name).open('wb') as out:
                            shutil.copyfileobj(src, out, 1024**2)
                    path = tmp/Path(image).name
            src = stack.enter_context(rasterio.open(path))
            if src.nodata != 0:
                raise ValueError(f'Unexpected USGS nodata: {path}')
            for (x, y), window in _windows(src, 4326):
                data = src.read(1, window=window)
                if not data.any():
                    continue
                counts = np.bincount(data.ravel(), minlength=max(legend)+1).tolist()
                if sum(counts[code] for code in legend) != data.size:
                    raise ValueError(f'Unknown USGS MaterialID in {path}')
                n = sum(counts[code] for code in minerals)
                if n >= 5:
                    props = {key: counts[code] for code, (key, _) in legend.items()}
                    props.update(sheet=sheet, pixels=data.size, mineral_pixels=n,
                                 pixel_width=src.res[0], pixel_height=src.res[1])
                    yield _cell(x, y, props, sheet + '-')


def _us(work, session, inputs, minerals, flags, doi, published, title, description, method):
    fields = {
        'sheet': _field('USGS mosaic. Do not sum sheets in overlapping cells.', None),
        'pixel_width': _field('Native longitude spacing.', 'degrees'),
        'pixel_height': _field('Native latitude spacing.', 'degrees'),
        'pixels': _field('All pixel centres in this sheet and cell, including nodata and flags.'),
        'mineral_pixels': _field('Pixels assigned mineral classes, excluding all flagged and vegetation classes.'),
    }
    for table, suffix in ((minerals, ''), (flags, ' Excluded from mineral_pixels.')):
        for code, (key, label) in table.items():
            fields[key] = _field(f'DN {code}: {label}.{suffix}')
    hashes = '; '.join(f'{name}: {sha}' for _, files in inputs.values() for name, sha in files.items())
    return {
        'id': 'doi-10-5066-' + doi, 'source': 'https://doi.org/10.5066/' + doi, 'published': published,
        'publisher': 'U.S. Geological Survey', 'region': 'Western United States', 'topic': 'Mineralogy',
        'license': 'CC0 1.0 Universal', 'license_url': 'https://creativecommons.org/publicdomain/zero/1.0/',
        'title': title, 'description': description, 'fields': fields,
        'methodology': method + ' Survey 28 counts mutually exclusive USGS MaterialID classes by native pixel '
                       'centre in 0.25° WGS84 cells (west and south edges included). Northwest and southwest '
                       'sheets use different grids and overlap; kept separate, not additive. Includes scene margins '
                       'outside the US. Require at least five mineral pixels. Divide a mineral class count by '
                       'mineral_pixels for its share of mineral classifications, not land area. Compare coverage '
                       'and QA counts first. Mixed surfaces, vegetation and weathering can mimic alteration; '
                       'zeros are not evidence of absence. No grade, deposit or hazard inference. This aggregation '
                       'is not endorsed or warranted by USGS. Input SHA-256: ' + hashes + '.',
        'rows': _us_cells(work, session, inputs, minerals, flags),
    }


# Each layer digest covers the concatenated binary SHA-256 digests of all 37
# Band1 TIFFs in sheet order. A missing, substituted or permuted sheet fails.
SHEETS = ('SD52 SD53 SD54 SE51 SE52 SE53 SE54 SE55 SF50 SF51 SF52 SF53 SF54 SF55 '
          'SG50 SG51 SG52 SG53 SG54 SG55 SG56 SH50 SH51 SH52 SH53 SH54 SH55 SH56 '
          'SI50 SI51 SI53 SI54 SI55 SI56 SJ54 SJ55 SK55').split()
LAYERS = {
    'kaolin': ('Kaolin_Group_Index', 'Kaolin group (B6/B5)',
               'ff35382cf5415bedc32961a4e692bb976be5afab696d123b3e93930dc3506c59'),
    'feoh': ('FeOH_Group_Content', 'FeOH group ((B6+B8)/B7)',
             '155f60c46e9f3413c62a7dc424be2d033abfe2c65bc486471c53e2e93738429f'),
    'mgoh': ('MgOH_Group_Content', 'MgOH/carbonate group ((B6+B9)/(B7+B8))',
             '6f77cfd5244d389edf7d96e170b727efba810bc66f3efca8c83db11e3863d9ad'),
    'ferrous': ('Ferrous_Iron_Content_in_MgOH', 'Ferrous iron in MgOH/carbonate (B5/B4)',
                'bf3ba28b7f9b8634b97ebba629a72818f28ad20c866349a18e5717a00b830fd2'),
}


def _mosaic(parts):
    # The national sheets share boundary pixels. Only assemble a mosaic for
    # cells crossing a seam; differentiate out-of-sheet space from a null DN.
    if len(parts) == 1:
        src, window = parts[0]
        values = src.read(1, window=window, masked=True).filled(0)
        return values, values.size
    values = np.zeros((900, 900), dtype=np.uint8)
    covered = np.zeros(values.shape, dtype=bool)
    for src, window in parts:
        block = src.read(1, window=window, masked=True).filled(0)
        lon, lat = src.transform * (window[1][0] + 0.5, window[0][0] + 0.5)
        i, j = 899 - floor(lat*3600) % 900, floor(lon*3600) % 900
        region = np.s_[i:i+block.shape[0], j:j+block.shape[1]]
        prior = covered[region]
        if not np.array_equal(values[region][prior], block[prior]):
            raise ValueError(f'Conflicting ASTER sheet seam: {src.name}')
        values[region] = block
        covered[region] = True
    return values, int(np.count_nonzero(covered))


def _australian_cells(work, session):
    cells = {}
    for layer, (folder, _, expected) in LAYERS.items():
        digest = hashlib.sha256()
        product = folder.replace('_Content_in_', '_in_')
        paths = [work/f'{sheet}_{product}_Band1.tif' for sheet in SHEETS]
        for path in paths:
            digest.update(_fetch(session, path, DEA + folder + '/' + path.name))
        if digest.hexdigest() != expected:
            raise ValueError(f'National ASTER checksum changed: {folder}')
        parts = defaultdict(list)
        with ExitStack() as stack:
            for path in paths:
                src = stack.enter_context(rasterio.open(path))
                if not np.allclose(src.res, 1/3600):
                    raise ValueError(f'Unexpected National ASTER spacing: {path}')
                for key, window in _windows(src, 4283):
                    parts[key].append((src, window))
            for key, pieces in parts.items():
                values, pixels = _mosaic(pieces)
                props = cells.setdefault(key, {'pixels': pixels})
                if props['pixels'] != pixels:
                    raise ValueError(f'National ASTER footprints differ in {key}')
                hist = np.bincount(values[values != 0], minlength=256)
                n = int(hist.sum())
                props[layer + '_pixels'] = n
                props[layer + '_ceiling'] = int(hist[255])
                cumulative = hist.cumsum()
                props[layer + '_p50'] = int(cumulative.searchsorted((n+1)//2)) if n >= 5 else None
                props[layer + '_p90'] = int(cumulative.searchsorted((9*n+9)//10)) if n >= 5 else None
    for (x, y), props in cells.items():
        if any(props[k + '_pixels'] >= 5 for k in LAYERS):
            yield _cell(x, y, props)


def _australia(work, session):
    fields = {'pixels': _field('Distinct native pixel centres in the mapped grid, including nulls; full cell 810,000.')}
    for key, (_, label, _) in LAYERS.items():
        fields[key + '_pixels'] = _field(label + ': unmasked nonzero pixels; pixels minus this count are excluded.')
        fields[key + '_ceiling'] = _field(label + ': retained pixels at the upper display limit (255).')
        fields[key + '_p50'] = _field(label + ': 50th percentile among retained pixels.', 'DN')
        fields[key + '_p90'] = _field(label + ': 90th percentile among retained pixels.', 'DN')
    hashes = '; '.join(f'{key}: {sha}' for key, (_, _, sha) in LAYERS.items())
    return {
        'id': 'doi-10-4225-25-560e19d4926f4', 'source': 'https://doi.org/10.4225/25/560e19d4926f4',
        'title': 'Australia: ASTER kaolin, FeOH, MgOH and ferrous iron spectral indices',
        'description': 'Surface mineral signals from four National ASTER Map products. Kaolin-group responses '
                       'can reflect clay-rich strata or advanced argillic alteration; MgOH, FeOH and ferrous iron '
                       'can reflect chlorite, carbonates and other minerals. These are not unique identifications.',
        'publisher': 'Geoscience Australia', 'region': 'Australia', 'topic': 'Mineralogy', 'published': '2012-08-07',
        'license': 'Creative Commons Attribution 4.0 International',
        'license_url': 'https://creativecommons.org/licenses/by/4.0/',
        'methodology': 'Survey 28 aggregation of Cudahy, Caccetta & Thomas, National ASTER Map of Australia v1 '
                       '(2012), GA 74357–74359 and 74361, via Digital Earth Australia. © CSIRO, Commonwealth of '
                       'Australia (Geoscience Australia) and the geological surveys of WA, SA, NT and Queensland. '
                       'See Cudahy, Australian ASTER Geoscience Product Notes, table 2. Use 37 native Band1 sheets '
                       'per product, 1 arc-second grid (30 m SWIR), GDA94 approximated as WGS84 (EPSG:1150). '
                       'Bin pixel centres once in 0.25° cells including west and south edges. Exclude raster masks '
                       'and DN 0, which combines below-threshold responses with masking for cloud, dark surfaces, '
                       'sun glint and vegetation. Ferrous also requires MgOH content index >1.06. Each layer has '
                       'its own denominator; report nearest-rank percentiles only at ≥5 retained pixels, omitting '
                       'cells where none qualify. Higher digital numbers (DN, 1–255) indicate stronger relative '
                       'responses within a product, not raw ratios, percentages or grades. National stretches are '
                       'linear for kaolin, FeOH and MgOH, equalised for ferrous. FeOH accuracy is low; others '
                       'moderate. Residual vegetation, fires, clouds and scene seams can bias results. Not deposit '
                       'evidence. SHA-256 of concatenated binary TIFF SHA-256s in sheet order: ' + hashes + '.',
        'fields': fields, 'rows': _australian_cells(work, session),
    }


def build(work: Path):
    with requests.Session() as session, rasterio.Env(GDAL_CACHEMAX=256*1024**2):
        yield _us(work, session, ASTER_INPUTS, ASTER, ASTER_FLAGS, 'f7cr5rk7', '2017-04-03',
                  'Western US: ASTER hydrothermal alteration and exposed mineral groups',
                  'Regional counts of advanced argillic, phyllic-related, carbonate-propylitic, iron and other '
                  'surface spectral classes from two USGS satellite mosaics, including quality flags.',
                  'Rockwell & Bonham (USGS, 2017; date from USGS data release page), 2000–2007 ASTER visible '
                  'through shortwave infrared imagery, nominal 30 m. USGS combined mineral groups using Boolean '
                  'rules (SIM 3190); no formal attribute accuracy test. Band 5 and 7 warnings can also compromise '
                  'nearby classifications.')
        yield _us(work, session, LANDSAT_INPUTS, LANDSAT, LANDSAT_FLAGS, 'p9byv5h4', '2021-02-22',
                  'Western US: Landsat 8 iron sulfate, iron oxide and clay-group signals',
                  'USGS multispectral classes from 2013–2014, including possible sulfide oxidation and iron '
                  'sulfate responses. Exposed rocks, soils and mine waste can give similar signals.',
                  'Rockwell & Gnesda (USGS, 2021), six spectral indices from Landsat 8 OLI, nominal 30 m '
                  '(SIM 3466). USGS selected scenes for low cloud and vegetation cover. Clay group here means '
                  'clay, sulfate, mica and/or marble, not clay alone. Exclude agricultural and vegetation '
                  'confounders, including iron-bearing ones, from the mineral denominator.')
        yield _australia(work, session)
