"""Named land surveys in the Australian National Gravity Database rr2 station archive."""
from collections import defaultdict
from pathlib import Path
import re
from xml.etree import ElementTree

import h5py
import numpy as np

from ingest import rr2
from ingest.sources import catalog


_EDITION = '88c7054b7e6ed44982f7f09277e4f2051b79937e133fde4506c78c194058d733'
_FIELDS = {
    'positions': {'description': 'Distinct published station positions supporting both anomalies.', 'unit': 'positions'},
    'observations': {'description': 'Paired records before combining repeated positions.', 'unit': 'records'},
    'limited_control': {'description': 'Records with uncertain classification or poor or weak control (reliab_index 1–3).', 'unit': 'records'},
}
for _channel, _label in [('bouguer', 'Bouguer'), ('freeair', 'free-air')]:
    for _key, _stat in [('p10', '10th percentile'), ('median', 'Median'), ('p90', '90th percentile')]:
        _FIELDS[f'{_channel}_{_key}'] = {
            'description': f'{_stat} of {_label} anomalies over distinct positions.', 'unit': 'mGal',
        }


def _projects():
    # Several project numbers also have derived grids filed under a different
    # jurisdiction. Resolve those collisions using the station directory.
    candidates = defaultdict(list)
    base = f'{rr2.ORIGIN}/catalog/rr2/ground_gravity/'
    with rr2.client() as client:
        def folders(name):
            response = client.get(base + name + '/catalog.xml', timeout=(15, 45))
            response.raise_for_status()
            root = ElementTree.fromstring(response.content)
            return {ref.get('name') for ref in root.iterfind('.//{*}catalogRef')}

        for state in ('ACT', 'Commonwealth', 'NSW', 'NT', 'Qld', 'SA', 'Tas', 'Vic', 'WA'):
            for name in folders(state):
                if re.fullmatch(r'P[0-9]{6}', name):
                    candidates[name].append(f'{state}/{name}')
        if len(candidates) != 1631:
            raise ValueError(f'Review changes to rr2 gravity survey census: {len(candidates)} project IDs')
        for number, routes in sorted(candidates.items()):
            route, = routes if len(routes) == 1 else [s for s in routes if 'points' in folders(s)]
            yield f'ground_gravity/{route}/points/{number}_GNDGRAV/{number}_GNDGRAV.nc'


def _aggregate(f):
    # The lookup indices are zero-based. Require the publisher's actual
    # gridding selection in addition to excluding the unreliable category.
    if ('GDA94' not in rr2.attr(f['crs'], 'spatial_ref')
            or rr2.attr(f['longitude'], 'units') != 'degrees_east'
            or rr2.attr(f['latitude'], 'units') != 'degrees_north'
            or f['gridflag'][2] != b'Station used in the production of GA grids.'
            or not f['reliab'][0].startswith(b'Unreliable data') or f['reliab'].shape != (10,)):
        raise ValueError(f'Unexpected station schema: {f.filename}')
    lon, lat = f['longitude'][:], f['latitude'][:]
    reliability = f['reliab_index'][:]
    mask = ((f['gridflag_index'][:] == 2) & (reliability > 0) & (reliability < 10)
            & (lon > 105) & (lon < 164) & (lat > -50) & (lat < 0))
    anomalies = []
    for key in ('bouguer', 'freeair'):
        var = f[key]
        if rr2.attr(var, 'units') != 'um/s^2' or 'scale_factor' in var.attrs or 'add_offset' in var.attrs:
            raise ValueError(f'Check {key} units or packing: {f.filename}')
        values = var[:]
        mask &= np.isfinite(values) & (values != var.attrs['_FillValue'].item())
        anomalies.append(values)
    indexes = np.flatnonzero(mask)
    # Keep repeated observations in the support counts but weight each
    # distinct position once. Most surveys need no duplicate reduction.
    groups = defaultdict(list)
    for i in indexes:
        groups[int(lon[i] * 4), int(np.floor(lat[i] * 4))].append(i)
    for (x, y), idx in groups.items():
        if len(idx) < 5:
            continue
        xy = np.column_stack([lon[idx], lat[idx]])
        positions, inverse, counts = np.unique(xy, axis=0, return_inverse=True, return_counts=True)
        if len(positions) < 5:
            continue
        data = np.column_stack([a[idx] for a in anomalies]).astype(np.float64) / 10
        if len(idx) > len(positions):
            distinct = np.empty((len(positions), 2))
            distinct[inverse] = data
            for k in np.flatnonzero(counts > 1):
                distinct[k] = np.median(data[inverse == k], axis=0)
            data = distinct
        props = {'positions': len(positions), 'observations': len(idx),
                 'limited_control': int(np.count_nonzero(reliability[idx] <= 3))}
        percentiles = np.quantile(data, [0.1, 0.5, 0.9], axis=0)
        for name, (bouguer, freeair) in zip(('p10', 'median', 'p90'), percentiles):
            props[f'bouguer_{name}'] = round(float(bouguer), 4)
            props[f'freeair_{name}'] = round(float(freeair), 4)
        yield rr2.cell(x, y, props)


