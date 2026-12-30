"""Survey-level 2017 Australian airborne magnetic grids, not national mosaics or tiles."""
from pathlib import Path
import re

import h5py
import numpy as np

from ingest import rr2
from ingest.sources import catalog


_EDITION = '4f88c173d622d5b0765a2994550e5cf69068fa5e1f20c01547eb623bae89e555'
# 2017 DataCite TMI edition, checked against NCI sidecars and embedded DOIs.
# One unsuffixed grid per project, excluding tiles and alternate file names.
# Pin membership with the edition rather than relying on a mutable search.
_PROJECTS = {
    'NSW': (
        409, 435, 436, 443, 454, 489, 503, 504, 525, 526, 565, 576, 578, 583, 617, 625, 633, 642, 650,
        659, 681, 732, 733, 734, 735, 736, 737, 738, 739, 740, 743, 744, 745, 746, 747, 753, 754, 755,
        756, 908, 1027, 1028, 1037, 1038, 1104, 1105, 1106, 1198, 1218, 1252, 1253,
    ),
    'NT': (
        331, 370, 418, 425, 445, 527, 532, 535, 541, 544, 545, 548, 552, 553, 554, 558, 560, 571, 572,
        573, 574, 581, 601, 609, 610, 612, 616, 621, 622, 646, 664, 694, 834, 1001, 1002, 1003, 1004,
        1005, 1006, 1007, 1009, 1010, 1011, 1012, 1013, 1014, 1015, 1016, 1018, 1019, 1020, 1021,
        1024, 1102, 1103, 1137,
    ),
    'Ql': (
        180, 221, 282, 285, 348, 367, 368, 480, 481, 486, 495, 514, 518, 519, 523, 568, 570, 579, 589,
        590, 600, 666, 673, 678, 759, 789, 791, 792, 793, 794, 795, 796, 797, 798, 799, 827, 828, 929,
        1000, 1029, 1072, 1094, 1107, 1108, 1109, 1110, 1111, 1144, 1145, 1146, 1147, 1148, 1159,
        1160, 1161, 1174, 1175, 1176, 1183, 1197, 1247, 1248, 1249,
    ),
    'SA': (
        234, 250, 271, 375, 400, 455, 474, 476, 577, 588, 592, 628, 641, 675, 701, 702, 703, 706, 708,
        709, 710, 711, 712, 714, 715, 716, 717, 718, 719, 750, 751, 765, 766, 786, 801, 814, 829, 830,
        831, 832, 833, 852, 854, 856, 858, 859, 860, 905, 909, 910, 917, 918, 923, 924, 925, 926, 927,
        1031, 1032, 1033, 1034, 1098, 1101, 1139, 1162, 1163, 1164, 1165, 2000, 2003, 2004, 2005, 2006,
        2007, 2008, 2009, 2012, 2013, 2014, 2015, 2016, 2017, 2019, 2020, 2021, 2022, 2024, 2025, 2026,
        2027, 2028, 2029, 2030, 2031, 2032, 2034, 2035, 2036, 2037, 2038, 2039, 2040, 2041, 2042,
    ),
    'Tas': (
        478, 629, 630, 652, 781, 783, 784, 820, 821, 822, 823, 824, 825, 835, 836, 1046, 1079, 1142,
        1143, 1180, 1181, 1182, 1193, 1194,
    ),
    'Vic': (
        488, 546, 564, 582, 602, 603, 615, 624, 637, 638, 639, 640, 653, 654, 662, 663, 669, 682, 689,
        690, 691, 692, 760, 762, 778, 779, 1505, 1507, 1514, 1516, 1520, 1521, 1526, 1528, 1534, 1557, 1566,
    ),
    'WA': (
        176, 189, 190, 226, 371, 401, 430, 439, 440, 456, 457, 458, 461, 462, 463, 490, 491, 492, 493,
        537, 539, 550, 556, 580, 584, 586, 587, 596, 597, 605, 607, 608, 613, 614, 618, 623, 626, 627,
        631, 632, 635, 636, 648, 649, 651, 656, 657, 685, 687, 688, 696, 723, 725, 727, 748, 837, 838,
        841, 842, 843, 916, 1051, 1075, 1083, 1084, 1088, 1089, 1090, 1092, 1093, 1097, 1116, 1117, 1118,
        1119, 1121, 1122, 1123, 1124, 1127, 1128, 1129, 1130, 1131, 1132, 1134, 1136, 1149, 1155, 1169,
        1171, 1172, 1173, 1178, 1184, 1188, 1189, 1199, 1200, 1201, 1202, 1204, 1205, 1207, 1208, 1211,
        1212, 1214, 1221, 1222, 1225, 1227, 1228, 1229, 1230, 1232, 1233, 1235, 1238, 1239, 1240, 1241,
        1242, 1243, 1245, 1256, 1261, 1263, 1264,
    ),
}
_FIELDS = {
    'grid_nodes': {'description': 'Grid centres in this bin inside the rectangular file extent, including fill.', 'unit': 'nodes'},
    'valid_nodes': {'description': 'Unmasked finite grid centres used, not independent flight readings.', 'unit': 'nodes'},
    'support_pct': {'description': 'Approximate full-cell support from valid native grid nodes, not flight coverage.', 'unit': '%'},
    'line_spacing_m': {'description': 'Nominal survey flight-line spacing from Geoscience Australia.', 'unit': 'm'},
    'p10_nt': {'description': '10th percentile of gridded magnetic anomaly.', 'unit': 'nT'},
    'median_nt': {'description': 'Median gridded magnetic anomaly.', 'unit': 'nT'},
    'p90_nt': {'description': '90th percentile of gridded magnetic anomaly.', 'unit': 'nT'},
    'mean_nt': {'description': 'Arithmetic mean gridded magnetic anomaly.', 'unit': 'nT'},
    'sd_nt': {'description': 'Population standard deviation among grid nodes, not measurement uncertainty.', 'unit': 'nT'},
    'extreme_nodes': {'description': 'Nodes with absolute anomaly above 10,000 nT, retained for review.', 'unit': 'nodes'},
}


