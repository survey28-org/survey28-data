"""Alberta Geological Survey model surfaces, one release per licensed DIG.

DIG 2010-0036 is deliberately absent: its adjacent raster documentation
prohibits redistribution despite the newer open catalogue entry.
"""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from typing import NamedTuple
from xml.etree import ElementTree
from zipfile import ZipFile

import numpy as np
from pyproj import Transformer
import requests

from ingest.sources import catalog


_CANADA = catalog._Portal('Canada', 'https://open.canada.ca/data', '/en/dataset/', '')
_ALBERTA = 'https://open.alberta.ca'
_TERMS = _ALBERTA + '/licence'
_PUBLISHER = 'Alberta Energy Regulator/Alberta Geological Survey'
_PROJECT = Transformer.from_crs(3400, 4326, always_xy=True, allow_ballpark=False)
_STATS = {'min': 'Minimum', 'p10': '10th percentile', 'median': 'Median',
          'p90': '90th percentile', 'max': 'Maximum', 'mean': 'Arithmetic mean'}


class _Grid(NamedTuple):
    uid: str
    dig: str
    geo_id: str
    iso_sha: str
    zip_sha: str
    spacing: int
    valid: int
    sparse: int
    cells: int
    quantity: str
    description: str


_GRIDS = (
    _Grid('a0231a3d-b478-4a0b-99c8-f48a011b2906', '2016-0039', 'e7f7b37fe49041319a75f96f53a81bde',
          '282cab576d4bf999087fbca046076472ec9e62046db1fbff56ec389dbe9d88e5',
          '749cf27b007562749dcc3d81d0179aef42e84fd9b387bbc329ac618449b66e05',
          500, 2656179, 2, 1541, 'elevation',
          'Elevation of the bedrock surface, not depth below ground. AGS Map 602 combines published and '
          'new geological information, weighting observations by quality before interpolation.'),
    _Grid('48c46cf8-b69e-49fa-9c0c-570130a7249e', '2012-0021', '6174c82894ac4e969d45e41cb28de3aa',
          '491e30f0db782cc553ab924e1bd392c2c5c2dd45cae02772f159a910c4cf8a45',
          '13bd5970f7db130a620046356e15df70f0478340d1e9c4c566a0a685296caa77',
          1000, 19685, 1, 112, 'thickness',
          'Modelled thickness of the basal Haynes aquifer. AGS used sand content in 25 m slices parallel '
          'to the base of the Paskapoo Formation to delineate the sandstone body (AGS Bulletin 66).'),
    _Grid('acca2e03-3076-4cbc-9fb8-572fb23bef4e', '2012-0019', 'ed94f81fe5384ed0a403478a13b1940f',
          '456da6632881418de7f84f7047cbc5894b59167a7bb3d165224dc93c6ad9ac72',
          'dbd3a8e83af7d1f2765cbc674bd970ce2d283433b9cdd1a454f2860ede6cf727',
          500, 57896, 4, 110, 'thickness',
          'Approximate Sunchild aquifer thickness in the Paskapoo Formation. AGS subtracted the Lacombe '
          'Member surface from the Sunchild surface. Stacked sands need not be connected (AGS Bulletin 66).'),
    _Grid('ad58b1ab-5df7-4527-ba74-ccffec429d1a', '2012-0026', 'c57060a2c5104fc489a30ef5d089ddf7',
          '1b1f8738a89ec4a61cfcb278573898bd50008056c80a09fa1837ba626aad07da',
          '4e9183882d3ee5879cf3cd1e0bd6e3b91ba1ec6327d8bebb14ef01a13af93ceb',
          1000, 19475, 1, 112, 'elevation',
          'Elevation of the top of the Haynes aquifer, not a water level. AGS interpreted the upper '
          'surface of sandstone exceeding 55% sand in a model of 25 m Paskapoo slices (AGS Bulletin 66).'),
)


