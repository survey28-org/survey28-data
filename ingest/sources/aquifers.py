"""GEUS groundwater-body geometry, not water supply or point abstraction data.

Reject changed terms, editions, feature IDs, ambiguous horizons and unknown
contact flags. Check clipping against the provider's full polygon areas. Keep
superposed model horizons separate and never sum them as unique land area.
"""
from collections import defaultdict
import hashlib
from pathlib import Path

import numpy as np
import pyogrio
import pyproj
import requests
import shapely

from ingest.sources.canada import _download, _json


_DOI = '10.22008/FK2/HHGESF'
_ROOT = 'https://dataverse.geus.dk/api/'
_FILE = 'grunddata_res.gpkg'
_SHA = 'b966cbe76dc857e2c8378f72bd7b4642d144b7dcecc735929ff606d8897417a4'
_TERMS = 'https://creativecommons.org/licenses/by-sa/4.0/'
_LAYER = 'dkm_gvf_vp3genbesog_kontakt'
_FIELDS = {
    'unit_code': ('GEUS model horizon (horizon). Not a depth in metres.', None),
    'formation': ('Published geological group for this horizon (geoForm).', None),
    'aquifers': ('Distinct magasinid features with positive area in this cell and horizon.', 'features'),
    'bodies': ('Different GVForekom identifiers represented in this cell and horizon.', 'bodies'),
    'mapped_km2': ('Area covered by this horizon, counting overlaps once.', 'km²'),
    'gross_km2': ('Sum of clipped feature areas, retaining any overlap.', 'km²'),
    'surface_link_km2': ('Union area of features carrying linkSWBody=Y. Not the contact area.', 'km²'),
    'ecosystem_link_km2': ('Union area of features carrying linkTerEco=Y. Not the contact area.', 'km²'),
}


def _source(work):
    with requests.Session() as session:
        meta = _json(session, _ROOT + 'datasets/:persistentId', persistentId='doi:' + _DOI)['data']
        version = meta['latestVersion']
        if (version['datasetPersistentId'] != 'doi:' + _DOI or version['versionState'] != 'RELEASED'
                or (version['versionNumber'], version['versionMinorNumber']) != (9, 0)
                or version['license']['name'] != 'CC BY-SA 4.0'
                or version['license']['uri'].replace('http:', 'https:').rstrip('/') != _TERMS.rstrip('/')):
            raise ValueError('Review GEUS edition and terms')
        item, = [f for f in version['files'] if f['dataFile']['filename'] == _FILE]
        if item['restricted'] or item['dataFile']['id'] != 110218:
            raise ValueError('Review GEUS file access')
        path = work / _FILE
        if path.exists():
            with path.open('rb') as stream:
                sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        else:
            sha = _download(session, _ROOT + 'access/datafile/110218', path)
        if sha != _SHA:
            raise ValueError('Unexpected GEUS groundwater package')
        return path, version['releaseTime'][:10]


def _rows(path):
    columns = ['magasinid', 'GVForekom', 'horizon', 'geoForm', 'Area_mag', 'linkSWBody', 'linkTerEco']
    data = pyogrio.read_dataframe(path, layer=_LAYER, columns=columns, use_arrow=True)
    shapes = data.geometry.to_numpy()
    area = shapely.area(shapes)
    if (data.crs.to_epsg() != 25832 or len(data) != 2259 or data[columns].isna().any().any()
            or not data.magasinid.is_unique or data.GVForekom.nunique() != 2049 or data.horizon.nunique() != 20
            or data.groupby('horizon').geoForm.nunique().max() != 1 or not shapely.is_valid(shapes).all()
            or not np.all(area > 0) or not np.allclose(area, data.Area_mag, rtol=0, atol=0.01)
            or not data[['linkSWBody', 'linkTerEco']].isin(['Y', 'N']).all().all()):
        raise ValueError('Review DK model horizons, completeness, flags and mapped area')

    # Clip in the native ETRS89 / UTM zone 32N plane. Densify meridians and
    # parallels with an identical binary step on both sides of shared edges.
    project = pyproj.Transformer.from_crs(4326, 25832, always_xy=True)
    xs, ys = np.meshgrid(np.arange(32, 61), np.arange(218, 232))
    west, south = xs.ravel()/4, ys.ravel()/4
    grid = shapely.segmentize(shapely.box(west, south, west+0.25, south+0.25), 1/256)
    grid = shapely.transform(grid, project.transform, interleaved=False)
    cells, features = shapely.STRtree(shapes).query(grid, predicate='intersects')
    pieces = shapely.intersection(grid[cells], shapes[features])
    sizes = shapely.area(pieces)
    if not np.allclose(np.bincount(features, weights=sizes, minlength=len(data)), area, rtol=1e-8, atol=0.01):
        raise ValueError('Aquifer clipping lost or duplicated support')
    groups = defaultdict(list)
    horizon = data.horizon.to_numpy()
    for i in np.flatnonzero(sizes > 0):
        groups[cells[i], horizon[features[i]]].append(i)
    surface = (data.linkSWBody == 'Y').to_numpy()
    ecosystem = (data.linkTerEco == 'Y').to_numpy()
    for (cell, code), indexes in groups.items():
        ids = features[indexes]
        shapes_in_cell = pieces[indexes]
        props = dict(unit_code=code, formation=data.geoForm.iat[ids[0]], aquifers=len(ids),
                     bodies=data.GVForekom.iloc[ids].nunique(), gross_km2=round(sizes[indexes].sum()/1e6, 6))
        for key, subset in [('mapped_km2', shapes_in_cell), ('surface_link_km2', shapes_in_cell[surface[ids]]),
                            ('ecosystem_link_km2', shapes_in_cell[ecosystem[ids]])]:
            props[key] = round(shapely.union_all(subset).area / 1e6, 6)
        x, y = west[cell], south[cell]
        yield dict(id=f'{int(x*4)}-{int(y*4)}-{code.lower().replace("_", "-")}',
                   west=x, south=y, east=x+0.25, north=y+0.25, properties=props)


def build(work: Path):
    path, published = _source(work)
    yield dict(id='doi-10-22008-fk2-hhgesf', title='Denmark: groundwater bodies by geological horizon',
               topic='Groundwater', region='Denmark', publisher='Geological Survey of Denmark and Greenland (GEUS)',
               description='Compare mapped aquifer extent and the footprints of aquifers linked to surface water '
                           'and terrestrial ecosystems across 20 DK model horizons and five geological groups.',
               source='https://doi.org/' + _DOI.lower(), published=published, license='CC BY-SA 4.0', license_url=_TERMS,
               methodology=(
                   'Adapted by Survey 28 from Troldborg, Lars, Supplementary basic data on Danish groundwater bodies, '
                   f'GEUS Dataverse, doi:{_DOI}, V9. Published date is the release of this edition. Derived data '
                   f'licensed under CC BY-SA 4.0. {_FILE}, layer {_LAYER}, SHA-256 {_SHA}. '
                   'Intersect 2,259 aquifer features in ETRS89 / UTM 32N with densified WGS84 0.25° cells. '
                   'Check the pieces against Area_mag per feature. Include positive polygon area only. Dissolve '
                   'by horizon within each cell, separately for each flag. Different horizons can overlap vertically; '
                   'a groundwater body can recur across cells and horizons. Link flags apply to the source features, '
                   'not the clipped location. Model extents do not establish water volume, quality, yield or access.'),
               fields={k: dict(description=d, unit=u) for k, (d, u) in _FIELDS.items()}, rows=_rows(path))