def _surveys():
    for prefix, numbers in _PROJECTS.items():
        state = 'Qld' if prefix == 'Ql' else prefix
        for project in numbers:
            stem = f'm{prefix}{project:04}'
            yield project, f'airborne_geophysics/{state}/P{project}/magnetics/grid/{stem}/{stem}.nc'


def _slices(coords):
    bins = np.floor(coords * 4).astype(int)
    edges = np.flatnonzero(np.diff(bins)) + 1
    first = 0
    for end in [*edges, len(bins)]:
        yield int(bins[first]), slice(first, end)
        first = end


def _rows(grid, line_spacing):
    values = grid['mag_tmi_anomaly']
    lon, lat = grid['lon'][:], grid['lat'][:]
    if (rr2.attr(values, 'units') != 'nT' or 'scale_factor' in values.attrs or 'add_offset' in values.attrs
            or rr2.attr(grid['lon'], 'units') != 'degrees_east' or rr2.attr(grid['lat'], 'units') != 'degrees_north'
            or 'GDA94' not in rr2.attr(grid['crs'], 'spatial_ref') or values.shape != (len(lat), len(lon))
            or not np.all(np.diff(lon) > 0) or not np.all(np.diff(lat) < 0)
            or not (100 < lon[0] < lon[-1] < 165 and -55 < lat[-1] < lat[0] < 0)):
        raise ValueError(f'Unexpected magnetic grid axes or encoding: {grid.filename}')
    dx = (lon[-1] - lon[0]) / (len(lon) - 1)
    dy = (lat[0] - lat[-1]) / (len(lat) - 1)
    if not np.allclose(np.diff(lon), dx) or not np.allclose(np.diff(lat), -dy):
        raise ValueError(f'Irregular magnetic lattice: {grid.filename}')
    node_pct = float(100 * dx * dy / 0.25**2)
    fill = values.attrs['_FillValue'].item()
    columns = list(_slices(lon))
    for y, rows in _slices(lat):
        strip = values[rows, :]
        for x, col in columns:
            block = strip[:, col]
            data = block[(block != fill) & np.isfinite(block)]
            support = min(100.0, data.size * node_pct)
            if data.size < 5 or support < 1:
                continue
            p10, median, p90 = np.quantile(data, [0.1, 0.5, 0.9], overwrite_input=True)
            yield rr2.cell(x, y, {
                'grid_nodes': block.size, 'valid_nodes': data.size,
                'support_pct': round(support, 3), 'line_spacing_m': line_spacing,
                'p10_nt': round(float(p10), 3), 'median_nt': round(float(median), 3),
                'p90_nt': round(float(p90), 3), 'mean_nt': round(float(data.mean(dtype=np.float64)), 3),
                'sd_nt': round(float(data.std(dtype=np.float64)), 3),
                'extreme_nodes': int(np.count_nonzero(np.abs(data) > 10000)),
            })


