"""USGS southeast Missouri igneous rock assays by collection phase and method."""
import csv
import hashlib
import math
import re
from collections import Counter, defaultdict
from io import TextIOWrapper
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryFile
from zipfile import ZipFile

from pyproj import Transformer
import requests


_URL = ('https://www.sciencebase.gov/catalog/file/get/5a2ffb4de4b08e6a89d57ab1'
        '?f=__disk__75%2F5e%2F23%2F755e232d8ae60a36549bc4e5aba654be084dd65a')
_SHA256 = '7b9b988fc39b4b24f879d5bcde45669a796e7836b11c9ec8b2e1a903211d3e73'
_MEDIA = {'natural exposure/outcrop': 'outcrop', 'drill core': 'core'}
# Parameter.txt and AnalyticMethod.txt. FA_MS alone does not specify the flux.
_METHODS = {
    'AES_ST': ('ICP atomic emission spectrometry', 'Na2O2 sinter'),
    'MS_ST': ('ICP mass spectrometry', 'Na2O2 sinter'),
    'WDX_Fuse': ('Wavelength-dispersive X-ray fluorescence', 'LiBO2-Li2B4O7 fusion'),
    'FA_MS': ('Gold by fire assay and ICP mass spectrometry', 'PbO fire assay; ICP-MS'),
}
_ELEMENTS = {
    'Al': 'Aluminium', 'As': 'Arsenic', 'Au': 'Gold', 'B': 'Boron', 'Ba': 'Barium', 'Bi': 'Bismuth',
    'Ca': 'Calcium', 'Ce': 'Cerium', 'Co': 'Cobalt', 'Cr': 'Chromium', 'Cs': 'Caesium', 'Cu': 'Copper',
    'Dy': 'Dysprosium', 'Er': 'Erbium', 'Eu': 'Europium', 'Fe': 'Iron', 'Ga': 'Gallium', 'Gd': 'Gadolinium',
    'Ge': 'Germanium', 'Hf': 'Hafnium', 'Ho': 'Holmium', 'K': 'Potassium', 'La': 'Lanthanum', 'Li': 'Lithium',
    'Lu': 'Lutetium', 'Mg': 'Magnesium', 'Mn': 'Manganese', 'Mo': 'Molybdenum', 'Na': 'Sodium', 'Nb': 'Niobium',
    'Nd': 'Neodymium', 'Ni': 'Nickel', 'P': 'Phosphorus', 'Pb': 'Lead', 'Pr': 'Praseodymium', 'Rb': 'Rubidium',
    'Sb': 'Antimony', 'Sc': 'Scandium', 'Si': 'Silicon', 'Sm': 'Samarium', 'Sn': 'Tin', 'Sr': 'Strontium',
    'Ta': 'Tantalum', 'Tb': 'Terbium', 'Ti': 'Titanium', 'Tl': 'Thallium', 'Tm': 'Thulium', 'V': 'Vanadium',
    'W': 'Tungsten', 'Y': 'Yttrium', 'Yb': 'Ytterbium', 'Zn': 'Zinc', 'Zr': 'Zirconium',
}
_EXCLUDE = re.compile(
    r'uran|thorium|thorian|monazite|pitchblende|nure|radioact|radiometr|radium|radon|nuclear|military|'
    r'ordnance|weapon|missile|restricted|confidential|\b(?:u|th|uo2|u3o8|tho2)\b|concentrate|separate|'
    r'tailing|slag|fraction|standard|reference material|duplicate|replicate|waste|xenolith|glass|inclusion', re.I
)


def _table(archive, name):
    with TextIOWrapper(archive.open(name), encoding='cp1252', newline='') as text:
        yield from csv.DictReader(text, delimiter='\t')


