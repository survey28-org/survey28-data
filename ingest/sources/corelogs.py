"""Historical exploration inventories, not individual sites or estimates of ore.

Reject incomplete transfers, broken joins and changed licences. Count collar
records, not reference or interval rows. Never substitute a report, extract or
public-release year for a drilling year, or a shared collar for spatial support.
"""
import hashlib
from io import BytesIO
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import duckdb
import pyarrow as pa
import pyarrow.csv as csv
import pyogrio
from pyproj import Geod
import requests
import shapely

from ingest.sources.canada import _citation, _download, _json, _unsafe


_GEOD = Geod(ellps='WGS84')
_WA = 'MINERAL_DRILLHOLES_OpenFile_GDA2020'
_NS = 'dp003v6sgkx_NS_Drillhole_Database'
_NB = 'https://gnb.socrata.com/resource/tb6b-ss94.csv'


def _points(table, geometry):
    if (shapely.get_type_id(geometry) != 0).any():
        raise ValueError('Expected point collars')
    # Keep empty SIGÉOM points through the reference screen and integrity
    # checks. They have no position and cannot contribute to a cell.
    geometry[shapely.is_empty(geometry)] = None
    return table.append_column('lon', pa.array(shapely.get_x(geometry))).append_column(
        'lat', pa.array(shapely.get_y(geometry)))


def _layer(db, name, path, layer, columns, minimum, key=None, crs=None):
    info = pyogrio.read_info(path, layer=layer)
    if info['features'] < minimum or (crs and info['crs'] != crs):
        raise ValueError(f'Review coverage or projection for {layer}')
    # Only SIGÉOM needs coordinates decoded from point geometry. Other layers
    # already publish decimal degrees; stream the large open-file inventory.
    if crs == 'EPSG:4269':
        meta, data = pyogrio.read_arrow(path, layer=layer, columns=columns.split())
        geom = meta['geometry_name']
        db.register(name, _points(data.drop([geom]), shapely.from_wkb(data[geom].to_numpy())))
    else:
        with pyogrio.open_arrow(path, layer=layer, columns=columns.split(), read_geometry=False,
                                use_pyarrow=True) as (_, reader):
            db.register('features', reader)
            db.execute(f'CREATE TABLE {name} AS SELECT * FROM features')
            db.unregister('features')
    check = f'count(distinct {key})' if key else 'count(*)'
    if db.execute(f'SELECT count(*), {check} FROM {name}').fetchone() != (info['features'],) * 2:
        raise ValueError(f'Incomplete inventory or repeated key in {layer}')


