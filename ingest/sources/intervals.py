"""Downhole support and censored assays from Geoscience Australia's WA pilot.

The processed file omits report subjects and contains legacy positions. Link
both the accession and collar to open state inventories before binning. Never
infer a drilling date from a report, or an analyte technique from a sample flag.
"""
from datetime import datetime, timezone
import hashlib
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import duckdb
import requests

from ingest.release import canonical, digest
from ingest.sources import corelogs, filings, laboratory
from ingest.sources.canada import _download, _json, _unsafe
from ingest.sources.catalog import _CC_BY, _doi_id


_DOI = '10.26186/150804'
_FILE = '150804_02_0.CSV'
_DATA = 'https://d28rz98at9flks.cloudfront.net/150804/' + _FILE
_SHA = 'c0ab24325c992f75f5679505c0bf4256a96235433b4ab7c684420d3ef1958391'
_WA_ROOT = 'https://catalogue.data.wa.gov.au'
_COLLARS = 'b1fbb22b-bd3f-419f-a577-e2bcb9e6c90c'
_GDB = ('https://warsydprdstadasc.blob.core.windows.net/downloads/dasc/Dynamic/Drillholes/'
        + corelogs._WA + '_GDB.zip')
# Only elemental ppm fields. Keep major oxides, loss on ignition and mixed
# species out of the elemental distributions.
_METALS = 'Ag As Au Bi Ce Co Cr Cu Dy Ga In La Li Mn Mo Nb Nd Ni Pb Pd Pt Sb Sc Sn Ta Te V W Y Zn Zr'.split()
_DRILL = {'AC': 'Air core', 'AUG': 'Auger', 'CORE': 'Diamond core', 'PERC': 'Percussion',
          'RAB': 'Rotary air blast', 'RC': 'Reverse circulation', 'SON': 'Sonic', 'VAC': 'Vacuum'}
_BANDS = (0, 50, 150, 300, 600)


_FIELDS = {
    key: laboratory._FIELDS[key] for key in (
        'symbol', 'element', 'source_field', 'source_unit', 'positions',
        'p25_low', 'p25_high', 'median_low', 'median_high', 'p75_low', 'p75_high')
}
_FIELDS.update({
    'reports': ('Open-file Western Australian Mineral Exploration Index (WAMEX) A-number.', None),
    'report_year': ('WAMEX report year where valid, not sampling year.', 'year'),
    'release_year': ('Year of WAMEX date_released, not necessarily first availability.', 'year'),
    'period_start_year': ('Start year of the reporting window, if dated and ordered.', 'year'),
    'period_end_year': ('End year of the reporting window, if dated and ordered.', 'year'),
    'drill_method': ('Drilling type as coded in the Industry Geochemistry Compilation (IGC).', None),
    'method': ('IGC AnalyticalMethod code: a sample-level proxy, not confirmed per element.', None),
    'digest_method': ('IGC DigestMethod code: a sample-level preparation proxy.', None),
    'depth_from_m': ('Inclusive lower bound on interval midpoint along hole.', 'm'),
    'depth_to_m': ('Exclusive upper bound on interval midpoint; null for the deepest band.', 'm'),
    'holes': ('Distinct linked state collars with this element and interval support.', 'holes'),
    'assays': ('Intervals with a reported value for this element, including presumed non-detects.', 'intervals'),
    'below': ('Negative IGC values interpreted as below detection, included in assays.', 'intervals'),
    'sampled_m': ('Sum of full reported interval lengths for this element, not true thickness.', 'm'),
    'crossing_intervals': ('Intervals extending outside their assigned midpoint band.', 'intervals'),
    'median_span_m': ('Median of position medians of individual interval lengths.', 'm'),
    'median_midpoint_m': ('Median of position medians of along-hole interval midpoints.', 'm'),
})


