"""USGS Arizona whole-rock trace elements, by campaign and mapped unit age."""
from collections import defaultdict
import csv
from datetime import date
import hashlib
from io import StringIO
import math
from pathlib import Path
import re
from statistics import quantiles
from typing import NamedTuple
from xml.etree import ElementTree

import requests

from ingest.sources.ozarks import _ELEMENTS, _EXCLUDE


class _Campaign(NamedTuple):
    year: int
    doi: str
    item: str
    authors: str
    data: str
    data_sha: str
    metadata: str
    metadata_sha: str


_CAMPAIGNS = (
    _Campaign(2024, 'P13HEUF3', '68b1e1a7d4be024847d7b9f8', 'Borchardt, J.S., and Beno, C.J.',
              'Whole Rock Data.csv', '608f25cae78bc5ef27c6c0a4dfd8b3a1d73334e1517d0d1f848452ee9e49c744',
              'WGR Metadata.xml', 'dc970f52c09e98e7538d5e7b78cb74b5b2924a9ca8d283127f6e30325e0931be'),
    _Campaign(2025, 'P1HIK2B9', '69efb938b66b01834e21eff9', 'Beno, C.J., and Borchardt, J.S.',
              'Whole Rock Data_AZPCB_25.csv', 'f8c3f353145e0ffad11155a35f308e705f6c8b5a3c035ebda6b5fa88f1f20094',
              'Whole Rock Data_AZPCB25.xml', '30be03368ea96ba23297a117d4232957f5b8baf1d61d214fe16509afc2459cc0'),
)
_LIMITS_SHA = '8924119f77da8c0d6a12483333462707152cf72cf315d469d04e1ec85c7f1065'
_SYMBOLS = ('As B Ba Bi Ce Co Cr Cs Cu Dy Er Eu Ga Gd Ge Hf Ho La Li Lu Mn Mo Nb Nd Ni Pb Pr Rb Sb Sc '
            'Sm Sn Sr Ta Tb Tl Tm V W Y Yb Zn Zr').split()
_AGES = {'paleocene-cretaceous': 'Paleocene–Cretaceous', 'paleoproterozoic': 'Paleoproterozoic'}


def _file(session, campaign, name, expected):
    url = 'https://www.sciencebase.gov/catalog/file/get/' + campaign.item
    response = session.get(url, params={'name': name}, timeout=(20, 90))
    response.raise_for_status()
    if hashlib.sha256(response.content).hexdigest() != expected:
        raise ValueError(f'Arizona {campaign.year}: changed or incomplete {name}')
    return response.content


def _limits(session, campaign):
    data = _file(session, campaign, 'Reporting Limits.csv', _LIMITS_SHA)
    table = csv.reader(StringIO(data.decode('utf-8-sig')))
    if next(table) != ['Reporting Limit', 'Element', 'Unit', 'Method']:
        raise ValueError('Unexpected Arizona reporting limit schema')
    limits = {}
    for threshold, symbol, unit, method in table:
        if symbol not in _SYMBOLS:
            continue
        if (symbol in limits or unit != 'ppm' or method != 'ICP-OES' or
                not threshold.startswith('<') or not 0 < float(threshold[1:]) < 1_000_000):
            raise ValueError(f'Unexpected Arizona analytical definition: {symbol}')
        limits[symbol] = float(threshold[1:])
    if limits.keys() != set(_SYMBOLS):
        raise ValueError('Incomplete Arizona reporting limits')
    return limits


def _groups(session, campaign, limits, labs, samples, points):
    data = _file(session, campaign, campaign.data, campaign.data_sha)
    table = csv.DictReader(StringIO(data.decode('utf-8-sig')))
    required = {'Lab No.', 'Field No.', 'Strat Age', 'Region', 'Rock Name', 'LON_DEC', 'LAT_DEC', 'DATUM'}
    if campaign.year == 2025:
        required.add('State')
    columns = {s: s + '_ppm' for s in limits}
    required.update(columns.values())
    if not required.issubset(table.fieldnames) or len(set(table.fieldnames)) != len(table.fieldnames):
        raise ValueError('Unexpected Arizona whole-rock schema')
    groups = defaultdict(list)
    for row in table:
        # In these two editions each sample, laboratory ID and WGS84 position
        # occurs once, even across years. Never treat a repeat as new support.
        for column, seen in (('Lab No.', labs), ('Field No.', samples)):
            key = re.sub('[^a-z0-9]', '', row[column].lower())
            if not key or key in seen:
                raise ValueError('Missing or repeated Arizona sample identifier')
            seen.add(key)
        lon, lat = float(row['LON_DEC']), float(row['LAT_DEC'])
        if (row['DATUM'] != 'WGS84' or row.get('State', 'AZ') != 'AZ' or (lon, lat) in points or
                not (-115 <= lon < -109 and 31 <= lat < 38)):
            raise ValueError('Unexpected or repeated Arizona position')
        points.add((lon, lat))
        age = row['Strat Age'].strip().lower().replace('--', '-')
        description = ' '.join((row['Region'], row['Rock Name'], row['Strat Age']))
        if (age not in _AGES or _EXCLUDE.search(description) or
                re.search('mine|prospect|quarry|private|deposit', description, re.I)):
            continue
        x, y = math.floor(lon), math.floor(lat)
        for symbol, column in columns.items():
            text = row[column]
            value = None if text == '' else float(text)
            if value is not None and not limits[symbol] <= value <= 1_000_000:
                raise ValueError(f'Unexpected Arizona {symbol} result')
            groups[x, y, age, symbol].append(value)
    return groups


