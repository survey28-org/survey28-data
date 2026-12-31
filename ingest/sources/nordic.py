"""SGU Bergartskemi: regional rock chemistry from the Swedish OGC Features census."""
import csv
from collections import defaultdict
import hashlib
from io import BytesIO, TextIOWrapper
import json
import math
from pathlib import Path
import re
from statistics import median, quantiles

from pyproj import Transformer
import requests


_COLLECTION = 'https://api.sgu.se/oppnadata/bergartskemi/ogc/features/v1/collections/bergartskemi'
_CRS = 'http://www.opengis.net/def/crs/EPSG/0/3006'
_DOCUMENT = 'https://resource.sgu.se/dokument/produkter/lithogeochemistry-description.pdf'
_DOCUMENT_SHA = 'a0669cafb8a196873c32ae0e2d46d63c2009be68c8d8a93167d36c4efd06dde7'
_SCHEMA_SHA = '3d0057f1f763e33cbee07baac8ea506bd46bebc11768f661b82f5db2fd98876e'
_HEADER_SHA = 'f6da313dd0f485401b8f80af30efc79b069578f35c75d3fa3ada5e1c2a163626'
_CENSUS_SHA = 'a5706e38b97b76a56b79bcd939a7e781187b38ce699a12c256431f61f4ad6a46'
_ANALYSES = 166206
_PAGE = 10000

# SGU Lithogeochemistry, product 1.0, document 2.0, pp. 3, 5–16 and 33–34.
# Use elemental ppm fields only. Generic packages and undocumented codes are not methods.
_ELEMENTS = {
    'Ag': 'Silver', 'Au': 'Gold', 'Ba': 'Barium', 'Be': 'Beryllium', 'Bi': 'Bismuth',
    'Ce': 'Cerium', 'Co': 'Cobalt', 'Cr': 'Chromium', 'Cs': 'Caesium', 'Cu': 'Copper',
    'Dy': 'Dysprosium', 'Er': 'Erbium', 'Eu': 'Europium', 'Ga': 'Gallium', 'Gd': 'Gadolinium',
    'Ge': 'Germanium', 'Hf': 'Hafnium', 'Ho': 'Holmium', 'In': 'Indium', 'La': 'Lanthanum',
    'Li': 'Lithium', 'Lu': 'Lutetium', 'Mn': 'Manganese', 'Mo': 'Molybdenum', 'Nb': 'Niobium',
    'Nd': 'Neodymium', 'Ni': 'Nickel', 'Pb': 'Lead', 'Pd': 'Palladium', 'Pr': 'Praseodymium',
    'Pt': 'Platinum', 'Rb': 'Rubidium', 'Re': 'Rhenium', 'Sb': 'Antimony', 'Sc': 'Scandium',
    'Se': 'Selenium', 'Sm': 'Samarium', 'Sn': 'Tin', 'Sr': 'Strontium', 'Ta': 'Tantalum',
    'Tb': 'Terbium', 'Te': 'Tellurium', 'Tm': 'Thulium', 'V': 'Vanadium', 'W': 'Tungsten',
    'Y': 'Yttrium', 'Yb': 'Ytterbium', 'Zn': 'Zinc', 'Zr': 'Zirconium',
}
_METHODS = {
    '1DX': 'Aqua regia digestion, ICP-MS',
    'ME-MS81': 'Lithium borate fusion, ICP-MS',
    'ME-ICP41': 'Aqua regia digestion, ICP-AES',
    'ME-MS41': 'Aqua regia, ICP-MS (51 analytes)',
    'ME-MS42': 'Aqua regia, ICP-MS (up to 34 elements)',
    'ME-4ACD81': 'Four-acid digestion, ICP-AES',
    'Au-AA25': 'Fire assay and AAS, 30 g',
    'PGM-ICP23': 'Pt, Pd and Au, ICP-AES, 30 g',
    'PGM-MS23': 'Fire assay and ICP-MS, 30 g',
    'Cu-AA46': 'Aqua regia digestion, AAS',
    'Pb-AA46': 'Aqua regia digestion, AAS',
    'Zn-AA46': 'Aqua regia digestion, AAS',
    'Cu-OG46': 'Aqua regia digestion, ICP or AAS finish',
    'Cu-OG62': 'Four-acid digestion, ICP or AAS finish',
}
_LABS = {'ALS', 'ALS Scandinavia AB', 'ACME', 'ACME, Vancouver'}
_SCREEN = ('prov_id', 'alt_id', 'ext_id', 'bart_tx', 't_bart_tx', 'strat_p_tx', 'bart_kemi',
           'bart_anm', 'strat_anm', 'reference', 'stuff_anm')