def _pilot(session, db, work, tmp):
    # A retry can reuse a multi-GB input only if it is the exact reviewed file.
    path = work / _FILE
    if path.exists():
        sha = digest(path)
    else:
        path = tmp / _FILE
        sha = _download(session, _DATA, path)
    if sha != _SHA:
        raise ValueError('Review revised IGC pilot, units, quality flags and licence')
    # Typed projection in one pass. Six decimal places retain all source depths;
    # exact length arithmetic avoids boundary drift and order-sensitive sums.
    columns = ', '.join(f'{k}_ppm::DOUBLE AS {k}_ppm' for k in _METALS)
    parquet = tmp / 'pilot.parquet'
    db.sql(f"""
        SELECT SampleID_State::BIGINT AS sample_id, ReportID::INTEGER AS rid,
               StateHoleID::INTEGER AS hid, LongitudeGDA2020::DOUBLE AS x, LatitudeGDA2020::DOUBLE AS y,
               DepthFrom::DECIMAL(11,6) AS d1, DepthTo::DECIMAL(11,6) AS d2,
               DrillMethod AS drill, DigestMethod AS digest_code, AnalyticalMethod AS technique, {columns}
        FROM read_csv(?, header=true, all_varchar=true) WHERE DataSource='WAMEX'
    """, params=[str(path)]).write_parquet(str(parquet))
    db.read_parquet(str(parquet)).create_view('pilot')
    if db.execute('SELECT count(*), count(DISTINCT hid) FROM pilot').fetchone() != (9063997, 577268):
        raise ValueError('Incomplete Geoscience Australia IGC pilot')


def _permissions(session):
    for uid in (_COLLARS, filings._WA_ID):
        package = _json(session, _WA_ROOT + '/api/3/action/package_show', id=uid)['result']
        if (package['id'] != uid or package['state'] != 'active' or package['private']
                or package['license_id'] != 'cc-by' or package['license_url'] != _CC_BY[1]
                or (uid == filings._WA_ID and not any(r['url'] == filings._WA for r in package['resources']))):
            raise ValueError(f'Review WAMEX open-file licence and distribution: {uid}')


def _reports(session, db):
    ids = [r[0] for r in db.execute('SELECT DISTINCT rid FROM pilot ORDER BY rid').fetchall()]
    if len(ids) != 7706:
        raise ValueError('Incomplete IGC report inventory')
    subjects = ('title', 'abstract', 'project', 'operator', 'author_company', 'keywords',
                'target_commodity', 'report_type')
    fields = ('anumber', *subjects, 'extract_date', 'report_year', 'date_released', 'date_from', 'date_to')
    sha = hashlib.sha256()
    today = datetime.now(timezone.utc).date()
    reports = {}
    stamps = set()
    for offset in range(0, len(ids), 350):
        block = ids[offset:offset + 350]
        page = _json(session, filings._WA + '/query', f='json', returnGeometry='false',
                     outFields=','.join(fields), orderByFields='anumber',
                     where='anumber IN (' + ','.join(map(str, block)) + ')')
        items = [f['attributes'] for f in page['features']]
        if page.get('exceededTransferLimit') or [r['anumber'] for r in items] != block:
            raise ValueError('Incomplete, duplicated or withdrawn WAMEX report links')
        for item in items:
            sha.update(canonical(item))
            stamps.add(item['extract_date'])
            release = filings._day(item['date_released'], today)
            if not release or not item['title'] or any(
                    filings._OMIT.search(item[k] or '') or _unsafe(item[k]) for k in subjects):
                continue
            year = item['report_year']
            start = filings._day(item['date_from'], today)
            end = filings._day(item['date_to'], today)
            valid = start and end and start <= end
            reports[item['anumber']] = dict(
                report_year=year if year and 1900 <= year <= today.year else None,
                release_year=release.year, period_start_year=start.year if valid else None,
                period_end_year=end.year if valid else None)
    if len(stamps) != 1 or None in stamps or not reports:
        raise ValueError('Inconsistent WAMEX reporting extract')
    stamp = datetime.fromtimestamp(stamps.pop() / 1000, timezone.utc).date()
    return reports, f'DMIRS-033 ({stamp}, ordered report attributes SHA-256 {sha.hexdigest()})'


