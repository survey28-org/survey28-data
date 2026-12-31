"""One AAFC drainage comparison, not separate surveys for each map scale."""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

import numpy as np
import pandas as pd
import pyogrio
import pyproj
import requests
import shapely

from ingest.sources.canada import _CANADA, _LICENCES, _download, _json
from ingest.sources.catalog import _plain


_PUBLISHER = 'Agriculture and Agri-Food Canada'
_DATE = '2013-04-05'
_LICENCE, _TERMS = _LICENCES['ca-ogl-lgo']
_ROOT = 'https://agriculture.canada.ca/atlas/data_donnees/watersheds2013/'
_SPEC = (_ROOT + 'supportdocument_documentdesupport/en/'
         'ISO_19131_AAFC_Watersheds_Project_2013_Data_Product_Specification.pdf')
_SPEC_SHA = 'ea4ba8b217cd8d62ba8f498dac69b87d76bac65020dc738ce2080d0fb14bcc23'


class _Map(NamedTuple):
    uid: str
    resource: str
    layer: str
    sha: str


_GROSS = _Map('7220bfbb-8d36-441d-97a2-5155cf9ab505', '0c4258c9-6edc-4be1-ba5e-f2c21e24f081',
              'HYD_AAFC_INCRML_GROSS_DRAIN', '011ec33a3c7de9799400ad049d58b96caa1e5a2cda0f28dc67414aa5241f0b69')
_EFFECTIVE = _Map('b8d8003f-f252-4c93-a5ba-883137d5dcaa', '84b5e740-a0a9-4287-962d-7e95dcf5591e',
                  'HYD_AAFC_INCRML_EFF_DRAIN', '8da48f9a86d12888b6f2b778eeb7ae643fa9881022afdaf4f5085709ad480bb5')
# These are independent checks on the aggregation, not additional observations.
_CONTROLS = {
    'SUBBASIN_CODE': (51, _Map('9d44201c-8a12-41b0-b677-ac42955d5fc9', '3f3d9c41-ed96-4a8b-8958-b0c4cbeccf3b',
                              'HYD_AAFC_SUB_BASIN', '5c72fc14ac1ece968ac0ec38dd5c7bcfa6d105230bad0b0e3b20b06e848c2c51')),
    'MAJOR_BASIN_NAME': (23, _Map('27c70cf8-2ad2-4c69-a529-90f91561b741', 'b88fd786-e111-409c-b9f1-1e0cbda63592',
                                 'HYD_AAFC_MAJOR_BASIN', '39ffa0197bc7022c4e28b67b21db199a47c4ec21b5acd7b48d7541d714f9ef0f')),
    'MAJOR_SYSTEM_NAME': (3, _Map('63a40754-28a0-4fdc-8e6e-c56854e16dec', '482c0235-b55b-4e25-9e0f-6eeb9a322a5e',
                                 'HYD_AAFC_MAJ_DRAINAGE_SYS', '3b6318b2b14d23943d9f2fb7930604468b18294b3c3c3eee2cead7ddf8e45c25')),
}
_ID = 'UNIQUE_STATION_ID'
_KM2 = ['INCR_GROSS_SQKM_AREA', 'INCR_EFFECTIVE_SQKM_AREA']
_FIELDS = {
    'subbasin': ('AAFC sub-basin code, Standard Drainage Area Classification 2003.', None),
    'major_basin': ('Major river or lake basin assigned by AAFC.', None),
    'drainage_system': ('Receiving water of the major drainage system.', None),
    'gross_km2': ('Mapped incremental drainage area in this cell and basin combination.', 'km²'),
    'effective_km2': ('Part of gross area expected to supply surface runoff under average conditions.', 'km²'),
    'non_contributing_km2': ('Gross less effective area, not a permanent absence of runoff.', 'km²'),
    'effective_pct': ('Effective area as a share of this row’s gross drainage area.', '%'),
    'cell_pct': ('Gross area of this basin combination as a share of the entire cell.', '%'),
}


def _rights(session):
    # Pin the operative licence text, excluding the portal's navigation and alerts.
    with session.get(_TERMS, timeout=(15, 60)) as response:
        response.raise_for_status()
        text = _plain(response.content.decode('utf-8'))
    body = text.partition('Using Information under this licence')[2]
    terms = body.partition('Open Government Licence Consultation Report')[0].strip()
    if hashlib.sha256(terms.encode()).hexdigest() != 'a75092ee78b38e0649a9cb7c6f4f1572271f8439ec5a972bd38baaa755a85423':
        raise ValueError('Review Open Government Licence – Canada terms')