def _summary(db, meta, sha, method, query, date_type, measure, extra):
    """Each input row is one eligible collar. Keep the units next to the SQL."""
    fields = {}
    expressions = []

    def add(key, expression, description, unit='holes'):
        fields[key] = {'description': description, 'unit': unit}
        if expression:
            expressions.append(f'{expression} AS {key}')

    add('holes', 'count(*)', 'Eligible collar records, including those missing dates or lengths.')
    add('sites', 'count(DISTINCT pos)', 'Distinct reported collar positions, not independent campaigns.', 'sites')
    add('holes_per_100_km2', None, 'Collar records per 100 square kilometres of full cell area.', 'holes/100 km²')
    add('length_holes', 'count(mm)', f'Records with usable {measure}.')
    for key, fn, label in [('reported_metres', 'sum(mm)', 'Sum'), ('p10_length_m', 'quantile_cont(mm, 0.1)', '10th percentile'),
                           ('median_length_m', 'median(mm)', 'Median'), ('p90_length_m', 'quantile_cont(mm, 0.9)', '90th percentile')]:
        add(key, f'CASE WHEN count(DISTINCT pos) FILTER (mm IS NOT NULL) >= 5 THEN round({fn}/1000, 3) END',
            f'{label} of {measure} across records with usable values.', 'm')
    add('metres_per_km2', None, 'Reported metres per square kilometre of full cell area.', 'm/km²')
    add('at_least_500m', 'count(*) FILTER (mm >= 500000)', f'Records with {measure} of at least 500 m.')
    label = {'drill': 'drilling', 'period_end': 'reporting period end', 'record': 'primary record'}[date_type]
    add('dated_holes', 'count(yr)', f'Records with a usable {label} year.')
    add(f'distinct_{date_type}_years', 'count(DISTINCT yr)', f'Distinct {label} years represented.', 'years')
    for key, fn, description in [('first', 'min(yr)', 'Earliest'), ('median', 'quantile_disc(yr, 0.5)', 'Lower median'),
                                 ('last', 'max(yr)', 'Latest')]:
        add(f'{key}_{date_type}_year', f'CASE WHEN count(DISTINCT pos) FILTER (yr IS NOT NULL) >= 5 THEN {fn} END',
            f'{description} reported {label} year among dated records.', 'year')
    edges = [1990, 2000, 2010, 2020]
    if date_type != 'period_end':
        edges = [1950, 1970, *edges]
    add(f'{date_type}_pre_{edges[0]}', f'count(*) FILTER (yr < {edges[0]})', f'Records with {label} year before {edges[0]}.')
    for start, stop in zip(edges, edges[1:]):
        add(f'{date_type}_{start}_{stop-1}', f'count(*) FILTER (yr BETWEEN {start} AND {stop-1})',
            f'Records with {label} year in {start}–{stop-1}, inclusive.')
    if date_type != 'record':  # The 2023 Nova Scotia edition ends in 2019.
        add(f'{date_type}_since_2020', 'count(*) FILTER (yr >= 2020)', f'Records with {label} year in 2020 or later.')
    for name, spec in extra.items():
        add(name, *spec)

    result = db.execute(f'''
        WITH eligible AS ({query}), cells AS (
            SELECT *, (lon, lat) AS pos, floor(lon*4)::INTEGER AS x, floor(lat*4)::INTEGER AS y,
                CASE WHEN metres > 0 AND metres < 9999 THEN round(metres*1000)::BIGINT END AS mm,
                CASE WHEN event_year BETWEEN 1800 AND year(current_date) THEN event_year::INTEGER END AS yr
            FROM eligible
        )
        SELECT x, y, {', '.join(expressions)} FROM cells
        GROUP BY x, y HAVING count(DISTINCT pos) >= 5 ORDER BY y, x
    ''')
    names = [d[0] for d in result.description[2:]]
    rows = []
    previous_y = None
    for x, y, *values in result.fetchall():
        w, s, e, n = x / 4, y / 4, (x+1) / 4, (y+1) / 4
        if y != previous_y:
            area = _GEOD.polygon_area_perimeter([w, e, e, w], [s, s, n, n])[0] / 1e6
            previous_y = y
        props = dict(zip(names, values, strict=True))
        props['holes_per_100_km2'] = round(props['holes'] * 100 / area, 5)
        total = props['reported_metres']
        props['metres_per_km2'] = None if total is None else round(total / area, 5)
        rows.append(dict(id=f'cell-{x+720}-{y+360}', west=w, south=s, east=e, north=n, properties=props))
    if not rows:
        raise ValueError(f'No supported cells: {meta["id"]}')
    if meta['license'].startswith('Open Government Licence'):
        method = f'Contains information licensed under the {meta["license"]}. {method}'
    return dict(**meta, topic='Drilling', fields=fields, rows=rows, methodology=(
        f'{method} Publication dates describe the dataset, not drilling or discovery. Screen sensitive topics; '
        'field coverage varies. Bin by collar in 0.25° cells with at least five distinct positions. '
        'Years outside 1800 through retrieval year and lengths outside (0, 9999) m are missing; round to mm '
        'before summing or taking continuous percentiles. Year and length summaries require five contributing '
        'positions; null means insufficient support. Counts include co-located holes. Densities use whole WGS84 '
        'geodesic cell area including water, not surveyed land. Length totals are record sums, not vertical depth '
        'or unique metres drilled. Uneven reporting and omissions preclude inference of absence or grade. '
        f'Input SHA-256: {sha}.'
    ))


