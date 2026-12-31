"""Regional distributions of NRCan's 2026 national models, not field measurements."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

import numpy as np
import pyogrio
import requests

from ingest.sources import catalog
from ingest.sources.canada import _CANADA, _LICENCES, _download, _json
from ingest.sources.drainage import _rights


_PORTAL = catalog._Portal('Canada', _CANADA, '/en/dataset/', '')
_ROOT = 'https://ftp.maps.canada.ca/pub/nrcan_rncan/Geology_Geologie/critical_mineral-mineraux_critiques/'
_PAPER = 'https://doi.org/10.1007/s11053-026-10699-8'
_FEATURES = 364064
_FIELDS = {
    'model_cells': dict(description='Distinct published model cell centres, not occurrences or samples.', unit='cells'),
    'score_p25': dict(description='Lower quartile of the published prospectivity scores.', unit='unitless'),
    'score_median': dict(description='Median of the published prospectivity scores.', unit='unitless'),
    'score_p75': dict(description='Upper quartile of the published prospectivity scores.', unit='unitless'),
}


class _Model(NamedTuple):
    uid: str
    subject: str
    layer: str
    resource: str
    archive: str
    zip_sha: str
    notes_sha: str
    bins: int
    sparse: int


_MODELS = (
    _Model('2b2a4b5f-46bf-b535-bb97-e849f879c21f', 'magmatic nickel', 'magmatic_nickel',
           '1fefbfd7-6db9-4fd5-bbeb-aada1bcc6984',
           'magmatic_nickel-nickel_magmatique/magmatic_nickel_data-donnees_nickel_magmatique.zip',
           '41c61c23fef80a3b5fbdfc3a3975b0a7e459545949cbc0ea3e26517326cd9e61',
           '5f919937bc3910ba5ec5e56a3ed1208cb937d6d6d2bc90c37617a96275d6564e', 3118, 826),
    _Model('b9c088d0-d514-bca5-afff-89d246b4913e', 'flake graphite', 'graphite',
           'b710c1ca-c8e9-493d-95b5-d0f037170738',
           'flake_graphite-graphite_paillettes/graphite_data-donnees_graphite.zip',
           'ec170e08a5156d9176af73838626c01cad79227cce0da528f97cffb258181cc3',
           'ffd790b860989cc05cd93250fe3e82e5adda8cda0c81166d1e29d4125d8ec952', 2705, 716),
    _Model('a80d8df7-0f44-c350-ed6d-005eb00b6b1e', 'Mississippi Valley-type lead-zinc', 'lead_zinc',
           '25254bf1-7429-48c9-a469-5208ebb26166',
           'mvt_lead_zinc-plomb_zinc_vtm/lead_zinc_data-donnees_plomb_zinc.zip',
           '0063a91ff192a2a058f445cc5dc048159569a24544d993576544f2dcda3207a0',
           '24a8d33430221dda7ba430e258a6da2673130f77ca306318a3d0c078e8a0d70b', 3095, 1064),
)


def _citation(session, model):
    response = _json(session, f'{_CANADA}/api/3/action/package_show', id=model.uid)
    item = response['result']
    record = catalog._package(_PORTAL, item)
    org = item['organization']
    if (response['success'] is not True or not record or item['id'] != model.uid or item['private'] is not False
            or item['status'] != 'completed' or item['jurisdiction'] != 'federal' or item['association_type']
            or org['name'] != 'nrcan-rncan' or org['state'] != 'active' or org['approval_status'] != 'approved'
            or record['publisher'] != 'Natural Resources Canada' or item['org_section']['en'] != 'Geological Survey of Canada'
            or item['creator'] != 'Julie Bourdeau' or record['published'] != '2026-08-01'
            or record['title'] != f'Updated {model.subject} national prospectivity'
            or item['license_id'] != 'ca-ogl-lgo' or item['license_title'] != 'Open Government Licence - Canada'
            or (record['license'], record['license_url']) != _LICENCES['ca-ogl-lgo']
            or item['notes'] != item['notes_translated']['en'] or sha256(item['notes'].encode()).hexdigest() != model.notes_sha):
        raise ValueError(f'Review NRCan edition, method or rights: {model.uid}')
    resources = [r for r in item['resources'] if r['language'] == ['en'] and r['state'] == 'active'
                 and r['package_id'] == model.uid]
    data, = (r for r in resources if r['format'] == 'GPKG' and r['resource_type'] == 'dataset')
    if (data['id'] != model.resource or data['url'] != _ROOT + model.archive
            or not any(r['resource_type'] == 'guide' and r['url'] == _PAPER for r in resources)):
        raise ValueError(f'Review NRCan distribution or publication: {model.uid}')
    return record


def _read(session, model, work):
    with TemporaryDirectory(dir=work) as tmp:
        path = Path(tmp) / 'model.zip'
        if _download(session, _ROOT + model.archive, path) != model.zip_sha:
            raise ValueError(f'Changed NRCan archive: {model.layer}')
        grid = f'/vsizip/{path.resolve()}/{model.layer}.gpkg'
        info = pyogrio.read_info(grid, layer=model.layer)
        if (info['driver'] != 'GPKG' or info['crs'] != 'EPSG:3978' or info['geometry_type'] != 'MultiPolygon'
                or info['fid_column'] != 'fid' or info['features'] != _FEATURES
                or list(info['fields']) != ['latitude', 'longitude', model.layer]
                or list(info['dtypes']) != ['float64'] * 3):
            raise ValueError(f'Review model schema: {model.layer}')
        # In these pinned files every WGS84 centre falls inside its corresponding
        # EPSG:3978 polygon. Use the supplied centres, not reprojected centroids.
        frame = pyogrio.read_dataframe(grid, layer=model.layer, read_geometry=False, fid_as_index=True, use_arrow=True)
    if (len(frame) != _FEATURES or not frame.index.is_unique or frame.duplicated(['latitude', 'longitude']).any()
            or not frame.longitude.between(-142, -52).all() or not frame.latitude.between(41, 84).all()
            or not frame[model.layer].between(0, 1 + 1e-14).all()):
        raise ValueError(f'Invalid model support or scores: {model.layer}')
    return frame


def _cells(frame, model):
    x = np.floor(frame.longitude.to_numpy() * 2).astype(np.int16)
    y = np.floor(frame.latitude.to_numpy() * 2).astype(np.int16)
    groups = frame[model.layer].groupby([x, y])
    stats = groups.quantile([0.25, 0.5, 0.75], interpolation='linear').unstack()
    stats['model_cells'] = groups.size()
    kept = stats[stats.model_cells >= 5]
    if len(kept) != model.bins or kept.model_cells.sum() != _FEATURES - model.sparse:
        raise ValueError(f'Changed regional coverage: {model.layer}')
    return [dict(id=f'w{-ix}-n{iy}', west=ix / 2, south=iy / 2, east=(ix + 1) / 2, north=(iy + 1) / 2,
                 properties=dict(model_cells=count, score_p25=round(low, 6), score_median=round(middle, 6),
                                 score_p75=round(high, 6)))
            for (ix, iy), low, middle, high, count in kept.itertuples(name=None)]


def build(work: Path):
    with requests.Session() as session:
        session.headers.update({'User-Agent': 'Survey28/1.0 (+https://survey28.org)', 'Connection': 'close'})
        _rights(session)
        for model in _MODELS:
            record = _citation(session, model)
            frame = _read(session, model, work)
            rows = _cells(frame, model)
            minimum = frame[model.layer].min()
            del frame
            caveat = ('The nickel catalogue abstract mentions graphite training data, unlike the linked study. '
                      'The model name follows the published layer and study; training labels were not verified. '
                      if model.layer == 'magmatic_nickel' else '')
            yield dict(record, fields=_FIELDS, rows=rows, description=(
                f'Regional distributions of modelled {model.subject} prospectivity in Canada. '
                'Only the published subset of the model grid is represented. These are relative scores, '
                'not measurements, calibrated discovery probabilities, grades or resource estimates.'), methodology=(
                'Contains information licensed under the Open Government Licence – Canada. '
                f'Julie Bourdeau, Geological Survey of Canada, Natural Resources Canada. https://doi.org/10.23687/{model.uid} '
                f'GeoPackage {model.layer}, archive SHA-256 {model.zip_sha}. '
                f'Bourdeau et al. (2026), {_PAPER}, describe autoencoder features from geological and geophysical '
                'data and a deep ensemble refined with Nunavut occurrence records. ' + caveat +
                'Training coverage and exploration bias limit transfer across regions. Overlap with input data '
                'is not independent confirmation. Survey 28 bins the supplied WGS84 centres of H3 resolution 7 '
                f'cells by flooring to 0.5°. Of {_FEATURES:,} distinct centres, omit {model.sparse:,} in bins with '
                'fewer than five. Weight each centre equally, not by area. Report linear score quartiles on the '
                '0–1 scale rounded to six decimals, absorbing floating-point overshoots of at most 1e-14. '
                f'The lowest supplied score is {minimum:.6f}. Missing cells are not zeros. Footprints differ by '
                'model; do not compare scores across commodities. Quartiles describe spatial variation within '
                'the published subset, not ensemble uncertainty.'))