def _read(session, root, product, columns, count, repairs=0):
    result = _json(session, f'{_CANADA}/api/3/action/package_show', id=product.uid)
    item = result['result']
    org = item['organization']
    url = f'{_ROOT}data_donnees/fgdb/{product.layer}_FGDB.zip'
    active = [r for r in item['resources'] if r['state'] == 'active' and r['package_id'] == product.uid]
    if (result['success'] is not True or item['id'] != product.uid or item['state'] != 'active'
            or item['status'] != 'completed' or item['type'] != 'dataset' or item['private'] is not False
            or org['name'] != 'aafc-aac' or org['state'] != 'active' or org['approval_status'] != 'approved'
            or item['parent_id'] != 'c20d97e7-60d8-4df8-8611-4d499a796493' or item['portal_release_date'] != _DATE
            or item['restrictions'] != 'unrestricted' or item['license_id'] != 'ca-ogl-lgo'
            or item['license_title'] != 'Open Government Licence - Canada' or item['license_url'] != _TERMS
            or not any(r['url'] == _SPEC and r['resource_type'] == 'guide' for r in active)
            or not any(r['id'] == product.resource and r['url'] == url and r['format'] == 'FGDB/GDB'
                       and r['resource_type'] == 'dataset' for r in active)):
        raise ValueError(f'Review AAFC rights, edition or distribution: {product.uid}')
    path = root / f'{product.layer}.zip'
    if _download(session, url, path) != product.sha:
        raise ValueError(f'Changed AAFC drainage archive: {product.layer}')
    frame = pyogrio.read_dataframe(f'/vsizip/{path}/{product.layer}.gdb', layer=product.layer,
                                   columns=[*columns, 'Shape_Area'], use_arrow=True)
    if frame.crs.to_epsg() != 3857 or len(frame) != count or frame.isna().any().any():
        raise ValueError(f'Incomplete AAFC polygons or unexpected CRS: {product.layer}')
    # The incremental files have three self-touching rings. Require the repair
    # to preserve each published Web Mercator shape area, never used as ground area.
    bad = ~frame.geometry.is_valid
    if bad.sum() != repairs:
        raise ValueError(f'Review AAFC ring topology: {product.layer}')
    if repairs:
        frame.loc[bad, 'geometry'] = shapely.make_valid(frame.geometry[bad].array, method='structure', keep_collapsed=False)
    if not np.allclose(frame.geometry.area, frame.Shape_Area, rtol=0, atol=1):
        raise ValueError(f'AAFC geometry area mismatch: {product.layer}')
    frame.to_crs(6933, inplace=True)
    return frame


def _clip(frame, field, grid, groups, n):
    shapes = frame.geometry.to_numpy()
    area = shapely.area(shapes)
    if (not np.all(area > 0) or not shapely.is_valid(shapes).all() or not shapely.coverage_is_valid(shapes)
            or not np.allclose(area / 1e6, frame[field], rtol=0.0005, atol=0)):
        raise ValueError(f'Invalid incremental coverage or km² discrepancy: {field}')
    # Both CRSs are cylindrical: parallels and meridians stay axis-aligned.
    # Only use areas from the fast rectangle clip, not its output geometries.
    tree = shapely.STRtree(shapes)
    support = np.zeros(len(frame))
    totals = np.zeros((len(grid), n))
    for i, cell in enumerate(grid):
        hits = tree.query(cell)
        if not len(hits):
            continue
        pieces = shapely.area(shapely.clip_by_rect(shapes[hits], *cell.bounds))
        support[hits] += pieces
        totals[i] = np.bincount(groups[hits], weights=pieces, minlength=n)
    if (not np.allclose(support, area, rtol=0, atol=0.01)
            or np.any(totals.sum(axis=1) > shapely.area(grid) + 0.01)):
        raise ValueError(f'AAFC cell clipping lost or duplicated support: {field}')
    return totals


def _measure(session, root, grid):
    gross = _read(session, root, _GROSS, [_ID, *_KM2, 'PRIMACY_GAUGE_IND', *_CONTROLS], 3118, 1)
    gross.set_index(_ID, verify_integrity=True, inplace=True)
    references = gross[_KM2]
    if not gross.PRIMACY_GAUGE_IND.eq(1).all() or (gross[_KM2[0]] < gross[_KM2[1]]).any():
        raise ValueError('Review primary incremental drainage areas')
    groups, labels = pd.MultiIndex.from_frame(gross[list(_CONTROLS)]).factorize(sort=True)
    labels.names = list(_CONTROLS)
    mapped = _clip(gross, _KM2[0], grid, groups, len(labels))
    del gross

    # Sub-basins and named major basins cross-cut. Check each classification
    # separately, without assigning a whole sub-basin to its largest overlap.
    by_label = pd.Series(mapped.sum(axis=0), index=labels)
    for field, (count, product) in _CONTROLS.items():
        check = _read(session, root, product, [field], count).set_index(field, verify_integrity=True)
        totals = by_label.groupby(level=field).sum()
        if len(totals) != count or not np.allclose(totals.reindex(check.index), check.geometry.area, rtol=0, atol=2):
            raise ValueError(f'Incomplete or inconsistent AAFC area by {field}')

    effective = _read(session, root, _EFFECTIVE, [_ID, *_KM2], 3118, 2).set_index(_ID, verify_integrity=True)
    effective = effective.reindex(references.index)
    if not effective[_KM2].equals(references):
        raise ValueError('AAFC gross and effective drainage features do not match')
    active = _clip(effective, _KM2[1], grid, groups, len(labels))
    if np.any(active > mapped + 1) or np.any((active > 0) & (mapped == 0)):
        raise ValueError('AAFC effective drainage exceeds gross support')
    return labels, mapped, active


