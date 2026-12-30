"""Matched-pixel Landsat trajectories from two CC BY 4.0 UMD GLAD archives."""
from contextlib import ExitStack
import hashlib
from pathlib import Path

import numpy as np
import rasterio
import requests


BASE = 'https://storage.googleapis.com/earthenginepartners-hansen/'
WATER = 'waterC2/{tile}/{year}_percent.tif'
LAND = 'GLCLU2000-2020/v2/{year}/{tile}.tif'
EPOCHS = (2000, 2009, 2016, 2023)
WATER_YEARS = [year for start in EPOCHS for year in range(start, start + 3)]
LAND_YEARS = range(2000, 2021, 5)
ASIA = [(50, x) for x in range(50, 120, 10)] + [(40, x) for x in range(50, 80, 10)]
AFRICA = [(0, 20)] + [(y, x) for y in (-10, -20) for x in (10, 20, 30)]
WATER_SHA = 'c52b0f903f5a9699d43f3440b83c845a82d42a7f964502b3f814497d7ceda5e7'
LAND_SHA = '9d42170bea28c0350a8ce48ef3aaf91c01470c0c2dfd05863d0571ff8e574f50'


def _acquire(work, tiles, years, template, checksum):
    # Commit to the complete series, including its order, before computing changes.
    cohort = hashlib.sha256()
    sheets = {}
    with requests.Session() as session:
        for north, west in tiles:
            tile = f"{abs(north):02d}{'S' if north < 0 else 'N'}_{west:03d}E"
            paths = sheets[north, west] = []
            for year in years:
                url = BASE + template.format(tile=tile, year=year)
                path = work / (f'{tile}-{year}' + ('_percent.tif' if template == WATER else '.tif'))
                if not path.exists():
                    tmp = path.with_suffix('.part')
                    with session.get(url, stream=True, timeout=(10, 90)) as response:
                        response.raise_for_status()
                        with tmp.open('wb') as out:
                            for block in response.iter_content(1024**2):
                                out.write(block)
                        if tmp.stat().st_size != int(response.headers['Content-Length']):
                            raise ValueError(f'Incomplete GLAD raster: {url}')
                    tmp.replace(path)
                with path.open('rb') as source:
                    cohort.update(hashlib.file_digest(source, 'sha256').digest())
                paths.append(path)
    if cohort.hexdigest() != checksum:
        raise ValueError(f'GLAD archive changed: {template}')
    return sheets


def _sum(values):
    # One 0.25°-high strip, forty adjacent 200 x 200 sample grids.
    return values.reshape(200, 40, 200).sum(axis=(0, 2), dtype=np.int64)


def _ratio(numerator, denominator, minimum):
    return np.divide(numerator, denominator, where=denominator >= minimum,
                     out=np.full(denominator.shape, np.nan))