def _samples(archive):
    nad27 = Transformer.from_pipeline('EPSG:1175', always_xy=True)
    samples = {}
    for row in _table(archive, 'Geology.txt'):
        medium = _MEDIA.get(row['SAMPLE_SOURCE'])
        if (not medium or row['STATE'] != 'MO' or row['PRIMARY_CLASS'] != 'rock' or
                row['SECONDARY_CLASS'] != 'igneous' or row['METHOD_COLLECTED'] != 'single/grab' or
                row['GEOLOGIC_AGE'] not in ('Late Precambrian', 'Mesoproterozoic') or
                _EXCLUDE.search(' '.join(row.values()))):
            continue
        year = int(row['DATE_COLLECT'].split()[0].split('/')[-1])
        point = float(row['LONGITUDE']), float(row['LATITUDE'])
        datum = row['DATUM']
        # The FGDC horizontal accuracy report assigns NAD27 to the earlier
        # outcrops, not to cores or to all records with an empty datum.
        if not datum and medium == 'outcrop' and 1989 <= year <= 1994:
            datum = 'NAD27'
        if datum == 'NAD27':
            point = nad27.transform(*point, errcheck=True)
        elif datum != 'WGS84':
            continue
        if not (-92 <= point[0] < -89.5 and 37 <= point[1] < 39):
            raise ValueError('Unexpected southeast Missouri sample extent')
        samples[row['LAB_ID']] = point, medium, year
    return samples


def _groups(archive):
    samples = _samples(archive)
    groups = defaultdict(list)
    for row in _table(archive, 'Chem_Data.txt'):
        sample = samples.get(row['LAB_ID'])
        symbol, code = row['SPECIES'], row['ANALYTIC_METHOD']
        if not sample or symbol not in _ELEMENTS or code not in _METHODS or not row['DATA_VALUE']:
            continue
        point, medium, year = sample
        # Older WDX records repeat elements and can pair oxide DATA_VALUEs
        # with elemental QUALIFIED_VALUEs. Never mix those two bases.
        if year <= 1994 and code == 'WDX_Fuse':
            continue
        if row['DECOMPOSITION'] != _METHODS[code][1] or row['DIGESTION'] != 'T':
            raise ValueError('Unexpected Missouri assay preparation')
        qualifier = row['QUALIFIER']
        value = float(row['DATA_VALUE']) * {'ppm': 1, 'pct': 10_000}[row['UNITS']]
        if qualifier not in ('', '<', '>') or not 0 < value <= 1_000_000:
            raise ValueError('Unexpected Missouri result or limit')
        x, y = (math.floor(c * 2) for c in point)
        phase = '1989-1994' if year <= 1994 else '2013-2017'
        groups[x, y, medium, phase, symbol, code].append((point, year, qualifier, value))
    return groups


def _rows(work):
    with TemporaryFile(dir=work) as raw:
        digest = hashlib.sha256()
        with requests.get(_URL, stream=True, timeout=(20, 90),
                          headers={'User-Agent': 'Survey28Data/1.0 (+https://survey28.org)'}) as response:
            response.raise_for_status()
            for chunk in response.iter_content(1 << 16):
                digest.update(chunk)
                raw.write(chunk)
        if digest.hexdigest() != _SHA256:
            raise ValueError('Missouri rock archive changed or incomplete')
        with ZipFile(raw) as archive:
            groups = _groups(archive)

    for (x, y, medium, phase, symbol, code), results in groups.items():
        sites = defaultdict(list)
        for point, _, qualifier, value in results:
            if not qualifier:
                sites[point].append(value)
        if len(sites) < 5:
            continue
        # Only the supported groups have a single limit per direction.
        counts = Counter()
        limits = {}
        for _, _, qualifier, value in results:
            counts[qualifier] += 1
            if qualifier and limits.setdefault(qualifier, value) != value:
                raise ValueError('Multiple reporting limits within a Missouri assay group')
        p25, p50, p75 = quantiles(map(median, sites.values()), method='inclusive')
        method, preparation = _METHODS[code]
        yield {
            'id': f'{medium}-{phase}-{symbol}-{code}-{x+360}-{y+180}'.lower().replace('_', '-'),
            'west': x / 2, 'south': y / 2, 'east': (x + 1) / 2, 'north': (y + 1) / 2,
            'properties': dict(
                symbol=symbol, element=_ELEMENTS[symbol], method_code=code, method=method,
                preparation=preparation, medium='Igneous rock: ' + ('drill core' if medium == 'core' else 'outcrop'),
                phase=phase, first_year=min(r[1] for r in results), last_year=max(r[1] for r in results),
                positions=len(sites), samples=counts[''], below=counts['<'], above=counts['>'],
                lower_limit=limits.get('<'), upper_limit=limits.get('>'), p25=p25, median=p50, p75=p75,
            ),
        }


