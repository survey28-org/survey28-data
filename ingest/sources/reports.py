"""Canadian assessment archives: one regional vote per public catalogue number.

Reject incomplete extracts, changed rights or projections, orphaned work codes
and conflicting duplicates. Never count polygon parts, repeated report numbers
or coincident locations as independent support. Keep the clocks of the report,
submission and public archive separate; none establish field or discovery dates.
"""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import hashlib
from math import floor
from pathlib import Path
import re
import sqlite3
from statistics import median, median_low
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
import pandas as pd
import pyogrio
import requests
import shapely

from ingest.sources.canada import _citation, _download, _json, _unsafe


_QC = 'https://gq.mines.gouv.qc.ca/documents/SIGEOM/TOUTQC/FRA/GPKG/SIGEOM_QC_Examine_GPKG.zip'
_YK = 'https://map-data.service.yukon.ca/GeoYukon/Geological/Assessment_Report_Footprints/'
_NB = 'https://gnb.socrata.com/resource/2etq-g55h'
_EXCLUDE = re.compile(
    r'radiom[eé]tr|radio[- ]?acti|gamma|scintill|spectrom[eé]trie a[eé]roport|uranif|uraninite|'
    r'\b(?:uran\w*|nucl[eé]aire\w*|militaire\w*|arm[eé]e|munitions?|arch[eé]olog\w*|patrimoine|'
    r'cimeti[eè]re|sacr[eé]e?|s[eé]pulture\w*|premi[eè]res nations|confidentiel\w*|annul[eé]e?)\b', re.I,
)


def _sensitive(*values):
    return _unsafe(*values) or any(isinstance(v, str) and _EXCLUDE.search(v) for v in values)


def _layer(path, layer, columns, minimum, crs):
    info = pyogrio.read_info(path, layer=layer)
    if info['crs'] != crs or info['features'] < minimum:
        raise ValueError(f'Review projection or coverage of {layer}')
    # The FileGDB includes MultiSurfaces. Let GDAL linearize curves before
    # WKB conversion: the Arrow path can silently replace them with nulls.
    data = pyogrio.read_dataframe(path, layer=layer, columns=columns.split(), use_arrow=False)
    if len(data) != info['features']:
        raise ValueError(f'Partial report inventory: {layer}')
    return data


def _footprints(data, key, geometry):
    """Dissolve split records without summing repeated attributes or losing holes."""
    data = data.set_index(key)
    if data.index.hasnans or not data.index.str.strip().all():
        raise ValueError(f'Missing archive identifier: {key}')
    if not np.isin(shapely.get_type_id(geometry), [-1, 3, 6]).all():
        raise ValueError(f'Unexpected report geometry: {key}')
    invalid = ~shapely.is_valid(geometry) & ~shapely.is_missing(geometry)
    if invalid.any():
        geometry[invalid] = shapely.make_valid(geometry[invalid], method='structure', keep_collapsed=False)
    repeated = data.index.duplicated(keep=False)
    data['features'] = 1
    if repeated.any():
        duplicates = data[repeated].groupby(level=0)
        if duplicates.nunique(dropna=False).gt(1).any().any():
            raise ValueError(f'Inconsistent report attributes: {key}')
        keep = ~data.index.duplicated()
        parts = geometry[repeated]
        for indexes in duplicates.indices.values():
            parts[indexes[0]] = shapely.union_all(parts[indexes])
        geometry[repeated] = parts
        geometry = geometry[keep]
        data = data[keep].copy()
        sizes = duplicates.size()
        data.loc[sizes.index, 'features'] = sizes
    return data, geometry


def _year(value, today):
    if pd.notna(value) and 1800 <= value <= today.year and value == int(value):
        return int(value)
    return None