def _lag_fields():
    return {
        'release_dated_holes': ('count(*) FILTER (released >= yr)', 'Dated records with a public year no earlier than drilling.'),
        'median_release_lag_years': (
            'CASE WHEN count(DISTINCT pos) FILTER (released >= yr) >= 5 '
            'THEN median(released-yr) FILTER (released >= yr) END',
            'Median public year minus drilling year, excluding missing or reversed pairs.', 'years'),
    }


def _quebec(session, db, directory):
    meta = _citation(session, '2f367972-7a55-47f9-aaa6-6d3939b7136f', 'qc-cc-by',
                     'Gouvernement du Québec, Ministère des Ressources naturelles et des Forêts',
                     'Québec diamond drilling, lithology and selected mineral intersections',
                     'Compare historical drilling effort with location confidence, rock units, selected '
                     'mineralized intersections and the delay before SIGÉOM release.')
    archive = directory / 'qc.zip'
    sha = _download(session, 'https://gq.mines.gouv.qc.ca/documents/SIGEOM/TOUTQC/FRA/GPKG/SIGEOM_QC_Sondages_GPKG.zip', archive)
    with ZipFile(archive) as package:
        path = package.extract('sigeom.gpkg', directory)
    _layer(db, 'collars', path, 'F5E02_FORAGE_DIAMANT',
           'NUMR_FORG_DIAMN CODE_PREC_LOCL NUMR_RAPR AN_FORG DATE_PREM_DIFS LONG_TOTAL PLON_DEPR '
           'SOMR_LITH COMN_FORG_DIAMN DOCM_EXTRA_EXAMINE', 190613, 'NUMR_FORG_DIAMN', 'EPSG:4269')
    _layer(db, 'rocks', path, 'F5E05_UNITE_LITHOLOGIQUE',
           'NUMR_FORG_DIAMN LITH NUMR_SEQN_LITH PROF_FIN_UNITE_LITH', 1150495)
    _layer(db, 'intersections', path, 'F5E06_SEQUENCE_MINERALISATION',
           'NUMR_FORG_DIAMN CODE_ELMN_CHIM CODE_MINR', 337963)
    for table in ('rocks', 'intersections'):
        if db.execute(f'SELECT 1 FROM {table} ANTI JOIN collars USING (NUMR_FORG_DIAMN) LIMIT 1').fetchone():
            raise ValueError('Unmatched SIGÉOM drillhole number')
    # Aggregate each child independently. FK in the mineralization table
    # points to the lithology, not the collar; all three share the hole number.
    query = r'''
        WITH logs AS (
            SELECT NUMR_FORG_DIAMN, count(*) AS units,
                bool_or(regexp_matches(LITH, '^[IV]3')) AS mafic,
                bool_or(regexp_matches(LITH, '^[IV]4')) AS ultramafic,
                bool_or(regexp_matches(LITH, 'uran|thorium|radioacti|\b(U3|U3O8|UO2|ThO2)\b', 'i')) AS flagged,
                CASE WHEN arg_min(LITH, NUMR_SEQN_LITH) = 'MT' AND count(*) FILTER (LITH = 'MT') = 1 AND count(*) > 1
                     THEN arg_min(PROF_FIN_UNITE_LITH, NUMR_SEQN_LITH) END AS mt
            FROM rocks GROUP BY NUMR_FORG_DIAMN
        ), mineral AS (
            SELECT NUMR_FORG_DIAMN,
                bool_or(CODE_ELMN_CHIM IN ('U', 'U3O8', 'Th', 'ThO2') OR CODE_MINR = 'U3') AS excluded,
                bool_or(CODE_ELMN_CHIM = 'Au') AS au, bool_or(CODE_ELMN_CHIM = 'Cu') AS cu,
                bool_or(CODE_ELMN_CHIM = 'Ni') AS ni, bool_or(CODE_ELMN_CHIM = 'Zn') AS zn,
                bool_or(CODE_ELMN_CHIM IN ('Li', 'Li2O')) AS li
            FROM intersections GROUP BY NUMR_FORG_DIAMN
        ), records AS (
            SELECT lon, lat, NUMR_RAPR, CODE_PREC_LOCL, abs(PLON_DEPR) AS dip,
                LONG_TOTAL AS metres, AN_FORG AS event_year, year(DATE_PREM_DIFS) AS released,
                units, mafic, ultramafic, CASE WHEN mt > 0 AND mt < LONG_TOTAL THEN mt END AS cover,
                au, cu, ni, zn, li, coalesce(excluded, false) OR coalesce(flagged, false) OR
                sensitive(concat_ws(' ', SOMR_LITH, COMN_FORG_DIAMN, DOCM_EXTRA_EXAMINE)) AS omit
            FROM collars LEFT JOIN logs USING (NUMR_FORG_DIAMN) LEFT JOIN mineral USING (NUMR_FORG_DIAMN)
        ) SELECT * FROM records WHERE lon BETWEEN -80 AND -57 AND lat BETWEEN 44 AND 63
          AND NUMR_RAPR NOT IN (SELECT NUMR_RAPR FROM records WHERE omit)
    '''
    return _summary(db, meta, sha, (
        'Adapted from Sondages, Données Québec (2018), provincial SIGÉOM GeoPackage. Count each '
        'NUMR_FORG_DIAMN once, including extensions and some non-mineral holes. NAD83 positions approximated '
        'as WGS84. AN_FORG is drilling year; DATE_PREM_DIFS is record release, not necessarily first knowledge. '
        'Exclude entire references flagged in comments, logs or mineral codes. Join independent per-hole '
        'summaries of F5E05 and F5E06. Read leading lithology codes per DV 2014-06. Intersections are selected '
        'by the compiler, may combine intervals and are not complete assays. Logging and intersection capture '
        'curtailed since 2020; a zero indicates no matching entry, not barren rock.'
    ), query, 'drill', 'downhole length (LONG_TOTAL)', {
        **_lag_fields(),
        'reports': ('count(DISTINCT NUMR_RAPR)', 'Distinct source references.', 'reports'),
        **{f'{label}_precision_holes': (f"count(*) FILTER (CODE_PREC_LOCL = '{code}')",
                                        f'Collars of {label} location precision (SIGÉOM code {code}).')
           for code, label in enumerate(('unknown', 'low', 'medium', 'high'))},
        'vertical_holes': ('count(*) FILTER (dip = 90)', 'Records with absolute initial plunge of 90°.'),
        'logged_holes': ('count(units)', 'Records with linked lithologic units.'),
        'logged_units': ('coalesce(sum(units), 0)', 'Linked lithologic unit records.', 'units'),
        'mafic_holes': ('count(*) FILTER (mafic)', 'Holes with a unit starting I3 or V3 (mafic igneous).'),
        'ultramafic_holes': ('count(*) FILTER (ultramafic)', 'Holes with a unit starting I4 or V4 (ultramafic igneous).'),
        'cover_holes': ('count(cover)', 'One initial MT unit with positive end depth below total length and a subsequent unit.'),
        'median_cover_m': ('CASE WHEN count(DISTINCT pos) FILTER (cover IS NOT NULL) >= 5 THEN median(cover) END',
                           'Median end depth of qualifying MT (overburden) units along hole, not vertical thickness.', 'm'),
        **{f'{metal}_intersection_holes': (f'count(*) FILTER ({code})', f'Holes with selected {label} mineralization entries.')
           for code, metal, label in [('au', 'gold', 'Au'), ('cu', 'copper', 'Cu'), ('ni', 'nickel', 'Ni'),
                                      ('zn', 'zinc', 'Zn'), ('li', 'lithium', 'Li or Li2O')]},
    })


