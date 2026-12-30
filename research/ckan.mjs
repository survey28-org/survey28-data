import { excludedTitle, location, omit, site } from './screens.mjs';

const portals = [
  { region: 'Canada', root: 'https://open.canada.ca/data', route: '/en/dataset/' },
  { region: 'Australia', root: 'https://catalogue.data.wa.gov.au', route: '/dataset/',
    organization: 'department-of-mines-industry-regulation-and-safety', licence: 'cc-by' },
  { region: 'Ireland', root: 'https://data.gov.ie', route: '/dataset/',
    organization: 'geological-survey-of-ireland', licence: 'CC-BY-4.0' },
];
const canadianLicences = new Map([
  ['ca-ogl-lgo', 'Open Government Licence – Canada'],
  ['ab-ogla', 'Open Government Licence – Alberta'],
  ['bc-oglbc', 'Open Government Licence – British Columbia'],
  ['sk-suudl', 'Government of Saskatchewan Standard Unrestricted Use Data Licence (Version 2.0)'],
]);

function licensed(portal, item, record) {
  if (item.license_url !== record.license_url) return false;
  if (portal.region === 'Canada') {
    // CKAN's isopen flag is false even for Alberta's reviewed open licence.
    return item.restrictions === 'unrestricted' && item.license_url?.startsWith('https://') &&
      canadianLicences.has(item.license_id) && canadianLicences.get(item.license_id) === record.license;
  }
  return item.isopen === true && item.license_id === portal.licence &&
    item.license_url === 'https://creativecommons.org/licenses/by/4.0/' &&
    record.license === 'Creative Commons Attribution 4.0 International';
}

const link = /\b(?:https?:\/\/|www\.|doi:|mailto:)|\S+@\S+/i;

function plain(value) {
  return (value ?? '').replace(/&#(x[\da-f]+|\d+);/gi, (_, n) => {
    const code = Number(n.replace(/^x/i, '0x'));
    return code <= 0x10ffff ? String.fromCodePoint(code) : ' ';
  }).replace(/&amp;/g, '&').replace(/&nbsp;/g, ' ').replace(/&quot;/g, '"').replace(/&apos;/g, "'")
    .replace(/<\/?[a-z][^<>]*>/gi, ' ').replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]/g, '')
    .trim().replace(/\s+/g, ' ');
}

function normalized(text) {
  return text.normalize('NFKC').replaceAll('_', ' ');
}

function unsafe(item, title, publisher) {
  const heading = normalized(`${title} ${publisher}`);
  const abstract = normalized(plain(item.notes_translated?.en || item.notes));
  const tags = (item.tags ?? []).map(tag => tag.name);
  const subjects = normalized(plain([...(item.keywords?.en ?? []), ...tags].join(' ')));
  const intro = abstract.slice(0, 640).split(link, 1)[0].trim();
  return !publisher || !title || title.length > 380 || intro.length < 65 ||
    excludedTitle.test(normalized(title)) ||
    link.test(heading) || location.test(heading) || location.test(intro) ||
    omit.test(subjects) || omit.test(heading) || omit.test(abstract) || site.test(heading) || site.test(abstract);
}

function published(item) {
  const value = item.date_published || item.issued;
  if (!/^\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d:\d\d(?:\.\d+)?Z?)?$/.test(value)) return null;
  const day = value.slice(0, 10);
  const date = new Date(day);
  return Number.isFinite(date.getTime()) && date.toISOString().startsWith(day) ? day : null;
}

const dataFormats = new Set(['CSV', 'TSV', 'XLS', 'XLSX', 'ODS', 'PARQUET', 'JSON', 'GEOJSON',
  'SHP', 'TAB', 'GPKG', 'GDB', 'ASC', 'GRD', 'GEOTIFF', 'NETCDF', 'LAS', 'LAZ']);
const notData = /\b(?:brochure|read[ -]?me|metadata|dictionary|code[ -]?book|documentation|schema|guide|manual|legend|report|fact[ -]?sheet|preview|thumbnail|viewer|licen[cs]e|sample file)\b/i;

