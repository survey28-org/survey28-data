"""Recover overlapping country series and U.S. state tables from USGS MCS PDFs."""
from contextlib import closing
import hashlib
from pathlib import Path
import re

import pdfplumber
import pyogrio
import pypdfium2
import requests


_SOURCE = 'https://www.usgs.gov/centers/national-minerals-information-center/mineral-commodity-summaries'
_RIGHTS = 'https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits'
# The publisher replaces PDFs at the same address, including posted corrections.
_EDITIONS = {
    2000: 'c8fb883f02f9b7fab06d40d9078445bbbb576195f9f75639ff9d3e5d403822cc',
    2001: '6c401a6c378bb22cd51c23bd3cb29c6b5a704dc7ac01e0354c4bbfde93933184',
    2002: 'ab8f7595d4244783205660662e4899b76ff8aa80f1774c928b7da7f287506f40',
    2003: 'da00b3da0e4acace70f81c54703291214dc887bac30d8bf809c0b1101c39658c',
    2004: '2f825cf2ad768b90afc36cdfd07a884aa453d8c0c6f6aa8e92c0d92499dc1c9c',
    2005: 'a0d160bfbddfcb8304114dbc04a77cf458a306a0406d002ba1ee45c34ed5472d',
    2006: 'c41f6d3a98b4615a92dcf314f96479e1a4852fea298e98ef754e9a663bc3c897',
    2007: '2b8af09d3669214fa03d0d908a1f7134ed70e1ea9c80068f8b423e65c3a8af6f',
    2008: '0ee8378b5eada754ed437cfe1d879f74155c6ce98d6222041bb66bbca5c174b7',
    2009: 'effce0820b641a199aca3dade5d8d0255342d532ca34198b734ef992c0fab71b',
    2010: '6a03437f3bf1e0e379684e82b46da62d8bf50996569196a9d06a443431de105d',
    2011: '982c80eacf53e8083c8a69267129b388d4e7852671386d684e752f9e03fc5617',
    2012: '10e6ed9479eb4f3ab91c9607e87a1dbef2f33ddf64e9ba58c764544f64049e61',
    2013: '164fa7f2760c2e52e2700e40108339c04cd52784904890f7fd1c6a18c96fc7bf',
    2014: '800c56490be6b272f781b1e690976bc546453cba04b2a5a6435af8d491bbf36a',
    2015: 'c03c7f845d1cf0ee9a16a26ae99face32a0f9675407a237d6375a5d962d02ff4',
    2016: '92524196ab0b3fe0f731a3a7c8ed8eb96c7cfb2b766c71c74e3ee0f18d84899c',
    2017: 'a19c4673715be99770fea662ad6fc3247e9747a797539efc7d53681cc9c6033b',
    2018: '8813c1b5c67301f288a52843e36360de98e15db9675328343c5cfa45d1f337c1',
    2019: 'd0052fbd7ed3887fddc36feb250028f1f347fadf718855e044f013892d66d882',
    2020: 'e4b770130cc858b42c9b14b08f31924264e19611330440d18c93820abaec1361',
    2021: '35645e7c2a975cfd61d7ffb501e1ac85277d128c5fc5a9ef254883704d71db9a',
    2022: '9d0bc40407a5e9766e25ad8615a844f4aae435263b2b1eff803282e09eb37223',
    2023: 'f02c82335ee535b6ee837f91fdcdfd844a92b97dd7251910de2f560881a16c7c',
    2024: 'a4da4050fc9a63a98538960a531d93c6b758c689f01d66a09a49796f58a5a562',
    2025: '4b3e4e00ed65365efb7b1f14c7c2f94b7005d4924e52cfb370cd2a8cd256d7e4',
    2026: '595e6e66674236dea40125a03eb1ea6b347f331c0bcf3411a1e77eba53c0d391',
}
_WAREHOUSE = {2014: '70100414', 2015: '70140094', 2016: '70170140',
              2017: '70180197', 2018: '70194932', 2019: '70202434'}
