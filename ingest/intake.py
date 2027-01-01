"""Build only scheduled public releases. No database credentials during acquisition."""
from datetime import datetime, timedelta, timezone
from importlib import import_module
import json
import sys
from pathlib import Path
import re
import runpy

import requests

from ingest import release
from ingest.sources import catalog, seismicity
from ops import watch


def _citations():
    # A small overlapping window of new USGS CC0 citations, not a catalogue snapshot.
    feed, = (f for f in catalog._FEEDS if isinstance(f, catalog._Repository) and f.client == 'usgs.prod')
    end = datetime.now(timezone.utc)
    start = (end - timedelta(days=14)).replace(hour=0, minute=0, second=0, microsecond=0)
    _, url = watch.registry(feed, start, end)
    page = watch.fetch(url)
    if page['meta']['total'] != len(page['data']) or len(page['data']) > watch.PAGE:
        raise ValueError('Incomplete USGS deposit window')
    titles = set()
    compared = 0
    for item in page['data']:
        match = watch.candidate(feed, item, start, end)
        if not match:
            continue
        row = match[0]
        if (row['publisher'] != 'U.S. Geological Survey' or not row['id'].startswith('doi-10-5066-')
                or (row['license'], row['license_url']) != catalog._CC0):
            continue
        title = re.sub(r'[\W_]+', ' ', row['title'].casefold()).strip()
        if title in titles:
            continue
        titles.add(title)
        compared += 1
        if compared > watch.LOOKUPS:
            raise ValueError('USGS comparison budget exceeded')
        if watch.fetch(watch.SURVEY + row['id'], lookup=True) is None:
            yield row


def _survey_ids(pattern, ids):
    keys = sorted(ids)
    if (not keys or len(keys) > watch.LOOKUPS or len(keys) != len(set(keys))
            or any(not release.ID.fullmatch(key) or not re.fullmatch(pattern, key) for key in keys)):
        raise ValueError('Unexpected survey catalogue or ID')
    return keys


def prepare(source, pins, *, review=False):
    work = Path('work') / source
    records = None
    surveys = json.loads(Path('ops/surveys.json').read_bytes())
    if review or source in surveys:
        pattern = surveys[source]
        adapter = import_module('ingest.sources.' + source)
        if review:
            # Only new products are in scope. Never infer permission to update
            # a live release, and never treat an API failure as a missing ID.
            keys = _survey_ids(pattern, adapter.discover())
            parents = {key: None for key in keys if watch.fetch(watch.SURVEY + key, lookup=True) is None}
            if not parents:
                return []
        else:
            parents = {key: pins[key][0] for key in _survey_ids(pattern, pins)}
        records = adapter.build_selected(work, list(parents))
    elif source == 'catalog':
        records = list(_citations())
        if not records:
            return []
        parents = {row['id']: None for row in records}
    elif source == 'seismicity':
        key = 'usgs-global-seismicity'
        records = seismicity.monthly(Path('usgs-terms.html').read_text(encoding='utf-8'))
        previous = watch.fetch(watch.SURVEY + key, lookup=True)
        parents = {key: previous['release'] if previous else None}
    else:
        if not pins:
            raise ValueError('No approved releases')
        parents = {key: pair[0] for key, pair in pins.items()}
    release.build(source, work, parents=parents, records=records)
    manifest = json.loads((work / 'manifest.json').read_bytes())
    datasets = manifest['datasets']
    if ((work / 'raw').exists() or len(datasets) > 40 or sum(d['count'] for d in datasets) > 100000
            or sum(d['bytes'] or 0 for d in datasets) > 32 * 1024**2):
        raise ValueError('Unapproved originals or oversized intake')
    if review:
        if any(not d['count'] for d in datasets):
            raise ValueError('Survey has no regional measurements')
        # The review runtime receives no publishing credentials. Return only
        # the citation, method, schema and aggregate release metadata.
        return datasets
    if source == 'seismicity':
        current, = datasets
        if previous:
            if current['sha256'] == previous['sha256']:
                return []
            if (current['count'] < previous['count'] * 0.97 or not previous['count']
                    or any(previous[k] != current[k] for k in ('source', 'fields', 'license_url', 'publisher'))):
                raise ValueError('Review seismicity coverage or contract change')
    elif source != 'catalog':
        for d in datasets:
            if not d['count'] or d['sha256'] != pins[d['id']][1]:
                raise ValueError('Review changed measurements for ' + d['id'])
    return [{k: row[k] for k in ('id', 'release', 'count')} for row in datasets]


def verify(receipt):
    if not __debug__:
        raise RuntimeError('Assertions required')
    verifier = runpy.run_path('test/verify.py')['verify']
    with requests.Session() as client:
        client.headers['Cache-Control'] = 'no-store'
        for expected in receipt:
            response = client.get(watch.SURVEY + expected['id'], timeout=30, allow_redirects=False)
            response.raise_for_status()
            current = response.json()
            if any(current[k] != v for k, v in expected.items()):
                raise ValueError('Current API release mismatch for ' + expected['id'])
            if current['count']:
                verifier(client, current)
    print('Verified public API and measured files:', len(receipt), flush=True)


if __name__ == '__main__':
    source = sys.argv[1]
    path = Path(source + '.json')
    if sys.argv[2:] == ['verify']:
        verify(json.loads(path.read_bytes()))
    else:
        pins = json.loads(Path('ops/approved.json').read_bytes()).get(source)
        path.write_bytes(release.canonical(prepare(source, pins, review=sys.argv[2:] == ['review'])))
