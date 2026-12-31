"""Dissolved lithium from two AGS Saline Aquifer Project field campaigns.

DIG 2019-0029 republishes these determinations with a report key and a
common volume basis. Do not publish the compilation as another survey or
include its older mixed-source series with differing detection conventions.
"""
from collections import defaultdict
from hashlib import sha256
from html import unescape
import json
from math import floor, fsum
from pathlib import Path
import re
from xml.etree import ElementTree

import requests


_CANADA = 'https://open.canada.ca/data'
_ALBERTA = 'https://open.alberta.ca'
_LICENCE = _ALBERTA + '/licence'
_PUBLISHER = 'Alberta Energy Regulator / Alberta Geological Survey'
_GEO = 'https://geodiscover.alberta.ca/geoportal/rest/metadata/item/'
_ITEM = 'fd251450944c4bb6b8867c8269ab4408'
_CATALOGUE = 'https://www.arcgis.com/sharing/rest/content/items/' + _ITEM
_SERVICE = ('https://services2.arcgis.com/jQV6VMr2Loovu7GU/arcgis/rest/services/'
            'Lithium_Content_in_Formation_Water/FeatureServer')
_DICTIONARY_SHA = '72737571d5feeb78955101a82802f07e6f2a517884294777c7a88066b09c0d30'
_QUERY_SHA = '34d6bf2e0b258ca8217d3c1e4dcf52ce80850d2d2633f3d2950acf09bc41ac5d'
_COLUMNS = 'OBJECTID,AGS_LITHID,UWI,Long_NAD83,Lat_NAD83,Li_mg_L,Li_mg_L_No,Date_Samp,Report_No,Reference'
_REPORTS = {
    'AGS DIG 2011-0007': dict(
        uid='12d215b1-40df-4f91-a805-1629781b1480', published='2011-06-28', year=2010, count=38,
        xml='14e78ce0e58b4460b8eb64e208f8228f', sha='e3cfe993077ee16e1f9d57b8d7bcf35ce4df9f15a5ef95226eacf715dc53bf65',
        authors='Huff, G.F., Stewart, S.A., Riddell, J.T.F. and Chisholm, S. (2011)'),
    'AGS DIG 2012-0001': dict(
        uid='98fa0fd0-888f-4772-ba10-cf3ef950b395', published='2012-03-01', year=2011, count=39,
        xml='c48ec10139f742b984d66bf1e5b52df1', sha='5800de27dab17984fb2275090ae624918f51d9e21bdf6d4198ee7c5759bda96a',
        authors='Huff, G.F., Bechtel, D.J., Stewart, S.A., Brock, E. and Heikkinen, C. (2012)'),
}
_FIELDS = {
    'positions': ('Distinct sampled positions, one dissolved lithium determination each.', 'positions'),
    'li_p25': ('Lower quartile of dissolved lithium concentrations.', 'mg/L'),
    'li_median': ('Median dissolved lithium concentration.', 'mg/L'),
    'li_p75': ('Upper quartile of dissolved lithium concentrations.', 'mg/L'),
    'li_mean': ('Arithmetic mean dissolved lithium concentration.', 'mg/L'),
}


