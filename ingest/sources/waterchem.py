"""BC Regional Geochemical Survey water assays, georegistered by sample and report."""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pyogrio
import requests


_BC = 'https://catalogue.data.gov.bc.ca'
_WATER = 'c3dbb093-da74-43ce-af2b-7aeb10bd6aa9'
_HYDRO = '49a73c36-4a25-4be5-b6d1-abd020fb031a'
_WATER_SHA = 'aaf02a30fef0787ec0a08dcfafba2ada65c40b75b7dd88035a2b188f580ded12'
_HYDRO_SHA = 'b4877ed75623aaf970937f1abb02aa56ea637442f8610f15469e00d5a7890942'
_MEDIA = {'STRM': 'Stream water', 'LAKE': 'Lake water', 'SPRING': 'Spring water'}

# Positive list from the 2015 headings and the RGS2020 hydro dictionary. The
# generic ICP suffix does not identify the finish for most major elements.
_TRACE = {
    'Ag': 'Silver', 'Al': 'Aluminium', 'As': 'Arsenic', 'Au': 'Gold', 'B': 'Boron', 'Ba': 'Barium',
    'Be': 'Beryllium', 'Bi': 'Bismuth', 'Br': 'Bromine', 'Cd': 'Cadmium', 'Ce': 'Cerium',
    'Co': 'Cobalt', 'Cr': 'Chromium', 'Cs': 'Caesium', 'Cu': 'Copper', 'Dy': 'Dysprosium',
    'Er': 'Erbium', 'Eu': 'Europium', 'Ga': 'Gallium', 'Gd': 'Gadolinium', 'Ge': 'Germanium',
    'Hf': 'Hafnium', 'Ho': 'Holmium', 'I': 'Iodine', 'In': 'Indium', 'La': 'Lanthanum',
    'Li': 'Lithium', 'Lu': 'Lutetium', 'Mn': 'Manganese', 'Mo': 'Molybdenum', 'Nb': 'Niobium',
    'Nd': 'Neodymium', 'Ni': 'Nickel', 'Os': 'Osmium', 'Pb': 'Lead', 'Pd': 'Palladium',
    'Pr': 'Praseodymium', 'Pt': 'Platinum', 'Rb': 'Rubidium', 'Re': 'Rhenium', 'Ru': 'Ruthenium',
    'Sb': 'Antimony', 'Sc': 'Scandium', 'Se': 'Selenium', 'Sm': 'Samarium', 'Sn': 'Tin',
    'Sr': 'Strontium', 'Ta': 'Tantalum', 'Tb': 'Terbium', 'Te': 'Tellurium', 'Ti': 'Titanium',
    'Tl': 'Thallium', 'Tm': 'Thulium', 'V': 'Vanadium', 'W': 'Tungsten', 'Y': 'Yttrium',
    'Yb': 'Ytterbium', 'Zn': 'Zinc', 'Zr': 'Zirconium',
}
_MAJOR = {'Ca': 'Calcium', 'Fe': 'Iron', 'K': 'Potassium', 'Mg': 'Magnesium', 'Na': 'Sodium',
          'P': 'Phosphorus', 'S': 'Sulphur', 'Si': 'Silicon'}
_IC = 'Ion chromatography, untreated water'
_COLUMNS = {
    **{f'{s}_FAw_ICPMS_ppb': (s, name, 'ICP-MS, filtered and acidified water') for s, name in _TRACE.items()},
    **{f'{s}_FAw_ICP_ppm': (s, name, ('ICP-ES' if s in ('P', 'S') else 'ICP-MS or ICP-ES')
                           + ', filtered and acidified water') for s, name in _MAJOR.items()},
    'Cl-_w_IC_ppm': ('Cl', 'Chloride', _IC), 'F-_w_IC_ppb': ('F', 'Fluoride', _IC),
    'NO3-_w_IC_ppm': (None, 'Nitrate', _IC), 'SO4-_w_IC_ppm': (None, 'Sulphate', _IC),
    'TAlk_w_TIT_ppm': (None, 'Total alkalinity', 'Titration, untreated water'),
    'TDS_GCE_PPM': (None, 'Total dissolved solids', 'Combination meter, untreated water'),
}
_FIELDS = {
    'symbol': ('Element symbol, including Cl for chloride and F for fluoride. Null for other non-element results.', None),
    'analyte': ('Element, ion or bulk water property as measured.', None),
    'medium': ('Water type from the linked survey record.', None),
    'method': ('Analytical method and water preparation.', None),
    'source_field': ('Measurement column in the 2015 water workbook.', None),
    'source_unit': ('Original unit before conversion to parts per billion.', None),
    'reports': ('Original release code from the water workbook.', None),
    'first_year': ('Earliest collection or survey completion year contributing.', 'year'),
    'last_year': ('Latest collection or survey completion year contributing.', 'year'),
    'positions': ('Distinct reported positions with results, including non-detects.', 'positions'),
    'assays': ('Determinations before taking position medians, including non-detects.', 'determinations'),
    'below': ('Determinations flagged below detection.', 'determinations'),
    'limit_min': ('Smallest limit encoded by a non-detect, if any.', 'ppb'),
    'limit_max': ('Largest limit encoded by a non-detect, if any.', 'ppb'),
    'p25_low': ('Lower bound on the lower quartile of position medians, if resolved.', 'ppb'),
    'p25_high': ('Upper bound on the lower quartile of position medians.', 'ppb'),
    'median_low': ('Lower bound on the median of position medians, if resolved.', 'ppb'),
    'median_high': ('Upper bound on the median of position medians.', 'ppb'),
    'p75_low': ('Lower bound on the upper quartile of position medians, if resolved.', 'ppb'),
    'p75_high': ('Upper bound on the upper quartile of position medians.', 'ppb'),
}