def _credit(xml, pid):
    """Use the project's legal notice, not the archive-wide default."""
    info = ElementTree.parse(xml).find('.//{*}identificationInfo/*')
    citation = info.find('./{*}citation/*')
    source, = (e.text for e in citation.findall('./{*}identifier/*/{*}code/*'))
    published, = (item.find('./{*}date/*').text[:10] for item in citation.findall('./{*}date/{*}CI_Date')
                  if item.find('./{*}dateType/*').get('codeListValue') == 'publication')
    constraints = info.findall('./{*}resourceConstraints/*')
    notice, = (e.text for rule in constraints for e in rule.findall('./{*}otherConstraints/{*}CharacterString'))
    licence, = (e.text for rule in constraints for e in rule.findall('./{*}reference/*/{*}title/*')
                if e.text and e.text.startswith('Creative Commons'))
    match = re.fullmatch(r'Creative Commons Attribution ([34][.]0) International Licence', licence)
    if source != pid or not match or not notice.startswith('(c) '):
        raise ValueError(f'Check project credit and rights: {xml.name}')
    return published, notice.replace('(c)', '©'), licence, f'https://creativecommons.org/licenses/by/{match[1]}/'


def build(work: Path):
    paths = list(_projects())
    files = rr2.download(work, paths, _EDITION)
    projects = []
    for path, (local, checksum) in zip(paths, files, strict=True):
        with h5py.File(local) as f:
            uid = rr2.attr(f, 'uuid')
            # This archive entry lacks a public project-level licence record.
            if uid != 'b96156a8-f193-4150-9432-a9ff81d35e4e':
                projects.append((path, local, checksum, uid))
    seen = set()
    records = rr2.records(work, (project[3] for project in projects))
    for (path, local, checksum, _), xml in zip(projects, records, strict=True):
        with h5py.File(local) as f:
            project = rr2.attr(f, 'survey_id')
            record = rr2.attr(f, 'ecat_id')
            if (local.name != f'P{project}_GNDGRAV.nc' or not record.isdecimal() or record in seen
                    or rr2.attr(f['ga_gravity_metadata'], 'SURVEYTYPE') != 'LAND'
                    or rr2.attr(f, 'institution') != 'Geoscience Australia'
                    or rr2.attr(f, 'source') != 'ground observation'):
                raise ValueError(f'Unrecognized gravity station product: {local.name}')
            seen.add(record)
            title = catalog._plain(rr2.attr(f, 'title'))
            subject = title + ' ' + rr2.attr(f, 'summary')
            if (not title or catalog._OMIT.search(subject) or catalog._SITE.search(title)
                    or catalog._LOCATION.search(title) or catalog._LINK.search(title)
                    or re.search(r'\b(?:restricted|prohibited|defence|defense|weapons?|army|navy|woomera)\b', subject, re.I)):
                continue
            rows = list(_aggregate(f))
            if not rows:
                continue
            start, end = (catalog._day(rr2.attr(f, 'time_coverage_' + k)[:10]) for k in ('start', 'end'))
            period = f' Reported survey interval: {start} to {end}.' if start and end and start <= end else ''
            readings = len(f['latitude'])
            listed = int(f['ga_gravity_metadata'].attrs['STATIONS'].item())
            metadata = f['ga_gravity_metadata']
            owner = f" Survey owner: {rr2.attr(metadata, 'OWNER')}." if 'OWNER' in metadata.attrs else ''
        pid = f'https://pid.geoscience.gov.au/dataset/ga/{record}'
        published, notice, licence, terms = _credit(xml, pid)
        yield {
            'id': f'ga-gravity-{project}', 'title': f'{title} — ground gravity P{project}',
            'publisher': rr2.PUBLISHER, 'region': 'Australia', 'topic': 'Geophysics',
            'description': (
                'Paired Bouguer and free-air gravity anomalies, station support and reliability flags. '
                'Variations reflect subsurface density and survey corrections, not mineral grades.' + period
            ),
            'source': pid, 'published': published,
            'license': licence, 'license_url': terms,
            'methodology': (
                f'Based on {title} (P{project}), {pid}, by Geoscience Australia. {notice}.{owner} '
                f'{licence}: {terms} Subject to the disclaimer of warranties in section 5. '
                f'Australian National Gravity Database, NCI rr2: {rr2.ORIGIN}/fileServer/rr2/{path} '
                f'SHA-256 {checksum}. Source table: {readings:,} observations; '
                f'header STATIONS: {listed:,}. The table, not the header, defines the input. '
                'Select observations used in GA grids (gridflag_index 2), reliability indices 1–9 and '
                'both finite non-fill anomalies. Use Australian longitudes 105–164°E and latitudes 0–50°S, '
                'GDA94 approximated as WGS 84 (EPSG:1150). Round down to 0.25° bins; require five distinct '
                'positions. Convert µm/s² to mGal by dividing by ten. Take medians of repeats at identical '
                'published positions then linear percentiles, equally weighting positions. No new reduction '
                'or interpolation. Survey control, reference datums, spacing and terrain treatment vary. '
                'Percentiles describe station values, not area-weighted estimates or uncertainty.'
            ),
            'fields': _FIELDS, 'rows': rows,
        }
