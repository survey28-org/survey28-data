"""Publish a reviewed regional release. A failed import never advances the catalog."""
import argparse
import hashlib
import json
import os
from pathlib import Path

import certifi
import psycopg
from psycopg.types.json import Jsonb
import pyarrow.parquet as pq
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .release import BOUNDS, canonical, digest


class Archive:
    def __init__(self):
        self.base = os.environ['S28_UPLOAD']
        if not self.base.startswith('https://'):
            raise ValueError('An HTTPS upload origin is required')
        self.session = requests.Session()
        self.session.headers['Authorization'] = 'Bearer ' + os.environ['S28_TOKEN']
        self.session.mount('https://', HTTPAdapter(max_retries=Retry(
            total=3, backoff_factor=1, allowed_methods={'PUT'}, status_forcelist=(429, 502, 503, 504))))

    def put(self, key, sha, data):
        res = self.session.put(f'{self.base}/{key}', headers={'X-Content-SHA256': sha}, data=data,
                               timeout=(10, 120), allow_redirects=False)
        if res.status_code not in (201, 204):
            raise RuntimeError(f'Archive refused {key}: HTTP {res.status_code}')

    def store(self, work, manifest):
        # A private manifest links the publisher's original files to their
        # ordered content-addressed blocks, even beyond a single PUT's limit.
        originals = {}
        raw = work / 'raw'
        for path in sorted(raw.rglob('*')):
            if not path.is_file():
                continue
            blocks = []
            with path.open('rb') as f:
                while block := f.read(32 * 1024**2):
                    sha = hashlib.sha256(block).hexdigest()
                    self.put('blocks/' + sha, sha, block)
                    blocks.append(sha)
            originals[str(path.relative_to(raw))] = blocks
        for d in manifest['datasets']:
            if d['file']:
                path = work / (d['id'] + '.parquet')
                if digest(path) != d['sha256'] or path.stat().st_size != d['bytes']:
                    raise ValueError('Release changed since validation: ' + d['id'])
                with path.open('rb') as f:
                    self.put(d['file'], d['sha256'], f)
        data = canonical(dict(manifest, originals=originals))
        sha = hashlib.sha256(data).hexdigest()
        self.put('manifests/' + sha, sha, data)
        print(f'Archived manifests/{sha}: {len(originals)} publisher files', flush=True)


def load(db, work, manifest):
    datasets = manifest['datasets']
    adapter = manifest['source']
    # COPY staging avoids a network round trip per dataset. Only new immutable
    # releases receive rows. Keep older pointers intact if a delayed run arrives.
    db.execute('CREATE TEMP TABLE incoming (LIKE releases) ON COMMIT DROP')
    with db.cursor().copy('''COPY incoming (dataset,release,title,description,publisher,region,topic,
             source,license,license_url,retrieved,published,methodology,fields,count,bbox,file,bytes,sha256)
             FROM STDIN''') as stream:
        for d in datasets:
            stream.write_row((d['id'], d['release'], d['title'], d['description'], d['publisher'],
                              d['region'], d['topic'], d['source'], d['license'], d['license_url'],
                              d['retrieved'], d['published'], d['methodology'], Jsonb(d['fields']),
                              d['count'], d['bbox'], d['file'], d['bytes'], d['sha256']))
    inserted = {row[0] for row in db.execute('''INSERT INTO releases SELECT * FROM incoming ORDER BY dataset
                                              ON CONFLICT DO NOTHING RETURNING dataset''')}
    for d in datasets:
        if d['id'] not in inserted or not d['count']:
            continue
        parquet = pq.ParquetFile(work / (d['id'] + '.parquet'), page_checksum_verification=True)
        if parquet.metadata.num_rows != d['count']:
            raise ValueError(f"Count mismatch for {d['id']}")
        with db.cursor().copy('''COPY observations (dataset,release,id,west,south,east,north,properties)
                                   FROM STDIN''') as stream:
            for batch in parquet.iter_batches(batch_size=4096, columns=['id', *BOUNDS, *d['fields']]):
                for row in batch.to_pylist():
                    stream.write_row((d['id'], d['release'], row['id'], *(row[k] for k in BOUNDS),
                                      Jsonb({k:row[k] for k in d['fields']})))
    changed = db.execute('''INSERT INTO datasets AS current (id, adapter, release, refreshed)
        SELECT dataset,%s,release,retrieved FROM incoming ORDER BY dataset
        ON CONFLICT (id) DO UPDATE SET release=excluded.release, refreshed=excluded.refreshed
        WHERE current.adapter=excluded.adapter AND current.refreshed < excluded.refreshed''', (adapter,)).rowcount
    # Each adapter emits one complete snapshot. A null pointer retires a
    # dataset from search without breaking citations to immutable releases.
    retired = db.execute('''UPDATE datasets d SET release=NULL, refreshed=%s
        WHERE adapter=%s AND refreshed < %s
          AND NOT EXISTS (SELECT FROM incoming i WHERE i.dataset=d.id)''',
        (datasets[0]['retrieved'], adapter, datasets[0]['retrieved'])).rowcount
    return len(inserted), changed, retired


def connect():
    return psycopg.connect(os.environ['S28_DATABASE'], sslmode='verify-full',
                           sslrootcert=certifi.where(), connect_timeout=15)


def publish(work):
    manifest = json.loads((work / 'manifest.json').read_bytes())
    Archive().store(work, manifest)
    with connect() as db:
        inserted, changed, retired = load(db, work, manifest)
    print(f'Committed {inserted} new releases; refreshed {changed} datasets; retired {retired}')


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('work', type=Path)
    publish(args.parse_args().work)
