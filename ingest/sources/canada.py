"""Regional observations from open Canadian geological and mine inventories.

Reject changed permissions, incomplete transfers, overlapping pages and broken
joins. Do not count co-located records as independent spatial support, combine
property and zone estimates, or infer production from MINFILE's producer flag.
"""
from collections import defaultdict
from collections.abc import Iterator
import csv
import hashlib
from math import floor, isfinite
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pyogrio
import requests

from ingest.sources.catalog import _OMIT, _day
from ingest.sources.minerals import _EXCLUDE, _SYMBOLS, _grid


_CANADA = 'https://open.canada.ca/data'
_YUKON = 'https://mapservices.gov.yk.ca/arcgis/rest/services/GeoYukon/GY_Geological/MapServer'
_NRCAN = 'https://maps-cartes.services.geo.ca/server_serveur/rest/services/NRCan/critical_minerals_en/MapServer'
_NB = 'https://gnb.socrata.com/resource/y6kx-pxd5.json'
_SIGEOM = 'https://gq.mines.gouv.qc.ca/documents/SIGEOM/TOUTQC/FRA/CSV/'
_NS = 'dp002v13sgkx_NS_Mineral_Occurrences'
_TIMEOUT = (15, 90)
_LICENCES = {
    'yk-oglyk': ('Open Government Licence – Yukon', 'https://open.yukon.ca/open-government-licence-yukon'),
    'nb-oglnb': ('Open Government Licence – New Brunswick', 'https://www.snb.ca/e/2000/data-E.html'),
    'ns-oglns': ('Open Government Licence – Nova Scotia', 'https://novascotia.ca/opendata/licence.asp'),
    'ca-ogl-lgo': ('Open Government Licence – Canada', 'https://open.canada.ca/en/open-government-licence-canada'),
    'qc-cc-by': ('Creative Commons Attribution 4.0 International', 'https://creativecommons.org/licenses/by/4.0/'),
}


def _json(session, url, **params):
    with session.get(url, params=params, timeout=_TIMEOUT) as response:
        response.raise_for_status()
        data = response.json()
    if isinstance(data, dict) and 'error' in data:
        raise ValueError(f'Publisher query failed at {url}: {data["error"]}')
    return data


def _citation(session, uid, licence_id, publisher, title, description):
    package = _json(session, f'{_CANADA}/api/3/action/package_show', id=uid)['result']
    if (package['id'] != uid or package['private'] or package['state'] != 'active'
            or package['type'] != 'dataset' or package['restrictions'] != 'unrestricted'
            or package['license_id'] != licence_id):
        raise ValueError(f'Review access and licence for {uid}')
    licence, terms = _LICENCES[licence_id]
    return dict(id=f'ckan-{uid}', title=title, description=description, publisher=publisher, region='Canada',
                source=f'{_CANADA}/en/dataset/{uid}', license=licence, license_url=terms,
                published=_day(package['date_published']))


def _download(session, url, path):
    digest = hashlib.sha256()
    with session.get(url, headers={'Accept-Encoding': 'identity'}, stream=True, timeout=_TIMEOUT) as response:
        response.raise_for_status()
        with path.open('wb') as dest:
            for block in response.iter_content(128 * 1024):
                digest.update(block)
                dest.write(block)
            if response.status_code != 200 or dest.tell() != int(response.headers['Content-Length']):
                raise ValueError(f'Incomplete download: {url}')
    return digest.hexdigest()


