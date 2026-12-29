"""Global EMAG2v3 context, not a mineral inventory or a targeting map."""
import hashlib
from pathlib import Path
import shutil

import numpy as np
import rasterio
import requests


FILE = 'EMAG2_V3_20170530_UpCont.tif'
URL = 'https://www.ngdc.noaa.gov/geomag/data/EMAG2/EMAG2_V3_20170530/' + FILE
SHA256 = '719db9d060a423b7292f09fa4312e7d0ebd4e284ba652079b34e3d05be5a370a'


def cells(path):
    with rasterio.open(path) as src:
        # NOAA numbers the grid from 0° east. Pixel centres are the nodes
        # 0..10799 and 2699..-2699 in 1/30° units; there is no polar node.
        if (src.shape != (5399, 10800) or not np.allclose(src.xy(0, 0), (0, 2699/30))
                or not np.allclose(src.xy(5398, 10799), (10799/30, -2699/30))):
            raise ValueError('Unrecognized NOAA EMAG2 grid')
        for south in range(-90, 90):
            start = 2700 - (south + 1) * 30
            strip = src.read(1, window=((start, start + 30), (0, src.width)), masked=True)
            values = strip.filled(np.nan).reshape(-1, 360, 30).transpose(1, 0, 2).reshape(360, -1)
            values[values == 99999] = np.nan
            counts = np.isfinite(values).sum(axis=1)
            valid = np.flatnonzero(counts)
            quartiles = np.nanpercentile(values[valid], [25, 50, 75], axis=1)
            for col, (low, midpoint, high) in zip(valid.tolist(), quartiles.T):
                west = (col + 180) % 360 - 180
                yield {'id': f'{west+180:03d}-{south+90:03d}', 'west': west, 'south': south,
                       'east': west+1, 'north': south+1, 'properties': {
                           'nodes': int(counts[col]), 'possible': values.shape[1],
                           'median': round(float(midpoint), 2), 'iqr': round(float(high-low), 2)}}


def build(work: Path):
    path = work / 'raw' / FILE
    path.parent.mkdir(exist_ok=True)
    if not path.exists():
        tmp = path.with_suffix('.part')
        with requests.get(URL, stream=True, timeout=(15, 120)) as response, tmp.open('wb') as dest:
            response.raise_for_status()
            shutil.copyfileobj(response.raw, dest, 1024**2)
        tmp.replace(path)
    with path.open('rb') as f:
        sha = hashlib.file_digest(f, 'sha256').hexdigest()
    if sha != SHA256:
        raise ValueError('NOAA raster checksum changed; review before release')
    yield {
        'id': 'emag2', 'title': 'Global magnetic anomalies at 4 km altitude',
        'description': 'Regional anomaly levels, variability and grid coverage in EMAG2v3. '
                       'The model combines airborne, ship and satellite data to represent crustal magnetism.',
        'publisher': 'NOAA National Centers for Environmental Information', 'topic': 'Geophysics',
        'region': 'Global', 'source': 'https://doi.org/10.7289/V5H70CVX', 'published': '2017-05-30',
        'license': 'U.S. public domain; cite source. Not for navigation.',
        'license_url': 'https://www.ncei.noaa.gov/access/metadata/landing-page/bin/iso?id=gov.noaa.ngdc.mgg.geophysical_models:EMAG2_V3',
        'methodology': 'Derived from Brian Meyer, Richard Saltus and Arnaud Chulliat (2017), EMAG2v3, NOAA NCEI, '
                       'doi:10.7289/V5H70CVX. Cite with access date. For each 1° cell summarize equally weighted '
                       '2-arc-minute nodes in the upward-continued band at 4 km above the geoid. Include west and '
                       'south edges, omit nodata and empty cells. These model nodes are not independent field '
                       'measurements. Coverage and interpolation vary; compare node counts before comparing IQR. '
                       'Not a resource estimate. No warranty. Input SHA-256: ' + sha + '.',
        'fields': {
            'nodes': {'description': 'Grid nodes with valid modeled values.', 'unit': 'nodes'},
            'possible': {'description': 'Grid nodes in this cell, including missing data.', 'unit': 'nodes'},
            'median': {'description': 'Median signed magnetic anomaly.', 'unit': 'nT'},
            'iqr': {'description': '75th minus 25th percentile of anomaly values.', 'unit': 'nT'},
        }, 'rows': cells(path)
    }
