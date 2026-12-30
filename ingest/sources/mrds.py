"""Historical mineral reports from the USGS worldwide MRDS flat-file digest."""
import csv
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
import hashlib
from io import TextIOWrapper
from math import floor
from pathlib import Path
import re
from tempfile import TemporaryFile
from zipfile import ZipFile

import requests

from ingest.sources.catalog import _OMIT


# The accompanying USGS mrds.met identifies the original distribution as
# https://mrdata.usgs.gov/mrds/mrds-csv.zip and lists no access or use constraints.
_ARCHIVE = (
    'https://www.datacommons.psu.edu/download/canary/canary-downloads/other-minerals/'
    'mineral-resource-online-spatial-data-usgs/mineral-resource-occurrences/'
    'mineral-resources-data-system-mrds/mrds-csv.zip'
)
_SHA256 = '31be4baaa86b082787bc74989146183db21badf7157db39b3f0a6fe0b38a5477'
_TERMS = 'https://www.arcgis.com/home/item.html?id=579544a8423e40bbba6c1229082554d1'

# Screen all names, geology, commodities (including minor ones) and citations.
# In contrast to a commodity symbol, PROD_SIZE = U means unknown production.
_TEXT = (
    'site_name', 'names', 'region', 'country', 'state', 'county', 'commod1', 'commod2', 'commod3',
    'oper_type', 'dep_type', 'dev_stat', 'ore', 'gangue', 'other_matl', 'orebody_fm', 'work_type',
    'alteration', 'conc_proc', 'ore_ctrl', 'hrock_unit', 'hrock_type', 'arock_unit', 'arock_type',
    'structure', 'tectonic', 'prod_yrs', 'discr',
)
_US_INITIALS = re.compile(r'\bU\.?\s+S\b\.?', re.I)
_SENSITIVE = re.compile(
    r'\b(?:uran\w*|th|tho2|thorianite|thorite|uo3|u3o\w*|uf6|coffinite|brannerite|'
    r'(?:meta)?(?:autunite|torbernite|tyuyamunite)|monazite|radiological|atomic|'
    r'reservation|cemetery|cultural property|traditional lands?|native lands?|'
    r'protected area|wildlife refuge|national (?:monument|park|preserve)|'
    r'army|navy|usaf|air base|restricted|private land|no trespassing|sensitive|classified)\b', re.I,
)