_CHAPTERS = {
    'ANTIMONY', 'BARITE', 'COBALT', 'COPPER', 'DIATOMITE', 'FLUORSPAR', 'GOLD',
    'GRAPHITE (NATURAL)', 'GYPSUM', 'IODINE', 'LEAD', 'LITHIUM', 'MOLYBDENUM', 'NICKEL',
    'PHOSPHATE ROCK', 'POTASH', 'PUMICE AND PUMICITE', 'RHENIUM', 'SAND AND GRAVEL (INDUSTRIAL)',
    'SILVER', 'TANTALUM', 'TIN', 'TUNGSTEN', 'VANADIUM', 'VERMICULITE', 'ZINC',
}
_TONNES = {'thousand metric tons': 1000, 'metric tons': 1, 'thousand kilograms': 1, 'kilograms': .001}
_ALIASES = {
    'United States': 'United States of America', 'Burma': 'Myanmar', 'Macedonia': 'North Macedonia',
    'Congo (Kinshasa)': 'Democratic Republic of the Congo', 'Czech Republic': 'Czechia',
    'Korea, Republic of': 'South Korea', 'Korea, North': 'North Korea',
    'Guadaloupe': 'Guadeloupe', 'French Guyana': 'French Guiana', 'Denmark (processed)': 'Denmark',
    'Canada (K2O content)*': 'Canada', 'Russia (K2O content)*': 'Russia', 'Russia (recoverable)': 'Russia',
}
_GROUPS = {'Other', 'Other countries', 'Commonwealth of Independent States',
           'Former Soviet Union', 'Morocco and Western Sahara'}


def _fetch(session, work, url, sha):
    path = work / url.rsplit('/', 1)[1]
    if not path.exists():
        with session.get(url, timeout=(10, 90), stream=True) as response:
            response.raise_for_status()
            with path.open('wb') as out:
                for chunk in response.iter_content(256 * 1024):
                    out.write(chunk)
    with path.open('rb') as data:
        if hashlib.file_digest(data, 'sha256').hexdigest() != sha:
            raise ValueError(f'Unexpected edition; review changes to {url}')
    return path


def _geography(session, work):
    def layer(name, sha):
        url = f'https://naturalearth.s3.amazonaws.com/50m_cultural/ne_50m_{name}.zip'
        return pyogrio.read_dataframe(_fetch(session, work, url, sha))

    units = layer('admin_0_map_units', 'f449ec126985e5aab30aea4b439c2d9eb0c5d40bd722fc1036ad3b6477e25cdd')
    countries = {r.GEOUNIT: (r.GU_A3, r.geometry.bounds) for r in units.itertuples()}
    for name, code in [('Belgium', 'BEL'), ('United Kingdom', 'GBR')]:
        countries[name] = (code, units[units.ADM0_A3 == code].total_bounds.tolist())
    provinces = layer('admin_1_states_provinces', '61f79e6705e62a55d6bcf698394295a589af5e24a4b2684c6519dd35c1300bf6')
    states = {r.name: (r.postal, r.geometry.bounds) for r in provinces.itertuples()
              if r.iso_a2 == 'US' and r.name != 'District of Columbia'}
    if len(states) != 50:
        raise ValueError('Expected all 50 state envelopes')
    return countries, states


def _pdf_url(y):
    if y < 2013:
        base = 'https://d9-wret.s3.us-west-2.amazonaws.com/assets/palladium/production/mineral-pubs/mcs'
    elif y < 2020:
        base = 'https://apps.usgs.gov/minerals-information-archives/mcs'
    else:
        base = f'https://pubs.usgs.gov/periodicals/mcs{y}'
    return f'{base}/mcs{y}.pdf'


