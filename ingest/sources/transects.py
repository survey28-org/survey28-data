"""Levelled marine survey profiles from Geoscience Australia's Mardat release."""
from collections import defaultdict
from pathlib import Path
import re
from zipfile import ZipFile

import numpy as np

from ingest import rr2
from ingest.release import digest


_ARCHIVE = '74656_00_0.zip'
_URL = 'https://d28rz98at9flks.cloudfront.net/74656/' + _ARCHIVE
_SHA256 = 'e252a84f916e468c7229530c5863101b9c7c5cc7cd609e6f323ebbbbc772606f'
_DOI = 'https://doi.org/10.26186/74656'
_EXTRA = 'grav_310+2476+3597.dat'

# The individual ASC files have day indices but no year. Supplement only where
# the processing reports in GA 74656 explicitly identify the survey and year.
_YEARS = {
    **{number: (year, year, '2010/34, table 7, p. 24') for number, year in [
        (12, 1971), (13, 1971), (14, 1971), (15, 1971), (1151, 1972), (1152, 1994),
        (1377, 1968), (1504, 1971), (1592, 1967), (1622, 1977), (206, 1998),
    ]},
    235: (2001, 2001, '2012/37, table 6, p. 20'),
    **{number: (year, year, '2012/37, table 9, p. 22') for number, year in [
        (17, 1972), (53, 1986), (55, 1986), (127, 1994), (170, 1996), (208, 1998),
        (1038, 1976), (1153, 1994),
    ]},
    310: (2008, 2009, '2012/37, table 8, p. 21'),
    2476: (2008, 2009, '2012/37, table 8, p. 21'),
    3597: (2002, 2003, '2012/37, table 8, p. 21'),
}

# levelled_faa_and_maganom_v4+v6.ddf and grav_310+2476+3597.ddf. The
# concatenated time fields and blank channels rule out whitespace splitting.
_PROFILE = np.dtype([
    ('survey', 'S4'), ('dot', 'S1'), ('day', 'S3'), ('time', 'S7'), ('line', 'S10'),
    ('lat', 'S10'), ('lon', 'S10'), ('', 'V10'), ('depth', 'S10'), ('', 'V20'),
    ('gravity', 'S10'), ('', 'V30'), ('magnetic', 'S10'), ('end', 'S1'),
])
# Use the supplementary levelled coordinates (LongGrav and LatGrav, columns
# 41–64), not the unedited ship track. See GA Record 2012/37, appendix B.
_GRAVITY = np.dtype([
    ('survey', 'S5'), ('line', 'S11'), ('', 'V24'), ('lon', 'S12'), ('lat', 'S12'),
    ('', 'V57'), ('gravity', 'S11'), ('', 'V33'), ('end', 'S2'),
])

_CHANNELS = {
    'gravity': ('free-air gravity anomaly', 'mGal'),
    'magnetic': ('magnetic anomaly', 'nT'),
    'depth': ('signed bathymetry', 'm'),
}
_STATS = {
    'samples': ('Contributing profile readings including repeats', 'records'),
    'positions': ('Distinct contributing published coordinate pairs', 'positions'),
    'lines': ('Distinct positive line codes; zero and blank identifiers not counted', 'codes'),
    'occupied': ('Parts of a 5 × 5 lattice touched by readings, not area covered', 'subcells'),
    'p10': ('10th percentile over positions', None),
    'median': ('Median over positions', None),
    'p90': ('90th percentile over positions', None),
    'iqr': ('75th minus 25th percentile over positions', None),
}


def _archive(work):
    path = work / _ARCHIVE
    if not path.exists():
        tmp = path.with_suffix('.part')
        with rr2.client() as session, session.get(_URL, stream=True, timeout=(15, 120)) as response:
            response.raise_for_status()
            with tmp.open('wb') as f:
                for block in response.iter_content(1024 * 1024):
                    f.write(block)
        tmp.replace(path)
    if digest(path) != _SHA256:
        raise ValueError('GA 74656 profile archive differs from the reviewed edition')
    return ZipFile(path)