def _arc(session, layer, columns, bounds):
    """Use the uncapped ID query to check ordered feature pages and endpoint stability."""
    url = layer + '/query'

    def ids():
        result = _json(session, url, f='json', where='1=1', returnIdsOnly='true')
        return sorted(result['objectIds'])

    expected = ids()
    if not expected or len(expected) != len(set(expected)):
        raise ValueError(f'Empty or duplicate inventory IDs: {layer}')
    w, s, e, n = bounds
    for start in range(0, len(expected), 1000):
        page = _json(session, url, f='json', where='1=1', orderByFields='OBJECTID',
                     outFields='OBJECTID,' + columns, outSR=4326, returnGeometry='true',
                     resultOffset=start, resultRecordCount=1000)
        features = page['features']
        if (page['spatialReference']['wkid'] != 4326 or page['geometryType'] != 'esriGeometryPoint'
                or [f['attributes']['OBJECTID'] for f in features] != expected[start:start + 1000]):
            raise ValueError(f'Incomplete or changed point layer: {layer}')
        for feature in features:
            geom = feature.get('geometry')
            if not geom:
                continue
            # The Yukon resource service includes misplaced points on the wrong
            # side of the globe. Do not repair signs or silently move estimates.
            x, y = geom['x'], geom['y']
            if w <= x <= e and s <= y <= n:
                yield x, y, feature['attributes']
    if expected != ids():
        raise ValueError(f'Inventory IDs changed during retrieval: {layer}')


# Use only commodity fields for these counts, never a metal in a model name.
_CODES = {
    **_SYMBOLS, 'Pt': 'platinum', 'Pd': 'palladium', 'Nb': 'niobium', 'Ta': 'tantalum',
    'Ti': 'titanium', 'V': 'vanadium', 'Cr': 'chromium', 'Bi': 'bismuth', 'Be': 'beryllium',
    'Sc': 'scandium', 'In': 'indium', 'GP': 'graphite', 'P2O5': 'phosphate', 'REE': 'rare_earths',
    'PGE': 'platinum_group', 'BaSO4': 'barite', 'WO3': 'tungsten', 'MoS2': 'molybdenum',
    'Li2O': 'lithium', 'TiO2': 'titanium', 'Nb2O5': 'niobium', 'Sc2O3': 'scandium',
    'ETR': 'rare_earths', 'TREO': 'rare_earths', 'LREO': 'rare_earths', 'HREO': 'rare_earths',
    'EGP': 'platinum_group',
}
_NAMES = {
    **{name: name for name in _CODES.values() if '_' not in name},
    'rare earth elements': 'rare_earths', 'platinum group metals': 'platinum_group',
    'platinum group elements': 'platinum_group', 'iron ore': 'iron', 'high-purity iron ore': 'iron',
    'lithium (spodumene)': 'lithium', 'lithium (petalite)': 'lithium', 'lithium (brine)': 'lithium',
    'potash': 'potash', 'fluorspar': 'fluorspar', 'scandium (ilmenite)': 'scandium',
}
_RESTRICTED = re.compile(
    r'uranif|thorite|thorianite|monazite|autunite|torbernite|pechblende|radioacti|scintillom|'
    r'archéolog|sépulture|autochtone|lieu sacré|accès (?:interdit|restreint)|site sensible|confidentiel|'
    r'\b(?:th|u|u3o8|uo[23]|tho2)\b', re.I,
)


def _unsafe(*values):
    return any(isinstance(v, str) and (_EXCLUDE.search(v) or _OMIT.search(v) or _RESTRICTED.search(v))
               for v in values if v)


def _commodities(text, lookup):
    tokens = (text or '').split(',')
    labels = {lookup[t] for part in tokens if (t := part.strip()) in lookup}
    if len(labels) > 1:
        labels.add('multiple_commodities')
    return labels


def _regional(meta, points, step, attributes, method, lookup=_CODES):
    fields = {name: f'Records listing {name.replace("_", " ")} ({", ".join(terms)}).'
              for name, terms in _aliases(lookup).items()}
    fields['multiple_commodities'] = 'Records listing at least two selected commodity groups.'
    fields.update(attributes)
    if meta['license'].startswith('Open Government Licence'):
        method = f'Contains information licensed under the {meta["license"]}. {method}'
    grid = _grid(points, step, fields, method)
    if not grid['rows']:
        raise ValueError(f'No supported cells from {meta["id"]}')
    # The source vocabularies overlap only partly. Do not create columns for
    # e.g. oxides or groups that never occur in a published cell.
    absent = {k for k in grid['fields'] if not any(row['properties'][k] for row in grid['rows'])}
    for key in absent:
        del grid['fields'][key]
        for row in grid['rows']:
            del row['properties'][key]
    return {**meta, **grid}