def _index(path):
    # PDFium (pdfplumber's renderer) only locates the chapters and unit captions.
    # Reading order alone would turn superscript footnotes into leading digits.
    previous = ''
    mines, states = {}, []
    with closing(pypdfium2.PdfDocument(path)) as doc:
        for j, page in enumerate(doc, 1):
            with closing(page), closing(page.get_textpage()) as text:
                body = text.get_text_bounded().replace('\r\n', '\n')
            if 'TABLE 3' in body.upper() and ('(thousands)' in body or '(millions)' in body):
                states.append(j)
            if 'World Mine' in body:
                for chapter in _CHAPTERS.intersection(s.strip() for s in body.splitlines()[:6]):
                    match = re.search(r'[\[(]Data in (.*?)[\])]\d?\s*\n', previous, re.S)
                    if not match or chapter not in previous or len(match[1]) > 125 or j in mines:
                        raise ValueError(f'{path.name} p. {j}: ambiguous unit caption')
                    caption = ' '.join(match[1].split())
                    unit = next(u for u in _TONNES if caption.startswith(u))
                    mines[j] = (chapter, caption, unit)
            previous = body
    if len(mines) != len(_CHAPTERS) or {m[0] for m in mines.values()} != _CHAPTERS or len(states) not in (2, 3):
        raise ValueError(f'Incomplete table index for {path.name}')
    return mines, states


def _lines(page):
    # (left, right, baseline proxy, point size, glyph), in PDF points. A 2 pt
    # tolerance keeps dashes on their row but separates 6 pt superscripts.
    glyphs = ((c['x0'], c['x1'], c['bottom'], c['size'], c['text'])
              for c in page.chars if not c['text'].isspace())
    rows = []
    for glyph in sorted(glyphs, key=lambda c: c[2]):
        if not rows or glyph[2] > rows[-1][0][2] + 2:
            rows.append([])
        rows[-1].append(glyph)
    for line in rows:
        line.sort()
    return rows


def _split(line, gap=7):
    cells = []
    for c in line:
        if not cells or c[0] - cells[-1][-1][1] > gap:
            cells.append([])
        cells[-1].append(c)
    return cells


def _chars(cell):
    return ''.join(g[4] for g in cell)


def _text(line):
    return ' '.join(map(_chars, _split(line, 1.7)))


def _mark(rows, i, cell):
    above = rows[i - 1]
    if max(c[3] for c in above) >= 8 or rows[i][0][2] - above[0][2] >= 8:
        return ''
    return _chars(c for c in above if cell[0][0] - 12 <= c[0] <= cell[-1][1] + 12)


def _citation(y, j, rows):
    front = 1 if y == 2000 else 2 if y in (2001, 2002, 2005) else 3 if y < 2017 else 4
    page = str(j - front)
    # Some page numbers are overprinted (one glyph at the same position twice).
    if not any(_chars(l) in (page, ''.join(d * 2 for d in page)) and l[0][3] >= 8 for l in rows):
        raise ValueError(f'MCS {y}: missing folio {page}')
    key = _WAREHOUSE.get(y, f'mineral{y}' if y < 2014 else f'mcs{y}')
    return dict(reports=key, report_year=y, page=int(page), pdf_page=j,
                document=f'{_pdf_url(y)}#page={j}', pdf_sha256=_EDITIONS[y])


def _row(key, bounds, props):
    w, s, e, n = bounds
    return dict(id=key, west=w, south=s, east=e, north=n, properties=props)


def _quantity(token, note):
    if token in ('—', '––', '--'):
        return 0., 'zero'
    if token in ('W', 'NA'):
        return None, 'withheld' if token == 'W' else 'not available'
    if token == '()' and note in ('6', '7'):
        return None, 'less than half a unit'
    if not re.fullmatch(r'\*?(?:\d{1,3}(?:,\d{3})*|\d{4})(?:\.\d+)?', token):
        raise ValueError(f'Unexpected mine production entry {token!r}')
    return float(token.lstrip('*').replace(',', '')), 'numeric'