_EXCLUDE = re.compile(
    r'uran|torium|thorium|thorian|monazit|pitchblende|pechblände|radioakt|radioact|radiometr|radium|'
    r'radon|nuclear|milit|ordnance|weapon|missile|restricted|confidential|sekretess|'
    r'\b(?:u|th|uo2|u3o8|tho2|slag|slagg)\b|concentrate|separate|tailing|fraction|standard|'
    r'reference material|duplicate|replicate|waste|xenolith|inclusion|varp|anrikning|gruvavfall|'
    r'malmhög|koncentrat|fraktion|samlingsprov|duplikat|omprov', re.I
)


def _get(client, url, **params):
    response = client.get(url, params=params, timeout=(20, 120))
    response.raise_for_status()
    return response


def _census(client):
    if hashlib.sha256(_get(client, _DOCUMENT).content).hexdigest() != _DOCUMENT_SHA:
        raise ValueError('Review changed SGU license, units and analytical methods')
    schema = _get(client, _COLLECTION + '/queryables', f='application/schema+json').json()['properties']
    if hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest() != _SCHEMA_SHA:
        raise ValueError('SGU Bergartskemi field types changed')
    url = _COLLECTION + '/items'
    if _get(client, url, f='application/geo+json', limit=1).json()['numberMatched'] != _ANALYSES:
        raise ValueError('SGU Bergartskemi census changed')

    # Keyset pages avoid expensive server-side offsets. The hash includes all CSV
    # headers and bodies in publisher order, not just the rows that pass screening.
    params = dict(f='text/csv', limit=_PAGE, sortby='bergartskemi_id', crs=_CRS)
    digest = hashlib.sha256()
    seen = set()
    for start in range(0, _ANALYSES, _PAGE):
        response = _get(client, url, **params)
        if response.headers.get('Content-Crs') != f'<{_CRS}>':
            raise ValueError('SGU response is not SWEREF 99 TM')
        digest.update(response.content)
        with TextIOWrapper(BytesIO(response.content), encoding='utf-8-sig', newline='') as text:
            rows = csv.DictReader(text, strict=True)
            if hashlib.sha256(','.join(rows.fieldnames).encode()).hexdigest() != _HEADER_SHA:
                raise ValueError('SGU CSV schema changed')
            for row in rows:
                key = row['bergartskemi_id']
                if (None in row or row['geom'] is None or not row['prov_id'].strip() or not row['kem_id'].isdigit()
                        or key != row['prov_id'] + '.' + row['kem_id'] or row['FID'] != 'bergartskemi.' + key
                        or key in seen):
                    raise ValueError('Malformed or repeated SGU analysis')
                seen.add(key)
                yield row
        if len(seen) != min(start + _PAGE, _ANALYSES):
            raise ValueError('Incomplete SGU page')
        params['filter'] = "bergartskemi_id > '" + key.replace("'", "''") + "'"
    if digest.hexdigest() != _CENSUS_SHA:
        raise ValueError('SGU Bergartskemi content changed; review the new census')


def _medium(row):
    # These are note categories, not an inferred sample type from location,
    # laboratory, another analysis of the same specimen or a neighbouring row.
    note = row['stuff_anm'].lower()
    core = 'borrkärn' in note or 'drill core' in note
    exposure = 'häll' in note or 'outcrop' in note
    if core and not exposure:
        return 'Rock: drill core noted'
    if not re.search(r'borr|kärn|drill|core|block|\bbh\b', note):
        if exposure:
            return 'Rock: exposure noted'
        if row['stuff_dat']:
            return 'Rock: dated collection, setting unspecified'