def _aliases(lookup):
    aliases = defaultdict(list)
    for term, group in lookup.items():
        aliases[group].append(term)
    return aliases


_YK_BOUNDS = (-142, 59, -122, 70)
_YK_PUBLISHER = 'Yukon Geological Survey, Government of Yukon'
_YK_MODELS = {
    'porphyry': 'Porphyry', 'vein': 'Vein', 'skarn': 'Skarn', 'epithermal': 'Epithermal',
    'orogenic_gold': 'Orogenic Au', 'vms': 'Volcanogenic Massive Sulphide',
    'sedex': 'Sediment hosted Sedimentary Exhalative', 'mvt': 'Sediment hosted Mississippi Valley',
    'mafic_ultramafic': 'Ultramafic', 'intrusion_gold': 'Plutonic Related Au',
}


def _minfile_points(session):
    fields = 'MINFILE_ID,MINFILE_NAME,ALIAS,DEPOSIT_TYPE,DEPOSIT_STATUS,MAIN_COMMODITY'
    seen = set()
    for x, y, a in _arc(session, _YUKON + '/4', fields, _YK_BOUNDS):
        if a['MINFILE_ID'] is None or a['MINFILE_ID'] in seen:
            raise ValueError('Missing or repeated Yukon MINFILE ID')
        seen.add(a['MINFILE_ID'])
        if _unsafe(*a.values()):
            continue
        labels = _commodities((a['MAIN_COMMODITY'] or '').casefold(), _NAMES)
        if not labels:
            continue
        model = (a['DEPOSIT_TYPE'] or '').strip()
        if model and model != 'Unknown':
            labels.add('model_reported')
            labels.update(key for key, prefix in _YK_MODELS.items() if model.startswith(prefix))
        if a['DEPOSIT_STATUS'] in ('Deposit', 'Prospect', 'Showing', 'Anomaly'):
            labels.add(a['DEPOSIT_STATUS'].lower())
        yield x, y, labels


_ESTIMATES = {
    'tonnage': ('TONNES_TOTAL', 'total tonnage', 't'),
    'gold_grade': ('AVG_AU_GT', 'average gold grade', 'g/t'),
    'silver_grade': ('AVG_AG_GT', 'average silver grade', 'g/t'),
    'copper_grade': ('AVG_CU_PCT', 'average copper grade', '%'),
}


