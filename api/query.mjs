import { Buffer } from 'node:buffer';
import { createHash } from 'node:crypto';
import { invalid, notFound } from './http.mjs';

export const idPattern = /^[a-z0-9][a-z0-9-]{0,95}$/;
export const releasePattern = /^[0-9a-f]{16}$/;
const decimal = /^-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;
const recordParameters = ['bbox', 'relation', 'symbol', 'reference', 'through'];
const geojsonLimit = 1000;

function parameters(url, allowed) {
  const values = Object.create(null);
  for (const [name, value] of url.searchParams) {
    if (!allowed.includes(name)) invalid(`Allowed parameters: ${allowed.join(', ')}.`);
    if (name in values) invalid(`Supply ${name} only once.`);
    values[name] = value;
  }
  return values;
}

function validateRelease(value) {
  if (value !== undefined && !releasePattern.test(value)) {
    invalid('release must contain 16 lowercase hexadecimal characters.');
  }
  return value;
}

function text(name, value) {
  if (value === undefined) return;
  value = value.trim();
  if (!/^[^\x00-\x1f\x7f\ufffd]{1,200}$/u.test(value)) {
    invalid(`${name} must contain 1 to 200 characters of text.`);
  }
  return value;
}

function evidence({ reference, through }) {
  reference = text('reference', reference);
  if (reference && !/^(?:sigeom|bcgs|ygs|gard|usgs|commodity|wamex|legend:[a-z0-9][a-z0-9-]{0,95}):\S.*$/u.test(reference)) {
    invalid('Use a reference from an observation, such as sigeom:GM 62155.');
  }
  if (through !== undefined && !/^(?:18|19|20)\d{2}$/.test(through)) {
    invalid('through must be an inclusive archive year from 1800 to 2099.');
  }
  return { reference, through: through === undefined ? undefined : Number(through) };
}

function catalog(params) {
  const { q, topic, region, indexed, bbox, symbol } = params;
  if (indexed !== undefined && indexed !== 'true' && indexed !== 'false') {
    invalid('indexed must be true or false.');
  }
  if (indexed === 'false' && [bbox, symbol, params.reference, params.through].some(v => v !== undefined)) {
    invalid('Metadata-only records cannot be filtered by bbox, symbol, reference or through.');
  }
  return {
    q: text('q', q), topic: text('topic', topic), region: text('region', region),
    indexed: indexed === undefined ? undefined : indexed === 'true',
    ...recordFilters(params),
  };
}

function coordinates(value, name, size) {
  const parts = value.split(',');
  if (parts.length !== size) invalid(`${name} requires ${size} comma-separated coordinates.`);
  return parts.map((part, index) => {
    const bound = index % 2 === 0 ? 180 : 90;
    const number = Number(part);
    if (!decimal.test(part.trim()) || !(Math.abs(number) <= bound)) {
      invalid(`${name} requires WGS84 longitudes from -180 to 180 and latitudes from -90 to 90.`);
    }
    return number;
  });
}

function boundingBox(value) {
  if (value === undefined) return;
  const box = coordinates(value, 'bbox', 4);
  const [west, south, east, north] = box;
  if (south >= north || west === east || (west === 180 && east === -180)) {
    invalid('bbox must have positive width and south must be less than north.');
  }
  return box;
}

function chemicalSymbol(value) {
  if (value !== undefined && !/^[A-Z][a-z]?$/.test(value)) invalid('Use an element symbol such as Cu or Zn.');
  return value;
}

function recordFilters(params) {
  const bbox = boundingBox(params.bbox);
  const { relation } = params;
  if (relation !== undefined && (!bbox || !['intersects', 'interior'].includes(relation))) {
    invalid('Use relation=intersects or relation=interior with bbox.');
  }
  // Omitted and explicit intersects have the same meaning and cursor, including
  // for URLs issued before relation was introduced.
  return {
    bbox, relation: relation === 'interior' ? relation : undefined,
    symbol: chemicalSymbol(params.symbol), ...evidence(params),
  };
}

function exportQuery(params) {
  const filters = recordFilters(params);
  if (!filters.bbox) invalid('Supply a bbox for the export.');
  const picks = params.datasets?.split(',', 13);
  if (!picks || picks.length > 12) invalid('Choose one to twelve indexed datasets.');
  const ids = new Set();
  const datasets = picks.map(pick => {
    const [dataset, release, extra] = pick.split('@', 3);
    if (!idPattern.test(dataset) || extra !== undefined) invalid('Use dataset or dataset@release.');
    if (ids.has(dataset)) invalid('Choose each dataset only once.');
    ids.add(dataset);
    return { dataset, release: validateRelease(release) };
  });
  filters.relation ??= 'intersects';
  return { kind: 'exports', filters: { datasets, ...filters } };
}