def _yukon(session, db, directory):
    meta = _citation(session, 'bd7a1cb4-908c-409a-a2d5-f2b6e5d1627c', 'yk-oglyk',
                     'Government of Yukon, Yukon Geological Survey',
                     'Yukon public mineral drill core by drilling year and condition',
                     'Compare historical drilling years, reported total lengths, core completeness, condition '
                     'and public availability dates in the Geological Survey collection.')
    meta['license_url'] = 'https://yukon.ca/en/your-government/open-government/open-government-licence-yukon'
    layer = 'Drillhole_Locations_250k'
    path = directory / 'yt.zip'
    sha = _download(session, f'https://map-data.service.yukon.ca/GeoYukon/Geological/{layer}/{layer}.fgdb.zip', path)
    _layer(db, 'core', f'/vsizip/{path}/{layer}.gdb', layer,
           'DRILLHOLE_ID PROPERTY YEAR_DRILLED TOTAL_LENGTH_M CORE_CONDITION_DESC COMPLETE_HOLE '
           'PUBLICLY_AVAILABLE COMMODITIES MINFILE_NAME PUBLIC_DATE LATITUDE_DD LONGITUDE_DD '
           'DEPOSIT_MATERIAL DEPOSIT_TYPE_LABEL', 1919)
    query = '''
        SELECT LONGITUDE_DD AS lon, LATITUDE_DD AS lat, YEAR_DRILLED AS event_year, year(PUBLIC_DATE) AS released,
            TOTAL_LENGTH_M AS metres, upper(COMPLETE_HOLE) AS complete, CORE_CONDITION_DESC AS condition
        FROM (SELECT * FROM core QUALIFY count(*) OVER (PARTITION BY DRILLHOLE_ID) = 1)
        WHERE PUBLICLY_AVAILABLE = 'YES' AND PUBLIC_DATE <= current_date AND DRILLHOLE_ID IS NOT NULL
          AND DEPOSIT_MATERIAL IN ('Metallic','Industrial')
          AND NOT sensitive(concat_ws(' ', PROPERTY, COMMODITIES, MINFILE_NAME, DEPOSIT_TYPE_LABEL))
          AND LONGITUDE_DD BETWEEN -141.1 AND -123 AND LATITUDE_DD BETWEEN 60 AND 70
    '''
    return _summary(db, meta, sha, (
        'Adapted from Drillhole Locations – 250k (GeoYukon). Restrict to public metallic or industrial '
        'records, omit repeated DRILLHOLE_IDs and positions south of 60°N. Use published decimal degrees '
        '(NAD83 approximated as WGS84). YEAR_DRILLED is distinct from collection PUBLIC_DATE. Use '
        'TOTAL_LENGTH_M only, never substitute END_OF_HOLE_M. This is a selective core library, not a census.'
    ), query, 'drill', 'total length (TOTAL_LENGTH_M)', {
        **_lag_fields(),
        'complete_holes': ("count(*) FILTER (complete = 'YES')", 'Records marked complete in the core collection.'),
        'incomplete_holes': ("count(*) FILTER (complete = 'NO')", 'Records marked incomplete in the core collection.'),
        'good_core_holes': ("count(*) FILTER (condition IN ('Good','Excellent'))", 'Records with good or excellent core condition.'),
        'fair_or_poor_core_holes': ("count(*) FILTER (condition IN ('Fair','Poor'))", 'Records with fair or poor core condition.'),
    })