def _inventory(session, by_zone):
    # The zone catalogue's generic REST link points to the property layer.
    # Its own GeoYukon item 27d0f624941f4afdad12f3d47caca197 identifies 121.
    if by_zone:
        uid, number, unit = '2faf0800-d713-4cc9-aa3c-244df5f32b6f', 121, 'zone'
    else:
        uid, number, unit = '89396b3f-48c9-4709-96c5-0e836fe385ac', 120, 'property'
    meta = _citation(session, uid, 'yk-oglyk', _YK_PUBLISHER,
                     f'Yukon hard-rock resources by {unit}: grades and reporting confidence',
                     f'Compare {unit} summaries by commodity, resource category, reporting standard and '
                     'median tonnage or grade. Historical estimates are included and flagged separately.')
    fields = {
        'ni_43_101': 'Summaries labelled 43-101 by the survey.', 'jorc': 'Summaries labelled JORC.',
        'historical': 'Summaries labelled Historic, not assumed to follow a current standard.',
        'resource': 'Summaries classified as Resource.', 'reserve': 'Summaries classified as Reserve.',
        'measured': 'Categories include Measured.', 'indicated': 'Categories include Indicated.',
        'inferred': 'Categories include Inferred.', 'probable': 'Categories include Probable.',
        'proven': 'Categories include Proven.', 'possible': 'Categories include Possible (historical terminology).',
        'unclassified': 'Categories absent or Unspecified.',
    }
    columns = 'PROPERTY,COMPLIANT,COMMODITIES,CATEGORIES,RESOURCE_RESERVE,'
    if by_zone:
        columns += 'ZONE,'
    columns += ','.join(key for key, _, _ in _ESTIMATES.values())
    for key, (_, name, _) in _ESTIMATES.items():
        fields[key + '_reported'] = f'Summaries reporting positive {name}.'
    step = 3
    statistics = defaultdict(lambda: defaultdict(list))
    properties = defaultdict(set)
    for x, y, a in _arc(session, f'{_YUKON}/{number}', columns, _YK_BOUNDS):
        prop = (a['PROPERTY'] or '').strip().casefold()
        if _unsafe(*a.values()) or not prop:
            continue
        labels = _commodities(a['COMMODITIES'], _CODES)
        if not labels:
            continue
        labels.add({'43-101': 'ni_43_101', 'JORC': 'jorc', 'Historic': 'historical'}[a['COMPLIANT']])
        labels.add({'Resource': 'resource', 'Reserve': 'reserve'}[a['RESOURCE_RESERVE']])
        categories = (a['CATEGORIES'] or 'Unspecified').lower().split(',')
        labels.update('unclassified' if c.strip() == 'unspecified' else c.strip() for c in categories)
        cell = floor((x + 180) / step) * step - 180, floor((y + 90) / step) * step - 90
        properties[cell].add(prop)
        for key, (field, _, _) in _ESTIMATES.items():
            value = a[field]
            if value is not None and isfinite(value) and value > 0:
                labels.add(key + '_reported')
                statistics[cell][key].append((value, (x, y), prop))
        statistics[cell]['points'].append((x, y, labels))

    # A single property may contribute many zone locations. Require independent
    # properties as well as the point threshold, before counting retained records.
    points = (p for cell, groups in statistics.items() if len(properties[cell]) >= 5 for p in groups['points'])
    result = _regional(meta, points, step, fields, (
        f'GeoYukon GY_Geological layer {number}, Deposits by {unit.title()}. Use one row per {unit} summary '
        'with a selected COMMODITIES code and a point in the Yukon region. A property may have multiple '
        'estimates and zones; these two inventories overlap. Do not add them. Categories may coexist within '
        'one summary. Exclude cells with fewer than five property names. Unweighted medians of positive '
        'publisher values require five positions and five properties per measure; otherwise null. These '
        'are summaries of mixed-vintage calculations, not grades of pooled ore or verified reserves. '
        'Consult original resource statements for exact figures.'
    ))
    rows = result['rows']
    for row in rows:
        cell = row['west'], row['south']
        row['properties']['properties_reported'] = len(properties[cell])
        for key in _ESTIMATES:
            samples = statistics[cell][key]
            value = None
            if len({p for _, p, _ in samples}) >= 5 and len({prop for _, _, prop in samples}) >= 5:
                value = float(median(v for v, _, _ in samples))
            row['properties']['median_' + key] = value
    result['fields']['properties_reported'] = {'description': 'Distinct property names.', 'unit': 'properties'}
    for key, (_, name, units) in _ESTIMATES.items():
        field = 'median_' + key
        if any(row['properties'][field] is not None for row in rows):
            result['fields'][field] = {'description': f'Median of reported {name} across summaries.', 'unit': units}
        else:
            for row in rows:
                del row['properties'][field]
    return result