function comparison(query) {
  const bbox = boundingBox(query.bbox);
  if (!bbox) invalid('Supply a bbox to compare signals.');
  const [w, s, e, n] = bbox;
  if ((w > e ? 360 - w + e : e - w) > 10 || n - s > 10) {
    invalid('Compare an area up to 10° wide and 10° high.');
  }
  const specs = query.signals?.split(',');
  if (!specs || specs.length < 2 || specs.length > 4) invalid('Choose two to four signals.');
  const ids = new Set();
  const signals = specs.map(spec => {
    const match = /^([^@:]+)(?:@([^@:]+))?:([a-z][a-z0-9_]*)$/.exec(spec);
    if (!match || !idPattern.test(match[1])) invalid('Use dataset:field or dataset@release:field.');
    const [, dataset, release, field] = match;
    if (ids.has(dataset)) invalid('Choose a different dataset for each signal.');
    ids.add(dataset);
    return { dataset, release: validateRelease(release), field };
  });
  return { kind: 'compare', filters: { bbox, signals, symbol: chemicalSymbol(query.symbol) } };
}

function observations(params) {
  const { dataset, release, bbox, near, radius_km } = params;
  if (dataset !== undefined && !idPattern.test(dataset)) invalid('Invalid dataset ID.');
  if (release !== undefined && !dataset) invalid('release requires dataset.');
  if (bbox !== undefined && near !== undefined) invalid('Use either bbox or near, not both.');
  if (radius_km !== undefined && near === undefined) invalid('radius_km requires near.');
  if (!dataset && [bbox, near, params.reference, params.through].every(v => v === undefined)) {
    invalid('Supply dataset, bbox, near, reference or through.');
  }

  const filters = { dataset, release: validateRelease(release), ...recordFilters(params) };
  if (near !== undefined) {
    filters.near = coordinates(near, 'near', 2);
    const radius = radius_km ?? '50';
    filters.radius = Number(radius);
    if (!decimal.test(radius.trim()) || !(filters.radius > 0 && filters.radius <= 500)) {
      invalid('radius_km must be greater than 0 and at most 500.');
    }
  }
  return filters;
}

// A checksum binds the seek key to this resource and its normalized filters, not
// the page size. This is a public position, not a credential or authorization.
function cursor(kind, filters, keys) {
  const tag = createHash('sha256').update(JSON.stringify([kind, filters, keys])).digest('base64url').slice(0, 16);
  return Buffer.from([tag, ...keys].join('.')).toString('base64url');
}

function position(kind, filters, token) {
  if (token === undefined) return;
  if (!/^[a-zA-Z0-9_-]{1,280}$/.test(token)) invalid('Invalid cursor.');
  const [, ...keys] = Buffer.from(token, 'base64url').toString('latin1').split('.');
  const valid = kind === 'observations'
    ? keys.length === 2 && keys.every(key => idPattern.test(key)) && (!filters.dataset || filters.dataset === keys[0])
    : keys.length === 1 && (kind === 'releases' ? releasePattern : idPattern).test(keys[0]);
  if (!valid || token !== cursor(kind, filters, keys)) invalid('Invalid cursor for these filters.');
  return keys;
}

function list(kind, filters, { limit = '50', cursor }) {
  if (!/^[1-9]\d{0,2}$/.test(limit) || Number(limit) > 200) {
    invalid('limit must be an integer from 1 to 200.');
  }
  return { kind, filters, limit: Number(limit), after: position(kind, filters, cursor) };
}

