"""Regional mineral drilling and assay coverage from the August 2026 NTGS DIP 001."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from zipfile import ZipFile

import duckdb
import pyarrow as pa
import pyarrow.csv as csv
import requests


_URL = 'https://geoscience.nt.gov.au/gemis/server/api/core/bitstreams/b7d91e78-71d8-440d-8c6e-54a66d85d4f2/content'
_SIZE = 1_069_757_473
_SHA256 = 'de88c0e1354d87d80caef142a4c22155dcec662f4c953cba1ab09651f1392eca'
_ELEMENTS = {
    'Au': 'Gold', 'Ag': 'Silver', 'Cu': 'Copper', 'Pb': 'Lead', 'Zn': 'Zinc',
    'Ni': 'Nickel', 'Co': 'Cobalt', 'Li': 'Lithium', 'Mn': 'Manganese',
    'Sn': 'Tin', 'W': 'Tungsten', 'Nd': 'Neodymium',
}


def _package(work: Path) -> Path:
    # GEMIS serves this large archive slowly over a single connection. Write
    # disjoint ranges in place; only retain the verified edition under raw/.
    raw = work / 'raw'
    raw.mkdir(exist_ok=True)
    target = raw / 'NTGS-DIP001.zip'
    path = target if target.is_file() else work / 'NTGS-DIP001.part'
    block = 32 * 1024 * 1024

    def download(start):
        end = min(start + block, _SIZE) - 1
        headers = {'Range': f'bytes={start}-{end}', 'Accept-Encoding': 'identity'}
        with requests.get(_URL, headers=headers, stream=True, timeout=(30, 120)) as response:
            response.raise_for_status()
            if response.headers.get('Content-Range') != f'bytes {start}-{end}/{_SIZE}':
                raise ValueError('Unexpected byte range for NTGS DIP 001')
            with path.open('r+b') as out:
                out.seek(start)
                for chunk in response.iter_content(1024 * 1024):
                    out.write(chunk)

    if path != target:
        with path.open('wb') as out:
            out.truncate(_SIZE)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(download, range(0, _SIZE, block)))
    with path.open('rb') as source:
        if hashlib.file_digest(source, 'sha256').hexdigest() != _SHA256:
            raise ValueError('NTGS DIP 001 does not match the 31 August 2026 edition')
    if path != target:
        path.replace(target)
    return target


def _table(package: ZipFile, name: str, columns: dict) -> pa.Table:
    with package.open(f'NTGS-DIP001/02_CSV_Files/NT_Drillhole{name}.csv') as data:
        return csv.read_csv(
            data,
            read_options=csv.ReadOptions(block_size=4 * 1024 * 1024),
            parse_options=csv.ParseOptions(newlines_in_values=True),
            convert_options=csv.ConvertOptions(include_columns=list(columns), column_types=columns),
        )


def _regional(work: Path):
    with ZipFile(_package(work)) as package:
        collars = _table(package, 'Collars', {
            'DrillholeId': pa.int64(), 'Longitude': pa.float64(), 'Latitude': pa.float64(),
            'DrillMethod': pa.string(), 'DrillPurpose': pa.string(), 'OpenFile': pa.string(),
            'TotalDepth': pa.float64(),
        })
        columns = {'DS_ID': pa.string(), 'DrillHoleID': pa.int64()}
        columns.update({f'{element}_ppm': pa.float64() for element in _ELEMENTS})
        samples = pa.concat_tables([_table(package, f'Samples_{half}', columns) for half in ('Nth', 'Sth')])

    # DS_ID repeats across reports, and a small number link to more than one
    # collar. Resolve matches before any collar filter can hide an ambiguity.
    cleaned, by_hole, by_cell = [], [], []
    for element in _ELEMENTS:
        e = element.lower()
        cleaned.append(f'CASE WHEN {e}_ppm >= -9998 THEN {e}_ppm END AS {e}')
        by_hole.append(f'''
            count({e}) AS {e}_assays,
            count(*) FILTER (WHERE {e} < 0) AS {e}_below_detection,
            median({e}) FILTER (WHERE {e} >= 0) AS {e}_median''')
        by_cell.append(f'''
            count(*) FILTER (WHERE {e}_assays > 0) AS {e}_holes,
            coalesce(sum({e}_assays), 0) AS {e}_assays,
            coalesce(sum({e}_below_detection), 0) AS {e}_below_detection,
            count({e}_median) AS {e}_uncensored_holes,
            CASE WHEN count(DISTINCT position) FILTER (WHERE {e}_median IS NOT NULL) >= 5
                 THEN round(median({e}_median), 9) END AS {e}_median_ppm''')

    # Decimal GDA94 longitude/latitude, not projected MGA eastings/northings.
    # EPSG:1150 is the zero-shift GDA94 to WGS 84 approximation (3 m).
    sql = f'''
        WITH holes AS (
            SELECT DISTINCT DrillholeId, (Longitude, Latitude) AS position,
                floor(Longitude * 4)::INTEGER AS x, floor(Latitude * 4)::INTEGER AS y,
                DrillMethod,
                CASE WHEN TotalDepth > 0 AND TotalDepth <> 9999
                     THEN round(TotalDepth * 1000)::BIGINT END AS depth_mm
            FROM collars
            WHERE OpenFile = 'Yes' AND lower(trim(DrillPurpose)) = 'mineral'
              AND DrillMethod NOT IN ('Pit', 'Trench', 'Costean')
              AND Longitude BETWEEN 129 AND 138 AND Latitude BETWEEN -26 AND -10
        ), measurements AS (
            SELECT DrillHoleID, {', '.join(cleaned)}
            FROM (SELECT DISTINCT * FROM samples)
            QUALIFY count(*) OVER (PARTITION BY DS_ID) = 1
        ), assayed AS (
            SELECT DrillHoleID, count(*) AS sample_count, {', '.join(by_hole)}
            FROM measurements
            WHERE coalesce({', '.join(e.lower() for e in _ELEMENTS)}) IS NOT NULL
            GROUP BY DrillHoleID
        )
        SELECT x, y, count(*) AS holes, count(DISTINCT position) AS sites,
            count(*) FILTER (WHERE DrillMethod = 'Diamond Drill') AS diamond_holes,
            count(*) FILTER (WHERE DrillMethod = 'RC') AS rc_holes,
            count(depth_mm) AS depth_holes,
            CASE WHEN count(DISTINCT position) FILTER (WHERE depth_mm IS NOT NULL) >= 5
                 THEN sum(depth_mm) / 1000 END AS drilled_metres,
            CASE WHEN count(DISTINCT position) FILTER (WHERE depth_mm IS NOT NULL) >= 5
                 THEN median(depth_mm) / 1000 END AS median_depth_m,
            count(sample_count) AS assayed_holes,
            coalesce(sum(sample_count), 0) AS assayed_samples,
            {', '.join(by_cell)}
        FROM holes LEFT JOIN assayed USING (DrillHoleID)
        GROUP BY x, y HAVING count(DISTINCT position) >= 5
        ORDER BY x, y
    '''
    with duckdb.connect(config={'threads': 2}) as db:
        db.register('collars', collars)
        db.register('samples', samples)
        result = db.execute(sql)
        names = [col[0] for col in result.description[2:]]
        return [
            {'id': f'nt-{x}-{abs(y)}', 'west': x / 4, 'south': y / 4,
             'east': (x + 1) / 4, 'north': (y + 1) / 4, 'properties': dict(zip(names, values, strict=True))}
            for x, y, *values in result.fetchall()
        ]


def _fields():
    def field(description, unit):
        return {'description': description, 'unit': unit}

    fields = {
        'holes': field('Distinct mineral drillhole IDs, including holes without sample results.', 'holes'),
        'sites': field('Distinct reported collar positions; several holes can share one position.', 'sites'),
        'diamond_holes': field('Holes classified as Diamond Drill.', 'holes'),
        'rc_holes': field('Reverse circulation holes classified as RC, excluding RC precollars.', 'holes'),
        'depth_holes': field('Holes with a usable reported total depth.', 'holes'),
        'drilled_metres': field('Sum of usable total depths, not vertical penetration or sampled length.', 'm'),
        'median_depth_m': field('Median usable total depth per hole.', 'm'),
        'assayed_holes': field('Holes with a sample reporting at least one selected element.', 'holes'),
        'assayed_samples': field('Distinct linked samples reporting any selected element, counted once.', 'samples'),
    }
    for element, name in _ELEMENTS.items():
        e = element.lower()
        fields[f'{e}_holes'] = field(f'{name}: holes with at least one result, including censored results.', 'holes')
        fields[f'{e}_assays'] = field(f'{name}: sample results in ppm, including below detection.', 'assays')
        fields[f'{e}_below_detection'] = field(f'{name}: results flagged below detection.', 'assays')
        fields[f'{e}_uncensored_holes'] = field(f'{name}: holes contributing a nonnegative result.', 'holes')
        fields[f'{e}_median_ppm'] = field(f'{name}: median of hole medians of nonnegative results only.', 'ppm')
    return fields


def build(work: Path):
    yield {
        'id': 'nt-drilling',
        'title': 'Northern Territory mineral drilling and assay coverage',
        'description': (
            'Compare drilling effort, sample coverage and detection limits across 0.25° cells. '
            'Includes gold, silver, copper, lead, zinc, nickel, cobalt, lithium, manganese, tin, '
            'tungsten and neodymium in open-file exploration reports and NTGS projects.'
        ),
        'publisher': 'Northern Territory of Australia (Northern Territory Geological Survey)',
        'region': 'Northern Territory, Australia',
        'topic': 'Drilling',
        'source': 'https://geoscience.nt.gov.au/web/entities/publication/b0e6cdd2-5db2-4748-8437-6d593abe49a7/full',
        'license': 'CC BY 4.0',
        'license_url': 'https://creativecommons.org/licenses/by/4.0/',
        'published': '2026-08-31',
        'methodology': (
            'Adapted from Northern Territory geochemical and drilling datasets, DIP 001, August 2026. '
            '© Northern Territory Government (Northern Territory Geological Survey) 2026. '
            'The edition date is not a drilling or discovery date. NTGS reports data current to 17 August 2026. '
            'Count open-file mineral collars once per DrillholeId, excluding pits, trenches and costeans. '
            'Assign by collar longitude and latitude (GDA94, EPSG:4283; WGS 84 approximation EPSG:1150), '
            'rounding down to quarter degrees. Location uncertainty can reach 150 m on legacy maps. '
            'Require five distinct collar positions per cell and five supporting positions for each depth '
            'or concentration summary; null means insufficient support. Exclude nonpositive TotalDepth and '
            'the apparent placeholder 9999 from depth calculations. '
            'Combine the north and south drillhole sample CSVs, not maxima or raw repeats. Collapse duplicate '
            'DS_ID records and omit ambiguous or unmatched drillhole links. Count a sample once per reported '
            'element, not once per laboratory run. In the selected ppm columns, blanks and values below -9998 '
            'are excluded; negative results in range count as below detection per the NTGS drillhole sample '
            'dictionary. No imputation. For each element, take the median of nonnegative results per hole '
            'then the median across contributing holes, without interval weighting. Variable detection limits, '
            'targeted sampling, methods and incomplete historical coverage bias these conditional medians. '
            'They are not representative grades, resources or evidence of exploration intent.'
        ),
        'fields': _fields(),
        'rows': _regional(work),
    }