def build(work: Path):
    surveys = list(_surveys())
    files = rr2.download(work, [path for _, path in surveys], _EDITION)
    for (project, path), (local, checksum) in zip(surveys, files, strict=True):
        with h5py.File(local) as grid:
            title = catalog._plain(rr2.attr(grid, 'title'))
            doi = rr2.attr(grid, 'doi').lower().split('doi.org/')[-1]
            if (rr2.attr(grid, 'license') != rr2.LICENCE + ' Licence'
                    or rr2.attr(grid, 'institution') != rr2.PUBLISHER
                    or rr2.attr(grid, 'survey_id') != str(project)
                    or not re.fullmatch(r'10[.]4225/25/[a-z0-9]+', doi)):
                raise ValueError(f'Mismatched rights or project: {local.name}')
            summary = rr2.attr(grid, 'summary')
            flight = re.search(r' by the ([A-Za-z, ]+) Government, and .*? at ([0-9]+)m line spacing', summary)
            if not flight:
                raise ValueError(f'Check agency and acquisition parameters: {local.name}')
            agency = flight[1].upper()
            line_spacing = int(flight[2])
            rows = list(_rows(grid, line_spacing))
            if not rows:
                continue
            pid = 'https://pid.geoscience.gov.au/dataset/ga/' + rr2.attr(grid, 'ecat_id')
            dates = [catalog._day(rr2.attr(grid, key)) if key in grid.attrs else None
                     for key in ('time_coverage_start', 'time_coverage_end')]
            spacing = abs(float(grid['lon'][1] - grid['lon'][0]))
        coverage = ''.join(f' Reported acquisition {label}: {day}.' for label, day in zip(('start', 'end'), dates) if day)
        yield {
            'id': catalog._doi_id(doi), 'source': f'https://doi.org/{doi}', 'title': title,
            'published': None, 'region': 'Australia', 'topic': 'Geophysics', 'publisher': rr2.PUBLISHER,
            'license': rr2.LICENCE, 'license_url': rr2.TERMS,
            'description': (
                f'Airborne magnetic anomaly distribution and variability from Geoscience Australia survey P{project}.'
                f'{coverage} Regional summaries of the gridded total magnetic intensity (TMI) anomaly, not ore grades.'
            ),
            'methodology': (
                f'Based on {title} ({pid}) by Geoscience Australia, Geophysical Acquisition and '
                f'Processing Section. Acquisition jurisdictions: {agency}. Grid © Commonwealth of Australia. '
                f'{rr2.LICENCE}: {rr2.TERMS} Subject to the disclaimer of warranties in section 5. '
                f'Survey P{project}, published 2017. NCI rr2: {rr2.ORIGIN}/fileServer/rr2/{path} '
                f'SHA-256 {checksum}. Native longitude step {spacing:.7g}°. '
                'Assign GDA94 grid centres to 0.25° bins by rounding longitude and latitude down, using the '
                'GDA94 to WGS 84 approximation (EPSG:1150). Exclude fill and non-finite values. Require five '
                'valid nodes and at least 1% nominal full-cell support: valid count times native angular pixel '
                'area divided by 0.25° squared, capped at 100% for edge rounding. Equal node weights, '
                'linearly interpolated percentiles, no clipping or '
                're-levelling. The 10,000 nT flag is descriptive, not a rejection rule. Flight spacing, '
                'height, interpolation, edge effects and extreme values can affect comparisons. Overlapping '
                'surveys are not independent. The publication year is not the acquisition date.'
            ),
            'fields': _FIELDS, 'rows': rows,
        }
