"""Build validated, content-addressed releases on the ingestion host, not the client."""
import argparse
from datetime import date, datetime, timezone
import hashlib
from importlib import import_module
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import pyarrow as pa
import pyarrow.parquet as pq
import shapely

ID = re.compile(r'[a-z0-9][a-z0-9-]{0,95}')
TEXT = {'title', 'publisher', 'source', 'region', 'topic', 'license', 'description', 'methodology'}
BOUNDS = ('west', 'south', 'east', 'north')


def canonical(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(',', ':')).encode()


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def validate(meta):
    if not ID.fullmatch(meta['id']) or meta.keys() != TEXT | {'id', 'fields', 'published', 'license_url'}:
        raise ValueError(f"Invalid dataset contract: {meta['id']}")
    for key in TEXT:
        if not meta[key].strip() or '\0' in meta[key]:
            raise ValueError(f"Invalid {key} for {meta['id']}")
    for url in (meta['source'], meta['license_url'] or meta['source']):
        parts = urlsplit(url)
        if parts.scheme != 'https' or not parts.hostname or parts.username or any(c.isspace() for c in url):
            raise ValueError(f"Invalid HTTPS link for {meta['id']}")
    if meta['published'] is not None:
        date.fromisoformat(meta['published'])
    for name, field in meta['fields'].items():
        if (not re.fullmatch('[a-z][a-z0-9_]*', name) or name.startswith('s28_')
                or name in (*BOUNDS, 'id', 'geometry', 'bbox') or
                field.keys() != {'description', 'unit'} or not field['description'].strip() or
                (field['unit'] is not None and not isinstance(field['unit'], str))):
            raise ValueError(f'Invalid field definition: {name}')


def write_parquet(path, meta, rows):
    # Adjacent row groups span nearby longitudes. Consumers can prune them with
    # the four scalar bounds without decoding any WKB or fetching the full file.
    rows.sort(key=lambda r: (r['west'], r['south'], r['id']))
    seen = set()
    for row in rows:
        if not ID.fullmatch(row['id']) or row['id'] in seen:
            raise ValueError(f"Invalid or repeated observation id: {row['id']}")
        seen.add(row['id'])
        w, s, e, n = (row[k] for k in BOUNDS)
        if not (-180 <= w < e <= 180 and -90 <= s < n <= 90 and min(e-w, n-s) >= 0.249999):
            raise ValueError(f"Invalid or too precise cell: {row['id']}")
        if row['properties'].keys() != meta['fields'].keys():
            raise ValueError(f"Properties differ from field definitions: {row['id']}")
        canonical(row['properties'])  # reject NaN and Infinity before writing anything
    arrays = {name: pa.array((r[name] for r in rows), type=pa.float64()) for name in BOUNDS}
    geometry = shapely.box(*(c.to_numpy() for c in arrays.values()))
    bbox = shapely.total_bounds(geometry).tolist()
    axes = ['xmin', 'ymin', 'xmax', 'ymax']
    geo = {'version': '1.1.0', 'primary_column': 'geometry', 'columns': {'geometry': {
        'encoding': 'WKB', 'geometry_types': ['Polygon'], 'bbox': bbox,
        'covering': {'bbox': {axis: ['bbox', axis] for axis in axes}}
    }}}
    columns = {'id': pa.array(r['id'] for r in rows), **arrays,
               'bbox': pa.StructArray.from_arrays(list(arrays.values()), names=axes),
               'geometry': pa.array(shapely.to_wkb(geometry, byte_order=1))}
    for key in sorted(meta['fields']):
        columns[key] = pa.array(r['properties'][key] for r in rows)
    table = pa.table(columns, metadata={b'geo': canonical(geo), b'survey28': canonical(meta)})
    pq.write_table(table, path, row_group_size=2048, compression='zstd', write_page_checksum=True)
    return bbox


def build(source, work, *, parents=None, records=None):
    if records is not None and parents is None:
        raise ValueError('Partial builds must declare the expected parent of every ID')
    if not source.isidentifier():
        raise ValueError('Expected a source module name')
    adapter = import_module('ingest.sources.' + source)
    work.mkdir(parents=True, exist_ok=True)
    manifest = work / 'manifest.json'
    if manifest.exists():
        raise FileExistsError('Use a new workspace for each run; publish the existing manifest separately.')
    now = datetime.now(timezone.utc).isoformat()
    datasets = {}
    for record in adapter.build(work) if records is None else records:
        meta = dict(record)
        rows = list(meta.pop('rows'))
        validate(meta)
        key = meta['id']
        if key in datasets:
            raise ValueError(f'Repeated dataset: {key}')
        if bool(rows) != bool(meta['fields']) or (rows and not meta['license_url']):
            raise ValueError(f'Incomplete measurements or licensing: {key}')
        bbox = file = size = sha = None
        if rows:
            path = work / f'{key}.parquet'
            bbox = write_parquet(path, meta, rows)
            sha, size = digest(path), path.stat().st_size
            release = sha[:16]
            file = f'v1/{key}/{release}.parquet'
        else:
            release = hashlib.sha256(canonical(meta)).hexdigest()[:16]
        datasets[key] = dict(meta, release=release, retrieved=now, count=len(rows), bbox=bbox,
                             file=file, bytes=size, sha256=sha)
    if not datasets:
        raise ValueError(f'No datasets from {source}')
    root = Path(__file__).resolve().parent.parent
    recipe = [root / 'requirements.txt', *sorted((root / 'ingest').rglob('*.py'))]
    contents = {'source': source, 'adapter_sha256': digest(Path(adapter.__file__)),
                'recipe': {str(path.relative_to(root)): digest(path) for path in recipe},
                'datasets': list(datasets.values())}
    if parents is not None:
        if parents.keys() != datasets.keys():
            raise ValueError('Unexpected ID set for scheduled intake')
        contents['parents'] = parents
        for path in ('ops/watch.py', 'test/verify.py'):
            contents['recipe'][path] = digest(root / path)
    tmp = manifest.with_suffix('.tmp')
    tmp.write_bytes(canonical(contents))
    tmp.replace(manifest)
    print(f'{source}: {len(datasets):,} datasets; {sum(d["count"] for d in datasets.values()):,} cells')
    print(f'Manifest SHA-256: {digest(manifest)}')


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('source')
    args.add_argument('work', type=Path)
    options = args.parse_args()
    build(options.source, options.work.resolve())