# A comma sometimes introduces a qualifier rather than another commodity
# (e.g. Stone, Dimension). Only count selected, explicit vocabulary tokens.
_COMMODITIES = {
    name: (name.title(),) for name in (
        'gold', 'silver', 'lead', 'zinc', 'iron', 'manganese', 'cobalt', 'lithium', 'molybdenum',
        'tungsten', 'tin', 'antimony', 'chromium', 'vanadium', 'aluminum', 'tantalum', 'graphite',
        'silica', 'stone', 'limestone',
    )
}
_COMMODITIES.update({
    'copper': ('Copper', 'Copper Oxide', 'Copper Sulfide'),
    'nickel': ('Nickel', 'Nickel Laterite'),
    'niobium': ('Niobium (Columbium)',),
    'platinum_group': ('PGE', 'Platinum', 'Palladium', 'Iridium', 'Osmium', 'Rhodium', 'Ruthenium'),
    'rare_earths': ('REE',),
    'phosphates': ('Phosphorus-Phosphates',),
    'fluorite': ('Fluorine-Fluorite',),
    'barite': ('Barium-Barite',),
    'sand_gravel': ('Sand and Gravel',),
})
_TOKENS = {name.lower(): key for key, names in _COMMODITIES.items() for name in names}
_PRIMARY = ('gold', 'copper', 'nickel', 'cobalt', 'lithium')
_PAIRS = (('copper', 'gold'), ('lead', 'zinc'), ('nickel', 'cobalt'))
_TYPES = ('vein', 'placer', 'replacement', 'stockwork', 'pegmatite', 'skarn', 'porphyry', 'massive sulfide')
_TYPE = re.compile(r'\b(' + '|'.join(_TYPES) + r')s?\b')
_CLASSES = {'M': 'metallic', 'N': 'nonmetallic', 'B': 'both'}
_STATUS = {
    'Occurrence': 'Occurrence: little development reported.',
    'Prospect': 'Prospect: work beyond the occurrence stage reported.',
    'Producer': 'Producer at data entry, including intermittent producers.',
    'Past Producer': 'Past Producer at data entry.',
    'Unknown': 'Development status unknown at data entry.',
}
_FIELDS = {
    'records': 'Included MRDS reports, including reports sharing coordinates.',
    'positions': 'Distinct published longitude and latitude pairs among included reports.',
    **{k.lower().replace(' ', '_'): v for k, v in _STATUS.items()},
    **{k: f'Reports classified as {k} (COM_TYPE = {code}).' for code, k in _CLASSES.items()},
    'legacy_mrds': 'Reports carrying a pre-merger MRDS identifier.',
    'legacy_mas': 'Reports carrying a MAS/MILS identifier, possibly also an MRDS identifier.',
    'primary_reported': 'Reports listing any primary commodity (COMMOD1).',
    'secondary_reported': 'Reports listing any secondary commodity (COMMOD2).',
    'tertiary_reported': 'Reports listing any tertiary commodity (COMMOD3).',
    **{k: f"Reports listing {' or '.join(v)} in any commodity tier." for k, v in _COMMODITIES.items()},
    **{f'primary_{k}': f'Reports listing {k} in COMMOD1.' for k in _PRIMARY},
    **{f'{a}_{b}': f'Reports listing both {a} and {b}, in any tiers.' for a, b in _PAIRS},
    'deposit_type_reported': 'Reports with a deposit type other than blank or Unknown (DEP_TYPE).',
    'model_reported': 'Reports with a deposit model other than blank or Unknown (MODEL).',
    **{k.replace(' ', '_'): f'Reports mentioning {k} in DEP_TYPE or MODEL.' for k in _TYPES},
    'host_rock_reported': 'Reports with host rock type other than blank or Unknown (HROCK_TYPE).',
    'reference_reported': 'Reports with nonblank REF; the citation may be incomplete.',
    **{f'score_{grade.lower()}': f'Reports assigned information score {grade} by USGS.' for grade in 'ABCDE'},
}


def _labels(row: dict[str, str]) -> set[str]:
    status = row['dev_stat']
    if status == 'Plant' or row['oper_type'] == 'Processing Plant':
        return set()
    tiers = row['commod1'], row['commod2'], row['commod3']
    if not any(tiers):
        return set()
    # The digest can concatenate numbered models without a separator, even
    # immediately after a commodity symbol. Restore the boundary before screening.
    model = re.sub(r'\d+:', ' ', row['model']).strip()
    citations = _US_INITIALS.sub('US', row['ref'] + '\n' + row['reporter'])
    text = '\n'.join([model, citations, *(row[k] for k in _TEXT)])
    if _OMIT.search(text) or _SENSITIVE.search(text):
        return set()

    labels = {status.lower().replace(' ', '_')}
    if row['com_type'] in _CLASSES:
        labels.add(_CLASSES[row['com_type']])
    if row['mrds_id'].strip():
        labels.add('legacy_mrds')
    if row['mas_id'].strip():
        labels.add('legacy_mas')
    for tier, value in zip(('primary', 'secondary', 'tertiary'), tiers):
        if not value:
            continue
        labels.add(tier + '_reported')
        for token in value.lower().split(','):
            key = _TOKENS.get(token.strip())
            if key:
                labels.add(key)
                if tier == 'primary' and key in _PRIMARY:
                    labels.add('primary_' + key)
    for a, b in _PAIRS:
        if a in labels and b in labels:
            labels.add(a + '_' + b)
    for key, value in (('deposit_type', row['dep_type']), ('model', model), ('host_rock', row['hrock_type'])):
        if value.strip().lower() not in ('', 'unknown'):
            labels.add(key + '_reported')
    geology = (row['dep_type'] + ' ' + model).lower().replace('sulphide', 'sulfide')
    labels.update(term.replace(' ', '_') for term in _TYPE.findall(geology))
    if row['ref'].strip():
        labels.add('reference_reported')
    if row['score']:
        labels.add('score_' + row['score'].lower())
    return labels