function fileFormats(resource, item) {
  if (resource.state !== 'active' || resource.package_id !== item.id ||
      (resource.resource_type && !['dataset', 'file', 'data', 'download'].includes(resource.resource_type)) ||
      (resource.access_level && resource.access_level !== 'open') ||
      (resource.section && resource.section !== 'data_downloads') ||
      (resource.resource_locator_function && resource.resource_locator_function !== 'download') ||
      !resource.url?.startsWith('https://') || !URL.canParse(resource.url)) return [];
  const url = new URL(resource.url);
  if (!url.hostname || url.username || url.password || /^(?:text\/html|application\/pdf|image\/(?:jpeg|png))/i.test(resource.mimetype)) return [];
  const name = normalized(plain(resource.name_translated?.en || resource.name));
  const filename = normalized(url.pathname.slice(url.pathname.lastIndexOf('/') + 1));
  if (notData.test(name) || notData.test(filename) || omit.test(name) || site.test(name) ||
      omit.test(normalized(plain(resource.description)))) return [];

  // A ZIP alone doesn't identify its contents. WA advertises several formats
  // on one download entry; Alberta wraps an explicitly labelled grid in ZIP.
  const ext = /\.([a-z0-9]+)$/i.exec(filename)?.[1]?.toUpperCase();
  if (ext && !dataFormats.has(ext) && !/^(?:ZIP|GZ|7Z|NC|TIF|TIFF|TXT)$/.test(ext)) return [];
  const label = (resource.format?.trim() || ext || '').toUpperCase()
    .replace(/\bASCII[ -]GRID\b/g, 'ASC').replace(/\bSHAPEFILE\b/g, 'SHP')
    .replace(/\bGEOPACKAGE\b/g, 'GPKG').replace(/\bNC\b/g, 'NETCDF');
  const formats = label.split(/[\s,;|+/]+/).filter(f => f && f !== 'ZIP');
  if (!formats.every(f => dataFormats.has(f))) return [];
  if (!ext && resource.section !== 'data_downloads' && resource.resource_locator_function !== 'download' &&
      resource.url_type !== 'upload' && !resource.datastore_active) return [];
  return formats;
}

export async function inspect(record, get) {
  const id = /^ckan-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/.exec(record.id)?.[1];
  const portal = portals.find(p => p.region === record.region);
  if (!portal || !id) throw new TypeError('Invalid CKAN identity');
  const evidence = `${portal.root}/api/3/action/package_show?id=${id}`;
  const hold = reason => ({ decision: 'hold', reason, formats: [], resources: 0, evidence });
  if (record.source !== portal.root + portal.route + id || !/^[0-9a-f]{16}$/.test(record.release)) return hold('identity_mismatch');

  const response = await get(evidence);
  const item = response?.result;
  if (response?.success !== true || typeof item?.id !== 'string' || typeof item.state !== 'string' ||
      typeof item.type !== 'string' || typeof item.private !== 'boolean' || !Array.isArray(item.resources)) {
    throw new TypeError('Malformed CKAN package');
  }
  if (item.id !== id) return hold('identity_mismatch');
  if (item.state !== 'active' || item.type !== 'dataset' || item.private ||
      (item.status && !/^(?:active|completed|ongoing|published|current)$/i.test(item.status)) ||
      item.organization.state !== 'active' || item.organization.approval_status !== 'approved') return hold('inactive_dataset');
  if (portal.organization && item.organization.name !== portal.organization) return hold('publisher_changed');
  if (portal.region === 'Australia' && (item.access_level !== 'open' || item.visibility !== 'public')) return hold('restricted_access');
  if (portal.region === 'Canada' && (!item.topic_category.some(t => t === 'geoscientific_information' || t === 'inland_waters') ||
      item.presentation_form?.includes('profile_digital'))) return hold('outside_catalogue');
  if (!licensed(portal, item, record)) return hold('licence_mismatch');

  const title = plain(item.title_translated?.en || item.title);
  const publisher = plain(item.organization.title.split(' | ')[0]);
  if (title !== record.title || publisher !== record.publisher || published(item) !== record.published) return hold('citation_changed');
  if (unsafe(item, title, publisher)) return hold('unsafe_metadata');

  const files = new Set();
  const formats = new Set();
  for (const resource of item.resources) {
    if (typeof resource?.state !== 'string' || typeof resource.package_id !== 'string') {
      throw new TypeError('Malformed CKAN resource');
    }
    if (portal.region === 'Canada' && resource.resource_type !== 'dataset') continue;
    const labels = fileFormats(resource, item);
    if (!labels.length) continue;
    files.add(resource.url);
    for (const label of labels) formats.add(label);
  }
  if (!files.size) return hold('no_data_files');
  return { decision: 'candidate', reason: 'downloadable_data', formats: [...formats].sort().slice(0, 15),
    resources: files.size, evidence };
}