def _workbook(session, root, uid, resource, filename, sha):
    url = f'{_BC}/dataset/{uid}/resource/{resource}/download/{filename}'
    with session.get(_BC + '/api/3/action/package_show', params={'id': uid}, timeout=(15, 60)) as response:
        response.raise_for_status()
        package = response.json()['result']
    if (package['id'] != uid or package['private'] or package['state'] != 'active'
            or package['security_class'] != 'PUBLIC' or package['download_audience'] != 'Public'
            or package['organization']['name'] != 'bc-geological-survey' or package['license_id'] != '2'
            or package['license_title'] != 'Open Government Licence - British Columbia'
            or not any(r['url'] == url and r['state'] == 'active' and r['resource_access_method'] == 'direct access'
                       for r in package['resources'])):
        raise ValueError(f'Review BC water survey rights and distribution: {uid}')
    path = root / filename
    digest = hashlib.sha256()
    with session.get(url, stream=True, allow_redirects=False, timeout=(15, 90)) as response:
        response.raise_for_status()
        with path.open('wb') as out:
            for block in response.iter_content(128 * 1024):
                digest.update(block)
                out.write(block)
    if digest.hexdigest() != sha:
        raise ValueError(f'Review revised BC water survey workbook: {filename}')
    return path


def _samples(session, root):
    water = _workbook(session, root, _WATER, '09300073-2f1a-4185-9030-1269733c4acc',
                      '2015watergeochemistry.xlsx', _WATER_SHA)
    hydro = _workbook(session, root, _HYDRO, 'd55bab93-e73e-497a-9cb3-08b579693f42',
                      'rgs2020_data.xlsx', _HYDRO_SHA)
    keys = ['MASTERID', 'REPORT']
    data = pyogrio.read_dataframe(water, layer='Water_geochemistry', columns=[*keys, *_COLUMNS])
    sites = pyogrio.read_dataframe(hydro, layer='hydro', columns=[*keys, 'LONG', 'LAT', 'TYPE2', 'YEAR', 'STATUS'])
    if (len(data) != 4332 or data.MASTERID.nunique() != 4332
            or len(sites) != 3500 or sites.MASTERID.nunique() != 3500):
        raise ValueError('Incomplete or duplicate BC water sample keys')
    paired = data.merge(sites, on=keys, validate='one_to_one')
    if (len(paired) != 3434 or not paired.LONG.between(-139, -114).all() or not paired.LAT.between(48, 60).all()
            or not paired.YEAR.between(1993, 2004).all() or not paired.TYPE2.isin(_MEDIA).all()
            or not paired.STATUS.isin([0, 10, 20]).all()):
        raise ValueError('Unexpected BC hydro linkage, geography or survey type')
    # In this report the two workbooks label Fe as ppm but differ by 1,000×.
    paired.loc[paired.REPORT == 'OF 1999-06/GSC OF 3704', 'Fe_FAw_ICP_ppm'] = None
    return paired.loc[paired.STATUS.isin([0, 10])].drop(columns=['MASTERID', 'STATUS'])