def _groups(client):
    project = Transformer.from_crs(3006, 4326, always_xy=True)
    groups = defaultdict(lambda: defaultdict(list))
    columns = [(s, *(s.lower() + suffix for suffix in ('_met', '_d', '_num', '_txt'))) for s in _ELEMENTS]
    for row in _census(client):
        lab = row['lab']
        if (lab not in _LABS or row['analyspkt'] != 'uppgift saknas. se metod per element.'
                or not row['e'] or not row['n']):
            continue
        medium = _medium(row)
        if not medium or _EXCLUDE.search(' '.join(row[k] for k in _SCREEN)):
            continue
        # The requested EPSG:3006 geometry is northing first; e and n are
        # SGU's integer metre coordinates. Count positions before reprojection.
        point = e, n = int(row['e']), int(row['n'])
        geom = re.fullmatch(r'POINT \(([\d.]+) ([\d.]+)\)', row['geom'])
        if not geom or abs(float(geom[1]) - n) > 1 or abs(float(geom[2]) - e) > 1:
            raise ValueError('Inconsistent SGU point and coordinates')
        lon, lat = project.transform(e, n, errcheck=True)
        if not (9.03 <= lon < 25.56 and 55.26 <= lat < 69.66):
            continue
        x, y = math.floor(2 * lon), math.floor(2 * lat)
        year = int(row['stuff_dat'][:4]) if row['stuff_dat'] else None
        for symbol, method, flag, number, text in columns:
            code = row[method]
            if code not in _METHODS or (code == '1DX') != lab.startswith('ACME') or not row[number]:
                continue
            qualifier = row[flag]
            literal, _, reported = row[text].partition(';')
            if (reported != code or qualifier not in ('', '<', '>') or
                    literal[:1] in ('<', '>') and literal[0] != qualifier or not literal.startswith(qualifier)):
                raise ValueError('Inconsistent SGU method or reporting qualifier')
            value = float(row[number])
            # Some numeric exports are rounded, including to zero. Do not
            # reconstruct a result or reporting limit from the text alone.
            if not 0 < value <= 1_000_000 or value != float(literal[len(qualifier):].replace(',', '.')):
                continue
            groups[x, y, medium, lab, row['malfat'], symbol, code][point].append((qualifier, value, year))
    return groups


def _rows():
    with requests.Session() as client:
        client.headers['User-Agent'] = 'Survey28Data/1.0 (+https://survey28.org)'
        groups = _groups(client)
    for (x, y, medium, lab, vessel, symbol, code), sites in groups.items():
        if len(sites) < 5:
            continue
        lows, highs, below, above, years = [], [], [], [], []
        analyses = 0
        for results in sites.values():
            analyses += len(results)
            for flag, value, year in results:
                if year:
                    years.append(year)
                if flag == '<':
                    below.append(value)
                elif flag == '>':
                    above.append(value)
            lows.append(median(0.0 if f == '<' else v for f, v, _ in results))
            highs.append(median(1_000_000.0 if f == '>' else v for f, v, _ in results))
        lo = quantiles(lows, method='inclusive')
        hi = quantiles(highs, method='inclusive')
        cohort = hashlib.sha256('\0'.join((medium, lab, vessel, code)).encode()).hexdigest()[:16]
        yield {
            'id': f'{symbol.lower()}-{x}-{y}-{cohort}',
            'west': x / 2, 'south': y / 2, 'east': (x + 1) / 2, 'north': (y + 1) / 2,
            'properties': dict(
                symbol=symbol, element=_ELEMENTS[symbol], medium=medium, laboratory=lab, grinding_vessel=vessel,
                method_code=code, method=_METHODS[code], positions=len(sites), analyses=analyses,
                dated=len(years), first_year=min(years, default=None), last_year=max(years, default=None),
                quantified=analyses - len(below) - len(above), below=len(below), above=len(above),
                min_lower_limit=min(below, default=None), max_lower_limit=max(below, default=None),
                min_upper_limit=min(above, default=None), max_upper_limit=max(above, default=None),
                p25_low=lo[0], median_low=lo[1], p75_low=lo[2], p25_high=hi[0], median_high=hi[1], p75_high=hi[2],
            ),
        }