export function parseQuery(url) {
  if (url.pathname === '/v1/facets') {
    if (url.search) invalid('This endpoint takes no parameters.');
    return { kind: 'facets', filters: {} };
  }
  if (url.pathname === '/v1/compare') return comparison(parameters(url, ['bbox', 'signals', 'symbol']));
  if (url.pathname === '/v1/exports') return exportQuery(parameters(url, ['datasets', ...recordParameters]));
  if (url.pathname === '/v1/timeline') {
    const params = parameters(url, ['dataset', 'release', 'bbox', 'relation', 'through']);
    if (!params.dataset) invalid('Supply an archive dataset.');
    return { kind: 'timeline', filters: observations(params) };
  }
  if (url.pathname === '/v1/datasets') {
    const params = parameters(url, ['q', 'topic', 'region', 'indexed', ...recordParameters, 'limit', 'cursor']);
    return list('datasets', catalog(params), params);
  }
  if (url.pathname === '/v1/observations') {
    const params = parameters(url, ['dataset', 'release', 'near', 'radius_km', ...recordParameters,
      'limit', 'cursor', 'format', 'download']);
    if (params.format !== undefined && params.format !== 'geojson') invalid('Use format=geojson or omit format for JSON.');
    if (params.format && !params.dataset) invalid('GeoJSON requires one dataset.');
    const filters = observations(params);
    if (params.format) filters.format = params.format;
    if (params.download !== undefined) {
      if (!params.format || !['true', 'false'].includes(params.download)) {
        invalid('download must be true or false and requires format=geojson.');
      }
      if (params.download === 'true') {
        if (params.limit !== undefined || params.cursor !== undefined) invalid('Omit limit and cursor for a complete download.');
        return { kind: 'observations', filters, limit: geojsonLimit, download: true };
      }
    }
    return list('observations', filters, params);
  }
  const match = /^\/v1\/datasets\/([^/]+)(\/releases)?$/.exec(url.pathname);
  if (!match) notFound('Unknown endpoint. See /v1 for available endpoints.');
  const dataset = match[1];
  if (!idPattern.test(dataset)) invalid('Invalid dataset ID.');
  if (match[2]) return list('releases', { dataset }, parameters(url, ['limit', 'cursor']));
  const { release } = parameters(url, ['release']);
  return { kind: 'dataset', filters: { dataset, release: validateRelease(release) } };
}

// Intersect the original rectangles, never their centres or resampled values.
// Latitude bands limit candidate joins. Only emit a pair in the first band
// of its intersection, even if a coarse cell extends over several bands.
function overlaps([west, south, east, north], signals) {
  const windows = west < east ? [[west, east]] : [[west, 180], [-180, east]];
  let parts = windows.filter(([w, e]) => w < e).map(([w, e]) => ({ w, e, s: south, n: north, ids: [] }));
  for (const { cells } of signals) {
    if (!parts.length) break;
    const bands = new Map();
    for (const [id, cell] of Object.entries(cells)) {
      const [, s, , n] = cell.bbox;
      for (let y = Math.floor(Math.max(s, south)); y < Math.min(n, north); y++) {
        if (!bands.has(y)) bands.set(y, []);
        bands.get(y).push([id, cell.bbox, cell.context.symbol]);
      }
    }
    const next = [];
    for (const part of parts) {
      for (let y = Math.floor(part.s); y < part.n; y++) {
        const band = bands.get(y);
        if (!band) continue;
        for (const [id, box, symbol] of band) {
          if (part.w >= box[2] || part.e <= box[0]) continue;
          // Records for different elements can occupy the same footprint.
          if (part.symbol && symbol && part.symbol !== symbol) continue;
          const s = Math.max(part.s, box[1]);
          const n = Math.min(part.n, box[3]);
          if (s >= n || Math.floor(s) !== y) continue;
          if (next.length === 5000) invalid('Over 5,000 spatial matches. Narrow the box or filter assays by symbol.');
          next.push({ w: Math.max(part.w, box[0]), e: Math.min(part.e, box[2]), s, n,
            symbol: symbol ?? part.symbol, ids: [...part.ids, id] });
        }
      }
    }
    parts = next;
  }
  return parts.sort((a, b) => b.n - a.n || a.w - b.w).map(p => p.ids);
}

function comparisonResult(url, filters, data) {
  const { bbox } = filters;
  if (data.length !== filters.signals.length) notFound('Dataset or release not found.');
  const signals = data.map(({ field, cells, ...dataset }) => {
    if (!Object.hasOwn(dataset.fields, field)) invalid(`No field ${field} in ${dataset.id}.`);
    return { dataset, field, cells };
  });
  if (filters.symbol && !signals.some(s => s.dataset.fields.symbol)) invalid('symbol requires an assay dataset.');
  url.searchParams.set('signals', signals.map(({ dataset: d, field }) => `${d.id}@${d.release}:${field}`).join(','));
  return { bbox, pinned: url.href, signals, overlaps: overlaps(bbox, signals) };
}

