import { excludedTitle, location, omit, site } from './screens.mjs';

const registry = 'https://api.datacite.org/dois';
const repositories = new Map([
  ['United States', { client: 'usgs.prod', host: /^(?:[a-z0-9-]+\.)*(?:usgs|sciencebase)\.gov$/ }],
  ['Australia', { client: 'ardcx.ga', host: /^(?:[a-z0-9-]+\.)*(?:geoscience|ga)\.gov\.au$/ }],
]);

// DataCite's metadata waiver is not a licence for the files. Match the single
// dataset identifier from catalog._rights and reject conflicting terms.
const licences = new Map([
  ['cc0-1.0', { name: 'CC0 1.0 Universal', url: 'https://creativecommons.org/publicdomain/zero/1.0/',
    label: 'Creative Commons Zero v1.0 Universal' }],
  ['cc-by-4.0', { name: 'Creative Commons Attribution 4.0 International', url: 'https://creativecommons.org/licenses/by/4.0/' }],
]);

function licensed(record, rights) {
  if (rights.length !== 1) return false;
  const [entry] = rights;
  const licence = licences.get(entry.rightsIdentifier?.toLowerCase());
  return licence && record.license === licence.name && record.license_url === licence.url &&
    (!entry.rightsIdentifierScheme || entry.rightsIdentifierScheme === 'SPDX') &&
    (!entry.rightsUri || entry.rightsUri === licence.url || entry.rightsUri === licence.url + 'legalcode') &&
    (!entry.rights || entry.rights === licence.name || entry.rights === licence.label);
}

function official(url, repository, download = false) {
  if (!URL.canParse(url)) return false;
  const target = new URL(url);
  return (target.protocol === 'https:' || (!download && target.protocol === 'http:')) &&
    !target.username && !target.password && !target.port && repository.host.test(target.hostname);
}

const restricted = /\b(?:embargoed|restricted access|access restricted|(?:on|upon) request|not (?:publicly )?available|no longer available|metadata only|no measurements)\b/i;

function plain(text) {
  return text.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]/g, '').replace(/\s+/g, ' ').trim();
}

function unsafe(title, publisher, attributes) {
  const text = plain([publisher, ...attributes.titles.map(t => t.title), ...attributes.descriptions.map(d => d.description)]
    .join(' ')).normalize('NFKC').replaceAll('_', ' ');
  const subjects = plain(attributes.subjects.map(s => s.subject).join(' ')).normalize('NFKC').replaceAll('_', ' ');
  return omit.test(text) || omit.test(subjects) || site.test(text) || restricted.test(text) ||
    excludedTitle.test(title.normalize('NFKC').replaceAll('_', ' ')) || /https?:\/\/|www\.|doi:|mailto:|@/i.test(`${title} ${publisher}`) ||
    /<\/?[a-z]|&#/i.test(text) || /<\/?[a-z]|&#/i.test(subjects) || location.test(text.replace(/https?:\/\/\S+/gi, ' '));
}

const formatsByType = new Map([
  ['csv', 'CSV'], ['text/csv', 'CSV'], ['tsv', 'TSV'], ['text/tab-separated-values', 'TSV'],
  ['xls', 'XLS'], ['application/vnd.ms-excel', 'XLS'], ['xlsx', 'XLSX'],
  ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'XLSX'],
  ['parquet', 'Parquet'], ['dbf', 'DBF'], ['gpkg', 'GPKG'], ['shp', 'SHP'], ['shapefile', 'SHP'],
  ['geojson', 'GeoJSON'], ['application/geo+json', 'GeoJSON'], ['netcdf', 'NetCDF'], ['nc', 'NetCDF'],
  ['geotiff', 'GeoTIFF'], ['hdf5', 'HDF5'], ['h5', 'HDF5'], ['xyz', 'XYZ'],
]);
const measured = /\b(?:measurements?|measured|observations?|concentrations?|analytical results|geochemical analyses|assay results|production quantities|time series|streamflow records|water levels|depth soundings)\b/i;
const tabular = /\b(?:data tables?|tables? of (?:measurements|results|observations)|tabular data|spreadsheets?|comma[- ]separated values)\b/i;
const obsolete = new Set(['IsPreviousVersionOf', 'IsObsoletedBy', 'IsReplacedBy']);