_QC_PUBLISHER = 'Géologie Québec, Ministère des Ressources naturelles et des Forêts'
_QC_MODELS = {
    'gold_vein': ('1520', '1521'), 'epithermal_gold': ('1510', '1512'), 'pegmatite': ('2100',),
    'porphyry': ('1900', '1910', '1920', '1930', '1940'), 'vms': ('630', '631', '632', '633', '634', '635', '641'),
    'sedex': ('610',), 'skarn_manto': ('2000', '2010', '2020', '2022', '2030', '2050'),
    'magmatic_nickel_copper': ('2700', '2710', '2712', '2713', '2714', '2715'),
    'iron_formation': ('310', '320', '410'),
}
_QC_STATES = {'I': 'unworked_showing', 'P': 'worked_showing', 'G': 'deposit', 'MA': 'active_mine', 'MF': 'closed_mine'}
_QC_STAGES = {'1': 'active_mine', '2': 'construction_startup', '3': 'project_appraisal', '4': 'care_maintenance'}
_PRIMARY = ['SUBST_PRIN', *(f'SUBST_P{i}' for i in range(2, 13))]
_SECONDARY = ['SUBST_SECN', *(f'SUBST_S{i}' for i in range(2, 13))]


def _quebec_points(path, projects):
    seen = set()
    with path.open(encoding='cp1252', newline='') as file:
        for a in csv.DictReader(file, strict=True):
            if None in a or a['Coord_Y'] is None:
                raise ValueError('Incomplete SIGÉOM CSV row')
            if projects:
                key = (a['NOM_MINE'],)
                codes = [a[f'CODE_SUB{i}'] for i in range(1, 11)]
                if _unsafe(a['NOM_MINE'], a['NOM_MINE_A'], *codes):
                    continue
                labels = _commodities(','.join(codes), _CODES)
                if not labels:
                    continue
                labels.add(_QC_STAGES[a['STAT_MINE']])
            else:
                # A gîte may have several corps; the CSV's generic id is not a key.
                key = a['NUMR_GITE'], a['NUMR_CORPS']
                primary = [a[k] for k in _PRIMARY]
                secondary = [a[k] for k in _SECONDARY]
                if (_unsafe(a['NOM_GITE'], a['NOM_CORPS'], a['TYPL'], *primary, *secondary)
                        or any(a[f'MINR{i}'] in {'MR', 'UP', 'UR', 'UL', 'UT', 'TH', 'MZ'} for i in range(1, 26))):
                    continue
                labels = _commodities(','.join(primary + secondary), _CODES)
                if not labels:
                    continue
                if any(c in _CODES for c in primary):
                    labels.add('primary_commodity')
                if a['CODE_ETAT']:
                    labels.add(_QC_STATES[a['CODE_ETAT']])
                if a['RESS_ESTIM'] == 'O':
                    labels.add('resource_estimate')
                if a['CODE_TYPL'] not in ('', '9999'):
                    labels.add('model_reported')
                    labels.update(k for k, codes in _QC_MODELS.items() if a['CODE_TYPL'] in codes)
            if not all(key) or key in seen:
                raise ValueError('Missing or repeated SIGÉOM key')
            seen.add(key)
            x, y = float(a['Coord_X']), float(a['Coord_Y'])
            if -80 <= x <= -56 and 44 <= y <= 64:
                yield x, y, labels