def _rows(west, south, cell_area, labels, mapped, active):
    for i, j in zip(*np.nonzero(mapped)):
        code, basin, system = labels[j]
        gross = mapped[i, j]
        # Independently exported outlines can disagree by less than a square metre.
        effective = gross if abs(gross - active[i, j]) <= 1 else active[i, j]
        props = dict(subbasin=code, major_basin=basin, drainage_system=system,
                     gross_km2=round(gross) / 1e6, effective_km2=round(effective) / 1e6,
                     non_contributing_km2=(round(gross) - round(effective)) / 1e6,
                     effective_pct=round(100 * effective / gross, 6), cell_pct=round(100 * gross / cell_area[i], 6))
        x, y = west[i], south[i]
        yield dict(id=f'{-int(4*x)}w-{int(4*y)}n-{code}-{basin}'.lower().replace(' ', '-'),
                   west=x, south=y, east=x + 0.25, north=y + 0.25, properties=props)


def build(work: Path):
    # Cover the transboundary project polygons, not the narrower catalogue box.
    x, y = np.meshgrid(np.arange(-129, -88, 0.25), np.arange(45, 63, 0.25))
    west, south = x.ravel(), y.ravel()
    project = pyproj.Transformer.from_crs(4326, 6933, always_xy=True)
    grid = shapely.transform(shapely.box(west, south, west + 0.25, south + 0.25), project.transform, interleaved=False)
    with requests.Session() as session, TemporaryDirectory(dir=work) as tmp:
        session.max_redirects = 0
        root = Path(tmp).resolve()
        _rights(session)
        if _download(session, _SPEC, root / 'spec.pdf') != _SPEC_SHA:
            raise ValueError('Review revised AAFC Watersheds Project data product specification')
        labels, mapped, active = _measure(session, root, grid)
    controls = ', '.join(f'{_CANADA}/en/dataset/{product.uid}' for _, product in _CONTROLS.values())
    yield dict(id=f'ckan-{_EFFECTIVE.uid}', source=f'{_CANADA}/en/dataset/{_EFFECTIVE.uid}',
               title='Canadian Prairie watersheds: effective and gross drainage area, 2013',
               topic='Hydrology', region='Canada', publisher=_PUBLISHER, published=_DATE,
               license=_LICENCE, license_url=_TERMS,
               description='Compare the area expected to contribute to average surface runoff with the full mapped '
                           'drainage area across the Prairie Provinces and adjoining parts of Canada and the US. '
                           'Filter by sub-basin, major basin or receiving water.',
               methodology=(
                   f'Contains information licensed under the Open Government Licence – Canada. Survey 28 adaptation of '
                   f'{_PUBLISHER}, Watersheds Project 2013 (ISO 19131 specification Rev A). Pair {_EFFECTIVE.layer} '
                   f'with {_GROSS.layer} ({_CANADA}/en/dataset/{_GROSS.uid}) on all 3,118 primary drainage identifiers. '
                   'Incremental polygons exclude upstream catchments. Repair three self-touching rings, transform '
                   'Web Mercator polygons to equal-area EPSG:6933 and check areas against AAFC km² within 0.05%. '
                   'Intersect both maps with 0.25° WGS84 cells. Sum by the joint basin labels of the gross polygons. '
                   'Check gross totals against all 51 sub-basins, 23 major basins and three drainage systems '
                   f'({controls}). These are classifications of the same project, not independent surveys. '
                   'Include positive gross support even where no effective polygon intersects. Treat differences '
                   'within 1 m² as equal and round areas to the nearest m². For regional shares, divide summed '
                   'effective by summed gross area. These are mapped drainage areas, not measured discharge or flood risk.'),
               fields={k: dict(description=d, unit=u) for k, (d, u) in _FIELDS.items()},
               rows=_rows(west, south, shapely.area(grid), labels, mapped, active))