def _get(session, url, digest=None, **params):
    with session.get(url, params=params, timeout=(10, 45), allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200 or (digest and sha256(response.content).hexdigest() != digest):
            raise ValueError(f'Review changed AGS input: {url}')
        return response.content


def _rights(session):
    # Ignore the evolving page furniture, but pin the full text of OGL Alberta 2.2.
    page = _get(session, _LICENCE).decode()
    text = ' '.join(unescape(re.sub('<[^>]*>', ' ', page)).split())
    end = 'date you accessed the information.'
    terms = text[text.index('You are encouraged to use the Information'):text.index(end) + len(end)]
    if sha256(terms.encode()).hexdigest() != '7e6647ed19ef25c8c998132745c145dfadafe58d90ea72bb681c6c3c2aa8094d':
        raise ValueError('Review revised Open Government Licence – Alberta')

    # The reviewed AGS dictionary also specifies NAD83, both source reports,
    # the density conversion to mg/L and the exact public-use terms.
    dictionary = ElementTree.fromstring(_get(session, _CATALOGUE + '/info/metadata/metadata.xml', _DICTIONARY_SHA))
    item = json.loads(_get(session, _CATALOGUE, f='json'))
    if (item['id'] != _ITEM or item['owner'] != 'alberta-geological-survey' or item['url'] != _SERVICE
            or item['access'] != 'public' or item['licenseInfo'] != dictionary.findtext('.//useLimit')
            or item['accessInformation'] != dictionary.findtext('.//idCredit')):
        raise ValueError('Review AGS DIG 2019-0029 distribution or rights')


def _publication(session, report, spec):
    uid = spec['uid']
    name = report.removeprefix('AGS ').replace(' ', '_').replace('-', '_')
    xml = _GEO + spec['xml'] + '/xml'
    archive = f'https://static.ags.aer.ca/files/document/DIG/{name}.zip'
    for base, licence in ((_CANADA, 'ab-ogla'), (_ALBERTA, 'OGLA')):
        package = json.loads(_get(session, base + '/api/3/action/package_show', id=uid))['result']
        if base == _CANADA:
            public = (package['organization']['name'] == 'ab' and package['restrictions'] == 'unrestricted'
                      and package['date_published'][:10] == spec['published'])
        else:
            public = (package['organization']['name'] == 'albertaenergyregulator' and package['isopen']
                      and package['sensitivity'] == 'unrestricted' and package['date_issued'] == spec['published'])
        resources = {r['url'] for r in package['resources'] if r['state'] == 'active' and r['package_id'] == uid}
        if (not public or package['id'] != uid or package['private'] or package['state'] != 'active'
                or package['license_id'] != licence or package['license_url'] != _LICENCE
                or package['license_title'] != 'Open Government Licence - Alberta' or not {xml, archive} <= resources):
            raise ValueError(f'Review {report} rights or crosswalk at {base}')
    # Pin the source's legal constraints, sample preparation and mapped point
    # census. The 2011 field season's abstract counts samples, not mapped wells.
    metadata = ElementTree.fromstring(_get(session, xml, spec['sha']))
    if int(metadata.findtext('.//{*}geometricObjectCount/{*}Integer')) != spec['count']:
        raise ValueError(f'Changed position census for {report}')


def _samples(session):
    layer = _SERVICE + '/0'
    info = json.loads(_get(session, layer, f='json'))
    aliases = {field['name']: field['alias'] for field in info['fields']}
    if (info['serviceItemId'] != _ITEM or info['geometryType'] != 'esriGeometryPoint'
            or aliases['Li_mg_L'] != 'Lithium (mg/L)' or aliases['Li_mg_L_No'] != 'Lithium (mg/L) [2]'
            or aliases['Long_NAD83'] != 'Longitude (NAD83)' or aliases['Lat_NAD83'] != 'Latitude (NAD83)'):
        raise ValueError('Review AGS lithium units or datum')
    query = layer + '/query'
    where = 'Report_No IN (' + ','.join(f"'{report}'" for report in _REPORTS) + ')'
    ids = json.loads(_get(session, query, f='json', where=where, returnIdsOnly='true'))['objectIds']
    page = json.loads(_get(session, query, _QUERY_SHA, f='json', where=where, returnGeometry='false',
                           outFields=_COLUMNS, orderByFields='OBJECTID'))
    rows = [feature['attributes'] for feature in page['features']]
    if (page.get('exceededTransferLimit') or [r['OBJECTID'] for r in rows] != sorted(ids)
            or len(set(ids)) != len(rows) or len({r['AGS_LITHID'] for r in rows}) != len(rows)
            or len({r['UWI'] for r in rows}) != len(rows)):
        raise ValueError('Incomplete or duplicate AGS saline aquifer samples')
    positions = set()
    bins = {report: defaultdict(list) for report in _REPORTS}
    for row in rows:
        report = row['Report_No']
        x, y = row['Long_NAD83'], row['Lat_NAD83']
        # Li_mg_L_No alone can turn a censored result into its limit. Parse
        # the unqualified text as float even when JSON gives a whole number.
        if not re.fullmatch(r'[0-9]+\.[0-9]', row['Li_mg_L']):
            raise ValueError(f'Unsupported AGS lithium qualifier for {report}')
        value = float(row['Li_mg_L'])
        if (not row['Reference'].endswith(report.removeprefix('AGS '))
                or not row['Date_Samp'].endswith(f"-{_REPORTS[report]['year']}")
                or not (-115 < x < -112 and 52 < y < 55) or (x, y) in positions
                or value <= 0 or value != row['Li_mg_L_No']):
            raise ValueError(f'Invalid or duplicate AGS determination for {report}')
        positions.add((x, y))
        bins[report][floor(x), floor(y)].append(value)
    for report, cells in bins.items():
        if sum(map(len, cells.values())) != _REPORTS[report]['count']:
            raise ValueError(f'Incomplete mapped coverage for {report}')
    return bins


def _rows(cells):
    for (x, y), values in cells.items():
        n = len(values)
        if n < 5:
            continue
        values.sort()
        props = dict(positions=n, li_p25=values[(n-1)//4], li_median=values[(n-1)//2],
                     li_p75=values[(3*n-1)//4], li_mean=round(fsum(values) / n, 1))
        yield dict(id=f'd{-x}-{y}', west=x, south=y, east=x+1, north=y+1, properties=props)


def build(work: Path):
    with requests.Session() as session:
        session.headers['User-Agent'] = 'Survey28/1.0 (+https://survey28.org)'
        _rights(session)
        for report, spec in _REPORTS.items():
            _publication(session, report, spec)
        bins = _samples(session)
    for report, spec in _REPORTS.items():
        year = spec['year']
        rows = list(_rows(bins[report]))
        kept = sum(r['properties']['positions'] for r in rows)
        note = ' The abstract reports 40 samples, but the AGS spatial inventory has 39 points.' if year == 2011 else ''
        yield dict(id='ckan-' + spec['uid'], source=_CANADA + '/en/dataset/' + spec['uid'],
                   title=f'Alberta Saline Aquifer Project: dissolved lithium in formation water, {year}',
                   publisher=_PUBLISHER, region='Alberta, Canada', topic='Groundwater', published=spec['published'],
                   license='Open Government Licence – Alberta', license_url=_LICENCE,
                   description=(f'Lithium concentrations in filtered water from oil wells sampled around Edmonton in '
                                f'{year}. Regional summaries span several geological units and depths.'),
                   methodology=(
                       'Contains information licensed under the Open Government Licence – Alberta. '
                       f'Source: {_PUBLISHER}. Survey 28 adaptation of {spec["authors"]}, Water Geochemical Data, '
                       f'Saline Aquifer Project, {report} ({_GEO}{spec["xml"]}/xml). Exova Laboratories analyzed '
                       'separated water filtered through glass wool and a 0.45 µm cartridge, chilled and acidified '
                       'with nitric acid for cations. Instrument not specified. Lithium only, as republished by '
                       'Lopez, G.P., Weiss, J.A. and Pawlowicz, J.G. (2020), AER/AGS DIG 2019-0029, '
                       f'{_SERVICE}/0. AGS multiplied mg/kg by density to report mg/L. Match Report_No and sample '
                       'year; require positive, unqualified Li_mg_L equal to Li_mg_L_No and unique samples, wells '
                       f'and positions across both campaigns. Retain {kept} of {spec["count"]} mapped positions.'
                       f'{note} Use NAD83 longitude and latitude as approximate WGS84. Require five positions per '
                       '1° cell per campaign. Nearest-rank quartiles (lower middle for even counts); mean rounded '
                       'to 0.1 mg/L. Not a water safety or resource assessment. Joint two-report JSON query '
                       f'in OBJECTID order, SHA-256 {_QUERY_SHA}.'),
                   fields={name: dict(description=d, unit=u) for name, (d, u) in _FIELDS.items()}, rows=rows)
