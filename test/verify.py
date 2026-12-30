"""Check every live GeoParquet on remote compute with bounded parallel readers."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json

import geopandas as gpd
import pyarrow.compute as pc
import pyarrow.parquet as pq
import requests
import shapely

BASE = 'https://api.survey28.org/v1'


def verify(client, dataset):
    key = dataset['id']
    version = dataset['release']
    url = f'https://data.survey28.org/v1/{key}/{version}.parquet'
    assert dataset['download'] == url
    response = client.get(url, timeout=90, allow_redirects=False)
    response.raise_for_status()
    content = response.content
    assert len(content) == dataset['bytes']
    assert hashlib.sha256(content).hexdigest() == dataset['sha256']
    parquet = pq.ParquetFile(io.BytesIO(content), page_checksum_verification=True)
    assert parquet.metadata.num_rows == dataset['count']
    metadata = json.loads(parquet.metadata.metadata[b'survey28'])
    geo = json.loads(parquet.metadata.metadata[b'geo'])
    assert all(dataset[k] == v for k, v in metadata.items())
    assert geo['columns']['geometry']['bbox'] == dataset['bbox']
    table = parquet.read()
    ids = table['id']
    assert pc.count_distinct(ids).as_py() == len(table)
    shapes = shapely.from_wkb(table['geometry'].to_numpy())
    assert shapely.is_valid(shapes).all()
    assert shapely.total_bounds(shapes).tolist() == dataset['bbox']
    boxes = shapely.bounds(shapes)
    # Exercise spatial pushdown in a second reader, including the GeoParquet
    # covering struct (the four scalar columns should remain available).
    filtered = gpd.read_parquet(io.BytesIO(content), bbox=tuple(boxes[0]))
    assert set(['west', 'south', 'east', 'north']).issubset(filtered.columns)
    assert set(filtered.id) == set(ids.to_numpy()[shapely.intersects(shapes, shapes[0])])
    for i, field in enumerate(['west', 'south', 'east', 'north']):
        assert (boxes[:, i] == table[field].to_numpy()).all()
    sample = client.get(BASE + '/observations', params={
        'dataset': key, 'release': version, 'limit': 3
    }, timeout=20)
    sample.raise_for_status()
    records = sample.json()['data']
    assert len(records) == min(3, dataset['count'])
    for record in records:
        row = table.slice(pc.index(ids, record['id']).as_py(), 1).to_pylist()[0]
        assert record['properties'] == {name: row[name] for name in dataset['fields']}
        assert record['bbox'] == [row[name] for name in ('west', 'south', 'east', 'north')]


def check_group(group):
    with requests.Session() as client:
        client.headers['Cache-Control'] = 'no-store'
        for dataset in group:
            try:
                verify(client, dataset)
            except Exception as error:
                error.add_note(f"Dataset {dataset['id']} release {dataset['release']}")
                raise


if __name__ == '__main__':
    if not __debug__:
        raise RuntimeError('Run verification with assertions enabled')
    with requests.Session() as client:
        client.headers['Cache-Control'] = 'no-store'
        url = BASE + '/datasets?indexed=true&limit=200'
        files = total = 0
        last_id = ''
        with ThreadPoolExecutor(max_workers=5) as workers:
            while url:
                response = client.get(url, timeout=30)
                response.raise_for_status()
                page = response.json()
                datasets = page['data']
                for dataset in datasets:
                    assert dataset['id'] > last_id
                    last_id = dataset['id']
                    total += dataset['count']
                list(workers.map(check_group, (datasets[i::5] for i in range(5))))
                files += len(datasets)
                print(f'{files:,} files · {total:,} observations · verified SHA-256, metadata, geometry and API samples', flush=True)
                url = page['next']
        facets = client.get(BASE + '/facets', timeout=30)
        facets.raise_for_status()
        assert files == facets.json()['indexed'] and total > 0