def _nova_scotia(session, db, directory):
    meta = _citation(session, '3a13c1ff-60ae-50e6-131d-099ac2f3d681', 'ns-oglns',
                     'Nova Scotia Department of Natural Resources, Geoscience and Mines Branch',
                     'Nova Scotia mineral drillholes, overburden and core coverage',
                     'Compare mineral exploration records, overburden depth, core links and the years of '
                     'primary records. These are not necessarily dates of drilling.')
    path = directory / 'ns.zip'
    sha = _download(session, f'https://novascotia.ca/natr/meb/data/exe/{_NS}.zip', path)
    with ZipFile(path) as package:
        if b'Open Government Licence' not in package.read(f'{_NS}/licence.txt'):
            raise ValueError('Review Nova Scotia drillhole licence')
    gdb = f'/vsizip/{path}/{_NS}/d003ns/gdb/d003ns_drillholes.gdb'
    _layer(db, 'holes', gdb, 'd003nsdh_drillholes',
           'DHID CID_cnt RID_cnt Status Type_drill Trgt_comm Year_ Depth_m OVB_m XY_source Lat_WGS84_dd Log_wgs84_dd',
           28341, 'DHID')
    _layer(db, 'refs', gdb, 'd003nsdf_references', 'DHID Trgt_comm Mineral Notes Company Status', 40367)
    query = '''
        SELECT Log_wgs84_dd AS lon, Lat_WGS84_dd AS lat, Year_ AS event_year, Depth_m AS metres,
            CASE WHEN OVB_m > 0 AND OVB_m < Depth_m AND Depth_m < 9999 THEN OVB_m END AS cover,
            Type_drill, CID_cnt, RID_cnt, XY_source
        FROM holes WHERE Status = 'Open' AND Log_wgs84_dd BETWEEN -67 AND -59 AND Lat_WGS84_dd BETWEEN 43 AND 48
          AND NOT ends_with(coalesce(XY_source,''), '_cntrd')
          AND NOT regexp_matches(Trgt_comm, 'Research|No Data|Coal|Oil|Gas|Water|Petroleum', 'i')
          AND DHID NOT IN (SELECT DHID FROM refs WHERE Status <> 'Open'
                           OR sensitive(concat_ws(' ', Trgt_comm, Mineral, Notes, Company)))
    '''
    return _summary(db, meta, sha, (
        'Adapted from DP ME 3 v6 (2023), O’Neill, MacKay and Poole. Use open d003nsdh collars once per DHID '
        'and screen all linked reference rows. Omit unspecified, research, fossil fuel and water targets, '
        'centroid sources and missing WGS84 positions. Other positions may still be approximate. Year_ belongs '
        'to the primary record; later work may have additional references. It is not a verified drilling year.'
    ), query, 'record', 'reported depth (Depth_m)', {
        'core_linked_holes': ('count(*) FILTER (CID_cnt > 0)', 'Records linked to at least one core ID.'),
        'multiple_reference_holes': ('count(*) FILTER (RID_cnt > 1)', 'Records linked to multiple source references.'),
        'log_position_holes': ("count(*) FILTER (XY_source = 'Drill Hole Log')", 'Positions attributed directly to drillhole logs.'),
        'diamond_holes': ("count(*) FILTER (Type_drill = 'Diamond')", 'Records explicitly classified as Diamond.'),
        'cover_holes': ('count(cover)', 'Positive overburden depth (OVB_m) less than a usable reported hole depth.'),
        'median_cover_m': ('CASE WHEN count(DISTINCT pos) FILTER (cover IS NOT NULL) >= 5 THEN median(cover) END',
                           'Median qualifying overburden depth; excludes ambiguous zeros, not a vertical correction.', 'm'),
    })


