"""SIGÉOM airborne electromagnetic picks, by original EXAMINE publication.

Keep the source symbols separate from interpretation. A cultural response,
doubtful pick, or missing channel is not a confirmed unsuccessful drill test.
"""
from collections import Counter, defaultdict
from contextlib import closing
import csv
import hashlib
import json
from math import floor
from pathlib import Path
import re
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import requests

from ingest.sources import canada, reports
from ingest.sources.laurentia import _cell, _field


_CITATIONS = 'a3e127d02bda09d83600db3b066ae4d4994d93e1e2df19fd043fce4500066a29'
_CSV = canada._SIGEOM + 'SIGEOM_QC_Anomalies_electromagnetiques_CSV/Anomalie%20electromagnetique.csv'
_LEGEND = 'https://gq.mines.gouv.qc.ca/documentation/symboles-abreviations-carte-geoscientifique/anomalies-electromagnetiques/'
_CHANNELS = {('C', 'S'): 'conductance', ('M', 'nT'): 'magnetic'}
_FIELDS = {
    'report': _field('Original EXAMINE publication number (NUMR_RAPR).'),
    'legend': _field('INPUT or frequency symbol family, not an inferred instrument model.'),
    'publication_year': _field('Report publication year in EXAMINE, not necessarily the flight year.', 'year'),
    'picks': _field('Classified SIGÉOM picks, including co-located and flagged records.', 'picks'),
    'positions': _field('Occupied 0.001° bins in this publication.', 'positions'),
    'cultural': _field('Picks with an explicit cultural symbol (IC or C series).', 'picks'),
    'doubtful': _field('Picks marked doubtful (ID).', 'picks'),
    'zero_channel': _field('Picks coded INPUT zero channels (I0C).', 'picks'),
    'six_channel': _field('Picks coded INPUT six channels (I6C).', 'picks'),
    'above_32s': _field('Frequency EM picks assigned the >32 S class (F32), excluding cultural symbols.', 'picks'),
    'in_phase': _field('Positive in-phase symbols (FN).', 'picks'),
    **{f'input_{i}': _field(f'Picks coded INPUT {i} channel(s) (I{i}C).', 'picks') for i in range(1, 6)},
    **{f'frequency_{i}': _field(f'Frequency EM picks in class F{i}, excluding cultural symbols.', 'picks')
       for i in (0, 1, 2, 4, 8, 16)},
}
for (_, unit), channel in _CHANNELS.items():
    _FIELDS[channel + '_positions'] = _field(f'Positions contributing positive {channel} values.', 'positions')
    _FIELDS[channel + '_ambiguous'] = _field(f'Otherwise eligible picks with repeated {channel} fields.', 'picks')
    _FIELDS[channel + '_median'] = _field(f'Median positive {channel} value across supported positions.', unit)
    _FIELDS[channel + '_p90'] = _field(f'Nearest-rank 90th percentile of positive {channel} values.', unit)


_CLASSES = {
    'IC': 'cultural', 'ID': 'doubtful', 'I0C': 'zero_channel', 'I6C': 'six_channel',
    'F32': 'above_32s', 'FN': 'in_phase', **{f'I{i}C': f'input_{i}' for i in range(1, 6)},
    **{f'F{i}': f'frequency_{i}' for i in (0, 1, 2, 4, 8, 16)},
    **{f'C{i}': 'cultural' for i in (0, 1, 2, 4, 8, 16, 32)},
}