def _quebec(session, directory, projects):
    if projects:
        uid = '963a87c9-3206-4221-b932-2ec5a0bee0e4'
        dataset = 'Activités minières'
        resource = 'SIGEOM_QC_Activites_minieres_CSV/Mines%20et%20projets.csv'
        title = 'Québec mines and advanced projects by development stage'
        description = 'Compare active mines, maintenance, construction and project appraisal for selected commodities.'
        step = 3
        attributes = {
            'active_mine': 'Active mine (STAT_MINE 1): at least 60% of nominal capacity for 90 consecutive days.',
            'construction_startup': 'Construction or production ramp-up (2).',
            'project_appraisal': 'Technical and economic studies from initial preliminary economic assessment (3).',
            'care_maintenance': 'Temporary closure with maintenance for possible restart (4).',
        }
        scope = ('Count Mines et projets rows with a selected CODE_SUB1–10, including associated substances. '
                 'Oxide codes indicate the underlying commodity, not an elemental grade. Exclude the separate '
                 'exploration property layer. Stages are publisher classifications, not forecasts.')
    else:
        uid = '385fc451-3e3d-4e61-80e1-80df8a033be7'
        dataset = 'Indices, gîtes, mines et carrières'
        resource = 'SIGEOM_QC_Indices_gites_mines_et_carrieres_CSV/Substances%20metalliques.csv'
        title = 'Québec metallic showings, deposits and mines by mineralization model'
        description = ('Compare metallic mineral bodies by primary and associated commodities, deposit type, '
                       'work status and whether a resource estimate is recorded.')
        step = 0.5
        attributes = {
            **{v: f'Bodies classified as {v.replace("_", " ")} (CODE_ETAT {k}).' for k, v in _QC_STATES.items()},
            **{k: f'{k.replace("_", " ").title()} models (CODE_TYPL {", ".join(values)}).'
               for k, values in _QC_MODELS.items()},
            'model_reported': 'Bodies with CODE_TYPL present and not indeterminate (9999).',
            'resource_estimate': 'Publisher resource estimate flag RESS_ESTIM = O.',
            'primary_commodity': 'Bodies listing a selected commodity among the primary substances.',
        }
        scope = ('Count Substances métalliques bodies (NUMR_GITE and NUMR_CORPS) with a selected primary or '
                 'secondary substance. Screen both lists, model and associated mineral codes. More than one '
                 'body can belong to a deposit. SIGÉOM uses element-specific reporting thresholds; these are '
                 'not uniform cut-off grades. Deposit models are interpretations.')
    meta = _citation(session, uid, 'qc-cc-by', _QC_PUBLISHER, title, description)
    path = directory / ('projects.csv' if projects else 'bodies.csv')
    sha = _download(session, _SIGEOM + resource, path)
    return _regional(meta, _quebec_points(path, projects), step, attributes, (
        f'Adapted from Ministère des Ressources naturelles et des Forêts, {dataset}, Données Québec, 2018, '
        f'https://www.donneesquebec.ca/recherche/dataset/{"activites-minieres" if projects else "indices-gites-et-gisements"}. '
        f'SIGÉOM CSV SHA-256 {sha}. {scope} Use NAD83 Coord_X/Y as approximate WGS84 at this scale. '
        'Coverage overlaps other Québec and national inventories.'
    ))


def _ns_points(path):
    root = f'/vsizip/{path.resolve()}/{_NS}/d002ns/shp/'

    def table(member, count):
        frame = pyogrio.read_dataframe(root + member + '.dbf', read_geometry=False)
        if len(frame) != count:
            raise ValueError(f'Incomplete DP ME 2 v13 table: {member}')
        return frame.itertuples(index=False)

    evidence = defaultdict(set)
    excluded = set()
    for row in table('dbf/COMM', 3699):
        if _unsafe(row.COMMODITY):
            excluded.add(row.OCC_NUMBER)
        if row.COMMODITY in _CODES:
            evidence[row.OCC_NUMBER].add(_CODES[row.COMMODITY])
    for labels in evidence.values():
        if len(labels) > 1:
            labels.add('multiple_commodities')
    for row in table('dbf/MINERAL_Table', 4384):
        if _unsafe(row.Mineral):
            excluded.add(row.OCC_number)
    for row in table('dbf/MODE', 2364):
        key = row.Occ_number
        mode = (row.MODEItem or '').casefold()
        if _unsafe(mode):
            excluded.add(key)
        if key in evidence:
            for term, label in (('vein', 'vein'), ('skarn', 'skarn'), ('pegmatite', 'pegmatite'),
                                ('disseminat', 'disseminated')):
                if term in mode:
                    evidence[key].add(label)
    for row in table('dbf/SURVEYS', 4513):
        key = row.OCC_NUMBER
        work = (row.SURVEYItem or '').casefold()
        if _unsafe(work):
            excluded.add(key)
        if key in evidence:
            evidence[key].add('work_reported')
            if 'drill' in work:
                evidence[key].add('drilling')
            if 'geochem' in work:
                evidence[key].add('geochemical_survey')
    positions = {}
    for row in table('d002nsmo/d002nsmo', 3254):
        key = row.Occ_num
        if key not in evidence:
            continue
        if _unsafe(row.Name, row.Comm_list, row.Min_list):
            excluded.add(key)
        status = (row.Status or '').strip().lower().replace(' ', '_')
        if status in ('past_producer', 'producer', 'prospect', 'occurrence'):
            evidence[key].add(status)
        x, y = row.Lon_WM84dd, row.Lat_WM84dd
        if -67 <= x <= -59 and 43 <= y <= 48:
            positions.setdefault(key, (x, y))
    for key, (x, y) in positions.items():
        if key not in excluded:
            yield x, y, evidence[key]