def _profile(z, member):
    records = np.frombuffer(z.read(member), dtype=_PROFILE)
    available = {key: records[key] != b'          ' for key in _CHANNELS}
    keep = available['gravity'] | available['magnetic'] | available['depth']
    if not keep.any():
        return
    data = records[keep]
    if (not np.all(data['survey'].astype(int) == int(member[:4])) or not np.all(data['dot'] == b'.')
            or not np.all(data['end'] == b'\n')):
        raise ValueError(f'Invalid time-indexed Mardat records: {member}')
    channels = {key: np.where(valid[keep], data[key], b'nan').astype(float)
                for key, valid in available.items() if valid.any()}
    yield from _cells(member, data['lon'].astype(float), data['lat'].astype(float),
                      np.where(data['line'] == b'          ', b'0', data['line']).astype(int),
                      data['day'].astype(int), channels)


def _supplement(z):
    records = np.frombuffer(z.read(_EXTRA), dtype=_GRAVITY)
    survey = records['survey'].astype(int)
    lines = records['line'].astype(int)
    lon, lat = records['lon'].astype(float), records['lat'].astype(float)
    gravity = records['gravity'].astype(float)
    if not np.all(records['end'] == b'\r\n') or not np.all(lines // 10000 == survey):
        raise ValueError('Invalid supplementary Mardat survey or split line')
    # Hackney (2012), figure 4.4 flags possible scale error on GA-310/44.
    keep = (lon != 99999) & (lat != 99999) & (gravity != 99999) & (lines != 3100044)
    for number in (310, 2476, 3597):
        pick = keep & (survey == number)
        yield number, list(_cells(_EXTRA, lon[pick], lat[pick], lines[pick], None, {'gravity': gravity[pick]}))


def _cells(member, lon, lat, lines, days, channels):
    if not np.all((lon >= 102) & (lon <= 172) & (lat >= -52) & (lat <= -8)):
        raise ValueError(f'Levelled positions outside GA 74656 bounds: {member}')
    if 'gravity' in channels:
        channels['gravity'] /= 10  # micrometres per second squared to mGal
    # Coordinates are reported to five decimal places. Encode them losslessly
    # as integers so both cell assignment and duplicate detection are exact.
    x = np.rint(lon * 100000).astype(np.int64)
    y = np.rint(lat * 100000).astype(np.int64)
    position = x * 10000000 - y
    cell = (x // 25000) * 1000 + (y // 25000 + 360)
    lattice = (x // 5000 % 5) * 5 + (y // 5000 % 5)
    order = np.lexsort((position, cell))
    for group in np.split(order, np.flatnonzero(np.diff(cell[order])) + 1):
        if group.size < 5:
            continue
        props = {'component': member}
        for name, values in channels.items():
            idx = group[np.isfinite(values[group])]
            if idx.size < 5:
                continue
            starts = np.r_[0, np.flatnonzero(np.diff(position[idx])) + 1]
            if starts.size < 5:
                continue
            readings = values[idx]
            if starts.size != idx.size:
                readings = np.add.reduceat(readings, starts) / np.diff(np.r_[starts, idx.size])
            p10, q1, median, q3, p90 = np.quantile(readings, (.1, .25, .5, .75, .9), overwrite_input=True)
            codes = lines[idx]
            props.update({
                f'{name}_samples': idx.size, f'{name}_positions': starts.size,
                f'{name}_lines': np.unique(codes[codes > 0]).size,
                f'{name}_occupied': np.unique(lattice[idx]).size,
                f'{name}_p10': round(float(p10), 3), f'{name}_median': round(float(median), 3),
                f'{name}_p90': round(float(p90), 3), f'{name}_iqr': round(float(q3 - q1), 3),
            })
            if days is not None:
                props['day_low'] = min(props.get('day_low', 1000), int(days[idx].min()))
                props['day_high'] = max(props.get('day_high', 0), int(days[idx].max()))
        if len(props) == 1:
            continue
        west, shifted = divmod(int(cell[group[0]]), 1000)
        row = rr2.cell(west, shifted - 360, props)
        row['id'] = member.split('_')[0].split('.')[0] + '-' + row['id']
        yield row


def _dataset(number, rows):
    members = sorted({r['properties']['component'] for r in rows})
    channels = [k for k in _CHANNELS if any(f'{k}_samples' in r['properties'] for r in rows)]
    labels = ', '.join(_CHANNELS[k][0] for k in channels)
    fields = {'component': {'description': 'Publisher profile filename within GA 74656.', 'unit': None}}
    extra = members == [_EXTRA]
    if not extra:
        fields.update({
            'day_low': {'description': 'Lowest source day index on contributing records; not a calendar date.', 'unit': 'index'},
            'day_high': {'description': 'Highest source day index; indices may exceed 366.', 'unit': 'index'},
        })
    period = 'No survey year given in the profile. The collection spans 1963–2011.'
    if number in _YEARS:
        start, end, citation = _YEARS[number]
        period = f'Acquisition: {start}' + (f'–{end}' if start != end else '') + f' (GA Record {citation}).'
        fields.update({
            'first_year': {'description': 'First survey year in the processing report.', 'unit': 'year'},
            'last_year': {'description': 'Last survey year in the processing report.', 'unit': 'year'},
        })
        for row in rows:
            row['properties'].update(first_year=start, last_year=end)
    for key in channels:
        label, unit = _CHANNELS[key]
        for stat, (description, measure) in _STATS.items():
            fields[f'{key}_{stat}'] = {'description': f'{description} for levelled {label}.', 'unit': measure or unit}
    for row in rows:
        props = row['properties']
        for field in fields.keys() - props.keys():
            props[field] = None

    if extra:
        method = ('Use AdjFaa and retained levelled positions (LongGrav, LatGrav) only, omitting 99999. '
                  'No time index. Split lines are processing segments, not original seismic lines. '
                  'GA Record 2012/37 describes loop levelling to DNSC08GRA. ')
        if number == 310:
            method += 'Omit split line 3100044 for suspected scale error (fig. 4.4). '
    else:
        method = ('Use nonblank adjusted fields in the individual fixed-width profiles, not unlevelled fields, '
                  'the overlapping combined file or grids. Keep file sections separate. Day indices are not '
                  'dates. v4 denotes 1998–2001 levelling; v6 includes regional revisions from 2009–2011. '
                  'Unsuffixed files have no version designation. ')
    if 'gravity' in channels:
        method += ('AdjFaa: divide µm/s² by 10 for mGal. Gravity ties and reductions vary; typical accuracy '
                   '2–5 mGal. ')
    if 'magnetic' in channels:
        method += 'AdjMag: IGRF removed, generation not recorded; typical accuracy about 5 nT. '
    if 'depth' in channels:
        method += 'AdjDepth: retain negative sign below sea level; typical accuracy within 5% of depth. '
    return {
        'id': f'ga-mardat-{number:04d}',
        'title': f'Australian marine survey {number:04d} — {labels}',
        'publisher': rr2.PUBLISHER, 'region': 'Australia',
        'topic': 'Bathymetry' if channels == ['depth'] else 'Geophysics',
        'description': f'Levelled ship-track {labels} and sampling support from Mardat survey {number:04d}. '
                       f'{period} Publication is the GA archive edition, not fieldwork or first availability.',
        'source': _DOI, 'published': '2024-04-24', 'license': rr2.LICENCE, 'license_url': rr2.TERMS,
        'methodology': (
            'Derived from Petkovic and Hackney (2012), Marine Gravity, Magnetic and Bathymetry Levelled Line '
            f'Data in the Australian Region, {_DOI}. © {rr2.PUBLISHER} 2024, CC BY 4.0. '
            f'GA 74656, survey {number:04d}: {", ".join(members)}. {_URL} SHA-256 {_SHA256}. '
            + method + 'Survey 28 bins published WGS 84 positions at 0.25° (west and south edges included). '
            'Require five distinct positions per file, channel and cell. Null means absent or insufficient '
            'support. Average repeats at each position, then take equally weighted linear percentiles. '
            'Channels can share positions; do not sum their counts. Nominal time-indexed spacing is about '
            '150 m, with gaps. Historic navigation errors can approach 2 km. Levelling reduces crossover '
            'differences, not position errors. Tracks are neither independent samples nor areal coverage. '
            'No warranty; not for navigation or resource estimation.'
        ),
        'fields': fields, 'rows': rows,
    }


def build(work: Path):
    with _archive(work) as z:
        # GA's README identifies the supplementary surveys. Group split a/b
        # files by survey, not by file, version, line or measured channel.
        profiles = defaultdict(list)
        for member in z.namelist():
            match = re.fullmatch(r'(\d{4})[ab]?(?:_v[46])?\.asc', member)
            if match:
                profiles[int(match[1])].append(member)
        for number, members in sorted(profiles.items()):
            rows = [row for member in sorted(members) for row in _profile(z, member)]
            if rows:
                yield _dataset(number, rows)
        for number, rows in _supplement(z):
            yield _dataset(number, rows)