function exportManifest(url, { datasets, ...selection }, data) {
  if (data.length !== datasets.length) notFound('Dataset or release not found.');
  // Build every link from the same normalized filters, never from an unpinned
  // catalog query or a cursor that reflects only part of the selection.
  url.search = '';
  for (const [name, value] of Object.entries(selection)) {
    if (value !== undefined) url.searchParams.set(name, value);
  }
  const filters = url.searchParams.toString();
  const totals = { matched: 0, count: 0, bytes: 0 };
  const layers = data.map(({ matched, ...dataset }) => {
    const { id, release, count, bytes } = dataset;
    if (!count) invalid(`${id}@${release} is metadata only. Choose indexed releases.`);
    totals.matched += matched;
    totals.count += count;
    totals.bytes += bytes;
    const metadata = `${url.origin}/v1/datasets/${id}?release=${release}`;
    const observations = `${url.origin}/v1/observations?dataset=${id}&release=${release}&${filters}`;
    const geojson = `${observations}&format=geojson`;
    return {
      dataset, matched, metadata, observations,
      geojson: {
        page: `${geojson}&limit=200`,
        download: matched <= geojsonLimit ? `${geojson}&download=true` : null,
      },
    };
  });
  url.searchParams.set('datasets', data.map(d => `${d.id}@${d.release}`).join(','));
  return { ...selection, pinned: url.href, totals, layers };
}

function nextPage(url, kind, filters, limit, data) {
  if (data.length <= limit) return null;
  data.pop();
  const last = data.at(-1);
  const keys = kind === 'observations' ? [last.dataset, last.id]
    : kind === 'releases' ? [last.release] : [last.id];
  url.searchParams.set('cursor', cursor(kind, filters, keys));
  return url.href;
}

function feature(row, metadata) {
  const { dataset, release, id, bbox } = row;
  const [w, s, e, n] = bbox;
  const properties = {
    s28_dataset: dataset, s28_release: release, s28_id: id,
    s28_metadata: metadata, s28_references: JSON.stringify(row.references),
  };
  // Keep the provenance when a GIS drops collection-level foreign members.
  // Escape the whole prefix, not just today's reserved names, to avoid collisions.
  for (const key in row.properties) {
    const value = row.properties[key];
    properties[key.startsWith('s28_') ? `s28_${key}` : key] =
      value !== null && typeof value === 'object' ? JSON.stringify(value) : value;
  }
  return {
    type: 'Feature', id: `${dataset}@${release}:${id}`, bbox,
    geometry: { type: 'Polygon', coordinates: [[[w, s], [e, s], [e, n], [w, n], [w, s]]] },
    properties,
  };
}

function featureCollection(url, { filters, limit, download }, data) {
  const [first] = data;
  if (!first) notFound('Dataset or release not found.');
  if (first.count === 0) invalid('GeoJSON requires an indexed release. Choose a dataset with indexed=true.');
  if (first.id === null) data.pop(); // The unmatched side of the release join.
  if (download && data.length > limit) {
    invalid(`Over ${limit} features. Narrow your filters, omit download to page, or use the full GeoParquet file.`);
  }

  const { dataset, release } = first;
  url.searchParams.set('release', release);
  if (!download) url.searchParams.set('limit', limit);
  const pinned = url.href;
  const metadata = `${url.origin}/v1/datasets/${dataset}?release=${release}`;
  const next = nextPage(url, 'observations', { ...filters, release }, limit, data);
  const links = [
    { rel: 'self', href: pinned, type: 'application/geo+json' },
    { rel: 'describedby', href: metadata, type: 'application/json' },
  ];
  if (next) links.push({ rel: 'next', href: next, type: 'application/geo+json' });
  return {
    type: 'FeatureCollection', dataset, release, pinned, metadata, links, next,
    numberReturned: data.length, features: data.map(row => feature(row, metadata)),
  };
}

export function page(url, query, data) {
  const { kind, limit, filters, after } = query;
  if (filters.format === 'geojson') return featureCollection(url, query, data);
  if (kind === 'facets') return data[0];
  if (kind === 'compare') return comparisonResult(url, filters, data);
  if (kind === 'exports') return exportManifest(url, filters, data);
  if (kind === 'timeline') {
    const [archive] = data;
    if (!archive) notFound('Dataset or release not found.');
    if (!archive.years) invalid('Choose annual disclosure cohorts with available_year and reports.');
    url.searchParams.set('release', archive.release);
    return { ...archive, pinned: url.href };
  }
  if (kind === 'dataset' || (kind === 'releases' && !after)) {
    if (!data.length) notFound('Dataset or release not found.');
    if (kind === 'dataset') return data[0];
  }
  return { data, next: nextPage(url, kind, filters, limit, data) };
}