def _regional(meta, sha, library, method, data, geometry, bounds, clock, second, labels, quantities, classify, today):
    fields = {}

    def define(key, description, unit='reports'):
        fields[key] = {'description': description, 'unit': unit}

    define('reports', 'Distinct full archive numbers assigned to the cell.')
    define('positions', 'Distinct 0.001° bins of representative points, not necessarily different properties.', 'positions')
    define('source_rows', 'Source footprint rows before merging repeated numbers.', 'rows')
    define('multipart_reports', 'Reports with more than one polygon after merging.')
    define('beyond_cell_reports', 'Reports whose footprint extends outside the assigned cell.')
    define('repeat_year_positions', f'Positions represented in at least two different {clock} years.', 'positions')
    for name in (clock, second):
        if name:
            define(f'{name}_dated_reports', f'Reports with a usable {name} year.')
            define(f'distinct_{name}_years', f'Number of different {name} years represented.', 'years')
            for stat, word in [('first', 'Earliest'), ('median', 'Lower median'), ('last', 'Latest')]:
                define(f'{stat}_{name}_year', f'{word} indexed {name} year among dated reports.', 'year')
    if second:
        define('reversed_dates', f'Reports with {second} year before {clock} year; excluded from lag.')
        define('paired_dates', f'Reports with {second} year no earlier than {clock} year.')
        define('median_lag_years', f'Median {second} year minus {clock} year for non-reversed pairs.', 'years')
    periods = [1950, 1960, 1970, 1980, 1990, 2000, 2010, 2020]
    if clock != 'submission':
        define(f'{clock}_pre_1950', f'Reports with {clock} year before 1950.')
    for start, end in zip(periods, periods[1:]):
        define(f'{clock}_{start}s', f'Reports with {clock} year in {start}–{end-1}, inclusive.')
    define(f'{clock}_since_2020', f'Reports with {clock} year 2020 or later.')
    for key, description in labels.items():
        define(key, description)
    for key, (source, unit) in quantities.items():
        define(f'{key}_reports', f'Reports with a positive {source} value.')
        define(f'total_{key}', f'Sum of positive {source} values, once per report.', unit)
        define(f'median_{key}', f'Median positive {source} value per reporting document.', unit)

    cells = defaultdict(list)
    points = shapely.point_on_surface(geometry)
    west, south, east, north = bounds
    for record, lon, lat, box, parts in zip(data.itertuples(), shapely.get_x(points), shapely.get_y(points),
                                           shapely.bounds(geometry), shapely.get_num_geometries(geometry), strict=True):
        if not (west <= lon <= east and south <= lat <= north):
            continue
        evidence = classify(record)
        if evidence is None:
            continue
        first, other, tags, amounts = evidence
        x, y = floor(lon * 4), floor(lat * 4)
        pos = floor(lon * 1000), floor(lat * 1000)
        outside = box[0] < x/4 or box[1] < y/4 or box[2] > (x+1)/4 or box[3] > (y+1)/4
        cells[x, y].append((pos, record.features, parts > 1, outside, _year(first, today), _year(other, today), tags, amounts))

    rows = []
    for (x, y), items in cells.items():
        positions = {r[0] for r in items}
        if len(positions) < 5:
            continue
        counts = Counter()
        history = defaultdict(set)
        values = defaultdict(list)
        support = defaultdict(set)

        def add(key, pos, value):
            values[key].append(value)
            support[key].add(pos)

        for pos, features, multi, outside, yr, subsequent, tags, amounts in items:
            counts['source_rows'] += features
            counts['multipart_reports'] += int(multi)
            counts['beyond_cell_reports'] += int(outside)
            counts.update(tags)
            if yr is not None:
                add(clock, pos, yr)
                history[pos].add(yr)
                period = 'pre_1950' if yr < 1950 else 'since_2020' if yr >= 2020 else f'{yr // 10 * 10}s'
                counts[f'{clock}_{period}'] += 1
            if subsequent is not None:
                add(second, pos, subsequent)
                if yr is not None:
                    if subsequent < yr:
                        counts['reversed_dates'] += 1
                    else:
                        add('lag', pos, subsequent - yr)
            for key, value in zip(quantities, amounts, strict=True):
                if pd.notna(value) and value > 0:
                    add(key, pos, value)
        counts['reports'] = len(items)
        counts['positions'] = len(positions)
        counts['repeat_year_positions'] = sum(len(years) > 1 for years in history.values())
        for name in (clock, second):
            if name:
                years = values[name]
                counts[f'{name}_dated_reports'] = len(years)
                counts[f'distinct_{name}_years'] = len(set(years))
                for stat, fn in [('first', min), ('median', median_low), ('last', max)]:
                    counts[f'{stat}_{name}_year'] = fn(years) if len(support[name]) >= 5 else None
        if second:
            counts['paired_dates'] = len(values['lag'])
            counts['median_lag_years'] = median(values['lag']) if len(support['lag']) >= 5 else None
        for key in quantities:
            counts[f'{key}_reports'] = len(values[key])
            for stat, fn in [('total', sum), ('median', median)]:
                counts[f'{stat}_{key}'] = round(fn(values[key]), 3) if len(support[key]) >= 5 else None
        if counts.keys() - fields.keys():
            raise ValueError(f'Unclassified archive fields: {counts.keys() - fields.keys()}')
        rows.append(dict(id=f'cell-{x+720}-{y+360}', west=x/4, south=y/4, east=(x+1)/4, north=(y+1)/4,
                         properties={k: counts[k] for k in fields}))
    if not rows:
        raise ValueError(f'No supported footprints: {meta["id"]}')
    represented = sum(r['properties']['reports'] for r in rows)
    first = min(r['properties'][f'first_{clock}_year'] for r in rows if r['properties'][f'first_{clock}_year'])
    last = max(r['properties'][f'last_{clock}_year'] for r in rows if r['properties'][f'last_{clock}_year'])
    meta['description'] += f' Includes {represented:,} distinct catalogue numbers; supported {clock} years span {first}–{last}.'
    if meta['license'].startswith('Open Government Licence'):
        method = f'Contains information licensed under the {meta["license"]}. {method}'
    return dict(**meta, topic='Exploration reports', fields=fields, rows=rows, methodology=(
        f'{method} Screen sensitive references. Repair invalid polygon rings, dissolve repeated numbers and assign '
        'each full number once by a point on its footprint in WGS84. Not work sites or coverage: large or split '
        'areas can span many cells. Require five distinct 0.001° position bins per 0.25° cell and per date '
        'median, extreme or quantity total; null means insufficient support. Years before 1800 or after retrieval '
        'are missing. Catalogue publication is not fieldwork, discovery or first access. Work categories overlap; '
        'zero means no qualifying entry, not absence. Report sums can repeat prior work. Licence covers the index, '
        f'not third-party documents. Input SHA-256: {sha}. Library: {library}'
    ))


