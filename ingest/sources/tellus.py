"""Geological Survey Ireland / GSNI Merge2022 quantitative airborne survey grids."""
from collections import defaultdict
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
from pyproj import Transformer
import rasterio
import requests

from ingest.release import digest


_DOWNLOAD = 'https://gsi.geodata.gov.ie/downloads/Geophysics/Data/'
_TERMS = 'https://creativecommons.org/licenses/by/4.0/'
_CREDIT = (
    'Contains Irish Public Sector Data (Geological Survey Ireland) licensed under a Creative Commons '
    'Attribution 4.0 International (CC BY 4.0) licence. https://creativecommons.org/licenses/by/4.0/ '
    'Contains UK public sector information (Geological Survey of Northern Ireland) licensed under the '
    'UK Open Government Licence v3.0. https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/'
)
# Archive digests fix the channel names, IRENET95 datum, sensor units and dummy values.
# The TIFF files are coloured images. Only the numeric GXF grids are measurements.
_PRODUCTS = (
    ('815940e0-44ea-4134-965a-55a99a338295', 'MAG_MERGE',
     '00cb5cb2b03d616f6e0f79bdf252c968c8566bd58ee8cf7e0d34b4f23034bf3a',
     'magnetic anomaly and derivatives',
     'Total magnetic intensity anomaly and two derivatives. Only the derivatives use the upward-continued '
     '(250 m), pole-reduced field. Their values do not measure depth or metal content.',
     (('TELLUS_MAG_MERGE_2022_TMI', 'tmi', 'microlevelled magnetic anomaly', 'nT'),
      ('TELLUS_MAG_MERGE_2022_UP250_1VD', 'vertical', 'first vertical derivative', 'nT/m'),
      ('TELLUS_MAG_MERGE_2022_UP250_TDR', 'tilt', 'tilt derivative', 'rad'))),
    ('2fbd0d12-d435-4c71-b4e1-13da2964160c', 'EM_MERGE_2F',
     'c5e3c7e7c721cdb4500555465feb7e0e2658f7937e2f42b5bda35650859d98ab',
     'electromagnetic apparent resistivity',
     'Half-space model estimates at two nominal frequencies. Instrument frequencies vary by survey, '
     'especially in eastern Northern Ireland. Conductive water, soil and infrastructure can influence the '
     'response. Neither channel represents a fixed depth.',
     (('TELLUS_EM_RES3_2F_MERGE_2022_COAST', 'res3', 'apparent resistivity near 3 kHz', 'Ω·m'),
      ('TELLUS_EM_RES12_2F_MERGE_2022_COAST', 'res12', 'apparent resistivity near 12 kHz', 'Ω·m'))),
)


def _distribution(path, transform):
    # The tilt lattice is offset from the anomaly grid and each EM channel has
    # its own nodata footprint. Transform centres on each native grid separately.
    blocks = defaultdict(list)
    with rasterio.open(path, driver='GXF') as grid:
        if grid.count != 1 or grid.res != (50, 50) or grid.nodata is None or grid.nodata > -1e30:
            raise ValueError(f'Unexpected Tellus georeferencing or fill: {path.name}')
        for top in range(0, grid.height, 256):
            data = grid.read(1, window=((top, min(top + 256, grid.height)), (0, grid.width)), masked=True)
            y, x = np.nonzero(~np.ma.getmaskarray(data))
            if not x.size:
                continue
            values = data.data[y, x]
            east, north = grid.transform * (x + 0.5, y + top + 0.5)
            lon, lat = transform.transform(east, north, errcheck=True)
            if not (np.isfinite(values).all() and -12 < lon.min() <= lon.max() < -4
                    and 51 < lat.min() <= lat.max() < 56):
                raise ValueError(f'Check Tellus grid values and coordinates: {path.name}')
            keys = (np.floor(lon * 4) * 360 + np.floor(lat * 4)).astype(np.int32)
            order = np.argsort(keys, kind='stable')
            keys, values = keys[order], values[order]
            cuts = np.flatnonzero(np.diff(keys)) + 1
            start = 0
            for end in [*cuts, len(keys)]:
                blocks[int(keys[start])].append(values[start:end])
                start = end
    if not blocks:
        raise ValueError(f'Empty channel: {path.name}')
    for key, pieces in blocks.items():
        values = np.concatenate(pieces)
        if len(values) >= 5:
            quantiles = np.quantile(values, [0.1, 0.5, 0.9], overwrite_input=True)
            yield divmod(key, 360), (len(values), *(round(float(q), 6) for q in quantiles))


