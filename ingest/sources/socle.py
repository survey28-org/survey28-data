"""Québec regional structures and independently sampled bedrock properties."""
from collections import defaultdict
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
import pandas as pd
import pyogrio
import requests
import shapely

from ingest.sources import canada, tethys
from ingest.sources.laurentia import _cell, _field


_BASE = 'https://gq.mines.gouv.qc.ca/documents/SIGEOM/TOUTQC/'
_MAP = _BASE + 'FRA/GPKG/SIGEOM_QC_Geologie_du_socle_GPKG.zip'
_MAP_HASH = '25d0292c5f90ccf65a4bccc1b59b1b93009ef6681697198405f457b8e8888dd8'
_ROCK = _BASE + 'Geophysique_proprietes_physiques/FRA/'
_ROCK_HASH = 'e26bd32b5079f342afaf706671b1b32919a7830c692933d67ce82c29266657db'
_POSITION = {'C': 'certain', 'P': 'probable', 'F': 'inferred from drilling',
             'G': 'inferred from geophysics', 'Q': 'projected beneath Quaternary deposits'}
_MOVEMENT = {'NO': 'normal', 'IV': 'reverse', 'DE': 'dextral', 'SE': 'sinistral',
             'DN': 'dextral normal', 'DI': 'dextral reverse', 'SN': 'sinistral normal',
             'SI': 'sinistral reverse', 'ID': 'undetermined'}
# Use the regional fault layer only. The generalized map repeats structures.
_LAYERS = {
    'F3E06_FAILLE_REGIONALE': (45710, {
        kind + pos + motion: (name, certainty, movement)
        for kind, name in [('F', 'brittle fault'), ('C', 'shear zone')]
        for pos, certainty in _POSITION.items() for motion, movement in _MOVEMENT.items()}),
    'F3E14_LINEAMENT': (80823, {
        'LINF': ('brittle lineament', None, None), 'LING': ('geophysical lineament', None, None),
        'LINT': ('topographic lineament', None, None), 'TSTR': ('bedding trajectory', None, None),
        'TFR30': ('regional foliation, dip <30°', None, None), 'TFR60': ('regional foliation, dip 30–60°', None, None),
        'TFR90': ('regional foliation, dip >60°', None, None), 'TFR99': ('regional foliation, dip unknown', None, None)}),
    'F3E09_CONTACT_GEOLOGIQUE': (254344, {
        'CGCP': ('geological contact', 'certain or probable', None),
        'CGIN': ('geological contact', 'uncertain', None), 'CGDC': ('unconformity', None, None)}),
}


def _traces(path, layer, expected, legend):
    frame = pyogrio.read_dataframe(path, layer=layer, columns=['CODE_SYMBL'], use_arrow=False)
    if (len(frame) != expected or frame.crs.to_epsg() != 4269 or not frame.CODE_SYMBL.isin(legend).all()
            or not frame.geom_type.isin(['LineString', 'MultiLineString']).all() or frame.geometry.is_empty.any()):
        raise ValueError(f'Review changed structures: {layer}')
    # Overlay collapses backtracking only on features crossing a grid edge.
    # Node retraced features first so internal cells use the same line support.
    complex_lines = ~frame.geometry.is_simple
    frame.loc[complex_lines, 'geometry'] = shapely.node(frame.geometry[complex_lines].array)
    frame.geometry = frame.geometry.normalize()
    frame = frame.drop_duplicates(['geometry', 'CODE_SYMBL'])
    lines = frame.geometry.to_numpy()
    parts, src, dst, grid = tethys._split(lines, frame.total_bounds, 1, False)
    if not np.isclose(shapely.length(lines).sum(), shapely.length(parts).sum(), rtol=1e-9):
        raise ValueError(f'Trace length not conserved: {layer}')
    symbols = frame.CODE_SYMBL.to_numpy()
    totals = defaultdict(float)
    for part, i, j in zip(parts, src, dst):
        totals[grid[j], symbols[i]] += tethys._GEOD.geometry_length(part) / 1000
    for ((x, y), symbol), length in totals.items():
        if length < 0.001:
            continue
        kind, position, movement = legend[symbol]
        row = _cell(x, y, dict(layer=layer, map_code=symbol, kind=kind, position=position,
                               movement=movement, trace_km=round(length, 3)))
        row['id'] += '-' + symbol.lower()
        yield row


