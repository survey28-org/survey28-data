"""Method-specific regional distributions from historical Canadian laboratory tables.

Never turn an unavailable assay into a zero or treat a signed limit as a
measurement. Keep sample provenance, analytical methods and media separate;
field repeats and co-located records cannot increase spatial support.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from pathlib import Path
import re
from shutil import copyfileobj
import sqlite3
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import duckdb
import numpy as np
import pyogrio
import requests

from ingest.sources import canada
from ingest.sources.assays import _ELEMENTS


_BC = '49a73c36-4a25-4be5-b6d1-abd020fb031a'
_YK = '3424abc1-8da0-41ee-a14d-d8e82ad9e94f'
_BC_DATA = (f'https://catalogue.data.gov.bc.ca/dataset/{_BC}/resource/'
            'd55bab93-e73e-497a-9cb3-08b579693f42/download/rgs2020_data.xlsx')
_BC_SHA = 'b4877ed75623aaf970937f1abb02aa56ea637442f8610f15469e00d5a7890942'
_YK_LAYER = 'Regional_Geochemical_Surveys_RGS_All_250k'
_YK_ROOT = f'https://map-data.service.yukon.ca/GeoYukon/Geological/{_YK_LAYER}/'
_NAMES = {**_ELEMENTS, 'Au': 'Gold', 'Be': 'Beryllium', 'Cs': 'Caesium', 'Fe': 'Iron',
          'Mn': 'Manganese', 'Pd': 'Palladium', 'Pt': 'Platinum', 'Re': 'Rhenium'}
_SCALE = {'ppm': 1, 'ppb': 0.001, '%': 10000}
_MEDIA = {'STRM': 'Stream sediment', 'LAKE': 'Lake sediment', 'MOSS': 'Moss-mat sediment',
          'SPRING': 'Spring sediment'}

# The litho dictionary identifies the digestion/finish by analyte, not just
# the suffix. In particular Fe is not an oxide, Au1/Au2 are replicates and
# the Pd_ICP_PPB heading conflicts with its description. Do not infer those.
_ICP = 'Ag As Au Ba Be Bi Cd Ce Co Cr Cs Cu Ga La Li Mn Mo Nb Ni Pb Pt Rb Re Sb Se Sn Ta Te V W Y Zn Zr'
_BC_METHODS = (
    ('ICP', _ICP, 'Aqua regia, ICP-MS'),
    ('ICP', 'Fe', 'Aqua regia, ICP-MS or ICP emission'),
    ('INA', 'Ag As Au Ba Cd Ce Co Cr Cs Fe La Mo Nd Ni Rb Sb Sc Se Sn Ta W Zn Zr',
     'Instrumental neutron activation analysis'),
    ('AAS', 'Ag Cd Co Cr Cu Fe Mn Mo Ni Pb Zn', 'Aqua regia, atomic absorption'),
    ('AAS', 'As Se', 'Aqua regia, hydride generation atomic absorption'),
    ('AAS', 'Sb', 'HCl–KClO₂ digestion, hydride generation atomic absorption'),
    ('AAS', 'Bi', 'HCl–KClO₂ digestion, atomic absorption'),
    ('AAS', 'Sn', 'Ammonium iodide fusion, atomic absorption'),
    ('AAS', 'Ba', 'HF–HClO₄–HNO₃ digestion, atomic absorption'),
    ('AAS', 'V', 'HF–HCl–HNO₃ digestion, atomic absorption'),
    ('CLR', 'W', 'Potassium bisulphate fusion, dithiol colorimetry'),
    ('FA', 'Au', 'Lead collection fire assay; AAS, DCP, INAA or ICP-MS finish'),
    ('FA', 'Ag', 'Palladium collection fire assay, atomic absorption'),
    ('FA', 'Pt Pd', 'Lead collection fire assay, ICP-MS'),
)
_YK_METHODS = (('ICP', _ICP + ' Fe Pd', 'Partial digestion (typically aqua regia), ICP-MS'),)


def _columns(packages, *, uppercase=False):
    columns = {}
    for code, elements, method in packages:
        for symbol in elements.split():
            if symbol == 'Fe':
                unit = 'PCT'
            elif symbol in ('Au', 'Pd', 'Pt', 'Re') or (symbol == 'Ag' and code == 'ICP'):
                unit = 'PPB'
            else:
                unit = 'PPM'
            name = f'{symbol}_{code}_{unit}'
            columns[name.upper() if uppercase else name] = symbol, '%' if unit == 'PCT' else unit.lower(), method
    return columns


_FIELDS = {
    'symbol': ('Element symbol.', None), 'element': ('Element name.', None),
    'medium': ('Sample material, as classified by the survey.', None),
    'method': ('Analytical method, including preparation or finish where identified.', None),
    'source_field': ('Assay column in the source table.', None),
    'source_unit': ('Unit in the source before conversion to mg/kg.', None),
    'reports': ('Original release followed by any archive reanalysis releases linked to the samples.', None),
    'first_year': ('Earliest reported collection or survey year, not the year of analysis.', 'year'),
    'last_year': ('Latest reported collection or survey year, not the year of analysis.', 'year'),
    'positions': ('Distinct reported positions with results, including non-detects.', 'positions'),
    'assays': ('Contributing determinations before taking position medians.', 'determinations'),
    'below': ('Determinations flagged below detection; included in assays.', 'determinations'),
    'p25_low': ('Lower bound on the lower quartile of position medians.', 'mg/kg'),
    'p25_high': ('Upper bound on the lower quartile of position medians.', 'mg/kg'),
    'median_low': ('Lower bound on the median of position medians.', 'mg/kg'),
    'median_high': ('Upper bound on the median of position medians.', 'mg/kg'),
    'p75_low': ('Lower bound on the upper quartile of position medians.', 'mg/kg'),
    'p75_high': ('Upper bound on the upper quartile of position medians.', 'mg/kg'),
}
_METHOD = (
    ' Omit blanks and zeros. Treat negative detection codes as intervals from zero to the absolute '
    'limit, not negative concentrations. Use reported positives, which may include capped results. '
    'Convert ppm directly, ppb × 0.001 and weight percent × 10,000 to mg/kg. Take medians at each '
    'coordinate pair and inclusive quartiles across positions, separately for each endpoint. Require '
    'at least five distinct positions per 0.5° cell, report group, medium and assay column. Bounds '
    'describe censoring only. Sampling density, sample preparation, detection limits and recoveries '
    'vary. Methods can overlap on the same samples. These are not estimates of ore grades or resources.'
)


def _fields(**extra):
    return {k: {'description': desc, 'unit': unit} for k, (desc, unit) in (_FIELDS | extra).items()}


def _package(session, uid, licence_id, resource):
    package = canada._json(session, canada._CANADA + '/api/3/action/package_show', id=uid)['result']
    if (package['id'] != uid or package['private'] or package['state'] != 'active'
            or package['type'] != 'dataset' or package['restrictions'] != 'unrestricted'
            or package['license_id'] != licence_id
            or not any(r['url'] == resource and r['state'] == 'active' for r in package['resources'])):
        raise ValueError(f'Review access, licence or distribution for {uid}')
    return package


def _metadata(session, uid, licence_id, region, publisher, title, description, resource):
    package = _package(session, uid, licence_id, resource)
    licence, terms = (('Open Government Licence – British Columbia', package['license_url'])
                      if licence_id == 'bc-oglbc' else canada._LICENCES[licence_id])
    return dict(id=f'ckan-{uid}', topic='Geochemistry', region=f'{region}, Canada', publisher=publisher,
                title=title, description=description, license=licence, license_url=terms,
                source=canada._CANADA + '/en/dataset/' + uid)


# Work one source column at a time: no multi-million-row unpivot. Co-located
# determinations have a single vote irrespective of field sampling intensity.
_QUARTILES = """
    WITH positions AS (
        SELECT x, y, medium, reports, min(yr) AS first_year, max(yr) AS last_year,
               count(*) AS n, count_if(v < 0) AS below,
               median(greatest(0, v)) AS lo, median(abs(v)) AS hi
        FROM ({source}) WHERE v <> 0
        GROUP BY x, y, medium, reports
    )
    SELECT floor(x*2)::INTEGER, floor(y*2)::INTEGER, medium, reports,
           min(first_year), max(last_year), count(*), sum(n), sum(below),
           quantile_cont(lo, [0.25,0.5,0.75]), quantile_cont(hi, [0.25,0.5,0.75])
    FROM positions GROUP BY 1, 2, 3, 4 HAVING count(*) >= 5
