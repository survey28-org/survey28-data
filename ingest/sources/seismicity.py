"""Regional seismicity from USGS-reviewed origins and magnitudes in ComCat."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timedelta, timezone
from html import unescape
from math import floor
from pathlib import Path
from statistics import median

import requests

from ingest.sources import catalog


_API = 'https://earthquake.usgs.gov/fdsnws/event/1/'
_TERMS = 'https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits'
_START = 2014
_FIELDS = {
    'year': ('Calendar year (UTC); the last year can be partial.', None),
    'months_covered': ('Months queried in this year, including months without events in the cell.', 'months'),
    'events': ('Reviewed earthquakes with USGS location and magnitude, preferred magnitude ≥4.5.', 'events'),
    'active_months': ('Distinct months with qualifying events.', 'months'),
    'shallow': ('Events at reported depth <70 km, including fixed-depth solutions.', 'events'),
    'intermediate': ('Events at depth ≥70 km and <300 km.', 'events'),
    'deep': ('Events at depth ≥300 km.', 'events'),
    'median_depth_km': ('Median reported hypocentral depth, not depth below local ground.', 'km'),
    'moment_magnitudes': ('Events with a preferred moment magnitude (Mw family).', 'events'),
    'body_wave_magnitudes': ('Events with a preferred mb body-wave magnitude.', 'events'),
}


def _year(end):
    query = {'starttime': f'{end.year}-01-01', 'endtime': f'{end}T23:59:59.999',
             'eventtype': 'earthquake', 'minmagnitude': '4.5'}
    with requests.Session() as session:
        session.headers['User-Agent'] = 'Survey28/1.0 (+https://survey28.org)'
        count = session.get(_API + 'count', params=query, timeout=(8, 45), allow_redirects=False)
        count.raise_for_status()
        expected = int(count.text)
        if not 200 * end.month <= expected < 20000:
            raise ValueError(f'Check ComCat coverage or result limit for {end}')
        response = session.get(_API + 'query', params={**query, 'format': 'csv'}, timeout=(8, 60),
                               allow_redirects=False)
        response.raise_for_status()
    cells = defaultdict(list)
    seen = set()
    months = set()
    for event in csv.DictReader(response.content.decode().splitlines()):
        key = event['id']
        stamp = datetime.fromisoformat(event['time'])
        if (not key or key in seen or event['type'] != 'earthquake' or stamp.tzinfo != timezone.utc
                or stamp.year != end.year or stamp.date() > end):
            raise ValueError(f'Unexpected or repeated ComCat event for {end}')
        seen.add(key)
        # ComCat also indexes third-party networks. Never publish their solutions.
        if event['status'] != 'reviewed' or not event['net'] == event['locationSource'] == event['magSource'] == 'us':
            continue
        lon, lat, depth, mag = (float(event[k]) for k in ('longitude', 'latitude', 'depth', 'mag'))
        if not (-180 <= lon <= 180 and -90 <= lat < 90 and -10 <= depth <= 800 and 4.5 <= mag <= 10
                and event['magType']):
            raise ValueError(f'Check ComCat units for {end}')
        months.add(stamp.month)
        cell = floor((-180 if lon == 180 else lon) / 2), floor(lat / 2)
        cells[cell].append((lon, lat, depth, stamp.month, event['magType'].lower()))
    if len(seen) != expected or len(months) != end.month or sum(map(len, cells.values())) < expected * 0.75:
        raise ValueError(f'Incomplete USGS origin or magnitude coverage for {end}')
    rows = []
    for (x, y), events in cells.items():
        if len(events) < 5 or len({v[:2] for v in events}) < 5:
            continue
        depths = [v[2] for v in events]
        props = dict(year=end.year, months_covered=end.month, events=len(events),
                     active_months=len({v[3] for v in events}), shallow=sum(d < 70 for d in depths),
                     intermediate=sum(70 <= d < 300 for d in depths), deep=sum(d >= 300 for d in depths),
                     median_depth_km=round(median(depths), 3), moment_magnitudes=sum(v[4].startswith('mw') for v in events),
                     body_wave_magnitudes=sum(v[4] == 'mb' for v in events))
        rows.append(dict(id=f'{end.year}-{x+90:03}-{y+45:02}', west=2*x, east=2*x+2,
                         south=2*y, north=2*y+2, properties=props))
    if len(rows) < 10 * end.month:
        raise ValueError(f'Sparse ComCat year: {end}')
    return rows


def build(work: Path):
    terms = requests.get(_TERMS, timeout=(8, 30), allow_redirects=False,
                         headers={'User-Agent': 'Survey28/1.0 (+https://survey28.org)'})
    if terms.status_code != 200 or terms.url != _TERMS:
        raise ValueError('Could not confirm current USGS data terms')
    yield from monthly(terms.text)


def monthly(terms):
    # The publisher also serves the statement as an escaped HTML fragment.
    statement = 'USGS-authored or produced data and information are considered to be in the U.S. Public Domain'
    if statement not in catalog._plain(unescape(terms)):
        raise ValueError('Review current USGS data terms')
    # Exclude the current month and the preceding month to allow review.
    last = datetime.now(timezone.utc).date().replace(day=1) - timedelta(days=1)
    end = last.replace(day=1) - timedelta(days=1)
    windows = [end.replace(year=y, month=12, day=31) for y in range(_START, end.year)] + [end]
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = [row for year in pool.map(_year, windows) for row in year]
    yield dict(id='usgs-global-seismicity', title='Global seismicity by year and focal depth — USGS solutions since 2014',
               publisher='U.S. Geological Survey', region='Global', topic='Geophysics',
               source='https://earthquake.usgs.gov/data/catalog/', license='U.S. public domain (USGS)',
               license_url=_TERMS, published=None,
               description=f'Reviewed M4.5+ earthquake counts by depth and regional median focal depth from 2014 through {end}. '
                           'Tectonic context, not a hazard forecast or evidence of a mineral deposit.',
               methodology=(f'Credit: U.S. Geological Survey, ANSS Comprehensive Earthquake Catalog (ComCat). {_API} '
                            f'Query earthquake events from 2014-01-01 through {end} UTC. Check each year against the count service. '
                            'Require status reviewed and net, locationSource and magSource all us. Include preferred magnitudes ≥4.5 '
                            'across scales; these are not interchangeable. Count each event ID once, including aftershocks. '
                            'Group epicentres in 2° WGS84 cells (south and west inclusive), with at least five distinct locations '
                            'in the year. Missing cells do not establish absence. Exclude the current and previous calendar months. '
                            'Locations, depths and completeness vary with network coverage, method and later revisions; partial years '
                            'are not annualized. Depths may be constrained and reference levels vary.'),
               fields={k: dict(description=d, unit=u) for k, (d, u) in _FIELDS.items()}, rows=rows)
