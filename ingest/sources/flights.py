"""USGS digital aeromagnetic profiles: OFR 02-361 and Alaska OFR 99-503."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import html
from pathlib import Path
import re

import numpy as np
import pandas as pd
from pyproj import Transformer
import requests


_US = 'https://pubs.usgs.gov/of/2002/ofr-02-361/'
_AK = 'https://pubs.usgs.gov/of/1999/ofr-99-0503/'
_EDITION = 'b0d362bcfad8e2adb5be3590673cd0c037ead8a2a372c1dcae5efef499ad1b66'

# Reviewed original digital profiles only. State indices cross-list files; use
# each publisher path once. Exclude sensitive subjects and incomplete projects
# (including damaged archives AZ 4191/4211, CA 4071 and WA 4197). Keep related
# sections in one release, but don't pool their heights or magnetic datums.
_FILES = {
    'AL': '4065',
    'AZ': ('1132A 1132B 3056A 3056B 3089 3094 3095 3127A 3127B 3161 3196 3197 3198 4013 4014 '
           '4015 4016 4017 4018 4027 4052 4053 4057 4109A 4109B 4109C 4114 4145 4234 4235'),
    'CA': ('1140 1141 3037 3038 3077A 3077B 3078 3080 3101 3110 3111 3133 3134 3135 3136 '
           '3153 3154 3155 3156 3157 3158 3159 3160 3168 3180 3181 3182 3199 4010 4011 4012 '
           '4024 4045 4046 4047 4048 4049 4050 4051 4058A 4058B 4058C 4058D 4064 4070 4072 '
           '4073 4074A 4074B 4134 4141 4142 4154 4155 4157_4158 4166 4167 4168 4170 4171 '
           '4172 4173 4188 4231 4232 4233'),
    'CO': '3059 3060 3125 3163 3164 4059 4066 4067 4068 4144 4146 4147',
    'FL': '3105A 3105B 3105C',
    'GA': '3048A 3048B 3084 3087A 3087B 3097 3145A 3145B 3183',
    'HI': '1068 1069 1070 1071',
    'ID': '3057 3120 3150 3187 3188 3193 4019 4020 4023 4054',
    'IL': '4040 4163', 'KS': 'KS08', 'MA': '0643', 'ME': '1097_1107A_1107B 4117',
    'MI': '3143A 3143B 3176A 3176B', 'MN': '1134', 'MO': '1092 1129 1143 3124 4060 4122',
    'MT': '3108 3109 3128 3129A 3129B 3130 3147 3148 3185 3186 4026 4055 4056 4119 4192 4201 4202',
    'NC': '3046 3070 3074 3075 3086A 3086B', 'ND': '4041 4042 4043', 'NH': '1108 4118', 'NJ': '3144',
    'NM': ('3028A 3028B 3096A 3096B 3096C 3165A 3165B 3175A 3175B 3194 3195 4061 '
           '4138 4139 4140 4189 4190 4194 4195 4217 4218'),
    'NV': ('1136 1137 3091 3162 3169 3170 3171 3172 3173 3190 4044 4111 4124 4125 4127 '
           '4128 4129 4130 4131 4132 4133 4143 4152 4203 4204 4253'),
    'NY': '1117 1121 3043 3052 3073 3113A 3113B 3141A 3141B 3142A 3142B',
    'OH': '3184 4039A 4039B 4069',
    'OR': ('1148 3065 3066 3079 3083 3112A 3112B 4005A 4005B 4006 4107 4108 4126 '
           '4169 4174_4175 4176 4178 4186 4187 4226'),
    'SC': '3034 3047_3050 3049 3071 3118', 'SD': '4000', 'TX': '4115 4116',
    'US': '3063A 3063B_3063F 3063C_3063E 3063D 3063G 3146',
    'UT': '3042 3126 3189 4091', 'VA': '1138 1139 3076 4156', 'VT': '1118 1122',
    'WA': ('1142 3025 3036 3081 3082 3115 3152 3191 3192A 3192B 4001 4002 4003 4004 '
           '4007A 4007B 4008 4009 4021 4022 4025 4088 4105 4106 4185'),
    'WI': '1133 1157A 1157B 4205 4206 4207 4208 4209 4221A 4221B 4221C 4221D 4222 4223',
    'WV': '3044 3072', 'WY': '3088 4200',
    'AK': ('3019 3029 3053 3054 3055 3069 3093m 3093n 3093s 3102 3103 3106 3121 3122 3123 '
           '3138 3178 4038 4092n 4092s 4094 4095a 4095b 4095c 4096a 4096b 4096c 4097 4123 '
           '4150 4160ab ak17 ak21-22 ak26-27-28 ak29 ak30 ak31 ak33-34 ak37'),
}

_FIELDS = {
    'component': {'description': 'Publisher file stem; sections are not combined.', 'unit': None},
    'flown': {'description': 'Reported acquisition period, not publication or data processing.', 'unit': None},
    'channel': {'description': 'Source magnetic channel. Compare like channels and datums only.', 'unit': None},
    'located': {'description': 'Positioned records, including missing channel values. Repeated across channels.', 'unit': 'records'},
    'samples': {'description': 'Valid values contributing to this channel distribution.', 'unit': 'records'},
    'positions': {'description': 'Distinct source coordinate pairs contributing to this channel.', 'unit': 'positions'},
    'lines': {'description': 'Distinct contributing line identifiers including ties; not a count of flights.', 'unit': 'lines'},
    'occupied': {'description': 'Subdivisions of a 5 × 5 lattice touched by valid samples; not area surveyed.', 'unit': 'subcells'},
    'mean_nt': {'description': 'Arithmetic mean of reported channel values.', 'unit': 'nT'},
    'sd_nt': {'description': 'Population standard deviation, not measurement uncertainty.', 'unit': 'nT'},
    'p10_nt': {'description': '10th percentile of reported channel values.', 'unit': 'nT'},
    'median_nt': {'description': 'Median reported channel value.', 'unit': 'nT'},
    'p90_nt': {'description': '90th percentile of reported channel values.', 'unit': 'nT'},
    'iqr_nt': {'description': '75th minus 25th percentile, insensitive to a constant datum offset.', 'unit': 'nT'},
    'min_nt': {'description': 'Lowest reported valid channel value, including possible spikes.', 'unit': 'nT'},
    'max_nt': {'description': 'Highest reported valid channel value, including possible spikes.', 'unit': 'nT'},
}
_AK_FIELDS = {**_FIELDS, 'composite_used': {
    'description': 'Contributing records marked USE_FLAG = 1 for the Alaska composite, not a quality score.',
    'unit': 'records',
}}


def _inputs(work):
    paths = {'table.html': _AK + 'DATABLE.HTM'}
    for state, parts in _FILES.items():
        for part in parts.split():
            if state == 'AK':
                paths[f'ak/{part}.gz'] = f'{_AK}data/{part}.gz'
            else:
                for suffix in ('.xyz.gz', '_meta.txt'):
                    name = f'State_data/{state}/{state}_{part}{suffix}'
                    paths[name] = _US + name

    def fetch(name):
        path = work / name
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.part')
            with requests.get(paths[name], stream=True, timeout=(15, 90)) as r:
                r.raise_for_status()
                with tmp.open('wb') as out:
                    for chunk in r.iter_content(1024 * 1024):
                        out.write(chunk)
            tmp.replace(path)
        with path.open('rb') as source:
            return hashlib.file_digest(source, 'sha256').hexdigest()

    names = sorted(paths)
    with ThreadPoolExecutor(3) as pool:
        sums = dict(zip(names, pool.map(fetch, names), strict=True))
    edition = hashlib.sha256()
    for name, digest in sums.items():
        edition.update(f'{name} {digest}\n'.encode())
    if edition.hexdigest() != _EDITION:
        raise ValueError('USGS profile or supporting metadata changed; review the survey edition')
    return sums


def _period(start, end):
    return start if start == end else f'{start} to {end}'


def _us_spec(path):
    text = ' '.join(path.read_text('latin1').split())
    if ('Access_Constraints: none Use_Constraints: none.' not in text or
            'Horizontal_Datum_Name: North American Datum of 1927' not in text or
            text.count('Attribute_Units_of_Measure: nanoTeslas') != 2):
        raise ValueError(f'Review survey terms, units or horizontal datum: {path.name}')
    title = re.search(r'Title: (.*?) Geospatial_Data_Presentation_Form:', text)[1]
    start, end = re.search(r'Beginning_Date: (\d+) Ending_Date: (\d+)', text).groups()
    period = _period(*('-'.join(filter(None, (s[:4], s[4:6], s[6:]))) for s in (start, end)))
    height, method, spacing = re.search(
        r'Survey height: (.+?) Altitude method: (.+?) Flight-line spacing: (.+?) Flight-line direction:', text
    ).groups()
    details = f'{method}, {height}' if 'ft' in height or 'feet' in height else method
    # Some FGDC records have an azimuth or a reference in the spacing field.
    if 'mi' in spacing:
        details += f'; line spacing {spacing}'
    return title.rstrip('.'), period, details.rstrip('.')


def _alaska_specs(table):
    # Table 1 explicitly separates digital profiles, digitized contours and grids.
    for row in re.findall(r'(?is)<tr\b[^>]*>(.*?)</tr>', table.read_text('latin1')):
        cells = [' '.join(html.unescape(re.sub('<[^>]*>', '', c)).split())
                 for c in re.findall(r'(?is)<td\b[^>]*>(.*?)</td>', row)]
        if len(cells) != 8 or cells[2] != 'digital flight lines':
            continue
        number, suffix, _, title, dates, spacing, _, height = cells
        dates = re.sub(r'(?<!\d)(\d{2})(?=-|$)', r'19\1', dates) if '/' not in dates else re.sub(r'/(\d{2})', r'/19\1', dates)
        yield (number + suffix).lower(), (title, dates, f'height (ft) {height}; line spacing {spacing.rstrip(".")}')


# OFR 02-361 FORTRAN layout: whitespace is not a reliable delimiter between
# adjacent full-width numeric fields. Preserve the terminator for alignment QA.
_XYZ = np.dtype([('line', 'S5'), ('azimuth', 'S4'), ('lon', 'S11'), ('lat', 'S9'),
                 ('aux', 'S32'), ('totmag', 'S9'), ('resmag', 'S9'), ('end', 'S3')])


def _numbers(column):
    try:
        return column.astype(np.float64)
    except ValueError:
        # Some Oasis exports mark absent or overflowed fields with asterisks.
        missing = np.isin(np.char.strip(column), (b'*', b'**'))
        return np.where(missing, b'nan', column).astype(np.float64)


def _us_profiles(path):
    with gzip.open(path) as f:
        records = np.frombuffer(f.read(), dtype=_XYZ)
    if not np.all(records['end'] == b' \r\n'):
        raise ValueError(f'Unexpected flight record layout: {path.name}')
    values = {key: _numbers(records[key]) for key in ('totmag', 'resmag')}
    for channel in values.values():
        channel[(channel == -9999.9) | (channel == -9999.99)] = np.nan
    return _numbers(records['lon']), _numbers(records['lat']), _numbers(records['line']), values, None


def _alaska_profiles(path):
    with gzip.open(path, 'rt', encoding='ascii') as f:
        names = [next(f) for _ in range(8)][5].split()[1:]
        data = pd.read_csv(f, names=names, sep=r'\s+', na_values=['1E+30', '1E+30*'],
                           usecols=['LINE', 'LAT', 'LON', 'MAG_COMP', 'MAG_MERGE', 'USE_FLAG'])
    # Line and Tie header records have no coordinates. The line code, including
    # its prefix and version, is repeated on the actual observations.
    lines = pd.factorize(data['LINE'])[0]
    values = {key: data[key].to_numpy() for key in ('MAG_COMP', 'MAG_MERGE')}
    return data['LON'].to_numpy(), data['LAT'].to_numpy(), lines, values, data['USE_FLAG'].to_numpy()


def _cells(path, state, component, flown):
    lon, lat, lines, channels, flags = (_alaska_profiles if state == 'AK' else _us_profiles)(path)
    w, s, e, n = {'AK': (-170, 53, -129, 73), 'HI': (-161, 18, -154, 23)}.get(state, (-130, 23, -63, 52))
    located = np.flatnonzero((lon > w) & (lon < e) & (lat > s) & (lat < n))
    x, y = lon[located], lat[located]
    # Native decimal-degree pairs at 0.0001° precision, before datum conversion.
    positions = np.rint(x * 10000).astype(np.int64) * 2000000 + np.rint(y * 10000).astype(np.int64)
    if state != 'HI':
        op = 1176 if state == 'AK' else 1173
        transform = Transformer.from_pipeline(f'urn:ogc:def:coordinateOperation:EPSG::{op}')
        y, x = transform.transform(y, x, errcheck=True, inplace=True)  # EPSG latitude first
    ix = np.floor(x * 20).astype(np.int32)
    iy = np.floor(y * 20).astype(np.int32)
    cell = (ix // 5) * 1000 + iy // 5
    occupied = ((ix % 5) * 5 + iy % 5).astype(np.int8)
    order = np.argsort(cell, kind='stable')
    cuts = np.flatnonzero(np.diff(cell[order])) + 1
    for group in np.split(order, cuts):
        if group.size < 5:
            continue
        west, south = divmod(int(cell[group[0]]), 1000)
        indices = located[group]
        for channel, readings in channels.items():
            data = readings[indices]
            keep = np.isfinite(data) & (data != 1e30)
            distinct = np.unique(positions[group[keep]]).size
            if distinct < 5:
                continue
            samples = data[keep]
            p10, q1, median, q3, p90 = np.quantile(samples, (.1, .25, .5, .75, .9), overwrite_input=True)
            props = {
                'component': component, 'flown': flown, 'channel': channel,
                'located': group.size, 'samples': samples.size, 'positions': distinct,
                'lines': np.unique(lines[indices[keep]]).size, 'occupied': np.unique(occupied[group[keep]]).size,
                'mean_nt': round(float(samples.mean()), 3), 'sd_nt': round(float(samples.std()), 3),
                'p10_nt': round(float(p10), 3), 'median_nt': round(float(median), 3),
                'p90_nt': round(float(p90), 3), 'iqr_nt': round(float(q3 - q1), 3),
                'min_nt': float(samples.min()), 'max_nt': float(samples.max()),
            }
            if flags is not None:
                props['composite_used'] = int(np.count_nonzero(flags[indices[keep]] == 1))
            yield {
                'id': f'{component}-{channel}-{west+720}-{south+360}'.lower().replace('_', '-'),
                'west': west / 4, 'south': south / 4, 'east': (west + 1) / 4, 'north': (south + 1) / 4,
                'properties': props,
            }


_COMMON = (
    'Survey 28 bins positioned records at 0.25° (west and south edges included). Count distinct source '
    'positions at 0.0001° precision. Require five per component, cell and channel. Include tie lines and '
    'weight each available record equally, including repeats. Linear percentiles, no clipping or re-levelling. '
    'Do not add counts across channels: they describe the same profiles. Variable line spacing, sampling, '
    'flight height, navigation errors, spikes and processing affect comparisons. No resource estimate.'
)


def _dataset(work, state, project, parts, specs, sums):
    alaska = state == 'AK'
    rows, names, sources, dates = [], [], [], []
    for part in parts:
        if alaska:
            component = part
            file = f'ak/{part}.gz'
            title, flown, detail = specs[part]
        else:
            component = f'{state}_{part}'
            stem = f'State_data/{state}/{component}'
            file = stem + '.xyz.gz'
            title, flown, detail = _us_spec(work / (stem + '_meta.txt'))
        names.append(title if len(parts) == 1 else title.split(',')[0])
        dates.append(flown)
        sources.append(f'{component}: {title}. Flown {flown}. {detail}. Archive SHA-256: {sums[file]}.')
        start = len(rows)
        rows.extend(_cells(work / file, state, component, flown))
        if len(rows) == start:
            raise ValueError(f'No supported observations for {component}')

    area = ' / '.join(dict.fromkeys(names))
    period = '; '.join(dict.fromkeys(dates))
    if alaska:
        source = _AK + 'DATABLE.HTM'
        publisher = 'U.S. Geological Survey'
        method = (
            'Source: Connard, Saltus, Hill, Carlson and Milicevic (1999), Alaska Digital Aeromagnetic '
            f'Database, USGS OFR 99-503. Files: {_AK}data/ (component.gz). Acquisition details from '
            'Table 1, not always consistent with the linked appendix. AG = above ground; B = barometric; '
            'question marks preserve source uncertainty. MAG_COMP is the anomaly levelled to the Alaska '
            'composite at survey height; MAG_MERGE is adjusted to the merged field nominally 1,000 ft '
            'above terrain. These are processed profile values, not two independent readings. Retain '
            'records whether or not used in the composite. Omit missing and 1E+30 dummy fields. Approximate '
            'the archive’s Clarke 1866 coordinates as NAD27; use EPSG:1176 to WGS 84, including nearshore. '
        )
        description = 'Composite and merged magnetic anomaly distributions along digital flight lines in Alaska.'
    else:
        source = f'{_US}State_html/{state}.html'
        publisher = 'U.S. Geological Survey and National Geophysical Data Center'
        datum = ('Hawaii is outside NAD27 coverage: use published geographic coordinates as approximate WGS 84. '
                 if state == 'HI' else 'NAD27 to WGS 84 via EPSG:1173, approximate near coasts and offshore. ')
        method = (
            'Credit: U.S. Geological Survey and National Geophysical Data Center (2002), Digital Aeromagnetic '
            'Datasets for the Conterminous United States and Hawaii, OFR 02-361, version 1.0, online edition. '
            f'Files: {_US}State_data/{state}/ (component.xyz.gz and component_meta.txt). Use the XYZ files, '
            'not catalogue bounds. Acquisition dates and nominal flight specifications from FGDC records. '
            'totmag is the reported total field (normally diurnally corrected); resmag is the field after '
            'geomagnetic reference correction. Reference models vary; residuals can retain large constants '
            'or arbitrary offsets. Use within-survey spread rather than comparing absolute levels. Omit '
            'asterisks, −9999.9 and −9999.99; no interpolation. ' + datum
        )
        description = 'Airborne magnetic intensity and variability along digital flight lines, by available channel.'
    return {
        'id': f'usgs-flight-{state}-{project}'.lower().replace('_', '-'),
        'title': f'{area} — aeromagnetic survey {state} {project}', 'publisher': publisher,
        'description': f'{description} Reported acquisition: {period}. Regional summaries in nanoteslas.',
        'region': 'United States', 'topic': 'Geophysics', 'published': None, 'source': source,
        'license': 'U.S. public domain; credit the source agencies.',
        'license_url': 'https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits',
        'methodology': method + _COMMON + ' ' + ' '.join(sources),
        'fields': _AK_FIELDS if alaska else _FIELDS, 'rows': rows,
    }


def build(work: Path):
    sums = _inputs(work)
    specs = dict(_alaska_specs(work / 'table.html'))
    for state, sections in _FILES.items():
        projects = defaultdict(list)
        for part in sections.split():
            # Suffixes identify sections (e.g. 3093m/n/s); a single file
            # combining several distinct numbers stays together as published.
            project = re.sub(r'^(\d{4})[a-zA-Z]+(?:_.*)?$', r'\1', part)
            projects[project].append(part)
        for project, parts in projects.items():
            yield _dataset(work, state, project, parts, specs, sums)