def _get(session, url, checksum=None):
    with session.get(url, timeout=(15, 90), allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200 or (checksum and sha256(response.content).hexdigest() != checksum):
            raise ValueError(f'Review AGS source edition: {url}')
        return response.content


def _package(session, root, uid, provider, licence, archive, xml):
    reply = json.loads(_get(session, f'{root}/api/3/action/package_show?id={uid}'))
    item = reply['result']
    org = item['organization']
    if (reply['success'] is not True or item['id'] != uid or item['state'] != 'active'
            or item['private'] is not False or org['state'] != 'active' or org['approval_status'] != 'approved'
            or org['name'] != provider or item['license_id'] != licence or item['license_url'] != _TERMS
            or item['license_title'] != 'Open Government Licence - Alberta'):
        raise ValueError(f'Review access or licence at {root} for {uid}')
    for label, url in (('ASCII GRID', archive), ('XML', xml)):
        resource, = (r for r in item['resources'] if r['format'].upper() == label)
        if (resource['url'] != url or resource['package_id'] != uid or resource['state'] != 'active'
                or resource.get('access_level', 'open') != 'open'
                or (root == _CANADA.root and resource['resource_type'] != 'dataset')):
            raise ValueError(f'Review {label} link at {root} for {uid}')
    return item


def _citation(session, grid, archive, xml):
    federal = _package(session, _CANADA.root, grid.uid, 'ab', 'ab-ogla', archive, xml)
    provincial = _package(session, _ALBERTA, grid.uid, 'albertaenergyregulator', 'OGLA', archive, xml)
    record = catalog._package(_CANADA, federal)
    # Pin GeoDiscover's complete ISO record, including the AER/AGS attribution,
    # methods and EPSG code. Sunchild's older FGDC datum is only 'User Defined'.
    iso = ElementTree.fromstring(_get(session, xml, grid.iso_sha))
    info = iso.find('./{*}identificationInfo/*')
    cite = info.find('./{*}citation/*')
    abstract = ' '.join(info.findtext('./{*}abstract/*').split())
    if (not record or federal['status'] != 'ongoing' or provincial['type'] != 'opendata'
            or provincial['isopen'] is not True or provincial['sensitivity'] != 'unrestricted'
            or not record['title'] == provincial['title'] == cite.findtext('./{*}title/*')
            or not record['published'] == provincial['date_issued'] == cite.findtext('./{*}date/*/{*}date/*')
            or federal['notes_translated']['en'] != abstract or ' '.join(provincial['notes'].split()) != abstract
            or iso.findtext('.//{*}referenceSystemInfo//{*}code/*') != 'EPSG:3400'
            or iso.findtext('.//{*}distributionInfo//{*}linkage/*') != archive):
        raise ValueError(f'Review Alberta publisher metadata for DIG {grid.dig}')
    return record


def _read(data, grid):
    with ZipFile(BytesIO(data)) as package:
        name, = (n for n in package.namelist() if n.endswith('.asc'))
        sidecar, = (n for n in package.namelist() if n.lower() == name + '.xml')
        meta = ElementTree.fromstring(package.read(sidecar))
        authors = '; '.join(e.text for e in meta.findall('./idinfo/citation/citeinfo/origin'))
        units = meta.findtext('.//eaover')
        if (meta.findtext('.//issue') != 'DIG ' + grid.dig or meta.findtext('.//accconst') != 'Public'
                or grid.quantity not in units or (grid.quantity == 'thickness' and 'in metres' not in units)
                or (grid.quantity == 'elevation' and (meta.findtext('.//altunits') != 'metres'
                    or meta.findtext('.//altdatum') != 'Canadian Geodetic Vertical Datum of 1928'))):
            raise ValueError(f'Review grid meaning or vertical reference: {name}')
        with package.open(name) as stream:
            header = dict(stream.readline().split() for _ in range(6))
            shape = int(header[b'nrows']), int(header[b'ncols'])
            if (shape != (int(meta.findtext('.//rowcount')), int(meta.findtext('.//colcount')))
                    or float(header[b'cellsize']) != grid.spacing or int(header[b'NODATA_value']) != -9999):
                raise ValueError(f'Review grid dimensions, spacing or mask: {name}')
            surface = np.loadtxt(stream)
    row, col = np.nonzero(surface != -9999)
    values = surface[row, col]
    if (surface.shape != shape or len(values) != grid.valid or not np.isfinite(values).all() or values.min() <= 0):
        raise ValueError(f'Unexpected grid values or coverage: {name}')
    # ESRI ASCII rows run north to south; the header gives the southwest corner.
    x = (col + 0.5) * grid.spacing + float(header[b'xllcorner'])
    y = (shape[0] - row - 0.5) * grid.spacing + float(header[b'yllcorner'])
    return name, authors, values, x, y


def _cells(grid, values, x, y):
    lon, lat = _PROJECT.transform(x, y, inplace=True, errcheck=True)
    if not (-120.01 <= lon.min() <= lon.max() <= -109.99 and 48.99 <= lat.min() <= lat.max() <= 60.01):
        raise ValueError(f'Unexpected Alberta extent: DIG {grid.dig}')
    # Within Alberta a quarter-degree latitude index fits in the low byte.
    keys = np.floor(lon * 4).astype(np.int32) * 256 + np.floor(lat * 4).astype(np.int32)
    order = keys.argsort(kind='stable')
    keys = keys[order]
    rows = []
    start = 0
    for stop in np.append(np.flatnonzero(np.diff(keys)) + 1, len(keys)):
        count = int(stop - start)
        if count >= 5:
            ix, iy = divmod(int(keys[start]), 256)
            sample = values[order[start:stop]]
            stats = np.quantile(sample, [0, 0.1, 0.5, 0.9, 1], overwrite_input=True)
            props = {f'{grid.quantity}_{k}': round(float(v), 2)
                     for k, v in zip(_STATS, (*stats, sample.mean()), strict=True)}
            rows.append(dict(id=f'q{-ix}-{iy}', west=ix/4, south=iy/4, east=(ix+1)/4, north=(iy+1)/4,
                             properties=dict(pixels=count, **props)))
        start = stop
    if len(rows) != grid.cells or sum(r['properties']['pixels'] for r in rows) != grid.valid - grid.sparse:
        raise ValueError(f'Changed regional coverage: DIG {grid.dig}')
    return rows


def build(work: Path):
    with requests.Session() as session:
        session.headers['User-Agent'] = 'Survey28/1.0 (+https://survey28.org)'
        text = catalog._plain(_get(session, _TERMS).decode('utf-8'))
        terms = text[text.index('You are encouraged'):text.index('Quick links')].strip()
        if sha256(terms.encode()).hexdigest() != '7e6647ed19ef25c8c998132745c145dfadafe58d90ea72bb681c6c3c2aa8094d':
            raise ValueError('Review Open Government Licence – Alberta version 2.2')
        for grid in _GRIDS:
            archive = f"https://static.ags.aer.ca/files/document/DIG/DIG_{grid.dig.replace('-', '_')}.zip"
            xml = f'https://geodiscover.alberta.ca/geoportal/rest/metadata/item/{grid.geo_id}/xml'
            record = _citation(session, grid, archive, xml)
            name, authors, values, x, y = _read(_get(session, archive, grid.zip_sha), grid)
            rows = _cells(grid, values, x, y)
            del values, x, y
            quantity = 'elevation (Canadian Geodetic Vertical Datum of 1928)' if grid.quantity == 'elevation' else 'thickness'
            fields = {f'{grid.quantity}_{k}': dict(description=f'{stat} of modelled {quantity}.', unit='m')
                      for k, stat in _STATS.items()}
            fields['pixels'] = dict(description='Valid native grid centres in this cell, not field observations.',
                                    unit='pixels')
            yield dict(record, publisher=_PUBLISHER, region='Alberta, Canada', description=grid.description,
                       fields=fields, rows=rows, methodology=(
                           'Contains information licensed under the Open Government Licence – Alberta. '
                           f'Source: {_PUBLISHER}, DIG {grid.dig}. Originators: {authors}. '
                           f'{archive} (SHA-256 {grid.zip_sha}), {name}. GeoDiscover: {xml}. '
                           f'Survey 28 transforms {grid.spacing} m grid centres from NAD83 / Alberta 10-TM '
                           '(Forest), EPSG:3400, to WGS84. Floor to 0.25° bins; edge bins can extend outside Alberta. '
                           f'Exclude -9999; of {grid.valid:,} valid pixels omit {grid.sparse} in bins with fewer '
                           'than five. Equal pixel weights, linear percentiles, rounded to 0.01 m for reporting, '
                           'not accuracy. Variation describes the model, not uncertainty. Regional context only; '
                           'not site conditions, groundwater availability or yield.'))