def _rows(campaign, limits, groups):
    for (x, y, age, symbol), results in groups.items():
        below = results.count(None)
        quantified = len(results) - below
        if quantified < 5:
            continue
        limit = limits[symbol]
        # Only columns with a single lower reporting threshold are admitted.
        low = quantiles((0.0 if v is None else v for v in results), method='inclusive')
        high = quantiles((limit if v is None else v for v in results), method='inclusive') if below else low
        yield {
            'id': f'{campaign.year}-{age}-{symbol.lower()}-{x+180}-{y+90}',
            'west': x, 'south': y, 'east': x+1, 'north': y+1,
            'properties': dict(
                symbol=symbol, element=_ELEMENTS[symbol], source_field=symbol + '_ppm',
                medium='Whole rock', geologic_age=_AGES[age], collection_year=campaign.year,
                method_code='ICP-OES', method='Inductively coupled plasma optical emission spectroscopy',
                positions=len(results), quantified=quantified, below=below, lower_limit=limit,
                p25_low=low[0], median_low=low[1], p75_low=low[2],
                p25_high=high[0], median_high=high[1], p75_high=high[2],
            ),
        }


_FIELDS = {
    'symbol': ('Element symbol.', None), 'element': ('Element name.', None),
    'source_field': ('Original whole-rock CSV column; ppm by mass.', None),
    'medium': ('Material analysed.', None),
    'geologic_age': ('Mapped unit age from Strat Age, not a sample date or mineralization age.', None),
    'collection_year': ('USGS field campaign year.', 'year'),
    'method_code': ('Analytical method from Reporting Limits.csv.', None),
    'method': ('Laboratory technique reported by USGS.', None),
    'positions': ('Distinct positions contributing to the bounds, including censored results.', 'positions'),
    'quantified': ('Positions with a numeric result at or above the reporting limit.', 'positions'),
    'below': ('Positions with a blank result interpreted as below the reporting limit.', 'positions'),
    'lower_limit': ('Lower reporting threshold for this element.', 'mg/kg'),
    **{f'{stat}_{side}': (f'{bound} bound on the {name} including censored results.', 'mg/kg')
       for stat, name in [('p25', 'lower quartile'), ('median', 'median'), ('p75', 'upper quartile')]
       for side, bound in [('low', 'Lower'), ('high', 'Upper')]},
}


def build(work: Path):
    labs, samples, points = set(), set(), set()
    with requests.Session() as session:
        session.headers['User-Agent'] = 'Survey28Data/1.0 (+https://survey28.org)'
        for campaign in _CAMPAIGNS:
            fgdc = ElementTree.fromstring(_file(session, campaign, campaign.metadata, campaign.metadata_sha))
            source = 'https://doi.org/10.5066/' + campaign.doi
            if (fgdc.findtext('.//onlink') != source or 'CC0-1.0' not in fgdc.findtext('.//useconst', '') or
                    not fgdc.findtext('.//accconst', '').startswith('No access constraints.')):
                raise ValueError('Unexpected Arizona release identity or rights')
            published = date.fromisoformat(fgdc.findtext('.//pubdate'))
            title = fgdc.findtext('.//title')
            limits = _limits(session, campaign)
            groups = _groups(session, campaign, limits, labs, samples, points)
            yield {
                'id': 'doi-10-5066-' + campaign.doi.lower(), 'source': source.lower(), 'title': title,
                'publisher': 'U.S. Geological Survey', 'published': published.isoformat(), 'region': 'United States',
                'topic': 'Geochemistry', 'license': 'CC0 1.0 Universal',
                'license_url': 'https://creativecommons.org/publicdomain/zero/1.0/',
                'description': (
                    f'Copper, molybdenum, zinc, lithium, rare earths and other trace elements in selected Arizona '
                    f'rocks collected in {campaign.year}. Compare regional quartile bounds by mapped unit age '
                    'with counts of quantified and below-limit results.'
                ),
                'methodology': (
                    f'Survey 28 aggregation of {campaign.authors}, {published.year}, {title}, U.S. Geological '
                    f'Survey data release. ScienceBase {campaign.data} SHA-256 {campaign.data_sha}. CC0 per '
                    'USGS metadata; no warranty of suitability. Use only elemental ICP-OES ppm columns (mg/kg) '
                    'with a single lower threshold in Reporting Limits.csv. Omit oxides, percent columns and '
                    'normalized values. Digestion is not specified. Screen descriptions for sensitive subjects, '
                    'named mines and nonbulk material. Normalize spelling and punctuation of the Paleoproterozoic '
                    'and Paleocene–Cretaceous unit ages. Require distinct field and laboratory identifiers and '
                    'WGS84 positions across the two campaigns. Compute inclusive quartiles separately by collection '
                    'year, mapped age, element and 1° cell with at least five quantified positions. USGS describes '
                    'blanks as outside reporting limits; bound each blank from zero to the stated lower threshold '
                    'and summarize endpoints separately. Bounds reflect censoring only. Samples recur across '
                    'elements; these are not paired assays. Rock types vary and sampling is clustered and '
                    'exploratory. Do not infer grades, regional background or time trends.'
                ),
                'fields': {key: {'description': desc, 'unit': unit} for key, (desc, unit) in _FIELDS.items()},
                'rows': _rows(campaign, limits, groups),
            }
