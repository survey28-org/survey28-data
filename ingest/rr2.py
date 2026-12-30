"""Licensed Geoscience Australia survey files at the National Computational Infrastructure."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import threading

import numpy as np
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from ingest.release import digest

ORIGIN = 'https://thredds.nci.org.au/thredds'
PUBLISHER = 'Commonwealth of Australia (Geoscience Australia)'
LICENCE = 'Creative Commons Attribution 4.0 International'
TERMS = 'https://creativecommons.org/licenses/by/4.0/'


def client():
    session = requests.Session()
    session.headers['User-Agent'] = 'Survey28/1.0 (+https://survey28.org)'
    session.mount('https://', HTTPAdapter(max_retries=Retry(
        total=3, backoff_factor=1, status_forcelist=(429, 502, 503, 504))))
    return session


def _fetch(cache, urls):
    """Pipeline four connections into a run-local cache. Fail on missing or incomplete files."""
    cache.mkdir(exist_ok=True)
    local = threading.local()

    def fetch(item):
        name, url = item
        output = cache / name
        if not output.exists():
            if not hasattr(local, 'session'):
                local.session = client()
            temp = output.with_suffix('.part')
            # urllib3 retries response headers. A dropped stream after the
            # headers needs a fresh body; never append to the failed transfer.
            for attempt in range(2):
                try:
                    with local.session.get(url, stream=True, timeout=(15, 120)) as response:
                        response.raise_for_status()
                        with temp.open('wb') as f:
                            for block in response.iter_content(1024 * 1024):
                                f.write(block)
                    temp.replace(output)
                    break
                except (requests.ConnectionError, requests.exceptions.ChunkedEncodingError):
                    if attempt:
                        raise
        return output

    with ThreadPoolExecutor(max_workers=4) as pool:
        yield from pool.map(fetch, urls)


def download(work, paths, edition):
    # Verify the pinned inventory before passing any file to HDF5, including
    # when resuming a run with a populated cache.
    urls = [(Path(path).name, f'{ORIGIN}/fileServer/rr2/{path}') for path in paths]
    if len({name for name, _ in urls}) != len(urls):
        raise ValueError('Duplicate survey filename')
    files = [(p, digest(p)) for p in _fetch(work / 'cache', urls)]
    inventory = ''.join(f'{p.name}:{sha}\n' for p, sha in sorted(files))
    if hashlib.sha256(inventory.encode()).hexdigest() != edition:
        raise ValueError('NCI survey archive differs from the reviewed edition')
    return files


def records(work, uuids):
    base = 'https://ecat.ga.gov.au/geonetwork/srv/api/records'
    return _fetch(work / 'credits', ((uid + '.xml', f'{base}/{uid}/formatters/xml') for uid in uuids))


def attr(group, name):
    value = group.attrs[name]
    # NetCDF can encode a scalar attribute as a one-element numeric vector.
    if isinstance(value, np.ndarray):
        value = value.item()
    return value.decode().strip() if isinstance(value, bytes) else str(value).strip()


def cell(x, y, properties):
    return {'id': f'{x}-{abs(y)}', 'west': x / 4, 'south': y / 4,
            'east': (x + 1) / 4, 'north': (y + 1) / 4, 'properties': properties}
