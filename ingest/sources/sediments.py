"""GSI Tellus sediment, historic lithium and shallow topsoil laboratory tables."""
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pyogrio
from pyproj import Transformer
import requests

from ingest.release import digest
from ingest.sources.assays import _ELEMENTS


_BASE = 'https://gsi.geodata.gov.ie/downloads/Geochemistry/Data/'
_LICENSE = 'https://creativecommons.org/licenses/by/4.0/'
_NAMES = {**_ELEMENTS, 'Au': 'Gold', 'Pd': 'Palladium', 'Pt': 'Platinum'}
_CREDIT = ('Contains Irish Public Sector Data (Geological Survey Ireland) licensed under a Creative Commons '
           'Attribution 4.0 International (CC BY 4.0) licence.')
# Limits from Units_Detection_Limits, common to the reviewed A v1.2 and C v1.1
# XRFS columns in mg/kg. Do not interpret a value at half the limit as a flag.
_XRF = {
    'Sc': (3, 2000), 'V': (3, 4500), 'Cr': (3, 25000), 'Co': (1.5, 3000), 'Ni': (1.3, 14000),
    'Cu': (1.3, 12000), 'Zn': (1.3, 12000), 'Ga': (1, 2000), 'As': (0.9, 4000), 'Rb': (1, 8500),
    'Sr': (1, 4000), 'Y': (1, 2000), 'Zr': (1, 2000), 'Nb': (1, 2000), 'Mo': (0.2, 2000),
    'Ta': (1, 2000), 'W': (0.6, 2000), 'Pb': (1.3, 10000), 'Bi': (0.3, 2000), 'Ag': (0.5, 2000),
    'Sn': (0.5, 2000), 'Sb': (0.5, 2000), 'Ba': (1, 70000), 'La': (1, 2000), 'Ce': (1, 2000),
}
# Source releases use different sample keys. Lithium is a separate analysis,
# not an extra set of locations to add to the Tellus sediment sample count.
_TABLES = {
    'C': ('GSI_Tellus_C_stream_sediment_geochemistry.zip',
          'ac70392f2f9d3cafdc25d36a30cec66b6161bc6708ebe456b2ad7a832f1f6a5a', 8861),
    'Li': ('GSI_Tellus_Lithium_in_Stream_Sediments_SEIreland_2021.zip',
           '8be5a3a124fa310c6d5d2310eec00bb4062d711652de47042aca05f0811d3ec7', 1906),
    'A': ('GSI_Tellus_A_shallow_topsoil_geochemistry.zip',
          'fb70e542fc0dfb9931f2258dffb987251d831d0ed7ab1eadcf3c054cd1e65779', 5643),
}


def _read(work, code):
    name, sha, size = _TABLES[code]
    archive = work / name
    if not archive.exists():
        r = requests.get(_BASE + name, timeout=(15, 90))
        r.raise_for_status()
        archive.write_bytes(r.content)
    if digest(archive) != sha:
        raise ValueError(f'Review revised Tellus methods and limits: {name}')
    with ZipFile(archive) as z:
        member, = [f for f in z.namelist() if f.endswith('.xlsx')]
        path = archive.with_suffix('.xlsx')
        path.write_bytes(z.read(member))
    table = pyogrio.read_dataframe(path, layer=0)
    key = 'GSI_ID' if code == 'Li' else 'Sample_ID'
    if len(table) != size or table[key].nunique() != size:
        raise ValueError(f'Incomplete or repeated sample numbers: {member}')
    if code == 'Li':
        x, y = table.X_ITM, table.Y_ITM
        crs = 2157
    else:
        x, y = table.Easting_ING, table.Northing_ING
        crs = 29903
    lon, lat = Transformer.from_crs(crs, 4326, always_xy=True).transform(x, y, errcheck=True)
    if not ((lon > -11) & (lon < -5) & (lat > 51) & (lat < 56)).all():
        raise ValueError(f'Unexpected Irish grid: {member}')
    table['position'] = table.groupby([x, y]).ngroup()
    return table.groupby([np.floor(lon * 4).astype(int), np.floor(lat * 4).astype(int)])


def _columns(code):
    if code == 'Li':
        yield 'Li', 'AAS', 'Li_AAS', 1, None, 1
        return
    for symbol, (limit, ceiling) in _XRF.items():
        yield symbol, 'XRFS', f'{symbol}_mgkg_XRFS', limit, ceiling, 1
    if code == 'C':
        for symbol, limit in [('Au', 1), ('Pd', 0.5), ('Pt', 0.1)]:
            yield symbol, 'FA ICP-MS', f'{symbol}_µgkg_FA_ICPMS', limit, 30000, 1000