def _nova_scotia(session, directory):
    meta = _citation(session, 'b3fe478b-761c-676b-73e1-8bc61654915c', 'ns-oglns',
                     'Nova Scotia Department of Natural Resources, Geoscience and Mines Branch',
                     'Nova Scotia mineral occurrences by work history and mineralization style',
                     'Compare commodity records with reported drilling, geochemical surveys, production status '
                     'and modes of mineralization, including veins and pegmatites.')
    path = directory / 'ns.zip'
    sha = _download(session, f'https://novascotia.ca/natr/meb/data/exe/{_NS}.zip', path)
    with ZipFile(path) as archive:
        if b'Open Government Licence' not in archive.read(f'{_NS}/licence.txt'):
            raise ValueError('Review Nova Scotia licence')
    return _regional(meta, _ns_points(path), 0.25, {
        **{s: f'Status recorded as {s.replace("_", " ")}.' for s in ('past_producer', 'producer', 'prospect', 'occurrence')},
        **{m: f'MODE entries mentioning {m} mineralization.' for m in ('vein', 'skarn', 'pegmatite', 'disseminated')},
        'work_reported': 'Occurrences with at least one SURVEYS record.',
        'drilling': 'SURVEYS entries mentioning drilling.',
        'geochemical_survey': 'SURVEYS entries mentioning geochemical work.',
    }, (
        'K. D. MacRae and J. C. Poole, DP ME 2 v13 (2026), extracted 2025-05-08. '
        f'ZIP SHA-256 {sha}. Join COMM, MINERAL_Table, MODE and SURVEYS by occurrence number. Count '
        'each occurrence with a selected commodity once at its first valid d002nsmo Lon_WM84dd/Lat_WM84dd '
        'position in file order. Several points can describe one occurrence. Coordinates may include map '
        'digitization errors. Survey mentions indicate documented work, not positive results.'
    ))


def _brunswick_points(session):
    def count():
        return int(_json(session, _NB, **{'$select': 'count(*) AS total'})[0]['total'])

    total = count()
    data = _json(session, _NB, **{'$select': 'urn,commodities,name,point', '$order': 'urn', '$limit': total})
    if len(data) != total or len({r['urn'] for r in data}) != total or count() != total:
        raise ValueError('Incomplete New Brunswick mineral occurrence inventory')
    for record in data:
        codes = record.get('commodities')
        if not codes or _unsafe(codes, record.get('name')):
            continue
        labels = _commodities(codes, _CODES)
        if labels and record['point']['type'] == 'Point':
            x, y = record['point']['coordinates']
            if -70 <= x <= -63 and 44 <= y <= 49:
                yield x, y, labels


