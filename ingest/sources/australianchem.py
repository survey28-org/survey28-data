"""Regional chemistry and mineralogy of Australian catchment outlet sediments."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
from tempfile import TemporaryFile
from zipfile import ZipFile

import numpy as np
import pandas as pd
import requests


_BASE = 'https://d28rz98at9flks.cloudfront.net/'
_LICENSE = 'https://creativecommons.org/licenses/by/4.0/'
# Geoscience Australia eCat public distributions. Publication dates are eCat's,
# not the CSV revision dates, collection dates or laboratory dates.
_PRODUCTS = {
    149233: ('Geochemical map of Australia (Second Edition) - Li (lithium) series',
             '2024-02-12', '149233_00_0.zip', '4e75056ae7227d9ac539c05a90ffbad6cb784f5903aca7e128105a48726305a9'),
    150328: ('National Geochemical Survey of Australia: The Mercury Concentrations Dataset',
             '2025-12-14', '150328_00_1.CSV', '3089b02331e8aff7e78ec8b972fa6ff9acfe85c9b49ae67462605cef3fbb247c'),
    150832: ('Northern Australia Geochemical Survey - Mineralogy and Cation Exchange Capacity Datasets',
             '2026-03-29', '150832_01_0.zip', '8d918873157d0edc28d51301f51d26debe2540d947fc2798cb157073725274a5'),
    150833: ('National Geochemical Survey of Australia - Mineralogy and Cation Exchange Capacity Datasets',
             '2026-03-29', '150833_01_0.zip', 'd1252e373c52207a4fbbbbb332a503b37121e4db6d11bf731ac9dd5008da1d43'),
}
_ACIDS = {'Be': ('Beryllium', 0.05), 'Cs': ('Caesium', 0.05), 'Li': ('Lithium', 0.1), 'Rb': ('Rubidium', 0.1)}
_ASSAY = {
    'symbol': ('Element symbol.', None), 'element': ('Element name.', None),
    'medium': ('Material and grain fraction.', None), 'method': ('Analytical method.', None),
}
_PHASES = {
    'cec': 'Cation Exchange Capacity (cmol/kg)', 'quartz': 'Quartz (wt%)',
    'kaolin': 'Kaolin (wt%)', 'amorphous': 'Amorphous content (wt%)',
}
_STATS = {'p25': 'Lower quartile', 'median': 'Median', 'p75': 'Upper quartile'}


def _url(number):
    return f'{_BASE}{number}/{_PRODUCTS[number][2]}'


@contextmanager
def _download(work, number):
    with TemporaryFile(dir=work) as file:
        digest = hashlib.sha256()
        with requests.get(_url(number), stream=True, allow_redirects=False, timeout=(15, 60)) as response:
            response.raise_for_status()
            for chunk in response.iter_content(1 << 20):
                digest.update(chunk)
                file.write(chunk)
        if digest.hexdigest() != _PRODUCTS[number][3]:
            raise ValueError(f'Review changed or incomplete GA distribution: {number}')
        file.seek(0)
        yield file


def _credit(number):
    title, published, _, sha = _PRODUCTS[number]
    return (f'Based on {title} https://pid.geoscience.gov.au/dataset/ga/{number} by Geoscience Australia '
            f'which is © Commonwealth of Australia (Geoscience Australia) {published[:4]} and is provided '
            'under a Creative Commons Attribution 4.0 International Licence and is subject to the disclaimer '
            f'of warranties in section 5 ({_LICENSE}legalcode#s5) of that licence. {_url(number)} SHA-256 {sha}.')


def _dataset(number, description, method, fields, rows):
    title, published, _, _ = _PRODUCTS[number]
    size = 1 if number == 150832 else 2
    return dict(id=f'doi-10-26186-{number}', source=f'https://doi.org/10.26186/{number}', title=title,
                publisher='Commonwealth of Australia (Geoscience Australia)', region='Australia',
                topic='Geochemistry', published=published, description=description,
                license='Creative Commons Attribution 4.0 International', license_url=_LICENSE,
                methodology=(f'{_credit(number)} Survey 28 grouped GDA94 longitude and latitude '
                             f'(EPSG:4283, approximately WGS 84) by flooring to {size}° cells aligned to 0°. '
                             f'{method} Use linear inclusive quartiles. Locations describe sampling positions, not '
                             'the contributing catchments. Samples may recur across products; do not add supports. '
                             'Not a measure of ore grade or an estimate for unsampled areas.'),
                fields={k: dict(description=d, unit=u) for k, (d, u) in fields.items()}, rows=rows)


def _cells(table, step):
    x, y = table['x'], table['y']
    if not (x.between(112, 154) & y.between(-44, -9)).all():
        raise ValueError('Invalid GDA94 sampling position')
    for (i, j), group in table.groupby([x // step, y // step]):
        if len(group) >= 5:
            west, south = int(i) * step, int(j) * step
            yield f'e{west}-s{-south}', dict(west=west, south=south, east=west+step, north=south+step), group


def _quartiles(values, prefix='', below=0):
    # Left-censored results have known ranks below every quantified value. Shift
    # the order statistics, never impute concentrations. Only fully identified
    # quartiles are reported in the reviewed edition.
    ranks = np.array([0.25, 0.5, 0.75]) * (len(values) + below - 1) - below
    if ranks[0] < 0:
        raise ValueError('Quartile falls below the determination limit')
    q = np.quantile(values, ranks / (len(values) - 1))
    return {prefix + key: round(float(v), 9) for key, v in zip(_STATS, q, strict=True)}


def _ngsa(file, size, count):
    table = pd.read_csv(file, skiprows=11, encoding='latin1', keep_default_na=False, dtype=str)
    table.columns = table.columns.str.replace(' ', '_', regex=False).str.removesuffix('_GDA94')
    table = table.rename(columns={'LONGITUDE': 'x', 'LATITUDE': 'y'})
    table[['x', 'y']] = table[['x', 'y']].astype(float)
    table['DUPLICATE_CODE'] = table.DUPLICATE_CODE.str.strip()
    if (len(table) != count or table.SAMPLEID.nunique() != count or table.duplicated(['SITEID', 'DEPTH']).any()
            or not table.GRAIN_SIZE.eq(size).all() or not table.DUPLICATE_CODE.isin(['', 'Duplicate 1', 'Duplicate 2']).all()):
        raise ValueError('Unexpected NGSA sample table')
    return table[table.DUPLICATE_CODE != 'Duplicate 2']


def _lithium(table):
    if not table.DEPTH.eq('TOS').all() or table.duplicated(['x', 'y']).any():
        raise ValueError('Unexpected NGSA top sediment positions')
    for cell, bounds, group in _cells(table, 2):
        for symbol, (name, limit) in _ACIDS.items():
            column = group[f'{symbol}_MA_mg/kg_{limit}']
            censored = column.eq(f'<{limit}')
            values = column[~censored & column.ne('')].to_numpy(dtype=float)
            if not (np.isfinite(values) & (values >= limit)).all():
                raise ValueError(f'Invalid NGSA {symbol} concentration')
            if len(values) < 5:
                continue
            below = int(censored.sum())
            yield dict(id=f'{symbol.lower()}-{cell}', **bounds, properties=dict(
                symbol=symbol, element=name, medium='Top outlet sediment, <2 mm', method='Mixed acid ICP-MS',
                positions=len(values)+below, below=below, limit=limit, **_quartiles(values, below=below)))


def _mercury(table):
    key = ['SITEID', 'x', 'y', 'DATE_SAMPLED']
    field = 'Hg_DMA_ng/g_0.01'
    top = table.loc[table.DEPTH == 'TOS', [*key, field]]
    deep = table.loc[table.DEPTH == 'BOS', [*key, field]]
    pairs = top.merge(deep, on=key, validate='one_to_one', suffixes=('_top', '_deep'))
    if len(pairs) != 1045 or pairs.duplicated(['x', 'y']).any():
        raise ValueError('Unexpected NGSA mercury site pairs')
    for cell, bounds, group in _cells(pairs, 2):
        # Dry ng/g to mg/kg. The instrument limit (0.01 ng) is a mass, not a concentration.
        t, b = group[[field+'_top', field+'_deep']].to_numpy(dtype=float).T / 1000
        if not (np.isfinite(t) & np.isfinite(b) & (t > 0) & (b > 0)).all():
            raise ValueError('Invalid NGSA mercury concentration')
        yield dict(id=f'hg-{cell}', **bounds, properties=dict(
            symbol='Hg', element='Mercury', medium='Outlet sediment, <75 µm', method='DMA-80, EPA 7473',
            positions=len(group), **_quartiles(t, 'surface_'), **_quartiles(b, 'deep_'),
            **_quartiles(t-b, 'difference_')))


def _mineralogy(archive, survey, primary):
    keys = ['SampleNo', 'Sample ID', 'Site ID', 'Longitude (GDA94)', 'Latitude (GDA94)']

    def read(kind, columns):
        with archive.open(f'{survey}_XRD_CEC_data_package/{survey}_{kind}.csv') as file:
            df = pd.read_csv(file, usecols=[*keys, *columns], encoding='latin1', dtype=str, keep_default_na=False)
        df['Sample ID'] = df['Sample ID'].str.strip()
        return df

    xrd = read('XRD', [_PHASES[k] for k in ('quartz', 'kaolin', 'amorphous')])
    cec = read('CEC', [_PHASES['cec']])
    table = xrd.merge(cec, on=keys, validate='one_to_one').rename(columns={
        'Longitude (GDA94)': 'x', 'Latitude (GDA94)': 'y', **{v: k for k, v in _PHASES.items()}})
    expected = 1314 if survey == 'NGSA' else 836
    if len(table) != expected or table.SampleNo.nunique() != expected:
        raise ValueError(f'Incomplete {survey} mineralogy and exchange capacity match')
    table[['x', 'y']] = table[['x', 'y']].astype(float)
    if survey == 'NGSA':
        # The mineralogy files omit field duplicate codes. Match the same top
        # sample without its grain-fraction suffix; the two exports round GPS
        # coordinates differently. Use the mineralogy coordinates for binning.
        table = table.merge(primary, on=['Site ID', 'Sample ID'], validate='one_to_one')
        if (len(table) != 1191 or (table.x - table.site_x).abs().max() > 0.000051
                or (table.y - table.site_y).abs().max() > 0.000051):
            raise ValueError('Review NGSA top sample correspondence')
    else:
        table = table[table.x.between(132, 142) & table.y.between(-22, -14)]
    values = table[list(_PHASES)].replace(['', 'ND', '<0.5', '<1'], np.nan).astype(float)
    table = table[['x', 'y']].join(values[(values > 0).all(axis=1)], how='inner')
    if not np.isfinite(table[list(_PHASES)]).all().all() or (table[['quartz', 'kaolin', 'amorphous']] > 100).any().any():
        raise ValueError(f'Invalid {survey} mineralogy')
    # Give co-located assays one vote, including repeated NAGS field positions.
    positions = table.groupby(['x', 'y'])
    medians = positions.median()
    medians['samples'] = positions.size()
    for cell, bounds, group in _cells(medians.reset_index(), 2 if survey == 'NGSA' else 1):
        properties = dict(positions=len(group), samples=int(group.samples.sum()))
        for key in _PHASES:
            properties.update(_quartiles(group[key], key+'_'))
        yield dict(id=cell, **bounds, properties=properties)


def build(work: Path):
    with _download(work, 149233) as file, ZipFile(file) as archive, archive.open('20240212-li-series-maps.CSV') as csv:
        coarse = _ngsa(csv, '<2 mm', 1315)
    yield _dataset(149233,
        'Lithium, beryllium, caesium and rubidium in milled coarse top outlet sediment across Australia.',
        'Bastrakov et al. (2024). NGSA samples collected 2007–2009, 0–10 cm. Use the CSV updated 2024-02-09, '
        'not the maps. The CSV licence statement, eCat and DOI specify CC BY 4.0 despite a legacy 3.0 URL '
        'on the next CSV line. Bureau Veritas MA110/MA112 low-level mixed acid digestion and ICP-MS: '
        'near-total concentrations. Exclude Duplicate 2 and blanks. Require five distinct quantified '
        'positions per element. Count explicit <limit results in the distribution below all quantified '
        'values; no reported quartile needs a censored value.',
        {**_ASSAY, 'positions': ('Distinct positions with results, including below-limit flags.', 'positions'),
         'below': ('Positions explicitly reported below the limit.', 'positions'),
         'limit': ('Lower detection limit from the column heading.', 'mg/kg'),
         **{key: (f'{label} of near-total concentration.', 'mg/kg') for key, label in _STATS.items()}},
        _lithium(coarse))
    primary = coarse[['SITEID', 'x', 'y']].rename(columns={'SITEID': 'Site ID', 'x': 'site_x', 'y': 'site_y'})
    primary['Sample ID'] = coarse.SAMPLEID.str.removesuffix(' Coarse')

    with _download(work, 150328) as file:
        fine = _ngsa(file, '<75 µm', 2396)
    yield _dataset(150328,
        'Total mercury in paired shallow and deep fine outlet sediment from the National Geochemical Survey of Australia.',
        'Schneider, L., Taylor, J.R. and de Caritat, P. (2025). CSV updated 2025-03-31. NGSA samples collected '
        '2007–2009. Exclude Duplicate 2. Match top and bottom by site, position and collection date within this '
        'file; require at least five distinct paired positions. Top is 0–10 cm; bottom averages 60–80 cm. '
        'ANU measured total mercury by thermal decomposition, amalgamation and atomic absorption. The 0.01 ng '
        'detection limit is a mass, not ng/g. Divide dry ng/g by 1,000 for mg/kg. Subtract within each pair '
        'before aggregation; the depth contrast is not a time trend.',
        {**_ASSAY, 'positions': ('Distinct positions with both depth measurements.', 'positions'),
         **{f'{k}_{stat}': (f'{label} of {desc}.', 'mg/kg') for stat, label in _STATS.items()
            for k, desc in [('surface', 'top concentrations'), ('deep', 'bottom concentrations'),
                            ('difference', 'top minus bottom concentrations at matched positions')]}},
        _mercury(fine))

    for number, survey, notes in (
        (150832, 'NAGS', 'Northern Territory and Queensland. Exclude five records west of the metadata extent. '
                         'Field duplicates are not labelled; distinct positions need not be independent.'),
        (150833, 'NGSA', 'National survey. Use the documented top outlet samples, despite the generic borehole '
                         'specimen code. Exclude Duplicate 2 by matching site and sample IDs to the 2007–2009 '
                         'NGSA lithium series (remove fraction suffix; check coordinates within rounding). '
                         f'Duplicate codes: {_credit(149233)}'),
    ):
        with _download(work, number) as file, ZipFile(file) as archive:
            rows = list(_mineralogy(archive, survey, primary))
        yield _dataset(number,
            f'{survey}: matched cation exchange capacity and bulk X-ray diffraction of top outlet sediment (0–10 cm).',
            f'Oborski et al. (2026). {notes} Match XRD and CEC CSVs on sample number, trimmed sample ID, site '
            'ID and coordinates (100 m nominal accuracy). Sietronics bulk XRD and ALS cation exchange capacity '
            '(Rayment & Lyons 2011, ICP-OES), May 2025–January 2026. Use only samples with positive numeric '
            'values for all four properties. Drop below-limit flags, non-detections and phases not refined '
            '(blanks). This selection can bias values upwards. Take medians by coordinate pair before computing '
            'regional distributions across at least five distinct positions. These selected components are not '
            'a complete mineral balance.',
            {'positions': ('Distinct reported positions supplying all four measurements.', 'positions'),
             'samples': ('Matched samples before combining repeated positions.', 'samples'),
             **{f'{k}_{stat}': (f'{label} of position medians for {column.split(" (")[0].lower()}.',
                               'cmol/kg' if k == 'cec' else 'wt%')
                for k, column in _PHASES.items() for stat, label in _STATS.items()}}, rows)