def _new_brunswick(session, db, directory):
    meta = _citation(session, '8d55cc9a-3caf-5dd3-e7ca-4bb0633f9671', 'nb-oglnb',
                     'Government of New Brunswick, Department of Energy',
                     'New Brunswick mineral exploration drilling by year and length',
                     'Compare collar density, historical drilling cohorts, downhole length and inclination '
                     'across mineral exploration reports of work.')
    meta['license_url'] = 'https://www.gnb.ca/en/campaign/geonb/open-government-license.html'
    expected = int(_json(session, _NB.replace('.csv', '.json'), **{'$select': 'count(*) as total'})[0]['total'])
    params = {'$select': 'objectid,the_geom,rept_no,yeardrille,length_m,dip,logsreport,comments,gridname,label,surfaceroc,locationde',
              '$limit': 50000, '$order': 'objectid'}
    with session.get(_NB, params=params, timeout=(15, 90)) as response:
        response.raise_for_status()
        sha = hashlib.sha256(response.content).hexdigest()
        data = csv.read_csv(BytesIO(response.content), convert_options=csv.ConvertOptions(
            column_types={'rept_no': pa.string(), 'logsreport': pa.string()}))
    if expected < 17960 or len(data) != expected or len(data['objectid'].unique()) != expected:
        raise ValueError('Incomplete New Brunswick collar inventory')
    db.register('holes', _points(data.drop(['the_geom']), shapely.from_wkt(data['the_geom'].to_numpy())))
    query = '''
        SELECT lon, lat, rept_no, yeardrille AS event_year, length_m AS metres, abs(dip) AS angle, logsreport
        FROM holes WHERE lon BETWEEN -69 AND -63 AND lat BETWEEN 44 AND 49
          AND rept_no NOT IN (SELECT rept_no FROM holes WHERE sensitive(
              concat_ws(' ', comments, gridname, label, surfaceroc, locationde)))
    '''
    return _summary(db, meta, sha, (
        'Adapted from Drillhole Dataset (tb6b-ss94). Count one WGS84 point per OBJECTID. Exclude references '
        'flagged in descriptive fields. YEARDRILLE is the reported drilling year, not a date derived from '
        'the report number. Dip signs vary; count only absolute angles up to 90°. Do not decode numeric log flags.'
    ), query, 'drill', 'length (LENGTH_M)', {
        'reports': ('count(DISTINCT rept_no)', 'Distinct mineral reports of work.', 'reports'),
        'dip_holes': ('count(*) FILTER (angle <= 90)', 'Records with usable absolute dip.'),
        'vertical_holes': ('count(*) FILTER (angle = 90)', 'Records with absolute dip of 90°.'),
        'logs_marked_yes': ("count(*) FILTER (logsreport = 'Yes')", 'Records explicitly marked Yes in LOGSREPORT.'),
    })