def _picks(path):
    groups = defaultdict(list)
    with path.open(encoding='cp1252', newline='') as f:
        reader = csv.reader(f)
        next(reader)
        for row in reader:
            code, number = row[1:3]
            if code == 'aaa':  # ENTTPX, no legend entry
                continue
            x, y = (floor(1000 * float(v.replace(',', '.'))) for v in row[21:23])
            family = 'input' if code.startswith('I') else 'frequency'
            groups[number, x // 250, y // 250, family].append(((x, y), _CLASSES[code], row[6:15]))
    return groups


def _summarize(picks):
    positions = {pos for pos, _, _ in picks}
    if len(positions) < 5:
        return None
    counts = Counter()
    values = {name: defaultdict(list) for name in _CHANNELS.values()}
    for pos, category, fields in picks:
        counts[category] += 1
        if category in ('cultural', 'doubtful', 'zero_channel'):
            continue
        # Slot order varies. Omit only the ambiguous channel, not the whole pick.
        channels = defaultdict(list)
        for j in (0, 3, 6):
            code, value, unit = fields[j:j+3]
            if code:
                channels[_CHANNELS[code, unit]].append(float(value.replace(',', '.')))
        for name, items in channels.items():
            if len(items) > 1:
                counts[name + '_ambiguous'] += 1
            elif items[0] > 0:
                values[name][pos].append(items[0])
    props = {key: counts[key] for key in _CLASSES.values()}
    props.update(picks=len(picks), positions=len(positions))
    for name, group in values.items():
        ordered = sorted(median(items) for items in group.values())
        n = len(ordered)
        props[name + '_ambiguous'] = counts[name + '_ambiguous']
        props[name + '_positions'] = n
        props[name + '_median'] = median(ordered) if n >= 5 else None
        props[name + '_p90'] = ordered[(9*n - 1)//10] if n >= 5 else None
    return props


def _publications(archive, numbers):
    with ZipFile(archive) as z, closing(sqlite3.connect(':memory:')) as db:
        db.deserialize(z.read('sigeom.gpkg'))
        marks = ','.join('?' for _ in numbers)
        rows = db.execute(f'''SELECT NUMR_RAPR, TITRE_DOCM, CAST(AN_PUBL AS INTEGER)
                              FROM E6E02_DOCUMENT WHERE NUMR_RAPR IN ({marks}) ORDER BY NUMR_RAPR''',
                          sorted(numbers)).fetchall()
    if [r[0] for r in rows] != sorted(numbers) or len(rows) != 94:
        raise ValueError('Expected one EXAMINE publication per survey number')
    return rows


def build(work: Path):
    with TemporaryDirectory(dir=work) as temp, requests.Session() as http:
        meta = canada._citation(http, '0d4f0d20-f775-4b89-a363-48bb4c99c17c', 'qc-cc-by', canada._QC_PUBLISHER,
                                'Anomalies électromagnétiques', 'Airborne electromagnetic anomalies')
        index = canada._citation(http, '7dcb80a6-eb36-47fd-88d7-5f61562cc48a', 'qc-cc-by', canada._QC_PUBLISHER,
                                 'Document Examine', 'EXAMINE publication metadata')
        csv_path, archive = Path(temp) / 'picks.csv', Path(temp) / 'examine.zip'
        sha = canada._download(http, _CSV, csv_path)
        if sha != 'fea4601325395633de59379f1d6bb59bbeced302c70d5d2d1b332c2fd66282cb':
            raise ValueError('Review changed SIGÉOM picks and channel codes')
        groups = _picks(csv_path)
        canada._download(http, reports._QC, archive)
        docs = _publications(archive, {key[0] for key in groups})
        digest = hashlib.sha256(json.dumps(docs).encode()).hexdigest()
        if digest != _CITATIONS:
            raise ValueError('Review changed EXAMINE titles or publication dates')
        by_report = defaultdict(list)
        for (number, x, y, family), picks in groups.items():
            props = _summarize(picks)
            if props is not None:
                props['legend'] = family
                row = _cell(x, y, props)
                row['id'] += '-' + family
                by_report[number].append(row)
        if {number for number, _, _ in docs} - by_report.keys() != {'DP-86-03'}:
            raise ValueError('Review sparse survey coverage')
        for number, title, year in docs:
            if number not in by_report:
                continue
            if reports._sensitive(title) or not year:
                raise ValueError(f'Review EXAMINE citation: {number}')
            rows = by_report[number]
            for row in rows:
                row['properties'].update(report=number, publication_year=year)
            yield {**meta, 'id': 'quebec-em-' + re.sub('[ -]', '', number.lower()),
                   'topic': 'Geophysics', 'title': f'Québec airborne EM anomalies, {number} — {title}',
                   'description': f'Airborne electromagnetic picks from {number} ({year}). Response classes, '
                                  'conductance and associated magnetic readings. Not drill outcomes or deposit labels.',
                   'methodology': (
                       f'Adapted by Survey 28 from {meta["publisher"]}, Données Québec, Anomalies électromagnétiques '
                       f'({_CSV}, SHA-256 {sha}) and Document Examine ({index["source"]}, selected number, title and '
                       f'year SHA-256 {digest}). Match NUMR_RAPR exactly; publication date on the dataset refers to '
                       'the provincial catalogue, not the survey. No report attachments used. Assign NAD83 positions '
                       'as approximate WGS 84 to 0.25° cells; require five occupied 0.001° bins per publication, '
                       'cell and symbol family. '
                       f'Symbols follow {_LEGEND} and do not identify the instrument. Omit unclassified aaa picks. '
                       'Count cultural, doubtful and zero-channel picks but exclude them from numeric summaries. '
                       'Use only positive values in a unique C/S or M/nT slot per pick, not class midpoints. Take '
                       'the median per bin, then the median and nearest-rank p90 over at least five bins per channel. '
                       'Survey coverage and picking practices vary; missing picks are not negative evidence.'),
                   'fields': _FIELDS, 'rows': rows}