def build(work: Path):
    transform = Transformer.from_crs(2157, 4326, always_xy=True)
    for uid, product, sha, title, description, channels in _PRODUCTS:
        path = work / f'GSI_Tellus_{product}_GRIDS_2022.zip'
        url = _DOWNLOAD + path.name
        if not path.exists():
            tmp = path.with_suffix('.part')
            with requests.get(url, stream=True, timeout=(20, 120)) as r:
                r.raise_for_status()
                with tmp.open('wb') as f:
                    for chunk in r.iter_content(1024 * 1024):
                        f.write(chunk)
            tmp.replace(path)
        if digest(path) != sha:
            raise ValueError(f'Unknown Tellus edition: {url}')
        fields, cells = {}, defaultdict(dict)
        with ZipFile(path) as archive, TemporaryDirectory(dir=work) as directory:
            grid = Path(directory) / 'grid.gxf'
            for stem, key, label, unit in channels:
                member, = [name for name in archive.namelist() if Path(name).name == stem + '.gxf']
                with archive.open(member) as src, grid.open('wb') as output:
                    copyfileobj(src, output, 1024 * 1024)
                names = [f'{key}_{suffix}' for suffix in ('nodes', 'p10', 'median', 'p90')]
                fields[names[0]] = {'description': f'Valid grid centres for {label}.', 'unit': 'nodes'}
                for name, statistic in zip(names[1:], ('10th percentile', 'Median', '90th percentile'), strict=True):
                    fields[name] = {'description': f'{statistic} of {label}.', 'unit': unit}
                for cell, values in _distribution(grid, transform):
                    cells[cell].update(zip(names, values, strict=True))
        yield {
            'id': 'ckan-' + uid, 'source': 'https://data.gov.ie/dataset/' + uid,
            'title': f'Tellus airborne {title} — island of Ireland, Merge2022',
            'description': 'Regional distributions from the 2005–2021 airborne surveys. ' + description,
            'publisher': 'Geological Survey Ireland and Geological Survey of Northern Ireland',
            'region': 'Ireland', 'topic': 'Geophysics', 'published': '2022-03-10',
            'license': 'CC BY 4.0 (GSI) and UK Open Government Licence v3.0 (GSNI)', 'license_url': _TERMS,
            'methodology': (
                f'{_CREDIT}\nDerived from {url} (SHA-256 {sha}). Release date from the enclosed grid README. '
                'Merge2022, not subsequent airborne coverage. See https://gsi.ie/data-and-maps/geophysics/ '
                'and the Merge2022 release notes, Table 1 and §4. Survey lines nominally 200 m apart. '
                'Map native 50 m GXF grid centres from IRENET95 / Irish Transverse Mercator (EPSG:2157) to '
                'WGS84. Floor to 0.25° bins. Exclude dummy nodes, require five valid nodes per channel and '
                'bin, then compute equal-weight linear percentiles independently. Null indicates insufficient '
                'support. The grids can differ in sampling and extent. Nodes are interpolated, not independent '
                'readings. Coastal effects, levelling, flight height and survey joins affect interpretation.'
            ),
            'fields': fields,
            'rows': [{'id': f'w{-x}-n{y}', 'west': x / 4, 'south': y / 4, 'east': (x + 1) / 4,
                      'north': (y + 1) / 4, 'properties': {k: props.get(k) for k in fields}}
                     for (x, y), props in cells.items()],
        }