# Signed limits sort before every measured concentration. Discrete ranks keep
# these markers out of arithmetic: a negative lower endpoint becomes null.
_QUARTILES = '''
    WITH readings AS (
        UNPIVOT water ON COLUMNS(* EXCLUDE (LONG, LAT, TYPE2, REPORT, YEAR)) INTO NAME col VALUE v
    ), positions AS (
        SELECT LONG, LAT, TYPE2, REPORT, col, min(YEAR) AS first_year, max(YEAR) AS last_year,
               count(*) AS n, count_if(v < 0) AS below,
               min(-v) FILTER (v < 0) AS min_limit, max(-v) FILTER (v < 0) AS max_limit,
               quantile_disc(v, 0.5) AS lo, quantile_disc(abs(v), 0.5) AS hi
        FROM readings WHERE v <> 0 GROUP BY LONG, LAT, TYPE2, REPORT, col
    )
    SELECT floor(LONG*2)::INTEGER, floor(LAT*2)::INTEGER, TYPE2, REPORT, col,
           min(first_year), max(last_year), count(*), sum(n), sum(below), min(min_limit), max(max_limit),
           quantile_disc(lo, [0.25,0.5,0.75]), quantile_disc(hi, [0.25,0.5,0.75])
    FROM positions GROUP BY 1, 2, 3, 4, 5 HAVING count(*) >= 5
'''


def _rows(data):
    with duckdb.connect(config={'threads': 1, 'memory_limit': '512MB'}) as db:
        db.register('water', data)
        for i, j, kind, report, col, start, end, sites, n, below, low, high, lo, hi in db.execute(_QUARTILES).fetchall():
            symbol, analyte, method = _COLUMNS[col]
            unit = col.rsplit('_', 1)[1].lower()
            scale = 1000 if unit == 'ppm' else 1
            props = dict(symbol=symbol, analyte=analyte, method=method, medium=_MEDIA[kind], reports=report,
                         source_field=col, source_unit=unit, first_year=start, last_year=end,
                         positions=sites, assays=n, below=below, limit_min=low * scale if below else None,
                         limit_max=high * scale if below else None)
            for name, a, b in zip(('p25', 'median', 'p75'), lo, hi, strict=True):
                props[name + '_low'] = a * scale if a > 0 else None
                props[name + '_high'] = b * scale
            key = hashlib.sha256(f'{kind}|{report}|{col}'.encode()).hexdigest()[:20]
            yield dict(id=f'{i+360}-{j+180}-{key}', west=i/2, south=j/2, east=(i+1)/2, north=(j+1)/2,
                       properties=props)


def build(work: Path):
    with requests.Session() as session, TemporaryDirectory(dir=work) as tmp:
        samples = _samples(session, Path(tmp))
    yield dict(id='ckan-' + _WATER, source='https://open.canada.ca/data/en/dataset/' + _WATER,
               title='British Columbia Regional Geochemical Survey: stream, lake and spring water',
               publisher='British Columbia Geological Survey', region='British Columbia, Canada', topic='Geochemistry',
               license='Open Government Licence – British Columbia', published=None,
               license_url='https://www2.gov.bc.ca/gov/content/data/open-data/open-government-licence-bc',
               description='Regional water chemistry from 1993–2004 surveys. Compare copper, lithium, zinc, rare earths, '
                           'major elements, ions and bulk water properties by water type, method and report.',
               methodology=(
                   'Contains information licensed under the Open Government Licence – British Columbia. '
                   'Survey 28 adaptation of Regional Geochemical Stream Water Sampling, 2015watergeochemistry.xlsx '
                   f'(Water_geochemistry, SHA-256 {_WATER_SHA}). The 2014-12-16 catalogue date predates this workbook, '
                   'added 2016-03-30; exact publication date unknown. Link to BCGS Regional Geochemical Survey Data '
                   f'(https://open.canada.ca/data/en/dataset/{_HYDRO}), 2020-05-08, RGS2020_data.xlsx '
                   f'(hydro, SHA-256 {_HYDRO_SHA}); use its companion hydro and Laboratories dictionaries. '
                   'Match 3,434 of 4,332 water samples one-to-one on MASTERID and REPORT for type, survey year, '
                   'duplicate status and NAD83 LONG/LAT, used as approximate WGS84. Do not supplement measurements '
                   'from 2020. Omit 898 unmatched fluoride or sulphate records with conflicting method labels and '
                   'iron from OF 1999-06/GSC OF 3704 because the ppm tables differ by a factor of 1,000. Keep '
                   'routine samples and first field duplicates (STATUS 0 or 10). Exclude blanks and zeros. '
                   'Negative codes are below detection, not measurements; some original values at the limit were '
                   'reclassified. Multiply ppm by 1,000 for ppb; no conversion to mass per litre. Rank non-detects '
                   'below all positives for lower bounds and at their absolute limits for upper bounds. Null lower '
                   'bounds mean the rank is censored. Take nearest-rank medians per position, then nearest-rank '
                   'quartiles across positions (lower middle for even counts). Require five distinct positions per '
                   '0.5° cell, water type, report and column. Bounds describe censoring only. Samples recur across '
                   'analytes. Not a water safety assessment or a measure of mineral resources.'),
               fields={k: dict(description=d, unit=u) for k, (d, u) in _FIELDS.items()}, rows=_rows(samples))