def _aggregate(reports: Iterable[dict[str, str]]) -> tuple[list[dict], int]:
    cells = defaultdict(lambda: (Counter(), set()))
    eligible = 0
    for row in reports:
        if None in row or row['score'] is None:
            raise ValueError('Malformed MRDS CSV record')
        if not row['latitude'] or not row['longitude']:
            continue
        lon, lat = float(row['longitude']), float(row['latitude'])
        if not (-180 <= lon < 180 and -90 <= lat < 90) or (lon == 0 and lat == 0):
            continue
        labels = _labels(row)
        if not labels:
            continue
        counts, positions = cells[floor(lon), floor(lat)]
        counts['records'] += 1
        counts.update(labels)
        positions.add((lon, lat))
        eligible += 1

    rows = []
    for (west, south), (counts, positions) in sorted(cells.items()):
        if len(positions) < 5:
            continue
        counts['positions'] = len(positions)
        rows.append({
            'id': f'{west + 180:04d}-{south + 90:04d}', 'west': west, 'south': south,
            'east': west + 1, 'north': south + 1,
            'properties': {key: counts[key] for key in _FIELDS},
        })
    return rows, eligible


def build(work: Path) -> Iterator[dict]:
    # Pin this dated export, not the older record count in mrds.met.
    # The site-level file is temporary and never part of the release.
    digest = hashlib.sha256()
    with TemporaryFile(dir=work) as data:
        with requests.get(_ARCHIVE, stream=True, timeout=(15, 90)) as response:
            response.raise_for_status()
            for block in response.iter_content(128 * 1024):
                digest.update(block)
                data.write(block)
        if digest.hexdigest() != _SHA256:
            raise ValueError('Incomplete or changed MRDS archive')
        with ZipFile(data) as archive, archive.open('mrds.csv') as source:
            records = csv.DictReader(TextIOWrapper(source, encoding='utf-8-sig', newline=''))
            rows, eligible = _aggregate(records)
    retained = sum(row['properties']['records'] for row in rows)
    yield {
        'id': 'global-mrds', 'title': 'Global mineral deposits, prospects and occurrences (MRDS)',
        'description': (
            'Compare reported commodities, deposit types and historical development stages in 1° cells. '
            'Check how many reports share coordinates, how well they are documented and how often '
            'copper and gold, lead and zinc, or nickel and cobalt appear in the same report.'
        ),
        'publisher': 'U.S. Geological Survey', 'region': 'Global', 'topic': 'Mining',
        'source': 'https://mrdata.usgs.gov/mrds/', 'published': None,
        'license': 'Public domain (U.S. Geological Survey)', 'license_url': _TERMS,
        'methodology': (
            'Map services and data are available from the U.S. Geological Survey Mineral Resources Data '
            'System (MRDS), provided by the U.S. Geological Survey via https://doi.org/10.3133/ds20. '
            'Use the combined MRDS and MAS/MILS digest, not the original CD. USGS metadata gives '
            '2005 publication and 2016-03-15 extraction; the 304,632-row CSV is dated 2022-08-23 '
            f'via Penn State Data Commons: {_ARCHIVE} (SHA-256 {_SHA256}). Systematic updates ceased in 2011. Status '
            'reflects data entry, not current activity. Reporting is uneven and strongest in the US. '
            'Count one report per CSV row listing a commodity. Exclude plants, records flagged for '
            'radioactive materials or sensitive sites, missing or invalid coordinates and (0, 0). '
            'Group approximate WGS84 positions in 1° cells including west and south edges. Keep cells '
            f'with at least five distinct positions ({retained:,} of {eligible:,} eligible reports). '
            'COM_TYPE counts omit blank and E codes. COMMOD1, 2 and 3 denote primary, secondary '
            'and tertiary interests; tertiary does not imply '
            'economic recovery. Match selected comma-separated labels in any tier unless marked primary. '
            'Deposit terms are word matches including plurals and sulphide spelling, not inferred models. '
            'Scores A (most informative) to E (least) describe documentation, not ore grade '
            '(Schweitzer, 2019, https://doi.org/10.5066/P9DYLWMP). Count each label once per report. '
            'Labels overlap; co-listing does not establish a shared ore body. Multiple reports and other '
            'inventories can describe the same deposit. Neither reports nor positions count unique '
            'deposits, and zero or missing coverage does not establish mineral absence.'
        ),
        'fields': {key: {'description': description, 'unit': 'positions' if key == 'positions' else 'records'}
                   for key, description in _FIELDS.items()},
        'rows': rows,
    }