def _collars(session, db, tmp, reports):
    archive = tmp / 'wa.zip'
    sha = _download(session, _GDB, archive)
    gdb = tmp / (corelogs._WA + '.gdb')
    gdb.mkdir()
    with ZipFile(archive) as package:
        for member in package.namelist():
            if member.startswith(f'ESRI/GEODATABASE/{gdb.name}/') and not member.endswith('/'):
                with package.open(member) as src, (gdb / Path(member).name).open('xb') as dest:
                    copyfileobj(src, dest)
    corelogs._layer(db, 'collars', gdb, corelogs._WA,
                    'COLLARID ANUMBER LONGITUDE LATITUDE MAXDEPTH EXTRACT_DATE',
                    3475869, 'COLLARID', 'EPSG:7844')
    stamps = db.execute('SELECT DISTINCT EXTRACT_DATE FROM collars').fetchall()
    if len(stamps) != 1 or not stamps[0][0]:
        raise ValueError('Inconsistent WA collar extract')
    # The IGC and GDA2020 collar coordinates differ slightly. Retain only
    # concordant pairs and use one authoritative position per state collar.
    linked = db.execute('''
        SELECT count(*) FROM pilot JOIN collars ON COLLARID=hid AND ANUMBER=rid
        WHERE abs(LONGITUDE-x)<0.0001 AND abs(LATITUDE-y)<0.0001
    ''').fetchone()[0]
    if linked < 9_000_000:
        raise ValueError('Review changed WA collar links or geographic datum')
    db.execute('''CREATE TEMP TABLE screened AS
        SELECT COLLARID, ANUMBER, LONGITUDE, LATITUDE, MAXDEPTH FROM collars
        WHERE ANUMBER IN (SELECT unnest(?::INTEGER[])) AND LONGITUDE BETWEEN 112 AND 129
          AND LATITUDE BETWEEN -36 AND -12 AND MAXDEPTH > 0 AND isfinite(MAXDEPTH)
    ''', [list(reports)])
    db.execute('DROP TABLE collars')
    return f'DMIRS-046 ({stamps[0][0].date()}, geodatabase ZIP SHA-256 {sha})'


# Partition by report, never by chunks of CSV: one collar and the whole
# regional population for a report must be together. Reject *both* sides of
# overlaps (including nested intervals) before checking analyte availability.
_INTERVALS = '''
    CREATE TEMP TABLE spans AS
    SELECT rid, hid, drill, technique, digest_code, d1, d2,
           round(LONGITUDE*10000)::INTEGER AS ix, round(LATITUDE*10000)::INTEGER AS iy,
           CASE {bands} ELSE {deep} END AS band, {columns}
    FROM pilot JOIN screened ON COLLARID=hid AND ANUMBER=rid
    WHERE rid % 12 = ? AND abs(LONGITUDE-x)<0.0001 AND abs(LATITUDE-y)<0.0001
      AND drill IN (SELECT unnest(?::VARCHAR[]))
      AND d1>=0 AND d2>d1 AND d2-d1<=10 AND d2<=MAXDEPTH
    WINDOW w AS (PARTITION BY hid ORDER BY d1, d2, sample_id)
    QUALIFY coalesce(max(d2) OVER (w ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0)<=d1
        AND lead(d1,1,d2) OVER w>=d2
'''.format(bands=' '.join(f'WHEN d1+d2 < {2*b} THEN {i}' for i, b in enumerate(_BANDS[1:])),
           deep=len(_BANDS)-1, columns=', '.join(k + '_ppm' for k in _METALS))

# Give a densely sampled collar position the same influence as a sparse
# one. Quantiles of endpoints bound the same quantiles of the unknown values.
_STATS = '''
    WITH sites AS (
        SELECT rid, drill, technique, digest_code, band, ix, iy,
               count(DISTINCT hid) AS holes, count(*) AS n, count_if(v<0) AS below,
               sum(d2-d1) AS metres, count(*) FILTER (d1<bottom OR d2>top) AS crossing,
               median((d2-d1)::DOUBLE) AS span, median((d1+d2)/2) AS midpoint,
               median(greatest(0,v)) AS lo, median(abs(v)) AS hi
        FROM (SELECT *, {column} AS v FROM spans) JOIN bands USING (band)
        WHERE v IS NOT NULL GROUP BY ALL
    )
    SELECT rid, drill, technique, digest_code, band,
           floor(ix/5000)::INTEGER AS i, floor(iy/5000)::INTEGER AS j,
           count(*), sum(holes), sum(n), sum(below), sum(metres)::DOUBLE, sum(crossing),
           median(span), median(midpoint), quantile_cont(lo,[.25,.5,.75]), quantile_cont(hi,[.25,.5,.75])
    FROM sites GROUP BY ALL HAVING count(*)>=5
'''