export async function inspect(record, get) {
  const doi = /^https:\/\/doi\.org\/(10\.\d{4,6}\/[a-z0-9]+(?:\/[a-z0-9]+)?)$/.exec(record.source)?.[1];
  const evidence = doi && doi.length <= 92 ? `${registry}/${doi}` : registry;
  const hold = reason => ({ decision: 'hold', reason, formats: [], resources: 0, evidence });
  const repository = repositories.get(record.region);
  if (!repository || !doi || doi.length > 92 || record.id !== 'doi-' + doi.replace(/[./]/g, '-') ||
      !/^[a-f0-9]{16}$/.test(record.release)) return hold('invalid_citation');

  // Resolve the exact identifier, not a registry-wide search. The caller
  // bounds the response even when a record includes its original XML.
  const response = await get(evidence);
  if (response === null) return hold('not_findable');
  const { id, type, attributes: a, relationships } = response.data;
  const client = relationships.client.data.id;
  if (type !== 'dois' || typeof id !== 'string' || typeof a.doi !== 'string' || typeof client !== 'string' ||
      typeof a.state !== 'string' || typeof a.isActive !== 'boolean' || typeof a.types.resourceTypeGeneral !== 'string' ||
      ![a.titles, a.descriptions, a.dates, a.rightsList, a.subjects, a.relatedIdentifiers, a.relatedItems,
        a.formats, a.contentUrl ?? []].every(Array.isArray)) throw new Error('Invalid DataCite record');
  if (id !== doi || a.doi !== doi || client !== repository.client || !official(a.url, repository)) return hold('identity_mismatch');
  if (a.state !== 'findable' || !a.isActive || a.types.resourceTypeGeneral !== 'Dataset' ||
      a.relatedIdentifiers.some(r => obsolete.has(r.relationType)) || a.relatedItems.some(r => obsolete.has(r.relationType)) ||
      a.dates.some(d => d.dateType === 'Withdrawn' || (d.dateType === 'Available' && Date.parse(d.date) > Date.now()))) return hold('not_current');
  if (!licensed(record, a.rightsList)) return hold('unsupported_license');

  const title = plain(a.titles.find(t => !t.titleType)?.title ?? '');
  const publisher = plain(typeof a.publisher === 'string' ? a.publisher : a.publisher.name);
  const issued = a.dates.find(d => d.dateType === 'Issued')?.date;
  const day = /^\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d:\d\d(?:\.\d+)?Z?)?$/.test(issued) ? issued.slice(0, 10) : null;
  if (!title || title.length > 380 || title !== record.title || !publisher || publisher !== record.publisher ||
      day !== record.published || Date.parse(issued) > Date.now()) return hold('citation_changed');
  if (unsafe(title, publisher, a)) return hold('excluded_metadata');
  const abstract = plain(a.descriptions.find(d => d.descriptionType === 'Abstract')?.description ?? '');
  if (abstract.length < 65 || abstract.toLowerCase() === title.toLowerCase() || !measured.test(abstract)) return hold('no_measurement_evidence');

  // Formats and prose are hints, not file counts. Count only distinct explicit
  // data links on the official host, without following or publishing them.
  const formats = new Set();
  for (const label of a.formats) {
    const format = formatsByType.get(label.trim().toLowerCase());
    if (format) formats.add(format.toUpperCase());
  }
  const files = new Set();
  for (const url of a.contentUrl ?? []) {
    if (!official(url, repository, true)) continue;
    const path = new URL(url).pathname;
    const format = formatsByType.get(path.slice(path.lastIndexOf('.') + 1).toLowerCase());
    if (format) {
      files.add(path);
      formats.add(format.toUpperCase());
    }
  }
  if (!formats.size && !tabular.test(abstract)) return hold('no_data_format');
  return { decision: 'candidate', reason: 'measurement_data', formats: [...formats], resources: files.size, evidence };
}