_FIELDS = {
    'symbol': ('Element symbol.', None), 'element': ('Element name.', None),
    'method_code': ('USGS ANALYTIC_METHOD code in Chem_Data.', None),
    'method': ('Laboratory technique. ICP: inductively coupled plasma.', None),
    'preparation': ('Decomposition or separation recorded for these results.', None),
    'medium': ('Rock class and sampling setting; single/grab specimens only.', None),
    'phase': ('USGS collection phase. Samples from the earlier phase were reanalysed in 2017.', None),
    'first_year': ('Earliest collection year, including censored results.', 'year'),
    'last_year': ('Latest collection year, including censored results.', 'year'),
    'positions': ('Distinct positions with at least one unqualified result.', 'positions'),
    'samples': ('Unqualified sample results used for the quartiles.', 'samples'),
    'below': ('Additional samples below the reporting limit, excluded from quartiles.', 'samples'),
    'above': ('Additional samples above the reporting limit, excluded from quartiles.', 'samples'),
    'lower_limit': ('Lower reporting limit if any results were below it.', 'mg/kg'),
    'upper_limit': ('Upper reporting limit if any results were above it.', 'mg/kg'),
    'p25': ('Lower quartile of position medians of quantified results only.', 'mg/kg'),
    'median': ('Median of position medians of quantified results only.', 'mg/kg'),
    'p75': ('Upper quartile of position medians of quantified results only.', 'mg/kg'),
}


def build(work: Path):
    yield {
        'id': 'doi-10-5066-f7w0955d', 'source': 'https://doi.org/10.5066/f7w0955d',
        'title': 'Southeast Missouri igneous rock assays by collection phase and laboratory method',
        'description': (
            'Copper, cobalt, gold, iron, rare earths and other elements in selected outcrop and drill core '
            'samples. Compare distributions of quantified results alongside counts and limits for censored assays.'
        ),
        'publisher': 'U.S. Geological Survey', 'published': '2017-12-15', 'region': 'United States',
        'topic': 'Geochemistry', 'license': 'CC0 1.0 Universal',
        'license_url': 'https://creativecommons.org/publicdomain/zero/1.0/',
        'methodology': (
            'Survey 28 aggregation of U.S. Geological Survey (2017), Geochemical Database for Iron '
            'Oxide-Copper-Cobalt-Gold-Rare Earth Element Deposits of Southeast Missouri, 2016-2017. '
            f'ScienceBase MO_ROCK_IOCG_REE_GX2017_Txt.zip SHA-256 {_SHA256}. CC0 per DOI record; '
            'acknowledge USGS. No warranty of accuracy or suitability. Join Geology to Chem_Data by LAB_ID '
            'for single/grab Precambrian igneous rock, screening descriptions for sensitive and nonbulk '
            'materials. Use separate analytical determinations, not the preferred-value compilation. Omit '
            'oxides and earlier-phase WDX records with ambiguous reporting basis. Convert elemental DATA_VALUE '
            'from ppm directly or weight percent × 10,000 to mg/kg. Exclude missing values; count < and > '
            'separately without substituting concentrations. Take medians of unqualified results per position, '
            'then inclusive quartiles across at least five such positions per 0.5° cell, collection phase, '
            'medium, method and element. Censoring can strongly bias these quartiles. Use WGS84 decimal degrees; '
            'transform NAD27 via EPSG:1175. The FGDC horizontal accuracy report specifies NAD27 for 1989–1994 '
            'outcrops with blank datum; omit other missing datums. Older outcrops were mapped and core locations '
            'may represent parcel centroids. Holes can cluster in one locality; depths are pooled within positions. '
            'Samples recur across methods and elements. These are not independent surveys, trends or deposit grades.'
        ),
        'fields': {name: {'description': d, 'unit': u} for name, (d, u) in _FIELDS.items()},
        'rows': _rows(work),
    }
