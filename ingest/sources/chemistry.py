"""Regional best-value chemistry from the USGS Geochemical Data Portal.

Fail closed on an incomplete inventory, changed source values or changed
archive-project exclusions. Never count a reanalysis, a repeated field ID,
an alternative determination or a second sample at one position as another
position. Qualified values are not point concentrations.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pyarrow as pa
import requests

from ingest.sources.assays import _ELEMENTS


_SERVICE = 'https://services.arcgis.com/v01gqwM5QqNysAAi/arcgis/rest/services/Geochem_features/FeatureServer'
_SYMBOLS = 'Cu Ni Zn Co Li Au Ag Pb Cr Mo Sn W As Sb Bi Ba Ce La Nb Sc V Y Zr'.split()
_NAMES = {**_ELEMENTS, 'Au': 'Gold'}
_COLUMNS = (
    'OBJECTID lab_id group_id field_id job_id project_name date_submitted date_collect country state '
    'district_name latitude longitude locate_desc depth primary_class secondary_class sample_source '
    'method_collected specific_name sample_comment addl_attr system_type deposit_type geologic_age '
    'stratigraphy chem_anom mineralization alteration prep mesh_pore_size'
).split() + [s + suffix for s in _SYMBOLS for suffix in ('_ppm', '_AM')]
_SCHEMA = pa.schema({
    k: pa.float64() if k in ('latitude', 'longitude') or k.endswith('_ppm') else
    pa.int64() if k == 'OBJECTID' else pa.string() for k in _COLUMNS
})
_WHERE = (
    'nure_rec_no IS NULL AND project_name IS NOT NULL AND job_id IS NOT NULL AND reanalysis IS NULL '
    'AND coords_comment IS NULL AND lab_id=group_id AND field_id IS NOT NULL AND date_submitted IS NOT NULL '
    'AND mine_name IS NULL AND deposit_name IS NULL AND '
)
# SHA-256 over ordered field vectors, not the changing ArcGIS response envelope.
_LAYERS = (
    ("sample_source IN ('stream','stream/river') AND mesh_pore_size IN "
     "('-80 mesh','-60 mesh','-100 mesh','-200 mesh','-230 mesh','-30 mesh')",
     163115, '34d5c25ffd73ed71561004b9b58bb7df8cd8757d05b1d04261dace17bcc304d6'),
    ("sample_source='natural exposure/outcrop' AND secondary_class='sedimentary'",
     38993, 'aef3e44418d102726109b312831744c6fd7f003b0a308d8b7bcf94b06159c999'),
)
_OVERLAP_SHA = 'bdd14b160248c53dd1a4b1b9b3cac12cd59db0fcb8d4828391aef38b2ec4867b'

# Analytical codes from the portal's fieldlists.js. Keep different digestions
# and finishes separate, even when two labels describe the same instrument.
_METHODS = {
    'ES_SQ': 'Semiquantitative emission spectrography, visual six-step or direct reader',
    'ES_Q': 'Quantitative DC arc emission spectrography',
    'AES_HF': 'ICP-AES, multi-acid digestion including HF',
    'AES_HF_UT': 'Ultratrace ICP-AES, four-acid digestion including HF',
    'AES_ST': 'ICP-AES, sodium peroxide sinter',
    'AES_AR_P': 'ICP-AES, partial aqua regia digestion',
    'AES_AZ_P': 'ICP-AES, partial H₂O₂-HCl leach and organic extraction',
    'MS_HF': 'ICP-MS, four-acid digestion including HF',
    'MS_HF_UT': 'Ultratrace ICP-MS, four-acid digestion including HF',
    'MS_AR_P': 'ICP-MS, partial hot aqua regia digestion',
    'MS_ST': 'ICP-MS, sodium peroxide sinter',
    'MS_ST_REE': 'ICP-MS rare earth package, sodium peroxide sinter',
    'AA_F_HF': 'Flame AAS, multi-acid digestion including HF',
    'AA_F_HBr': 'Flame AAS, HBr-Br₂ digestion and organic extraction',
    'AA_GF_HBr': 'Graphite furnace AAS, HBr-Br₂ digestion and organic extraction',
    'AA_GF_HF': 'Graphite furnace AAS, multi-acid digestion including HF and organic extraction',
    'AA_F_HNO3_P': 'Flame AAS, partial hot nitric acid digestion',
    'AA_F_HCl_OE_P': 'Flame AAS, partial HCl digestion and organic extraction',
    'AA_F_AZ_Fuse_P': 'Flame AAS, partial pyrosulfate fusion, HCl-KI and organic extraction',
    'AA_F_AZ_H2O2_P': 'Flame AAS, partial HCl-H₂O₂-KI digestion and organic extraction',
    'AA_F_AZ_HCl_P': 'Flame AAS, partial HCl-KI digestion and organic extraction',
    'AA_HG_HF': 'Hydride generation AAS, multi-acid digestion including HF',
    'AA_HG_ST': 'Hydride generation AAS, sodium peroxide sinter',
    'FA_AA': 'Lead oxide fire assay, AAS',
    'FA_DCP': 'Lead oxide fire assay, DC plasma emission',
    'FA_ES': 'Lead oxide fire assay, DC arc emission spectrography',
    'FA_MS': 'Nickel sulfide fire assay, ICP-MS',
    'EDX': 'Energy-dispersive X-ray fluorescence',
    'WDX_Fuse': 'Wavelength-dispersive X-ray fluorescence, lithium borate fusion',
}
_LITHOLOGIES = ('sandstone', 'limestone-dolomite', 'shale', 'siltstone', 'mudstone', 'limestone',
                'conglomerate', 'claystone', 'carbonate', 'chert', 'dolomite')
_SENSITIVE = (
    r'(?i)nure|hssr|urani|uranyl|pitchblende|yellowcake|carnotite|thorium|thorian|monazite|'
    r'radioacti|radionucl|radiometr|radium|radon|nuclear|plutonium|atomic energy|neutron|'
    r'los alamos|savannah river|oak ridge|weapons?|munition|missile|ordnance|military|naval|'
    r'proving ground|test site|air force|bombing range|confidential|restricted|private property|'
    r'archaeolog|archeolog|burial|sacred|tribal|reservation|indigenous|heritage|endangered|'
    r'\b(u|th|uo2|u3o8|tho2|doe|aec|lasl|usdoe|cmmi|cmdb|army|navy|af[br])\b'
)
_NONBULK = (r'(?i)concentrate|heavy mineral|heavy sand|panned|pan sample|separate|fraction\b|'
            r'tailing|waste rock|mine dump|slag|ore sample|reference material|standard sample|'
            r'replicate|duplicate|reanalys|resubmit|\b(dup|hmc|qc|blank)\b')


def _query(session, layer, **params):
    with session.post(f'{_SERVICE}/{layer}/query', data={'f': 'json', 'returnGeometry': 'false', **params},
                      timeout=(15, 120)) as response:
        response.raise_for_status()
        data = response.json()
    if 'error' in data or data.get('exceededTransferLimit'):
        raise ValueError(f'USGS layer {layer}: incomplete feature service response')
    return data


def _inventory(layer):
    where, count, _ = _LAYERS[layer]
    with requests.Session() as session:
        ids = sorted(_query(session, layer, where=_WHERE + where, returnIdsOnly='true')['objectIds'])
        if len(ids) != count or len(set(ids)) != count:
            raise ValueError(f'Review USGS layer {layer} sample inventory')
        # Names only, for a cross-layer denylist; never retrieve those samples.
        excluded = _query(session, layer, where='project_name IS NOT NULL AND nure_rec_no IS NOT NULL',
                          outFields='project_name', returnDistinctValues='true', resultType='standard',
                          resultRecordCount=16000)
        return ids, {f['attributes']['project_name'] for f in excluded['features']}


def _load(db):
    with ThreadPoolExecutor(max_workers=2) as pool:
        inventories = list(pool.map(_inventory, range(len(_LAYERS))))
    blocked = sorted(set.union(*(names for _, names in inventories)))
    if hashlib.sha256(json.dumps(blocked).encode()).hexdigest() != _OVERLAP_SHA:
        raise ValueError('Review USGS archive overlap')
    with requests.Session() as session:
        for layer, (ids, _) in enumerate(inventories):
            digest = hashlib.sha256()
            for start in range(0, len(ids), 4000):
                batch = ids[start:start + 4000]
                page = _query(session, layer, outFields=','.join(_COLUMNS), resultType='standard',
                              resultRecordCount=len(batch), orderByFields='OBJECTID ASC',
                              objectIds=','.join(map(str, batch)))
                rows = [f['attributes'] for f in page['features']]
                if [r['OBJECTID'] for r in rows] != batch:
                    raise ValueError('Incomplete or repeated USGS sample page')
                for row in rows:
                    digest.update(json.dumps([row[k] for k in _COLUMNS], ensure_ascii=False,
                                             separators=(',', ':')).encode())
                db.register('page_data', pa.Table.from_pylist(rows, schema=_SCHEMA))
                if layer == start == 0:
                    db.execute('CREATE TEMP TABLE samples AS SELECT * FROM page_data LIMIT 0')
                db.execute('INSERT INTO samples SELECT * FROM page_data')
            if digest.hexdigest() != _LAYERS[layer][2]:
                raise ValueError(f'Review changed USGS layer {layer} attributes or qualifiers')
    return blocked


def _screen(db, blocked):
    # Exclude whole projects with sensitive study descriptions. A chemical
    # anomaly flag disqualifies the individual sample, not all unrelated jobs.
    method_columns = ','.join(f'{s}_AM' for s in _SYMBOLS)
    db.execute(f"""
        CREATE TEMP TABLE screened AS
        WITH flagged AS (
            SELECT *, upper(trim(project_name)) AS project,
                concat_ws(' ', field_id, lab_id, job_id, project_name, district_name, locate_desc,
                    specific_name, sample_comment, addl_attr, system_type, deposit_type, stratigraphy,
                    mineralization, alteration, prep) AS notes
            FROM samples
        ), risk AS (
            SELECT DISTINCT project FROM flagged
            WHERE project_name = ANY(?) OR regexp_matches(notes, ?)
                OR regexp_matches(concat_ws(' ', {method_columns}), '(^| )(NA_|FA_NA)')
        ), unique_samples AS (
            SELECT * FROM flagged
            QUALIFY count(*) OVER (PARTITION BY project, upper(trim(field_id))) = 1
                AND count(*) OVER (PARTITION BY group_id) = 1
        )
        SELECT * EXCLUDE (notes), year(date_submitted::DATE) AS submitted, year(date_collect::DATE) AS collected,
               CASE WHEN primary_class='rock' THEN specific_name END AS lithology,
               coalesce(nullif(method_collected, 'unknown'), 'unspecified') AS collection
        FROM unique_samples ANTI JOIN risk USING (project)
        WHERE country='United States' AND NOT regexp_matches(notes, ?)
          AND NOT regexp_matches(coalesce(chem_anom,''), ?)
          AND (method_collected IS NULL OR method_collected IN ('single/grab','composite','channel','unknown','unspecified'))
          AND (primary_class='sediment' OR (specific_name = ANY(?) AND mesh_pore_size IS NULL
               AND coalesce(mineralization, 'none') IN ('none','not mineralized','unknown mineralization')))
    """, [blocked, _SENSITIVE, _NONBULK, _SENSITIVE, list(_LITHOLOGIES)])
    db.execute('DROP TABLE samples')


# Best values already include just one result per submitted sample. Negative
# limits conflate L, N and <. Positive .11111 suffixes encode upper limits.
# The nine 0.111 entries in the inventory are ambiguous, not decoded as limits.
_STATS = """
    WITH panel AS (
        SELECT longitude, latitude, primary_class, lithology, mesh_pore_size, geologic_age, collection,
               submitted // 10 * 10 AS decade, collected, submitted, project,
               {symbol}_AM AS technique, {symbol}_ppm AS v,
               round({symbol}_ppm - floor({symbol}_ppm), 7) = 0.11111 AS overrange
        FROM screened WHERE {symbol}_AM = ANY(?) AND {symbol}_ppm NOT IN (0, 0.111)
    ), sites AS (
        SELECT longitude, latitude, primary_class, lithology, mesh_pore_size, geologic_age, collection,
               decade, technique, min(submitted) AS first_sub, max(submitted) AS last_sub,
               min(collected) AS first_year, max(collected) AS last_year, count(collected) AS dated,
               count(*) AS samples, list(project) AS projects, count_if(v<0) AS below,
               count_if(overrange) AS above, min(-v) FILTER (v<0) AS min_limit,
               max(-v) FILTER (v<0) AS max_limit,
               median(CASE WHEN v<0 THEN 0 WHEN overrange THEN floor(v) ELSE v END) AS lo,
               median(if(overrange, 1e6, abs(v))) AS hi
        FROM panel GROUP BY ALL
    )
    SELECT floor(longitude)::INTEGER, floor(latitude)::INTEGER, primary_class, lithology, mesh_pore_size,
           geologic_age, collection, decade, technique, min(first_sub), max(last_sub), min(first_year),
           max(last_year), sum(dated), sum(samples), count(*), list_unique(flatten(list(projects))),
           sum(below), sum(above), min(min_limit), max(max_limit),
           quantile_cont(lo, [0.25,0.5,0.75]), quantile_cont(hi, [0.25,0.5,0.75])
    FROM sites GROUP BY ALL HAVING count(*) >= 5