def _structure(http, work):
    meta = canada._citation(http, '3b7fb055-02da-46f7-83df-783f8d26c3a4', 'qc-cc-by', canada._QC_PUBLISHER,
                            'Québec bedrock geology: regional faults, shear zones, lineaments and contacts',
                            'Clipped lengths by map symbol, including the distinction between mapped and '
                            'geophysically inferred faults, movement sense and interpreted structural trajectories.')
    # Allow the large provincial ZIP to be staged once in the release workspace.
    # Still recheck rights above and verify the same edition before extraction.
    archive = work.parent / _MAP.rsplit('/', 1)[1]
    if archive.exists():
        with archive.open('rb') as f:
            if hashlib.file_digest(f, 'sha256').hexdigest() != _MAP_HASH:
                raise ValueError('Unreviewed SIGÉOM bedrock archive')
    else:
        archive = tethys._archive(http, work, _MAP, _MAP_HASH)
    with ZipFile(archive) as z:
        path = z.extract('sigeom.gpkg', work)
    rows = [r for layer, (expected, legend) in _LAYERS.items() for r in _traces(path, layer, expected, legend)]
    return {**meta, 'topic': 'Geology', 'rows': rows,
            'fields': {'layer': _field('Regional SIGÉOM GeoPackage layer.'),
                       'map_code': _field('Original CODE_SYMBL, preserving source classification.'),
                       'kind': _field('Mapped feature type. A lineament need not be a fault.'),
                       'position': _field('Published position confidence or basis of interpretation, when coded.'),
                       'movement': _field('Published fault or shear movement sense, not evidence of current activity.'),
                       **tethys._LENGTH},
            'methodology': (
                f'Adapted by Survey 28 from {meta["publisher"]}, Données Québec, Géologie du socle. '
                f'{_MAP} SHA-256 {_MAP_HASH}. Legend: https://gq.mines.gouv.qc.ca/documentation/'
                'symboles-abreviations-carte-geoscientifique/geologie-du-socle/ . Use F3E06, F3E14 and F3E09, '
                'not the generalized provincial faults. Count retraced segments once within each feature. Remove '
                'identical geometries after direction and multipart normalization within each symbol. '
                'Keep distinct interpretations of the same trace. Treat NAD83 '
                'as approximate WGS 84. ' + tethys._GRID + tethys._LINES +
                'One row per symbol and cell with at least 1 m of trace. Overlapping classes and partially coincident '
                'features are not dissolved; lengths are not unique physical extents. Geophysical interpretations '
                'are not independent confirmation of anomalies. Publication date refers to the provincial catalogue.')}