def _mine(rows, citation, spec, countries):
    y = citation['report_year']
    chapter, caption, unit = spec
    title, = [_text(l).split(':')[0] for l in rows if _chars(l).startswith('WorldMine')]
    start, = [i for i, l in enumerate(rows) if _chars(l).startswith(f'{y-2}{y-1}')]
    end = next(i for i in range(start + 1, len(rows)) if _chars(rows[i]).lower().startswith('worldtotal'))
    head = next(i for i in range(start - 1, 0, -1) if _chars(rows[i]).startswith('Mineproduction'))
    production_note = _mark(rows, head, _split(rows[head])[0])
    # Later copper tables also have refinery columns with the same years.
    for column, header in enumerate(_split(rows[start])[:2], 1):
        year = int(_chars(header))
        if year != y - 3 + column:
            raise ValueError(f'{chapter} MCS {y}: wrong production year')
        year_note = _mark(rows, start, header)
        common = dict(citation, table_name=title, commodity=chapter.title(), year=year,
                      unit=unit, unit_note=caption, column_marker=production_note, year_marker=year_note)
        subtotal = 0
        observations = []
        for i in range(start + 1, end + 1):
            line = rows[i]
            if line[0][3] < 8 or line[0][0] > 380:  # superscript or reserves-only continuation
                continue
            cells = _split(line)
            country, amount = cells[0], cells[column]
            if abs(amount[-1][1] - header[-1][1]) > 6:
                raise ValueError(f'{chapter} MCS {y}: displaced production column')
            label, token = _text(country), _chars(amount)
            row_note, cell_note = _mark(rows, i, country), _mark(rows, i, amount)
            value, status = _quantity(token, cell_note)
            if i == end:
                world = value
                break
            if value is not None:
                subtotal += value
            if label in _GROUPS:
                continue
            name = _ALIASES.get(label, label)
            code, bounds = countries[name]
            markers = (production_note, year_note, row_note, cell_note)
            props = dict(common, country=name, row_label=label, row_marker=row_note, value_marker=cell_note,
                         estimate_marked=any('e' in m for m in markers), correction_marked='*' in label + token,
                         entry=f'({cell_note})' if token == '()' else token, status=status, value=value,
                         tonnes=None if value is None else value * _TONNES[unit])
            slug = re.sub('[^a-z]+', '-', chapter.lower()).strip('-')
            observations.append(_row(f'{code.lower()}-{slug}-{year}', bounds, props))
        gap = abs(subtotal / world - 1)
        if not observations or gap > .15:
            raise ValueError(f'{chapter} {year}: check printed world total against rows')
        for row in observations:
            row['properties']['total_discrepancy'] = gap > .02
            yield row


def _states(tables, states):
    first, _ = tables[0]
    y = first['report_year']
    rows = tables[0][1]
    h = next(i for i, l in enumerate(rows) if f'producedin{y-1}' in _chars(l).lower())
    title = _text(rows[h-2]) + ' ' + _text(rows[h])
    flag = _chars(rows[h-1])[0]
    if 'TABLE 3' not in title.upper() or flag not in ('e', 'p'):
        raise ValueError(f'Unexpected MCS {y} state title')
    last = tables[-1][1]
    partial, = [_chars(last[i-1]) for i, l in enumerate(last) if 'Partialtotal' in _chars(l)]
    total, = [float(_chars(cells[1]).replace(',', '')) for line in last
              if 'XX' in _chars(line) and _text((cells := _split(line, 4))[0]) == 'Total']
    found = {}
    for citation, rows in tables:
        unit, = [u for u in ('thousands', 'millions') if any(f'({u})' in _chars(l) for l in rows)]
        for i, line in enumerate(rows):
            name = _text(_split(line, 4)[0])
            if name not in states:
                continue
            # Some numbers sit on the second baseline of a wrapped state entry.
            values, description = [], []
            for n in range(i, len(rows)):
                part = rows[n]
                if n > i and (part[0][0] < 120 or part[0][3] < 8):
                    break
                for cell in _split(part, 4)[int(n == i):]:
                    if cell[0][0] < 275 and re.fullmatch(r'[$*\d.,]+', _chars(cell)):
                        values.append((cell[0][0], _chars(cell)))
                    else:
                        description.append(_text(cell))
            amount, rank, percent = (v for _, v in sorted(values))
            value = float(amount.lstrip('$').replace(',', ''))
            commodities = ' '.join(description)
            if name in found or not commodities.endswith('.'):
                raise ValueError(f'Ambiguous {name} listing for MCS {y}')
            marker = _mark(rows, i, line)
            code, bounds = states[name]
            props = dict(citation, state=name, table_name=title, year=y-1, unit=f'{unit} of USD',
                         value=value, usd=value * (1000 if unit == 'thousands' else 1000000),
                         status='estimated' if flag == 'e' else 'preliminary', rank=int(rank.lstrip('*')),
                         printed_rank=rank, share=float(percent), row_marker=marker,
                         partial_total=partial in marker.split(','), principal_commodities=commodities,
                         share_discrepancy=abs(value * 100 / total - float(percent)) > .05)
            found[name] = _row(f'us-{code.lower()}-{y-1}', bounds, props)
    if found.keys() != states.keys() or {r['properties']['rank'] for r in found.values()} != set(range(1, 51)):
        raise ValueError(f'Incomplete states or rankings for MCS {y}')
    return found.values()