"""


def _rows(work):
    with TemporaryDirectory(dir=work) as tmp, duckdb.connect(
        config={'threads': 1, 'memory_limit': '900MB', 'temp_directory': tmp}
    ) as db:
        _screen(db, _load(db))
        for symbol in _SYMBOLS:
            for row in db.execute(_STATS.format(symbol=symbol), [list(_METHODS)]).fetchall():
                (west, south, kind, lithology, mesh, age, collection, decade, code, submitted_first,
                 submitted_last, first_year, last_year, dated, samples, positions, projects,
                 below, above, min_limit, max_limit, lo, hi) = row
                cohort = hashlib.sha256(json.dumps(row[2:9]).encode()).hexdigest()[:16]
                yield {
                    'id': f'{symbol.lower()}-{west+180:03d}-{south+90:03d}-{cohort}',
                    'west': west, 'south': south, 'east': west + 1, 'north': south + 1,
                    'properties': dict(
                        symbol=symbol, element=_NAMES[symbol], method_code=code, method=_METHODS[code],
                        medium='Stream sediment' if kind == 'sediment' else 'Sedimentary outcrop',
                        lithology=lithology, mesh=mesh, geologic_age=age, collection=collection,
                        submission_decade=decade, first_submission=submitted_first, last_submission=submitted_last,
                        first_year=first_year, last_year=last_year, dated=dated, samples=samples,
                        positions=positions, projects=projects, below=below, above=above,
                        min_limit=min_limit, max_limit=max_limit, p25_low=lo[0], p25_high=hi[0],
                        median_low=lo[1], median_high=hi[1], p75_low=lo[2], p75_high=hi[2],
                    ),
                }


_FIELDS = {
    'symbol': ('Element symbol.', None), 'element': ('Element name.', None),
    'method_code': ('Publisher analytical method code in the element’s _AM column.', None),
    'method': ('Technique and digestion where specified. AAS: atomic absorption spectrophotometry.', None),
    'medium': ('Stream or river sediment, or sedimentary rock from natural exposures.', None),
    'lithology': ('Specific rock type, for outcrop samples.', None),
    'mesh': ('Reported sediment sieve fraction. Minus denotes material passing the sieve.', None),
    'geologic_age': ('USGS geologic age or range, where reported. Not a sample date.', None),
    'collection': ('Reported sample collection method; missing or unknown is unspecified.', None),
    'submission_decade': ('First year of the decade submitted to sample control.', 'year'),
    'first_submission': ('Earliest sample submission year.', 'year'),
    'last_submission': ('Latest sample submission year.', 'year'),
    'first_year': ('Earliest recorded field collection year, if any.', 'year'),
    'last_year': ('Latest recorded field collection year, if any.', 'year'),
    'dated': ('Samples with a recorded field collection date.', 'samples'),
    'samples': ('Original samples with a best value for this element and method, including limits.', 'samples'),
    'positions': ('Distinct reported WGS84 coordinate pairs supporting these quartiles.', 'positions'),
    'projects': ('Distinct project names, ignoring case and surrounding spaces.', 'projects'),
    'below': ('Sample results below the lower determination limit, including nondetections.', 'samples'),
    'above': ('Sample results above the upper determination limit.', 'samples'),
    'min_limit': ('Smallest reported lower limit among below-limit results, if any.', 'mg/kg'),
    'max_limit': ('Largest reported lower limit among below-limit results, if any.', 'mg/kg'),
    **{f'{stat}_{end}': (f'{bound} bound on the {name} of position medians.', 'mg/kg')
       for stat, name in [('p25', 'lower quartile'), ('median', 'median'), ('p75', 'upper quartile')]
       for end, bound in [('low', 'Lower'), ('high', 'Upper')]},
}


def build(work: Path):
    yield {
        'id': 'doi-10-5066-p1fxe9gk', 'source': 'https://doi.org/10.5066/p1fxe9gk',
        'title': 'US stream sediment and sedimentary outcrop chemistry by laboratory method and decade',
        'description': (
            'Historical distributions of copper, nickel, zinc, cobalt, lithium, gold, silver and 16 other '
            'elements. Compare analytical methods, sieve fractions, rock types and geological ages with '
            'separate counts for samples, positions and results outside laboratory limits.'
        ),
        'publisher': 'U.S. Geological Survey', 'published': '2026-01-21',
        'topic': 'Geochemistry', 'region': 'United States', 'license': 'CC0 1.0 Universal',
        'license_url': 'https://creativecommons.org/publicdomain/zero/1.0/',
        'methodology': (
            'Granitto et al. (2026), USGS Geochemical Data Portal, ArcGIS item 1726c290dc7a433a8dd0201032660837, '
            'layers 0 and 1. Use the preferred determination in each element’s _ppm field (mg/kg), not '
            'alternative results. Keep original submissions with field, batch and project identifiers and '
            'unflagged coordinates. Exclude archive-linked and sensitive projects, named deposits and mines, '
            'repeated field IDs within projects, nonbulk materials and flagged samples. Use explicit stream '
            'sediment sieve fractions and selected sedimentary outcrop lithologies. Separate by material, '
            'reported geological age, collection method, submission decade, element and analytical method. '
            'Submission is not collection, analysis or discovery; most collection dates are missing. '
            'Omit missing and ambiguous 0.111 values. Bound negative codes between zero and the absolute '
            'reported limit; the portal does not distinguish nondetections from detections below quantitation. '
            'Bound .11111 overrange codes between the integer limit and the physical maximum of 1,000,000 mg/kg. '
            'Take endpoint medians at each WGS84 position, then inclusive quartiles over at least five positions '
            'in each 1° cell. Bounds reflect censoring only. ES_SQ is semiquantitative; digestion, limits, '
            'sampling design and positional accuracy vary. Samples recur across elements and positions may '
            'recur across groups. These are neither time trends nor representative grades.'
        ),
        'fields': {k: {'description': desc, 'unit': unit} for k, (desc, unit) in _FIELDS.items()},
        'rows': _rows(work),
    }