"""


def _cell(i, j, props, lo, hi):
    factor = _SCALE[props['source_unit']]
    for name, a, b in zip(('p25', 'median', 'p75'), lo, hi, strict=True):
        props[name + '_low'] = a * factor
        props[name + '_high'] = b * factor
    identity = '|'.join(props.get(k, '') for k in (
        'medium', 'reports', 'source_field', 'symbol', 'method_code', 'capture'))
    key = hashlib.sha256(identity.encode()).hexdigest()[:20]
    return dict(id=f'{i+360}-{j+180}-{key}', west=i/2, south=j/2, east=(i+1)/2, north=(j+1)/2,
                properties=props)


def _rows(db, source, column, assay, labs=None):
    symbol, unit, method = assay
    for i, j, medium, reports, start, end, sites, n, below, lo, hi in db.execute(
            _QUARTILES.format(source=source)).fetchall():
        props = dict(symbol=symbol, element=_NAMES[symbol], source_field=column, source_unit=unit,
                     method=method, medium=medium, reports=reports, first_year=start, last_year=end,
                     positions=sites, assays=n, below=below)
        if labs is not None:
            matches = [labs[ref] for ref in reports.split('; ') if ref in labs]
            props['laboratory'] = matches[0] if len(matches) == 1 else None
        yield _cell(i, j, props, lo, hi)


def _sediment(data, assays, labs=None):
    if data[['x', 'y', 'medium', 'reports', 'yr']].isna().any().any() or canada._unsafe(*data.reports.unique()):
        raise ValueError('Missing or unsuitable sediment provenance')
    with duckdb.connect(config={'threads': 1, 'memory_limit': '512MB'}) as db:
        db.register('sediment', data)
        for col, assay in assays.items():
            values = data[col].dropna()
            if values.empty or not np.isfinite(values).all() or values.abs().max() * _SCALE[assay[1]] > 1e6:
                raise ValueError(f'Empty or invalid assay column {col}')
            sql = f'SELECT x, y, medium, reports, yr, "{col}" AS v FROM sediment'
            lookup = None if labs is None else labs.get(col.split('_')[1], {})
            yield from _rows(db, sql, col, assay, lookup)


def _bc_labs(path):
    # An all-text spreadsheet may come through with its headings as row 1.
    table = pyogrio.read_dataframe(path, layer='laboratories')
    if 'Data_Source' not in table:
        table.columns = table.iloc[0]
        table = table.iloc[1:]
    table = table.set_index(table.Data_Source.str.replace('/ ', '/', regex=False), verify_integrity=True)
    return {code: table[key].dropna().str.split(',').str[0].to_dict()
            for code, key in [('ICP', 'LAB_ICP'), ('AAS', 'LAB_AAS'), ('INA', 'LAB_INAA')]}


def _british_columbia(session, root):
    meta = _metadata(session, _BC, 'bc-oglbc', 'British Columbia', 'British Columbia Geological Survey',
                     'British Columbia Regional Geochemical Survey: sediment assays',
                     'Gold, copper, silver, nickel, lithium, platinum-group metals and other elements in '
                     'stream, lake, moss-mat and spring sediments. Compare original surveys and archived '
                     'material across laboratory methods without treating non-detects as zero.', _BC_DATA)
    path = root / 'rgs2020_data.xlsx'
    if canada._download(session, _BC_DATA, path) != _BC_SHA:
        raise ValueError('Review revised BC survey workbook against the GeoFile 2020-08 dictionary')
    assays = _columns(_BC_METHODS)
    refs = ['ORIGINAL_REP', 'UPDATE_REP1', 'UPDATE_REP2', 'UPDATE_REP3']
    data = pyogrio.read_dataframe(path, layer='litho', columns=[
        'MASTERID', 'TYPE2', 'STATUS', 'YEAR', 'LONG', 'LAT', *refs, *assays])
    if (len(data) != 65008 or data.MASTERID.nunique() != len(data) or data.ORIGINAL_REP.isna().any()
            or not data.LONG.between(-140, -114).all() or not data.LAT.between(48, 60).all()):
        raise ValueError('Incomplete or misplaced BC sediment sample table')
    data = data[data.STATUS.isin([0, 10])].rename(columns={'LONG': 'x', 'LAT': 'y', 'YEAR': 'yr'})
    data['medium'] = data.TYPE2.map(_MEDIA)
    data['reports'] = data[refs].apply(lambda row: '; '.join(v for v in row if v), axis=1)
    return dict(meta, published='2020-05-08', fields=_fields(laboratory=(
        'Lab where exactly one linked report lists one for this method family. Otherwise unknown.', None)),
        methodology=(
            'Contains information licensed under the Open Government Licence – British Columbia. '
            'Han and Rukhlov, BCGS GeoFile 2020-08, RGS2020_data.xlsx, litho and laboratories; '
            f'SHA-256 {_BC_SHA}. Publication date from the BC catalogue, not the 2011 registry date. '
            'Use routine and first field duplicate samples (STATUS 0 or 10), not second field duplicates '
            'or repeat assay columns. Use NAD83 LONG/LAT as approximate geographic coordinates. YEAR '
            'is survey completion or collection. Keep ORIGINAL_REP and all UPDATE_REP references as a '
            'sample history, not a per-result citation. Match LAB_AAS, LAB_INAA or LAB_ICP only when '
            'unambiguous. RGS2020_metadata.xlsx documents standardization to negative limits; some '
            'values originally equal to the limit were reclassified. Aqua regia is a partial digestion.'
            + _METHOD), rows=_sediment(data, assays, _bc_labs(path)))


def _yukon(session, root):
    meta = _metadata(session, _YK, 'yk-oglyk', 'Yukon', 'Yukon Geological Survey',
                     'Yukon Regional Geochemical Surveys: archived stream sediment reanalyses',
                     'Reanalysis of 1976–1995 stream sediments by ICP-MS. Compare copper, gold, zinc, '
                     'tungsten, silver and other elements by original and reanalysis Open File.', _YK_ROOT)
    path = root / (_YK_LAYER + '.fgdb.zip')
    digest = canada._download(session, _YK_ROOT + path.name, path)
    assays = _columns(_YK_METHODS, uppercase=True)
    data = pyogrio.read_dataframe(f'/vsizip/{path}/{_YK_LAYER}.gdb', layer=_YK_LAYER, columns=[
        'SAMPLE_ID', 'YEAR', 'REPEAT_STATION', 'OPEN_FILE_ORIGINAL', 'OPEN_FILE_REANALYSIS', *assays])
    if data.crs.to_epsg() != 3578 or len(data) != 31380 or data.SAMPLE_ID.nunique() != len(data):
        raise ValueError('Review revised Yukon regional survey')
    data = data[data.OPEN_FILE_REANALYSIS.notna() & data.REPEAT_STATION.eq(0)].to_crs(4326)
    data['x'], data['y'] = data.geometry.x, data.geometry.y
    del data['geometry']
    data['yr'] = data.YEAR.astype(int)
    if (len(data) != 20722 or not data.yr.between(1976, 1995).all()
            or not data.x.between(-142, -126).all() or not data.y.between(59, 70).all()):
        raise ValueError('Unexpected Yukon archive cohort or location')
    data['medium'] = 'Stream sediment, <177 µm'
    data['reports'] = data.OPEN_FILE_ORIGINAL + '; ' + data.OPEN_FILE_REANALYSIS
    for name in assays:
        data[name] = data[name].replace(-9999, np.nan)
    return dict(meta, published='2020-11-02', fields=_fields(), methodology=(
        'Contains information licensed under the Open Government Licence – Yukon. GeoYukon, Regional '
        'Geochemical Surveys – All – 250k, November 2020 compilation, FGDB ZIP SHA-256 '
        f'{digest}. Select all non-repeat stations (REPEAT_STATION 0) with an explicit reanalysis '
        'Open File. Use ICP-MS columns only, not legacy determinations or sample weights. Transform '
        'EPSG:3578 feature points to WGS84. YEAR refers to original sampling. Exclude -9999, the '
        'unavailable-data code shared across the analytical panel, before interpreting minus signs '
        'as below-limit results (e.g. YGS Open File 2012-6, readme). The partial digest does not '
        'fully recover resistant minerals. Small aliquots give poor precision for gold.' + _METHOD),
        rows=_sediment(data, assays))


_QC = '6cc7468b-c687-4eca-a3ae-cdd1e63d90b4'
_DOCS = '7dcb80a6-eb36-47fd-88d7-5f61562cc48a'
_QC_ROOT = 'https://gq.mines.gouv.qc.ca/documents/SIGEOM/TOUTQC/FRA/GPKG/'
# The province replaces these distributions in place. Pin the matched pair:
# an EXAMINE update can reclassify or withdraw an older report.
_QC_FILES = {
    'Geochimie': (1011292581, 'aad2fabe09aed2d5bc0c2b53b9cc26381caadae987f57abc4bdc31052e181666'),
    'Examine': (48656836, 'dbcf8325558b802a82fdd24eacfc97438676e0365667c8b6e2ff9242b91f82b2'),
}
_ROCKS = {'ER': 'In-place outcrop', 'AC': 'Compiled outcrop', 'BE': 'Glacial erratic'}
_CAPTURE = {'C': 'Manual compilation', 'I': 'Automated extraction from reports'}
_TECHNIQUES = {
    'AA': 'Atomic absorption', 'AN': 'Neutron activation analysis', 'CG': 'Classical chemical analysis',
    'CO': 'Colorimetry', 'FX': 'X-ray fluorescence', 'ICP': 'ICP-MS, AES or OES',
    'PL': 'Plasma emission', 'SM': 'Mass spectrometry', 'PY': 'Fire assay',
    'AR_ICP': 'Aqua regia, ICP-AES/OES', 'AR_SM': 'Aqua regia, ICP-MS',
    'AR_AA': 'Aqua regia, atomic absorption', 'DT_ICP': 'Four-acid digestion, ICP-AES/OES',
    'DT_AA': 'Four-acid digestion, atomic absorption', 'DT_SM': 'Four-acid digestion, ICP-MS',
    'FUS_SM': 'Lithium borate fusion, ICP-MS', 'FUS_ICP': 'Lithium borate fusion, ICP-AES/OES',
    'FUS_NA': 'Sodium peroxide fusion, ICP-MS', 'FUS_NA_ICP': 'Sodium peroxide fusion, ICP-AES/OES',
    'FUS_FX': 'Lithium borate fusion, X-ray fluorescence',
    'PY_AA': 'Fire assay, atomic absorption', 'PY_AG': 'Fire assay, gravimetry',
    'PY_AN': 'Fire assay, neutron activation', 'PY_ICP': 'Fire assay, ICP-AES/OES',
    'PY_PCC': 'Fire assay, direct current plasma', 'PY_SM': 'Fire assay, ICP-MS',
}
_OMIT_FR = re.compile(r'urani|thorif|radiom[eé]tr|nucl[eé]air|militair|explosi[fv]|patrimoine|'
                      r'territoire sacr[eé]|r[eé]serve indienne|arch[eé]olog|s[eé]pultur', re.I)


def _quebec_archive(work, root, product):
    size, expected = _QC_FILES[product]
    name = f'SIGEOM_QC_{product}_GPKG.zip'
    archive = work / name
    # A verified, pre-staged snapshot can also be used after a portal refresh.
    if not archive.exists():
        archive = root / name
        block = 16 << 20

        def fetch(start):
            end = min(start + block, size) - 1
            headers = {'Range': f'bytes={start}-{end}', 'Accept-Encoding': 'identity'}
            with requests.get(_QC_ROOT + name, headers=headers, stream=True, timeout=(45, 150)) as response:
                response.raise_for_status()
                if (response.status_code != 206
                        or response.headers['Content-Range'] != f'bytes {start}-{end}/{size}'):
                    raise ValueError(f'Review updated Québec archive {name}')
                with archive.open('r+b') as dest:
                    dest.seek(start)
                    for chunk in response.iter_content(1 << 20):
                        dest.write(chunk)
                    if dest.tell() != end + 1:
                        raise ValueError(f'Incomplete range in {name}')

        archive.touch()
        with ThreadPoolExecutor(max_workers=2) as pool:
            for _ in pool.map(fetch, range(0, size, block)):
                pass
    with archive.open('rb') as src:
        if hashlib.file_digest(src, 'sha256').hexdigest() != expected:
            raise ValueError(f'Incomplete or revised SIGÉOM distribution: {name}')
    path = root / f'{product}.gpkg'
    with ZipFile(archive) as z, z.open('sigeom.gpkg') as src, path.open('wb') as dst:
        copyfileobj(src, dst, 1 << 20)
    return path


def _unsafe_rock(*text):
    return canada._unsafe(*text) or any(_OMIT_FR.search(v) for v in text if v)


def _reports(path, cited):
    # Screen both the document text and structured work/mineralization codes.
    # Keep neither the text nor the names of authors, operators or properties.
    sql = """
        SELECT NUMR_RAPR, AN_PUBL, TITRE_DOCM, VAL_RESUM, COMP_INFR_DOCM_1, DESC_PLAN
        FROM E6E02_DOCUMENT WHERE CODE_TYPE_COLC='QERDEM' AND CODE_TYPE_SERIE='ASSMT'
          AND NUMR_RAPR LIKE 'GM %' AND AN_PUBL BETWEEN 1800 AND 2026
          AND NUMR_RAPR NOT IN (
              SELECT NUMR_RAPR FROM E6E23_MINERALISATION WHERE CODE_ELMN_CHIM IN ('U','Th')
              UNION ALL
              SELECT NUMR_RAPR FROM E6R08_DOCUMENT_NATURE_TRAVAUX
              WHERE CODE_NATUR_TRAVA IN ('66','74','103'))
    """
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        return {ref: year for ref, year, *text in db.execute(sql)
                if ref in cited and text[0] and not _unsafe_rock(*text)}


# Unlike the wide exports, R1E03 stores qualifiers separately and may have
# multiple results for one sample and technique. First give each sample one
# vote at its position. Preserve upper-range results as right-censored.
_ROCK_STATS = """
    WITH links AS (
        SELECT NUMR_ECHN_UNIQ, min(NUMR_RAPR) AS ref
        FROM citations GROUP BY 1 HAVING count(*) = 1
    ), eligible AS (
        SELECT s.*, ref AS reports, if(collection_year BETWEEN 1800 AND pub, collection_year, NULL) AS yr
        FROM (SELECT *, year(try_strptime(DATE_ECHN, '%Y%m%d')) AS collection_year FROM sites) s
        JOIN links USING (NUMR_ECHN_UNIQ) JOIN publications USING (ref)
    ), selected AS (
        SELECT s.NUMR_ECHN_UNIQ, s.x, s.y, s.CODE_ENTT_GEOMT AS medium,
               s.CODE_TYPE_ECHN_ROCH AS capture, reports, s.yr,
               a.CODE_ELMN_CHIM AS symbol, a.CODE_METH_ANLS AS technique,
               lower(a.CODE_UNITE_TENR) AS unit, a.TENR AS v, a.CODE_INDC_PLUS_PETT_QUE AS flag
        FROM eligible s JOIN analyses a USING (NUMR_ECHN_UNIQ)
        WHERE a.TENR > 0 AND a.CODE_METH_ANLS IN (SELECT unnest(?))
    ), samples AS (
        SELECT x, y, medium, capture, reports, symbol, technique, unit, NUMR_ECHN_UNIQ, yr,
               count(*) AS n, count_if(flag='<') AS below, count_if(flag='>') AS above,
               median(if(flag='<', 0, v)) AS lo,
               median(if(flag='>', if(unit='ppm', 1e6, 1e9), v)) AS hi
        FROM selected GROUP BY ALL
    ), positions AS (
        SELECT x, y, medium, capture, reports, symbol, technique, unit,
               min(yr) AS first_year, max(yr) AS last_year, count(yr) AS dated, count(*) AS samples,
               sum(n) AS n, sum(below) AS below, sum(above) AS above, median(lo) AS lo, median(hi) AS hi
        FROM samples GROUP BY ALL
    )
    SELECT floor(x*2)::INTEGER, floor(y*2)::INTEGER, medium, capture, reports, symbol, technique, unit,
           min(first_year), max(last_year), sum(dated), sum(samples), count(*), sum(n), sum(below), sum(above),
           quantile_cont(lo, [0.25,0.5,0.75]), quantile_cont(hi, [0.25,0.5,0.75])
    FROM positions GROUP BY ALL HAVING count(*) >= 5