def _western_australia(session, db, directory):
    uid = 'b1fbb22b-bd3f-419f-a577-e2bcb9e6c90c'
    root = 'https://catalogue.data.wa.gov.au'
    package = _json(session, root + '/api/3/action/package_show', id=uid)['result']
    if (package['id'] != uid or package['private'] or package['state'] != 'active' or package['license_id'] != 'cc-by'
            or package['license_url'] != 'https://creativecommons.org/licenses/by/4.0/'):
        raise ValueError('Review WA open-file permissions')
    meta = dict(id=f'ckan-{uid}', publisher='Government of Western Australia, Department of Mines, Petroleum and Exploration',
                title='Western Australia open-file mineral exploration drilling by reporting period',
                description='Compare historical drilling methods, reported targets and maximum depths in WAMEX. '
                            'Time groups describe exploration reporting windows, not individual drill dates.',
                region='Australia', source=root + '/dataset/' + uid, license='CC BY 4.0',
                license_url=package['license_url'], published='2019-08-29')
    archive = directory / 'wa.zip'
    sha = _download(session, 'https://warsydprdstadasc.blob.core.windows.net/downloads/dasc/Dynamic/Drillholes/'
                    f'{_WA}_GDB.zip', archive)
    gdb = directory / (_WA + '.gdb')
    gdb.mkdir()
    with ZipFile(archive) as package:
        for member in package.namelist():
            if member.startswith(f'ESRI/GEODATABASE/{gdb.name}/') and not member.endswith('/'):
                with package.open(member) as src, (gdb / Path(member).name).open('xb') as dest:
                    copyfileobj(src, dest)
    _layer(db, 'collars', gdb, _WA,
           'COLLARID ANUMBER LONGITUDE LATITUDE MAXDEPTH HOLETYPE TARGET_COMMODITY PROJECT OPERATOR '
           'PERIOD_FROM PERIOD_TO EXTRACT_DATE', 3475869, 'COLLARID', 'EPSG:7844')
    # Report attributes repeat across thousands of collars. Screen them once
    # per accession and fail if a join would multiply the collar inventory.
    db.execute('''CREATE TABLE reports AS SELECT DISTINCT ANUMBER, TARGET_COMMODITY, PROJECT, OPERATOR,
                  PERIOD_FROM, PERIOD_TO, EXTRACT_DATE FROM collars''')
    count, unique, first, last = db.execute('''SELECT count(*), count(DISTINCT ANUMBER), min(EXTRACT_DATE),
                                             max(EXTRACT_DATE) FROM reports''').fetchone()
    if count != unique or first != last or not first:
        raise ValueError('Inconsistent WAMEX extract or report fields')
    query = '''
        WITH screened AS (
            SELECT ANUMBER, TARGET_COMMODITY,
                CASE WHEN PERIOD_FROM <= PERIOD_TO AND PERIOD_TO <= EXTRACT_DATE THEN year(PERIOD_TO) END AS event_year,
                year(PERIOD_FROM) AS started
            FROM reports WHERE NOT sensitive(concat_ws(' ', TARGET_COMMODITY, PROJECT, OPERATOR))
              AND NOT regexp_matches(TARGET_COMMODITY, 'WATER|COAL|LIGNITE|OIL SHALE')
        ) SELECT LONGITUDE AS lon, LATITUDE AS lat, MAXDEPTH AS metres, HOLETYPE, ANUMBER,
                 s.TARGET_COMMODITY AS targets, s.event_year, s.started
          FROM collars JOIN screened s USING (ANUMBER)
          WHERE HOLETYPE IN ('DD','RC','RAB','AC','VAC','PERC','AUG','SON')
            AND LONGITUDE BETWEEN 112 AND 129 AND LATITUDE BETWEEN -36 AND -12
    '''
    return _summary(db, meta, sha, (
        f'Adapted from DMIRS-046, © Government of Western Australia, extract {first.date()}. Published date '
        'is the Data WA listing. Use distinct COLLARID records within documented WA extent (GDA2020 approximated '
        'as WGS84), excluding sensitive, water and fossil fuel reports. Include only DD, RC, RAB, AC, VAC, PERC, '
        'AUG and SON types. Reports may repeat holes. Targets describe reports, not intersections; groups overlap. '
        'Use PERIOD_TO only for ordered exploration windows ending by extraction, never as a drill or release date. '
        'Digital reporting mandatory only since 2007; confidentiality delays open filing, often by five years. '
        'Positions have limited tenement-level validation.'
    ), query, 'period_end', 'maximum depth (MAXDEPTH)', {
        'reports': ('count(DISTINCT ANUMBER)', 'Distinct open-file WAMEX report accessions.', 'reports'),
        'multiyear_window_holes': ('count(*) FILTER (yr > started)', 'Records whose reporting period crosses calendar years.'),
        **{f'{name}_holes': (f"count(*) FILTER (HOLETYPE = '{code}')", f'Records with {name.replace("_", " ")} type ({code}).')
           for code, name in [('DD', 'diamond'), ('RC', 'rc'), ('RAB', 'rotary_air_blast'), ('AC', 'air_core'),
                              ('VAC', 'vacuum'), ('PERC', 'percussion'), ('AUG', 'auger'), ('SON', 'sonic')]},
        **{f'{target}_target_holes': (f"count(*) FILTER (contains(targets, '{target.upper()}'))",
                                     f'Records on reports listing {target} as a target commodity.')
           for target in ('gold', 'copper', 'nickel', 'cobalt', 'iron', 'lithium', 'zinc')},
    })


def build(work: Path):
    with requests.Session() as session:
        for source in (_quebec, _yukon, _nova_scotia, _new_brunswick, _western_australia):
            with TemporaryDirectory(dir=work) as temp:
                db_config = {'threads': 2, 'memory_limit': '750MB', 'temp_directory': temp}
                with duckdb.connect(config=db_config) as db:
                    db.create_function('sensitive', lambda text: _unsafe(text), ['VARCHAR'], 'BOOLEAN')
                    yield source(session, db, Path(temp))