def _samples(path):
    frame = pd.read_csv(path, usecols=['NUMR_AFLR_GEOFC', 'DATE_OBSR', 'VAL_DENSI', 'VAL_SUSCE_MAGNE',
                                       'CODE_MESR_STAT_SUSCE', 'NB_MESUR_SUSCE', 'Coord_X', 'Coord_Y'])
    if (len(frame) != 13748 or frame.NUMR_AFLR_GEOFC.nunique() != 12708 or
            not frame.Coord_X.between(-80, -57).all() or not frame.Coord_Y.between(45, 63).all()):
        raise ValueError('Review changed rock property coverage')
    # M is a source mean with no prescribed number of faces; M2 and U are not
    # described in the data dictionary. Do not silently fold them into M1.
    mode, n = frame.CODE_MESR_STAT_SUSCE, frame.NB_MESUR_SUSCE
    valid = (mode == 'M') | ((mode == 'M1') & (n == 3)) | ((mode == 'M1_2') & (n == 6))
    frame['susceptibility'] = frame.VAL_SUSCE_MAGNE.where(valid)
    frame['density'] = frame.VAL_DENSI
    frame['paired'] = frame.susceptibility.notna() & frame.density.notna()
    frame['year'] = frame.DATE_OBSR // 10000
    frame = frame.dropna(subset=['density', 'susceptibility'], how='all')
    x, y = (np.floor(frame[key] * 1000).astype(int) for key in ('Coord_X', 'Coord_Y'))
    bins = frame.groupby([x, y]).agg(density=('density', 'median'), susceptibility=('susceptibility', 'median'),
                                     paired=('paired', 'any'), first=('year', 'min'), last=('year', 'max'),
                                     outcrops=('NUMR_AFLR_GEOFC', 'nunique'))
    for (x, y), data in bins.groupby([bins.index.get_level_values(i) // 250 for i in (0, 1)]):
        if max(data.density.count(), data.susceptibility.count()) < 5:
            continue
        props = dict(outcrops=int(data.outcrops.sum()), positions=len(data), paired_positions=int(data.paired.sum()),
                     first_year=int(data['first'].min()), last_year=int(data['last'].max()))
        for key in ('density', 'susceptibility'):
            series = data[key].dropna()
            props[key + '_positions'] = len(series)
            for p in (25, 50, 75):
                props[f'{key}_p{p}'] = round(float(series.quantile(p/100)), 6) if len(series) >= 5 else None
        yield _cell(x, y, props)


def _properties(http, work):
    meta = canada._citation(http, 'dd0ade33-bd70-4fdb-b275-abc559ee4b16', 'qc-cc-by', canada._QC_PUBLISHER,
                            'Québec bedrock density and magnetic susceptibility',
                            'Field laboratory measurements on mapping samples, by position. Density and magnetic '
                            'susceptibility distributions have separate support; paired coverage is explicit.')
    path = tethys._archive(http, work, _ROCK + 'CSV/Proprietes_physiques.csv', _ROCK_HASH)
    fields = {'positions': _field('Occupied 0.001° bins supporting either property.', 'positions'),
              'outcrops': _field('Distinct contributing SIGÉOM outcrop records.', 'outcrops'),
              'paired_positions': _field('Positions with at least one row reporting both retained values.', 'positions'),
              'first_year': _field('Earliest retained observation year.', 'year'),
              'last_year': _field('Latest retained observation year.', 'year')}
    for key, unit in [('density', 'g/cm³'), ('susceptibility', '10⁻³ SI')]:
        fields[key + '_positions'] = _field(f'Positions contributing {key}.', 'positions')
        for p in (25, 50, 75):
            fields[f'{key}_p{p}'] = _field(f'Percentile {p} of position medians for {key}.', unit)
    return {**meta, 'topic': 'Geophysics', 'fields': fields, 'rows': _samples(path),
            'methodology': (
                f'Adapted by Survey 28 from {meta["publisher"]}, Données Québec, Propriétés physiques. '
                f'{_ROCK}CSV/Proprietes_physiques.csv SHA-256 {_ROCK_HASH}. See {_ROCK}Lisez-moi.pdf . '
                'Use VAL_DENSI and reported VAL_SUSCE_MAGNE means: M, M1 with three readings, M1_2 with six. '
                'Exclude undocumented or inconsistent modes for susceptibility only. Preserve reported zero and '
                'negative values. Treat NAD83 as approximate WGS 84. Within 0.25° cells use inclusive quartiles '
                'over medians in at least five occupied 0.001° bins per property; omit cells supporting neither. '
                'These are distributions over selected samples, not bulk properties of the entire area. Publication '
                'date is the catalogue date, not a cutoff on sampling years.')}


def build(work: Path):
    with requests.Session() as http, TemporaryDirectory(dir=work) as temp:
        yield _properties(http, Path(temp))
        yield _structure(http, Path(temp))