def _rows(db, reports):
    bands = [*_BANDS, None]
    db.execute('CREATE TEMP TABLE bands AS SELECT unnest(?::INT[]) band, unnest(?::INT[]) bottom, '
               'unnest(?::INT[]) top', [list(range(len(_BANDS))), bands[:-1], bands[1:]])
    for part in range(12):
        db.execute(_INTERVALS, [part, list(_DRILL)])
        for symbol in _METALS:
            column = symbol + '_ppm'
            for (rid, drill, method, prep, band, i, j, sites, holes, n, below, metres, crossing,
                 span, midpoint, lo, hi) in db.execute(_STATS.format(column=column)).fetchall():
                props = dict(symbol=symbol, element=laboratory._NAMES[symbol], source_field=column,
                             source_unit='ppm', reports=f'A{rid}', **reports[rid],
                             drill_method=_DRILL[drill], method=method, digest_method=prep,
                             depth_from_m=bands[band], depth_to_m=bands[band+1], positions=sites,
                             holes=holes, assays=n, below=below, sampled_m=metres,
                             crossing_intervals=crossing, median_span_m=span, median_midpoint_m=midpoint)
                for name, lower, upper in zip(('p25', 'median', 'p75'), lo, hi, strict=True):
                    props[name + '_low'] = lower
                    props[name + '_high'] = upper
                key = f'{i}-{j+180}-{rid}-{drill}-{method}-{prep}-{bands[band]}-{symbol}'
                yield dict(id=key.lower().replace('_', '-'), west=i/2, south=j/2,
                           east=(i+1)/2, north=(j+1)/2, properties=props)
        db.execute('DROP TABLE spans')


def build(work: Path):
    with requests.Session() as session, TemporaryDirectory(dir=work) as temp:
        config = {'threads': 1, 'memory_limit': '750MB', 'temp_directory': temp,
                  'preserve_insertion_order': False}
        with duckdb.connect(config=config) as db:
            _permissions(session)
            _pilot(session, db, work, Path(temp))
            reports, index = _reports(session, db)
            collars = _collars(session, db, Path(temp), reports)
            yield dict(
                id=_doi_id(_DOI), source=f'https://doi.org/{_DOI}', published='2026-01-30',
                title='Western Australia downhole assays by report, depth and method — IGC pilot',
                publisher='Commonwealth of Australia (Geoscience Australia)', region='Western Australia, Australia',
                topic='Geochemistry', license=_CC_BY[0], license_url=_CC_BY[1],
                description='Trace historical whole-rock drill assays to individual WAMEX reports. Compare '
                            'interval support, presumed non-detects and position-balanced distributions for '
                            '31 elements by along-hole depth, drilling type and sample-level analytical flags.',
                methodology=(
                    f'Adapted from Lilly et al. (2025), Industry Geochemistry Compilation Pilot Project, '
                    f'© Commonwealth of Australia (Geoscience Australia) 2026. Processed {_FILE} SHA-256 {_SHA}. '
                    f'Linked to © Government of Western Australia, {index} and {collars}, catalogue.data.wa.gov.au. '
                    'Match state collar and A-number; require released, screened report metadata and collar '
                    'coordinates agreeing within 0.0001° per axis. Use state GDA2020 rounded to 0.0001° as '
                    'WGS84. Reporting windows are not drilling dates. Restrict to eight recognized drilling '
                    'types and positive intervals ≤10 m within recorded hole length; discard both sides of '
                    'overlapping or duplicate spans. Assign full intervals by midpoint, not vertical depth '
                    'or true thickness. Per 0.5° cell, report, drilling type, IGC method and digest codes, '
                    'depth band and element require five distinct positions. Take unweighted interval medians '
                    'per position, then inclusive quartiles across positions. IGC negatives bound presumed '
                    'non-detects from zero to absolute limit; use positives as given, ppm = mg/kg. Bounds '
                    'reflect censoring only. Original substitutions may remain. Method codes can be inferred '
                    'from reports or Al/As proxies; blanks, UNK and NOT_RECORDED stay distinct. The pilot '
                    'screens for near-total or total analyses, removes zeros and outliers and starts from '
                    'per-analyte maxima where repeated. Reports may overlap; never sum support across '
                    'elements or interpret as unbiased coverage, grades or resources.'),
                fields={k: dict(description=d, unit=u) for k, (d, u) in _FIELDS.items()},
                rows=_rows(db, reports))
