"""Time slices of the released EXAMINE archive, not a history of discoveries.

Use the same document, geometry and family screens as the regional inventory.
Do not collapse suffixes, let later years support earlier cells, use publication
as a proxy for public access or date an assay from a neighbouring report.
"""
from collections import Counter, defaultdict
from datetime import date
from math import floor
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory

import requests
import shapely

from ingest.sources.reports import _QC_WORK, _quebec_documents, _year


def _field(description, unit='reports'):
    return dict(description=description, unit=unit)


_FIELDS = {
    'available_year': _field('Year of first recorded archive dissemination (DATE_PREM_DIFS).', 'year'),
    'reports': _field('Distinct full GM numbers newly disseminated in this year, not a cumulative count.'),
    'document_ids': _field('Semicolon-separated EXAMINE numbers (NUMR_RAPR), including suffixes. All share the dissemination year, not necessarily the work categories.', None),
    'positions': _field('Different 0.001° representative point bins; not a count of work sites.', 'positions'),
    'paired_dates': _field('Reports with known AN_PUBL no later than first dissemination year.'),
    'median_lag_years': _field('Median dissemination minus publication year over valid pairs; null below five positions.', 'years'),
    'assessment_series': _field('Documents coded ASSMT.'),
    'with_map_details': _field('Documents with map details in E6E13.'),
    'work_coded': _field('Reports with at least one E6R08 work code.'),
    **{name: _field(f'E6R08 codes {", ".join(sorted(codes))}: {label}')
       for name, (codes, label) in _QC_WORK.items()},
}


def _cohorts(data, geometry, classify, today):
    cells = defaultdict(list)
    points = shapely.point_on_surface(geometry)
    for record, lon, lat in zip(data.itertuples(), shapely.get_x(points), shapely.get_y(points), strict=True):
        if not (-81 <= lon <= -57 and 44 <= lat <= 63):
            continue
        evidence = classify(record)
        if evidence is None:
            continue
        publication, year, tags, _ = evidence
        if not _year(year, today):
            continue
        if not re.fullmatch(r'GM [0-9]{5}(?:-[A-Z0-9]+)*', record.Index):
            raise ValueError('Review EXAMINE accession syntax')
        yr = _year(publication, today)
        lag = year - yr if yr and yr <= year else None
        pos = floor(lon * 1000), floor(lat * 1000)
        cells[year, 2*floor(lon/2), 2*floor(lat/2)].append((record.Index, pos, lag, tags))

    for (year, x, y), items in cells.items():
        positions = len({pos for _, pos, _, _ in items})
        if positions < 5:
            continue
        counts = Counter(tag for _, _, _, tags in items for tag in tags)
        pairs = [(pos, lag) for _, pos, lag, _ in items if lag is not None]
        props = {key: counts[key] for key in _FIELDS}
        props.update(available_year=year, reports=len(items), positions=positions,
                     document_ids='; '.join(sorted(item[0] for item in items)), paired_dates=len(pairs),
                     median_lag_years=median(lag for _, lag in pairs) if len({p for p, _ in pairs}) >= 5 else None)
        yield dict(id=f'{year}-{x+180}-{y+90}', west=x, south=y, east=x+2, north=y+2, properties=props)


def build(work: Path):
    today = date.today()
    with requests.Session() as session, TemporaryDirectory(dir=work) as tmp:
        meta, sha, data, geometry, classify = _quebec_documents(session, Path(tmp), today)
        rows = list(_cohorts(data, geometry, classify, today))
    total = sum(row['properties']['reports'] for row in rows)
    if total < 30000:
        raise ValueError('Review dissemination coverage')
    yield dict(meta, id='quebec-examine-history', topic='Exploration reports', fields=_FIELDS, rows=rows,
               title='Québec EXAMINE: exploration history by year of public disclosure',
               description=f'Follow {total:,} GM reports by first recorded dissemination. Count documents added each year, '
                           'compare drilling and mapping activity, and follow archive numbers to related measurements.',
               methodology=(
                   'Adapted from Géologie Québec, Document Examine, Données Québec (2018), SIGÉOM. Use E6E02 QERDEM '
                   'industry GM numbers with released localizable footprints. Keep suffixes, exclude large-survey flags '
                   'and screen whole GM families for sensitive content. Assign each document once by a point on its '
                   'footprint (NAD83 approximated as WGS84). Require five distinct 0.001° positions per 2° square per '
                   'dissemination year and for lag medians. Sparse years are omitted, not zero. Sum whole cohorts through '
                   'a cutoff to count supported reports. E6R08 work categories overlap and describe the group, not every '
                   'report. A document can span cells. Use the full archive number, not spatial overlap, to link evidence. '
                   'DATE_PREM_DIFS records first dissemination in today’s index, not fieldwork, discovery, digitization '
                   'or the public availability of later analyses. A retrospective reconstruction, not a historical dump. '
                   'Do not add these reports to the all-years inventory. Catalogue licence does not cover attachments. '
                   f'Input SHA-256: {sha}. Library: https://sigeom.mines.gouv.qc.ca/signet/classes/I1102_examine?l=F'))