_FIELDS = {
    'symbol': ('Element symbol.', None), 'element': ('Element name.', None),
    'medium': ('Rock sampling context from notes or presence of a collection date.', None),
    'laboratory': ('Laboratory label as recorded by SGU.', None),
    'grinding_vessel': ('SGU grinding vessel label. Stål: steel; Cr-stål: chromium steel; Okänt: unknown.', None),
    'method_code': ('SGU analytical method code specific to this element.', None),
    'method': ('Analytical method as described in the SGU product dictionary.', None),
    'positions': ('Distinct reported SWEREF 99 TM coordinate pairs, including censored results.', 'positions'),
    'analyses': ('Analysis records for this element, including limits, not distinct specimens.', 'analyses'),
    'dated': ('Analyses with a recorded collection date.', 'analyses'),
    'first_year': ('Earliest recorded collection year, if available.', 'year'),
    'last_year': ('Latest recorded collection year, if available.', 'year'),
    'quantified': ('Unqualified positive results.', 'analyses'),
    'below': ('Results below a lower reporting limit.', 'analyses'),
    'above': ('Results above an upper reporting limit.', 'analyses'),
    **{f'{stat}_{side}_limit': (f'{which} {side} reporting limit among censored results, if any.', 'mg/kg')
       for stat, which in [('min', 'Smallest'), ('max', 'Largest')] for side in ('lower', 'upper')},
    **{f'{stat}_{end}': (f'{bound} bound on the {name} of position medians.', 'mg/kg')
       for stat, name in [('p25', 'lower quartile'), ('median', 'median'), ('p75', 'upper quartile')]
       for end, bound in [('low', 'Lower'), ('high', 'Upper')]},
}


def build(work: Path):
    yield {
        'id': 'sgu-bergartskemi', 'source': _COLLECTION,
        'title': 'Swedish rock geochemistry by sampling context, laboratory and analytical method',
        'description': (
            'Copper, nickel, cobalt, lithium, gold, rare earths and other elements in selected Swedish rock '
            'analyses. Compare regional quartile bounds and reporting limits separately for drill core notes, '
            'exposure notes and other dated collections.'
        ),
        'publisher': 'Geological Survey of Sweden (Sveriges geologiska undersökning, SGU)',
        'published': None, 'region': 'Sweden', 'topic': 'Geochemistry', 'license': 'CC0 1.0 Universal',
        'license_url': 'https://creativecommons.org/publicdomain/zero/1.0/',
        'methodology': (
            'Survey 28 aggregation of SGU Bergartskemi (Lithogeochemistry), product 1.0. License, methods '
            f'and units: SGU product description 2.0, {_DOCUMENT}. Census of {_ANALYSES:,} OGC Features '
            'analysis records, distinct sample ID plus analysis number. SHA-256 of concatenated EPSG:3006 '
            f'CSV pages (10,000 per page, ascending bergartskemi_id): {_CENSUS_SHA}. SGU combines fieldwork, '
            'exploration cores and literature. Use notes mentioning drill core (borrkärn) or exposures '
            '(häll or outcrop), otherwise selected dated rock collections. Notes are not verified sampling '
            'protocols. Screen descriptions for sensitive or nonbulk material; omit ambiguous settings and '
            'incomplete or out-of-extent positions. Keep selected ALS and ACME records directing readers to '
            'element-specific methods. Separate laboratory labels, grinding vessels, methods and elements. '
            'Use positive elemental ppm (mg/kg) only when numeric and text results agree, including the limit '
            'for < or >. Excluding zeros and discordant values may bias low concentrations. Bound < between '
            'zero and the limit and > between the limit and 1,000,000 mg/kg, a physical ceiling, not a reading. '
            'Take endpoint medians within reported positions, then inclusive quartiles across at least five '
            'positions per group in each 0.5° WGS84 cell. Bounds address censoring only and may include groups '
            'without quantified results. Positions may pool depths; analyses can repeat specimens. Do not infer '
            'shared samples across elements or add counts as independent samples. Uneven sampling, preparation '
            'and location accuracy limit comparisons. These are not background levels or deposit grades.'
        ),
        'fields': {key: {'description': desc, 'unit': unit} for key, (desc, unit) in _FIELDS.items()},
        'rows': _rows(),
    }