"""


def _rock_rows(path, documents):
    notes = ['COMN_ECHN_ROCH', 'COMN_ECHN_ROCH_GEOLG', 'ERO_VAL_SIGNI', 'ERO_VAL_ANOMA', 'ERO_VAL_INDIC']
    rocks = pyogrio.read_dataframe(path, layer='R1E01_ECHANTILLON_ROCHE',
        columns=['NUMR_ECHN_UNIQ', 'CODE_ENTT_GEOMT', 'CODE_TYPE_ECHN_ROCH', 'DATE_ECHN', *notes],
        where="CODE_TYPE_ECHN_ROCH IN ('C','I') AND CODE_ENTT_GEOMT IN ('ER','AC','BE') AND ERO_IND_HORS_QUEBE='N'")
    if (rocks.crs.to_epsg() != 4269 or rocks.NUMR_ECHN_UNIQ.nunique() != len(rocks)
            or not rocks.geometry.x.between(-81, -57).all() or not rocks.geometry.y.between(44, 64).all()):
        raise ValueError('Review SIGÉOM sample coordinates and identifiers')
    rocks['x'], rocks['y'] = rocks.geometry.x, rocks.geometry.y
    safe = [not _unsafe_rock(*row) for row in rocks[notes].itertuples(index=False, name=None)]
    rocks = rocks.drop(columns=['geometry', *notes]).loc[safe]
    _, citations = pyogrio.read_arrow(path, layer='R1R16_ECHN_ROCHE_DOCUMENT', read_geometry=False,
                                     columns=['NUMR_ECHN_UNIQ', 'NUMR_RAPR'])
    reports = _reports(documents, set(citations['NUMR_RAPR'].unique().to_pylist()))
    _, analyses = pyogrio.read_arrow(path, layer='R1E03_RESULTAT_ANALYSE_ER', read_geometry=False,
        columns=['NUMR_ECHN_UNIQ', 'CODE_ELMN_CHIM', 'CODE_METH_ANLS', 'CODE_UNITE_TENR', 'TENR',
                 'CODE_INDC_PLUS_PETT_QUE'],
        where="CODE_ELMN_CHIM IN ('Au','Cu','Ag','Pt','Pd','Ni','Co','Pb','Zn','Mo','Li','As')")
    if len(citations) != 449572 or len(analyses) != 2782107 or not reports:
        raise ValueError('Incomplete SIGÉOM rock analyses or report links')
    with duckdb.connect(config={'threads': 1, 'memory_limit': '512MB'}) as db:
        db.register('sites', rocks)
        db.register('citations', citations)
        db.register('analyses', analyses)
        db.execute('CREATE TEMP TABLE publications AS SELECT unnest(?) AS ref, unnest(?) AS pub',
                   [list(reports), list(reports.values())])
        if db.execute("""
            SELECT count(*) FROM analyses WHERE CODE_INDC_PLUS_PETT_QUE NOT IN ('', '<', '>')
            OR CODE_INDC_PLUS_PETT_QUE IS NULL OR lower(CODE_UNITE_TENR) IS DISTINCT FROM
                if(CODE_ELMN_CHIM IN ('Au','Pt','Pd'), 'ppb', 'ppm')
            OR TENR > if(lower(CODE_UNITE_TENR)='ppm', 1e6, 1e9)
        """).fetchone()[0]:
            raise ValueError('Unexpected SIGÉOM unit, concentration or qualifier')
        for (i, j, kind, capture, ref, symbol, technique, unit, start, end, dated, samples, sites, n,
             below, above, lo, hi) in db.execute(_ROCK_STATS, [list(_TECHNIQUES)]).fetchall():
            props = dict(symbol=symbol, element=_NAMES[symbol], medium=_ROCKS[kind], capture=_CAPTURE[capture],
                         reports=ref, report_year=reports[ref], first_year=start, last_year=end, dated=dated,
                         source_field='TENR', source_unit=unit, method=_TECHNIQUES[technique], method_code=technique,
                         positions=sites, samples=samples, assays=n, below=below, above=above)
            yield _cell(i, j, props, lo, hi)


def _quebec(session, work, root):
    meta = _metadata(session, _QC, 'qc-cc-by', 'Québec',
        'Géologie Québec, Ministère des Ressources naturelles et des Forêts',
        'Québec SIGÉOM: rock assays from historical exploration reports',
        'Copper, gold, silver, lithium, nickel and seven other elements from outcrops and erratics. '
        'Compare assays within individual assessment reports by laboratory method and distinguish '
        'manual compilation from automated extraction.',
        _QC_ROOT + 'SIGEOM_QC_Geochimie_GPKG.zip')
    _package(session, _DOCS, 'qc-cc-by', _QC_ROOT + 'SIGEOM_QC_Examine_GPKG.zip')
    documents = _quebec_archive(work, root, 'Examine')
    path = _quebec_archive(work, root, 'Geochimie')
    fields = _fields(
        reports=('EXAMINE assessment report number (NUMR_RAPR).', None),
        report_year=('Report publication year (AN_PUBL), not a field or laboratory date.', 'year'),
        first_year=('Earliest usable DATE_ECHN collection year; null if undated.', 'year'),
        last_year=('Latest usable DATE_ECHN collection year; null if undated.', 'year'),
        dated=('Samples with usable collection dates.', 'samples'),
        capture=('How the survey compiled the rock sample from historical records.', None),
        method_code=('SIGÉOM analytical method code (CODE_METH_ANLS).', None),
        samples=('Distinct sample identifiers contributing to position medians.', 'samples'),
        above=('Determinations above the reporting range; included in assays.', 'determinations'))
    return dict(meta, published='2018-02-06', fields=fields, rows=_rock_rows(path, documents), methodology=(
        'Adapted from Géologie Québec, SIGÉOM Géochimie and Document Examine '
        f'(https://open.canada.ca/data/en/dataset/{_DOCS}), CC BY 4.0. The publication date is for '
        'the catalogue entry. Matched 26 December 2026 GeoPackage exports, SHA-256 respectively '
        f'{_QC_FILES["Geochimie"][1]} and {_QC_FILES["Examine"][1]}. Join R1E01, R1R16 and R1E03_ER '
        'by unique sample number. Select manual (C) or automated (I) outcrop and erratic records in '
        'Québec linked to exactly one report, a screened EXAMINE GM assessment (QERDEM, ASSMT). '
        'Omit invalid or post-publication sample dates from year ranges, not from assay counts. '
        'Use 12 elements with identified laboratory methods. In this relational table TENR is the '
        'magnitude; drop nonpositive or missing values. Bound explicit < results by zero and the '
        'reported limit, > results by the limit and the physical ceiling of 1,000,000 mg/kg. '
        'The ceiling is not a measurement. Use ppm directly and divide ppb by 1,000. Take medians '
        'per sample, then per NAD83 position, and inclusive quartiles over at least five positions '
        'per 0.5° cell, report, capture type, medium, method and element, separately by endpoint. '
        'Bounds address censoring only. Legacy digestion details can be incomplete. Transcription, '
        'automated extraction and location errors are possible; check the GM report. Selected specimens '
        'do not establish a deposit grade.'))


def build(work: Path):
    with requests.Session() as session, TemporaryDirectory(dir=work) as tmp:
        root = Path(tmp)
        yield _british_columbia(session, root)
        yield _yukon(session, root)
        yield _quebec(session, work, root)