def _critical_points(session):
    columns = 'PropertyNameEN,CommoditiesEN,DevelopmentStageEN,ActivityStatusEN'
    stages = {'advanced project': 'advanced_project', 'advanced unconventional project': 'unconventional',
              'mine': 'mine', 'past producer': 'past_producer'}
    for layer in (0, 2):
        for x, y, a in _arc(session, f'{_NRCAN}/{layer}', columns, (-142, 41, -52, 84)):
            stage = a['DevelopmentStageEN'].strip().lower()
            if stage == 'well(s) and/or plant' or _unsafe(*a.values()):
                continue
            labels = _commodities((a['CommoditiesEN'] or '').casefold(), _NAMES)
            if labels:
                labels.add(stages[stage])
                labels.add({'Active': 'active', 'On hold / suspended': 'on_hold'}[a['ActivityStatusEN']])
                yield x, y, labels


def build(work: Path) -> Iterator[dict]:
    with requests.Session() as session, TemporaryDirectory(dir=work) as tmp:
        meta = _citation(session, '7f095b49-10b6-4f12-96d7-59bcc9a9c070', 'yk-oglyk', _YK_PUBLISHER,
                         'Yukon MINFILE metal occurrences and deposit models',
                         'Compare recorded deposits, prospects and showings by commodity and interpreted model, '
                         'including porphyry, vein, skarn and massive sulphide mineralization.')
        yield _regional(meta, _minfile_points(session), 0.5, {
            **{k: f'DEPOSIT_TYPE beginning with {v}.' for k, v in _YK_MODELS.items()},
            **{s: f'DEPOSIT_STATUS classified as {s}.' for s in ('deposit', 'prospect', 'showing', 'anomaly')},
            'model_reported': 'A deposit type other than Unknown is reported.',
        }, (
            'GeoYukon GY_Geological layer 4, Mineral Occurrences – 250k. Count each MINFILE_ID listing a '
            'selected MAIN_COMMODITY once. Status and deposit models are survey interpretations; Deposit '
            'does not imply a producing mine. The separate mineral resource summaries can cover the same sites.'
        ), _NAMES)
        yield _inventory(session, by_zone=False)
        yield _inventory(session, by_zone=True)
        yield _quebec(session, Path(tmp), projects=False)
        yield _quebec(session, Path(tmp), projects=True)
        yield _nova_scotia(session, Path(tmp))
        meta = _citation(session, '058b74e9-de96-77c5-f196-e679a3d7ea38', 'nb-oglnb',
                         'New Brunswick Department of Natural Resources', 'New Brunswick mineral occurrence commodities',
                         'Compare listed metals and multi-commodity occurrences, including tin, tungsten and antimony.')
        yield _regional(meta, _brunswick_points(session), 0.25, {}, (
            'New Brunswick Open Data y6kx-pxd5. Count one URN per source occurrence with a selected '
            'COMMODITIES code. Include WO3 with tungsten and MoS2 with molybdenum. The public extract '
            'does not identify a deposit model or distinguish primary from associated commodities.'
        ))
        meta = _citation(session, '22b2db8a-dc12-47f2-9737-99d3da921751', 'ca-ogl-lgo',
                         'Natural Resources Canada, Lands and Minerals Sector',
                         'Canadian critical mineral projects and mines by development stage',
                         'Compare advanced exploration projects, mines and past producers by listed commodities '
                         'and activity status across Canada. Processing facilities are excluded.')
        yield _regional(meta, _critical_points(session), 5, {
            'advanced_project': 'Classified as Advanced project.',
            'unconventional': 'Classified as Advanced unconventional project.',
            'mine': 'Classified as Mine.', 'past_producer': 'Classified as Past producer.',
            'active': 'Activity status Active, including projects not yet producing.',
            'on_hold': 'Activity status On hold / suspended.',
        }, (
            'NRCan critical_minerals_en layers 0 and 2, one record per feature listing selected commodities; '
            'exclude wells/plants. Advanced projects require resources or reserves and preliminary economic '
            'or feasibility work. Mine records draw on Map 900A. A listed commodity may be secondary or '
            'non-critical. The inventory is not a census of all mines. Stages are publisher labels at '
            'retrieval; do not add counts to overlapping provincial inventories.'
        ), _NAMES)