# SIGÉOM, Fonds documentaire EXAMINE: use type-of-work codes rather than keywords.
_QC_WORK = {
    'diamond_drilling': ({'89', '97'}, 'Diamond drilling, surface or underground.'),
    'other_drilling': ({'88'}, 'Other drilling, including percussion and reverse circulation.'),
    'rock_analyses': ({'2'}, 'Rock analyses.'),
    'soil_analyses': ({'87'}, 'Soil analyses.'),
    'sediment_analyses': ({'85', '86'}, 'Lake or stream sediment analyses.'),
    'till_analyses': ({'92'}, 'Till analyses.'),
    'geological_surveys': ({'53'}, 'Geological surveys.'),
    'ground_geophysics': ({'46', '59', '63'}, 'Ground electromagnetic, gravity or magnetic surveys.'),
    'airborne_geophysics': ({'45', '62', '100'}, 'Airborne electromagnetic, magnetic or gravity surveys.'),
    'electrical_surveys': ({'51'}, 'Electrical surveys, including induced polarization.'),
    'surface_work': ({'94'}, 'Surface work such as stripping, trenching and bulk sampling.'),
    'compilations': ({'5', '29'}, 'Compilation or technical evaluation.'),
}


def _relations(path, refs):
    work = defaultdict(set)
    blocked = set()
    maps = set()
    with closing(sqlite3.connect(f'file:{path}?mode=ro&immutable=1', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        for table, column, minimum in (
            ('E6R08_DOCUMENT_NATURE_TRAVAUX', 'CODE_NATUR_TRAVA', 165000),
            ('E6E23_MINERALISATION', 'CODE_ELMN_CHIM', 16000),
            ('E6E13_CARTE_DETAIL', 'DESC_CARTE_DETL', 380000),
            ('E6E03_AUTEUR_COMPAGNIE', 'NOM_COMP', 70000),
            ('E6E05_DETENTEUR', 'NOM_DETN', 98000),
        ):
            if db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] < minimum:
                raise ValueError(f'Incomplete EXAMINE table: {table}')
            for ref, value in db.execute(f'SELECT NUMR_RAPR, {column} FROM {table}'):
                if ref not in refs:
                    raise ValueError(f'Orphaned EXAMINE reference in {table}')
                if not ref.startswith('GM '):
                    continue
                if column == 'CODE_NATUR_TRAVA':
                    work[ref].add(value)
                    if value in {'66', '67', '74', '84', '103'}:
                        blocked.add(ref[:8])
                elif column == 'CODE_ELMN_CHIM':
                    if value in {'U', 'U3O8', 'Th', 'ThO2', 'Ac'}:
                        blocked.add(ref[:8])
                else:
                    if column == 'DESC_CARTE_DETL':
                        maps.add(ref)
                    if _sensitive(value):
                        blocked.add(ref[:8])
    return work, blocked, maps


def _quebec_documents(session, directory, today):
    meta = _citation(session, '7dcb80a6-eb36-47fd-88d7-5f61562cc48a', 'qc-cc-by',
                     'Géologie Québec, Ministère des Ressources naturelles et des Forêts',
                     'Québec EXAMINE: industry exploration reports, maps and survey methods',
                     'Trace the GM collection through publication and archive dissemination years. Compare '
                     'assessment-series documents, mapped work types, report pages and recorded drillholes.')
    archive = directory / 'qc.zip'
    sha = _download(session, _QC, archive)
    with ZipFile(archive) as package:
        path = package.extract('sigeom.gpkg', directory)
    data = _layer(path, 'E6E02_DOCUMENT', 'NUMR_RAPR CODE_TYPE_COLC CODE_TYPE_SERIE AN_PUBL DATE_PREM_DIFS '
                  'TITRE_DOCM VAL_RESUM COMP_INFR_DOCM_1 DESC_PLAN NOTE_FORAG NOMB_PAGE NOMB_TROU_SOND IND_GRAND_LEVE',
                  89000, 'EPSG:4269')
    if not data.NUMR_RAPR.is_unique or data.NUMR_RAPR.isna().any():
        raise ValueError('Broken EXAMINE document keys')
    work, blocked, maps = _relations(path, set(data.NUMR_RAPR))
    data = data[(data.CODE_TYPE_COLC == 'QERDEM') & data.NUMR_RAPR.str.startswith('GM ')].copy()
    if len(data) < 74000 or not data.NUMR_RAPR.str.match(r'^GM \d{5}\b').all():
        raise ValueError('Review EXAMINE GM series')
    for r in data.itertuples():
        if _sensitive(r.TITRE_DOCM, r.VAL_RESUM, r.COMP_INFR_DOCM_1, r.DESC_PLAN, r.NOTE_FORAG):
            blocked.add(r.NUMR_RAPR[:8])
    data, geometry = _footprints(data.drop(columns='geometry'), 'NUMR_RAPR', data.geometry.to_numpy())

    def classify(r):
        if (r.Index[:8] in blocked or r.IND_GRAND_LEVE == 'O' or pd.isna(r.DATE_PREM_DIFS)
                or r.DATE_PREM_DIFS.date() > today):
            return None
        codes = work.get(r.Index, set())
        tags = {key for key, (wanted, _) in _QC_WORK.items() if codes & wanted}
        if codes:
            tags.add('work_coded')
        if r.CODE_TYPE_SERIE == 'ASSMT':
            tags.add('assessment_series')
        if r.Index in maps:
            tags.add('with_map_details')
        return r.AN_PUBL, r.DATE_PREM_DIFS.year, tags, (r.NOMB_PAGE, r.NOMB_TROU_SOND)

    return meta, sha, data, geometry, classify


def _quebec(session, directory, today):
    meta, sha, data, geometry, classify = _quebec_documents(session, directory, today)
    return _regional(meta, sha, 'https://sigeom.mines.gouv.qc.ca/signet/classes/I1102_examine?l=F', (
        'Adapted from Document Examine, Données Québec (2018), SIGÉOM GeoPackage. E6E02 QERDEM industry GM '
        'documents with released, localizable footprints, excluding large-survey flags. Preserve NUMR_RAPR '
        'suffixes: related documents can have different dates. Screen whole GM families using text, maps, '
        'companies, holders, work and element codes. Count E6R08 work types once per number. AN_PUBL is the '
        'document publication year. DATE_PREM_DIFS is the indexed first dissemination date, often January 1, '
        'not necessarily digitization or online release. Treat NAD83 as WGS84 at this scale.'
    ), data, geometry, (-81, 44, -57, 63), 'publication', 'dissemination', {
        'assessment_series': 'Industry GM documents specifically coded ASSMT.',
        'with_map_details': 'Reports with at least one E6E13 map detail record.',
        'work_coded': 'Reports with at least one linked E6R08 work code.',
        **{k: f'Reports citing work type {", ".join(sorted(codes))}: {label}'
           for k, (codes, label) in _QC_WORK.items()},
    }, {'pages': ('NOMB_PAGE', 'pages'), 'holes': ('NOMB_TROU_SOND', 'holes')}, classify, today)


_YK_WORK = {
    'drilling': ' - Drilling', 'diamond_drilling': 'Diamond - Drilling', 'trenching': ' - Trenching',
    'geochemistry': ' - Geochemistry', 'soil_geochemistry': 'Soil - Geochemistry',
    'rock_geochemistry': 'Rock - Geochemistry', 'silt_geochemistry': 'Silt - Geochemistry',
    'geology': ' - Geology', 'prospecting': 'Prospecting - Other', 'compiled_data': ' - Pre-existing Data',
    'ground_geophysics': ' - Ground Geophysics', 'airborne_geophysics': ' - Airborne Geophysics',
}


def _yukon(session, directory, today):
    meta = _citation(session, '229cc699-cf4a-4611-8a40-61b1b593e28e', 'yk-oglyk',
                     'Government of Yukon, Yukon Geological Survey',
                     'Yukon assessment and exploration program reports: work, drilling and filing history',
                     'Compare open hardrock and placer records across report and submission years, including '
                     'indexed geochemistry, geophysics, drilling metres and links to supporting data.')
    meta['license_url'] = 'https://yukon.ca/en/your-government/open-government/open-government-licence-yukon'
    name = 'Assessment_Report_Footprints'
    path = directory / 'yk.zip'
    sha = _download(session, _YK + name + '.fgdb.zip', path)
    data = _layer(f'/vsizip/{path}/{name}.gdb', name, 'REPORT_NUMBER REPORT_TYPE REPORT_STATUS TITLE YEAR '
                  'DATE_SUBMITTED WORKTYPES COMPANY PROPERTY CLAIMS COMMENTS LINK_TO_REPORT LINK_TO_DATA '
                  'HOLES_DRILLED METRES_DRILLED', 10800, 'EPSG:3578')
    if data.geometry.isna().any():
        raise ValueError('Missing Yukon report footprints')
    data, geometry = _footprints(data.drop(columns='geometry'), 'REPORT_NUMBER', data.geometry.to_crs(4326).to_numpy())
    data['shared'] = data.LINK_TO_REPORT.notna() & data.LINK_TO_REPORT.duplicated(keep=False)

    def classify(r):
        if r.REPORT_STATUS != 'Open' or _sensitive(r.TITLE, r.COMPANY, r.PROPERTY, r.CLAIMS, r.COMMENTS, r.WORKTYPES):
            return None
        series, material = r.REPORT_TYPE.split(' - ')
        tags = {{'Assessment Report': 'assessment_series', 'YMEP Report': 'ymep_series'}[series],
                {'Hardrock': 'hardrock', 'Placer': 'placer'}[material]}
        if r.LINK_TO_REPORT:
            tags.add('report_link')
        if r.LINK_TO_DATA:
            tags.add('data_link')
        if r.shared:
            tags.add('shared_link')
        if r.WORKTYPES:
            tags.add('work_coded')
            kinds = r.WORKTYPES.split(', ')
            tags.update(k for k, suffix in _YK_WORK.items() if any(t.endswith(suffix) for t in kinds))
        return r.YEAR, r.DATE_SUBMITTED.year, tags, (r.HOLES_DRILLED, r.METRES_DRILLED)

    return _regional(meta, sha, 'https://experience.arcgis.com/experience/bc791a2cc50c4f80a215ded3771a90b6', (
        'GeoYukon Assessment report footprints, FileGDB (curves linearized; Yukon Albers to WGS84). '
        'Only REPORT_STATUS Open. '
        'Preserve REPORT_NUMBER, not titles or URLs: several numbers can link to one file. YEAR is the index '
        'year, not independently verified work timing; DATE_SUBMITTED records filing, not release. Recent '
        'assessment reports generally have a five-year embargo. Link counts reflect populated fields, not '
        'tested downloads. WORKTYPES entries may be incomplete.'
    ), data, geometry, (-142, 59, -122, 70), 'report', 'submission', {
        'assessment_series': 'Mining assessment reports.', 'ymep_series': 'Yukon Mineral Exploration Program reports.',
        'hardrock': 'Hardrock reports in either series.', 'placer': 'Placer reports in either series.',
        'report_link': 'Entries with a report link.', 'data_link': 'Entries linking to associated data.',
        'shared_link': 'Entries sharing an exact report URL with another number anywhere in the source.',
        'work_coded': 'Entries with a work-type list.',
        **{k: f'Reports with WORKTYPES entries ending in {v.removeprefix(" - ")}.' for k, v in _YK_WORK.items()},
    }, {'holes': ('HOLES_DRILLED', 'holes'), 'metres': ('METRES_DRILLED', 'm')}, classify, today)


def _brunswick(session, directory, today):
    meta = _citation(session, 'b6724cbb-2cbf-d14f-8888-3b11d4e98fa7', 'nb-oglnb',
                     'Government of New Brunswick, Department of Natural Resources',
                     'New Brunswick Reports of Work: mineral exploration submissions and sample counts',
                     'Compare assessment filing history and reported drillholes, trenches and geochemical '
                     'samples without multiplying totals across separate work areas in a report.')

    def count():
        return int(_json(session, _NB + '.json', **{'$select': 'count(*)'})[0]['count'])

    expected = count()
    path = directory / 'nb.csv'
    digest = hashlib.sha256()
    with session.get(_NB + '.csv', params={'$order': 'objectid', '$limit': expected},
                     stream=True, timeout=(15, 90)) as response, path.open('wb') as f:
        response.raise_for_status()
        for block in response.iter_content(128 * 1024):
            digest.update(block)
            f.write(block)
    data = pd.read_csv(path, dtype={'report': str}, usecols=['report', 'objectid', 'submitted', 'company', 'property',
                                                             'trench_num', 'drilling_n', 'gc_samples', 'the_geom'])
    if (expected < 9900 or len(data) != expected or data.objectid.nunique() != expected or expected != count()
            or not data.report.str.fullmatch(r'\d{6}').all()):
        raise ValueError('Incomplete New Brunswick Reports of Work')
    geometry = shapely.from_wkt(data.pop('the_geom').to_numpy())
    data, geometry = _footprints(data.drop(columns='objectid'), 'report', geometry)

    def classify(r):
        if (pd.isna(r.submitted) or not 1950 <= r.submitted <= today.year - 3 or _sensitive(r.company, r.property)):
            return None
        amounts = r.drilling_n, r.trench_num, r.gc_samples
        tags = {'combined_work'} if sum(n > 0 for n in amounts) >= 2 else set()
        return r.submitted, None, tags, amounts

    return _regional(meta, digest.hexdigest(), 'https://dnr-mrn.gnb.ca/parisweb/assessmentreportsearch.aspx?lang=E', (
        'Reports of Work, Socrata 2etq-g55h, ordered WGS84 CSV. Use REPORT, not OBJECTID or scanned file: '
        'one report can have several work areas with repeated counts. SUBMITTED is filing year. Include '
        f'1950–{today.year - 3} to allow two full calendar years for confidentiality even where earlier release '
        'was possible. Most reports are digitized, but this index does not identify scans. Nonpositive counts '
        'do not establish that no work occurred.'
    ), data, geometry, (-69, 44, -63, 49), 'submission', None, {
        'combined_work': 'Reports with positive counts in at least two of the three work categories.',
    }, {'holes': ('DRILLING_N', 'holes'), 'trenches': ('TRENCH_NUM', 'trenches'),
        'samples': ('GC_SAMPLES', 'samples')}, classify, today)


def build(work: Path):
    today = date.today()
    with requests.Session() as session:
        for source in (_brunswick, _yukon, _quebec):
            with TemporaryDirectory(dir=work) as tmp:
                yield source(session, Path(tmp), today)