def _panel(work):
    current, state_rows = {}, []
    with requests.Session() as session:
        countries, states = _geography(session, work)
        for year, sha in _EDITIONS.items():
            path = _fetch(session, work, _pdf_url(year), sha)
            mines, state_pages = _index(path)
            tables = []
            with pdfplumber.open(path, pages=[*mines, *state_pages]) as pdf:
                for page in pdf.pages:
                    j = page.page_number
                    lines = _lines(page)
                    page.close()
                    citation = _citation(year, j, lines)
                    if j in state_pages:
                        tables.append((citation, lines))
                        continue
                    for row in _mine(lines, citation, mines[j], countries):
                        key = row['id']
                        prior = current[key]['properties'] if key in current else {}
                        props = row['properties']
                        if prior and (prior['report_year'] != year - 1 or props['year'] != year - 2):
                            raise ValueError(f'Conflicting vintage for {key}')
                        for field in _PRIOR:
                            props['prior_' + field] = prior.get(field)
                        props['changed'] = None if not prior else (props['tonnes'], props['status']) != (
                            prior['tonnes'], prior['status'])
                        current[key] = row
            state_rows.extend(_states(tables, states))
            print(f'MCS {year}: {len(current):,} country series entries, {len(state_rows):,} state entries', flush=True)
    if len(current) + sum(row['properties']['changed'] is not None for row in current.values()) != 2 * 8447:
        raise ValueError('Missing country cells in the reviewed editions')
    return current.values(), state_rows


_COMMON = {
    'reports': 'USGS Publications Warehouse index ID; https://pubs.usgs.gov/publication/ followed by this ID.',
    'report_year': 'Year of the Mineral Commodity Summaries edition, not the production year.',
    'page': 'Printed folio of the transcribed row.', 'pdf_page': 'One-based PDF page including front matter.',
    'document': 'USGS PDF with a direct page fragment.', 'pdf_sha256': 'SHA-256 of the reviewed PDF.',
    'table_name': 'Printed table heading, excluding footnote markers and continuation suffix.',
    'year': 'Calendar year of production.', 'row_marker': 'Superscripts on the geographic label, blank if none.',
    'unit': 'Native unit of value.', 'value': 'Production in the stated native unit; null for nonnumeric entries.',
}
_MINE = {
    'country': 'Country or territory, matched to Natural Earth.', 'row_label': 'Geographic row as printed.',
    'commodity': 'Mineral Commodity Summaries chapter.',
    'unit_note': 'Unit caption from preceding chapter page; consult footnotes for exceptions and recovery basis.',
    'entry': 'Production cell including stars and parenthesized note references.',
    'status': 'Numeric, zero (dash), withheld (W), not available (NA), or less than half a unit.',
    'column_marker': 'Mine production heading superscripts; numbers refer to notes on the cited page.',
    'year_marker': 'Year heading superscripts; e denotes estimated.', 'value_marker': 'Cell superscripts.',
    'estimate_marked': 'An explicit e on heading, year, row or entry. Its absence does not imply a final figure.',
    'correction_marked': 'Publisher correction or revision star on row label or value.',
    'tonnes': 'Converted mass on the chapter basis, not necessarily metal or gross ore mass.',
    'total_discrepancy': 'Disclosed numbers including grouped rows differ from the printed world total by over 2%.',
    'changed': 'Mass or disclosure status differs from prior vintage; null without overlap. Not a year-on-year change.',
}
_PRIOR = ('reports', 'report_year', 'page', 'document', 'pdf_sha256', 'entry', 'unit', 'tonnes', 'status',
          'row_label', 'row_marker', 'column_marker', 'year_marker', 'value_marker', 'total_discrepancy')