def _change(valid, first, last, minimum, scale):
    delta = np.subtract(last, first, dtype=np.int16)
    delta[~valid] = 0
    # Repeat the contrast on four interleaved subgrids to expose sensitivity
    # to sample alignment. This is not an error bar or a classifier validation.
    shape = (100, 2, 40, 100, 2)
    counts = valid.reshape(shape).sum(axis=(0, 3))
    totals = delta.reshape(shape).sum(axis=(0, 3), dtype=np.int64) * scale
    partial = _ratio(totals, counts, minimum // 4)
    matched = counts.sum(axis=(0, 2))
    return {'matched_pixels': matched, 'change_pp': _ratio(totals.sum(axis=(0, 2)), matched, minimum),
            'spread_pp': np.ptp(partial, axis=(0, 2))}


def _water(images, minimum):
    valid = np.ones(images[0].shape, dtype=bool)
    for image in images:
        if np.any((image > 100) & (image != 255)):
            raise ValueError('Invalid GLAD annual water percentage')
        valid &= image != 255
    high, low, medians = [], [], []
    for a, b, c in zip(images[::3], images[1::3], images[2::3]):
        lower, upper = np.minimum(a, b), np.maximum(a, b)
        high.append(valid & (np.minimum(lower, c) >= 75))
        low.append(valid & (np.maximum(upper, c) <= 5))
        median = np.minimum(upper, np.maximum(lower, c))
        median[~valid] = 0
        medians.append(median)
    result = _change(valid, medians[0], medians[-1], minimum, 1)
    for start, wet, dry, median in zip(EPOCHS, high, low, medians):
        result[f'high_{start}'] = _sum(wet)
        result[f'low_{start}'] = _sum(dry)
        result[f'frequency_{start}'] = _ratio(_sum(median), result['matched_pixels'], minimum)
    return result | {
        'stable_high': _sum(high[0] & high[1] & high[2] & high[3]),
        'stable_low': _sum(low[0] & low[1] & low[2] & low[3]),
        'low_to_high': _sum(low[0] & high[3]), 'high_to_low': _sum(high[0] & low[3]),
        'reversal_high': _sum(high[0] & high[3] & (low[1] | low[2])),
        'reversal_low': _sum(low[0] & low[3] & (high[1] | high[2])),
    }


def _land(images, minimum):
    # GLCLU v2 annual legend, not the distinct 2000–2020 change legend.
    missing, wet, used = (np.zeros(images[0].shape, dtype=bool) for _ in range(3))
    for v in images:
        water = ((v >= 100) & (v <= 148)) | ((v >= 200) & (v <= 207)) | (v == 241) | (v == 254)
        managed = (v == 244) | (v == 250)
        if np.any((v > 48) & ~water & ~managed & (v != 255)):
            raise ValueError('Unexpected GLCLU annual class')
        missing |= v == 255
        wet |= water
        used |= managed
    wet &= ~missing
    used &= ~(missing | wet)
    valid = ~(missing | wet | used)
    sparse = [valid & (v <= 4) for v in images]
    trees = [valid & (v >= 25) for v in images]
    covered_first = valid & (images[0] >= 19) & (images[1] >= 19)
    covered_last = valid & (images[3] >= 19) & (images[4] >= 19)
    result = _change(valid, sparse[0], sparse[4], minimum, 100)
    for year, bare, tree in zip(LAND_YEARS, sparse, trees):
        result[f'sparse_{year}'] = _sum(bare)
        result[f'trees_{year}'] = _sum(tree)
    return result | {
        'missing_pixels': _sum(missing), 'water_ice_pixels': _sum(wet), 'crop_built_pixels': _sum(used),
        'stable_sparse': _sum(sparse[0] & sparse[1] & sparse[2] & sparse[3] & sparse[4]),
        'stable_trees': _sum(trees[0] & trees[1] & trees[2] & trees[3] & trees[4]),
        'new_sparse': _sum(covered_first & sparse[3] & sparse[4]),
        'new_cover': _sum(sparse[0] & sparse[1] & covered_last),
        'middle_sparse': _sum(covered_first & sparse[2] & covered_last),
        'tree_to_short': _sum(trees[0] & trees[1] & ~trees[3] & ~trees[4]),
        'short_to_tree': _sum(~trees[0] & ~trees[1] & trees[3] & trees[4]),
    }


def _cells(sheets, summarize, minimum, nodata):
    for (north, west), paths in sheets.items():
        expected = rasterio.Affine(0.00025, 0, west, 0, -0.00025, north)
        with ExitStack() as stack:
            sources = [stack.enter_context(rasterio.open(p)) for p in paths]
            for src in sources:
                if (src.crs.to_epsg() != 4326 or src.transform != expected or src.shape != (40000, 40000)
                        or src.dtypes != ('uint8',) or src.nodata != nodata or src.overviews(1)):
                    raise ValueError(f'Unexpected GLAD grid or mask: {src.name}')
            for row in range(40):
                window = ((row * 1000, (row + 1) * 1000), (0, 40000))
                # With no overviews, nearest at this integer stride selects exactly
                # native indices 2, 7, ..., 997 along each axis of each cell.
                metrics = summarize([src.read(1, window=window, out_shape=(200, 8000),
                                              resampling=rasterio.enums.Resampling.nearest)
                                     for src in sources], minimum)
                for col, count in enumerate(metrics['matched_pixels']):
                    if count < minimum:
                        continue
                    props = {}
                    for key, values in metrics.items():
                        v = values[col].item()
                        props[key] = (round(v, 5) if np.isfinite(v) else None) if isinstance(v, float) else v
                    x, y = west * 4 + col, north * 4 - row - 1
                    yield {'id': f'{x+720:04d}-{y+360:03d}', 'west': x/4, 'south': y/4,
                           'east': (x+1)/4, 'north': (y+1)/4, 'properties': props}


def _field(description, unit='pixels'):
    return {'description': description, 'unit': unit}


CREDIT = {'publisher': 'Survey 28 (derived from University of Maryland GLAD)', 'published': None,
          'license': 'Creative Commons Attribution 4.0 International',
          'license_url': 'https://creativecommons.org/licenses/by/4.0/'}
GRID = ('Survey 28 matched-pixel analysis. Sample the centre native pixel of each 5 × 5 block '
        'on the same WGS84 0.00025° grid (nominal 30 m) every date: 40,000 samples per 0.25° cell, '
        '0.00125° spacing. Count pixels equally, not hectares. Narrow features can be missed. '
        'Spread tests alignment sensitivity, not classification error or statistical confidence. ')
SUPPORT = {
    'matched_pixels': _field('Sampled positions retained across all dates, out of 40,000.'),
    'spread_pp': _field('Range of change_pp across four row/column parity subgrids. Null if any subgrid '
                        'falls below the cell’s required support fraction.', 'percentage points'),
}
HASH = ' SHA-256 of binary TIFF SHA-256s ordered north to south, west to east, then by year: '


def _water_product(work):
    fields = SUPPORT | {
        'change_pp': _field('Mean water frequency in 2023–25 minus 2000–02.', 'percentage points'),
        'stable_high': _field('High water frequency in all four windows.'),
        'stable_low': _field('Low water frequency in all four windows.'),
        'low_to_high': _field('Low in 2000–02, high in 2023–25.'),
        'high_to_low': _field('High in 2000–02, low in 2023–25.'),
        'reversal_high': _field('High in both endpoint windows, low in at least one intervening window.'),
        'reversal_low': _field('Low in both endpoint windows, high in at least one intervening window.'),
    }
    for y in EPOCHS:
        fields[f'frequency_{y}'] = _field(f'{y}–{y+2}: mean of pixel median annual water percentages.', '%')
        fields[f'high_{y}'] = _field(f'{y}–{y+2}: ≥75% water in each of three years.')
        fields[f'low_{y}'] = _field(f'{y}–{y+2}: ≤5% water in each of three years.')
    return CREDIT | {
        'id': 'survey28-landsat-inner-asia-water-persistence',
        'title': 'Inner Asia: Landsat open-water persistence, loss and return, 2000–2025',
        'source': 'https://glad.earthengine.app/view/surface-water-dynamics-v2',
        'topic': 'Surface water', 'region': 'Central Asia and adjacent basins',
        'description': 'Repeated open-water signals from the Caspian and Aral regions east to Mongolia. '
                       'Four matched three-year windows distinguish sustained shifts from reversals. '
                       'Water frequency is not volume, quality, salinity or groundwater availability.',
        'methodology': 'Source: Hansen/UMD/Google/USGS/NASA. GLAD global surface water dynamics 1999–2025, '
                       'provisional v2.0, annual percent files from ' + BASE + 'waterC2/download.html. '
                       'Pickens, A.H., Hansen, M.C., Hancher, M., Stehman, S.V., Tyukavina, A., Potapov, P., '
                       'Marroquin, B., Sherani, Z. (2020). Mapping and sampling to characterize global inland '
                       'water dynamics from 1999 to 2018 with full Landsat time-series. Remote Sensing of '
                       'Environment 243, 111792. https://doi.org/10.1016/j.rse.2020.111792. '
                       '40–50°N, 50–120°E and 30–40°N, 50–80°E. ' + GRID +
                       'Use 2000–02, 2009–11, 2016–18 and 2023–25; omit a position if any year is NoData '
                       '(255), and cells below 50% matched support. GLAD counts only observations classified '
                       'as land or water from Landsat Collection 2. Use each pixel’s three-year median, then '
                       'average over matched positions. Separately call a window high only if all three annual '
                       'percentages are ≥75%, low if all ≤5%; other cases are neither. Endpoint switches need '
                       'not be monotonic. Sampling dates and clear-view counts vary and are not supplied here. '
                       'Cloud, ice, obscuring vegetation, sensors and seasonal bias can mimic shifts. No claim '
                       'of continuous coverage or cause.' + HASH + WATER_SHA + '.',
        'fields': fields,
        'rows': _cells(_acquire(work, ASIA, WATER_YEARS, WATER, WATER_SHA), _water, 20000, 255),
    }


def _land_product(work):
    fields = SUPPORT | {
        'change_pp': _field('Sparse share of matched positions in 2020 minus 2000.', 'percentage points'),
        'missing_pixels': _field('Excluded: at least one NoData label.'),
        'water_ice_pixels': _field('Excluded after NoData: any wetland, water, ocean or snow/ice label.'),
        'crop_built_pixels': _field('Excluded after both prior masks: any cropland or built-up label.'),
        'stable_sparse': _field('Sparse in all five maps.'), 'stable_trees': _field('Trees in all five maps.'),
        'new_sparse': _field('Covered in 2000 and 2005, sparse in 2015 and 2020.'),
        'new_cover': _field('Sparse in 2000 and 2005, covered in 2015 and 2020.'),
        'middle_sparse': _field('Sparse in 2010, covered in all four other maps.'),
        'tree_to_short': _field('Trees in 2000 and 2005, short vegetation classes in 2015 and 2020.'),
        'short_to_tree': _field('Short vegetation classes in 2000 and 2005, trees in 2015 and 2020.'),
    }
    for y in LAND_YEARS:
        fields[f'sparse_{y}'] = _field(f'{y}: sparse class (≤19% short vegetation) on matched land.')
        fields[f'trees_{y}'] = _field(f'{y}: tree class (≥3 m) on matched land.')
    return CREDIT | {
        'id': 'survey28-landsat-africa-cover-trajectories',
        'title': 'Central and southern Africa: Landsat sparse cover and tree transitions, 2000–2020',
        'source': 'https://glad.earthengine.app/view/glcluc-2000-2020',
        'topic': 'Land cover', 'region': 'Central and southern Africa',
        'description': 'Five-date trajectories of sparse vegetation and tree cover across the Congo basin, '
                       'Copperbelt and southern African drylands. Separates recurring sparse cover from '
                       'sustained shifts on land outside mapped wetlands, water, ice, crops and built areas.',
        'methodology': 'Derived from UMD GLAD Global Land Cover and Land Use v2 annual Landsat maps: ' + BASE +
                       'GLCLU2000-2020/v2/download.html. Potapov, P., Hansen, M.C., Pickens, A., Hernandez-Serna, A., '
                       'Tyukavina, A., Turubanova, S., Zalles, V., Li, X., Khan, A., Stolle, F. and Harris, N. '
                       '(2022). The global 2000–2020 land cover and land use change dataset derived from the '
                       'Landsat archive: first results. Front. Remote Sens. 3:856903. '
                       'https://doi.org/10.3389/frsen.2022.856903. 0–10°S, 20–30°E and 10–30°S, 10–40°E. ' + GRID +
                       'Match all five nominal map years (2000, 2005, 2010, 2015, 2020). Exclude any NoData '
                       '(255), then wetland (100–148), water (200–207), ocean (254), snow/ice (241), then '
                       'cropland (244) or built-up (250) on any date. Require ≥25% matched samples. Within '
                       'terra firma, short vegetation classes are 0–24, trees 25–48 (≥3 m), sparse 0–4 '
                       '(3–19% short vegetation) and covered 19–48 (≥79% short vegetation or trees). Compare '
                       'two early and two late labels; shifts can overlap. These are modelled classes, not '
                       'exact event dates. Cloud gaps, drought, fire, cultivation and label error can affect '
                       'results. Sparse cover does not identify rock, mining or a mineral.' + HASH + LAND_SHA + '.',
        'fields': fields,
        'rows': _cells(_acquire(work, AFRICA, LAND_YEARS, LAND, LAND_SHA), _land, 10000, None),
    }


def build(work: Path):
    with rasterio.Env(GDAL_CACHEMAX=128 * 1024**2):
        yield _water_product(work)
        yield _land_product(work)