def _cells(work, code):
    medium = 'Shallow topsoil' if code == 'A' else 'Stream sediment'
    for (i, j), group in _read(work, code):
        for symbol, method, column, limit, ceiling, divisor in _columns(code):
            valid = group[column].notna()
            positions = group.loc[valid, 'position'].nunique()
            if positions < 5:
                continue
            values = group.loc[valid, column].to_numpy(dtype=float)
            if not np.isfinite(values).all() or values.min() < 0 or (ceiling and values.max() > ceiling):
                raise ValueError(f'Invalid measurement: {code} {column}')
            p10, median, p90 = np.quantile(values, [0.1, 0.5, 0.9]) / divisor
            yield dict(id=f'{symbol.lower()}-w{-i}-n{j}', west=i/4, south=j/4, east=(i+1)/4, north=(j+1)/4,
                       properties=dict(symbol=symbol, element=_NAMES[symbol], method=method,
                                       medium=medium, positions=positions,
                                       samples=len(values), below_limit=int(np.sum(values < limit)),
                                       limit=limit/divisor, upper_limit=ceiling/divisor if ceiling else None,
                                       at_ceiling=int(np.sum(values == ceiling)) if ceiling else None,
                                       p10=round(float(p10), 9), median=round(float(median), 9), p90=round(float(p90), 9)))


def build(work: Path):
    fields = {
        'symbol': ('Chemical symbol.', None), 'element': ('Element name.', None),
        'medium': ('Sample material.', None),
        'method': ('XRFS: X-ray fluorescence. FA ICP-MS: fire assay with mass spectrometry. '
                   'AAS: atomic absorption spectroscopy.', None),
        'positions': ('Distinct supplied coordinate pairs with results.', 'positions'),
        'samples': ('Sample numbers with a nonblank result.', 'samples'),
        'limit': ('Published lower detection limit.', 'mg/kg'),
        'upper_limit': ('Published upper reporting limit where specified.', 'mg/kg'),
        'below_limit': ('Values below the lower limit, not a count of non-detects.', 'samples'),
        'at_ceiling': ('Values at the upper limit; null where the limit is unknown.', 'samples'),
        'p10': ('10th percentile of published values.', 'mg/kg'),
        'median': ('Median of published values, including any publisher substitutions.', 'mg/kg'),
        'p90': ('90th percentile of published values.', 'mg/kg'),
    }
    for uid, codes, title, description, source_notes in (
        ('66ba24fb-46c4-4246-a9c4-b4a4d2649a94', ('C', 'Li'),
         'Irish stream sediment assays: Tellus and historical lithium',
         'Southeast Ireland lithium from the 1986–1990 survey, alongside Tellus stream sediment chemistry '
         'including copper, gold, palladium and platinum. These tables share some samples.',
         'GSI Tellus C v1.1 (M. Szpak, 2020), <150 µm sediment. Convert FA ICP-MS µg/kg to mg/kg by '
         'dividing by 1,000. Lithium is the original AAS series, not a Tellus reanalysis: use all 1,906 '
         'distinct GSI_ID records in the 2021 southeast release, including those without a Tellus ID. '
         'Use Irish Transverse Mercator (EPSG:2157) for that series. No sample-level join.'),
        ('7520bfe1-d548-4ffb-bdd8-18cc534df855', ('A',), 'Irish shallow topsoil assays: Tellus A v1.2',
         'Selected XRFS analyses from the border, north, west and outer Dublin. Includes copper, zinc, '
         'nickel and rare-earth elements. Not a nationwide survey.',
         'GSI Tellus A v1.2 (M. Szpak and V. Lowe, revised March 2023). Use the Sample_ID suffix A, '
         'shallow topsoil (<2 mm, maximum depth 0.20 m), not the separate deeper survey.'),
    ):
        inputs = ' '.join(f'{_BASE}{_TABLES[k][0]} SHA-256 {_TABLES[k][1]}.' for k in codes)
        yield dict(id='ckan-' + uid, title=title, description=description, region='Ireland', topic='Geochemistry',
                   source='https://data.gov.ie/dataset/' + uid, publisher='Geological Survey Ireland',
                   license='Creative Commons Attribution 4.0 International', license_url=_LICENSE, published=None,
                   methodology=(f'{_CREDIT} {source_notes} Transform Tellus Irish Grid (EPSG:29903) to WGS84. '
                                'Assign by flooring to 0.25° bins. For each element require five distinct positions. '
                                'Drop blanks; give each remaining sample one vote. Use linear percentiles of the '
                                'released numbers. Tellus XRFS and FA ICP-MS replace non-detects with half the '
                                'lower limit but retain reported detections below it. High results may be capped. '
                                'Do not infer censor flags or ore grades. The registry publication date does not '
                                f'date the workbooks. {inputs}'),
                   fields={k: dict(description=d, unit=u) for k, (d, u) in fields.items()},
                   rows=(row for code in codes for row in _cells(work, code)))