_STATE = {
    'state': 'U.S. state.', 'usd': 'Production value in nominal U.S. dollars, not inflation adjusted.',
    'rank': 'Published state rank, not recalculated from disclosed figures.',
    'printed_rank': 'Rank as printed, retaining correction stars.', 'status': 'Publication flag: preliminary or estimated.',
    'share': 'Published percentage of U.S. total, not recalculated.',
    'share_discrepancy': 'Share differs from the ratio of printed values by more than 0.05 percentage points.',
    'partial_total': 'State total explicitly marked partial; withheld values go to Undistributed.',
    'principal_commodities': 'Principal commodities as listed; ordering convention varies by edition.',
}


def _dataset(key, title, region, description, method, fields, rows):
    units = {'usd': 'USD', 'share': '%', 'tonnes': 't', 'prior_tonnes': 't'}
    return dict(id='usgs-mcs-' + key, title=title, region=region, topic='Mineral production',
                publisher='U.S. Geological Survey', source=_SOURCE, published=None,
                license='U.S. public domain (USGS); public domain (Natural Earth)', license_url=_RIGHTS,
                description=description, methodology=(
                    'Survey 28 extraction from 27 USGS Mineral Commodity Summaries PDFs, editions 2000–2026. '
                    'Reconstructed rows by glyph position and isolated superscripts before parsing numbers. ' + method +
                    ' Bounds are Natural Earth 1:50m map envelopes (https://www.naturalearthdata.com/about/terms-of-use/), '
                    'not mine locations or historical borders. Dateline crossings can span almost all longitudes.'),
                fields={k: dict(description=v, unit=units.get(k)) for k, v in (_COMMON | fields).items()}, rows=rows)


def build(work: Path):
    mines, states = _panel(work)
    prior = {'prior_' + k: 'Earlier edition, if present: ' + (_COMMON | _MINE)[k] for k in _PRIOR}
    yield _dataset(
        'world-mine-production', 'Mine production by country, 1998–2025', 'World',
        'Annual mine output and revisions for 26 mineral commodities. Compare original figures with the next '
        'edition, including estimate markers, withheld figures, unit changes and links to the printed pages.',
        'One row per chapter, named country or territory and production year. Retained the later of overlapping '
        'columns, with earlier entries alongside. No reserve or refinery columns, regional groups or residuals. '
        'Country coverage varies. Unlisted does not mean zero. Preserve chapter-specific bases (including potash '
        'as K2O equivalent and rhenium recovery estimates). Totals may disagree because of rounding, withholding '
        'or source inconsistencies; no balancing or imputation. Check numbered notes before comparison.',
        _MINE | prior, mines)
    yield _dataset(
        'state-nonfuel-production', 'U.S. state nonfuel mineral production values, 1999–2025', 'United States',
        'Nominal production value, national share, rank and principal minerals for all 50 states, including '
        'preliminary, corrected and partial figures from Table 3.',
        'Joined wrapped state entries across lines and checked all 50 ranks for each year. Preserved reported '
        'percentages and ranks even when rounded values or withheld production do not reconcile. Excludes national '
        'and undistributed totals. Principal commodities are not an exhaustive inventory or always in value order.',
        _STATE, states)
