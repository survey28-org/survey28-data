import spec from '../openapi.json' with { type: 'json' };
import { readRows } from './database.mjs';
import { download } from './download.mjs';
import { HttpError, errorResponse, invalid, json, methods, preflight } from './http.mjs';
import { page, parseQuery } from './query.mjs';

const base = 'https://api.survey28.org/v1';
const discovery = {
  name: 'Survey 28 natural resources API',
  version: 'v1',
  openapi: 'https://api.survey28.org/openapi.json',
  datasets: `${base}/datasets`,
  facets: `${base}/facets`,
  examples: {
    indexed: `${base}/datasets?indexed=true`,
    dataset: `${base}/datasets/nt-drilling`,
    releases: `${base}/datasets/nt-drilling/releases`,
    observations: `${base}/observations?dataset=nt-drilling&limit=5`,
    geojson: `${base}/observations?dataset=nt-drilling&format=geojson&limit=5`,
    geojsonDownload: `${base}/observations?dataset=nt-drilling&format=geojson&download=true`,
    exports: `${base}/exports?datasets=us-soil-geochemistry,emag2&bbox=-124,38,-122,40&relation=interior`,
    reference: `${base}/datasets?reference=sigeom:GM%2062155`,
    history: `${base}/observations?dataset=quebec-examine-history&through=1980&limit=3`,
    timeline: `${base}/timeline?dataset=quebec-examine-history&through=1980`,
    compare: `${base}/compare?bbox=118.5,-26.5,119,-26&signals=au-mineral-occurrences:records,ga-gravity-201063:bouguer_median`,
  },
  usage: [
    'No API key required. Search datasets with q, topic, region, indexed, bbox, symbol, reference or through. Follow next for more results.',
    'With record filters, matched counts records passing all filters; count covers the entire release.',
    'Follow an observation’s references one at a time with reference on datasets or observations. These are exact archive, study or local legend keys, not spatial joins.',
    'through=YYYY includes only records with an explicit available_year no later than YYYY. This dates archive dissemination, not discovery or availability of later interpretations.',
    'Filter observations by dataset, bbox=west,south,east,north or near=longitude,latitude with optional radius_km. Coordinates are WGS84.',
    'With bbox, use relation=interior for positive-area intersections only. By default touching edges and corners also count. Compare always requires positive area.',
    'At /v1/exports supply bbox and datasets=id,id@release (up to 12). Save pinned. Each layer includes its full GeoParquet metadata, matched count and filtered GeoJSON links.',
    'Use release with a dataset ID to pin a version. Indexed releases include a GeoParquet download URL and SHA-256 checksum.',
    'For one indexed dataset, format=geojson returns full regional polygons. Save pinned and follow next until null. Add download=true instead of limit and cursor for a complete selection of up to 1,000 features.',
    'Compare two to four datasets at /v1/compare with bbox and signals=dataset:field,dataset:field. Save pinned for reproduction.',
    'Check each dataset’s source, license, field definitions and methodology before using the data.',
  ],
};

function geoHeaders({ dataset, release, links, features }, download) {
  const name = `${dataset}-${release}`;
  const page = features.length ? `-page-${features[0].properties.s28_id}` : '-empty';
  return {
    'Content-Type': 'application/geo+json',
    'Content-Disposition': download ? `attachment; filename="${name}.geojson"` : `inline; filename="${name}${page}.geojson"`,
    Link: links.map(({ href, rel, type }) => `<${href}>; rel="${rel}"; type="${type}"`).join(', '),
  };
}

async function api(request, url, env, ctx) {
  if (url.pathname === '/' || url.pathname === '/v1' || url.pathname === '/openapi.json') {
    if (url.search) invalid('This endpoint takes no parameters.');
    return json(request, url.pathname === '/openapi.json' ? spec : discovery, 'public, max-age=300');
  }

  const query = parseQuery(url);
  const { q, bbox, near, reference, release } = query.filters;
  // Don't store free-text or location searches. Only populate the edge cache
  // from successful public first-page GETs, never ranges, errors or files.
  const privateRequest = q || bbox || near || reference || request.headers.has('Authorization') ||
    /\bno-store\b/i.test(request.headers.get('Cache-Control'));
  const cacheable = !privateRequest && request.method === 'GET' && !query.after && !query.download &&
    !request.headers.has('Range') && !/\bno-cache\b/i.test(request.headers.get('Cache-Control'));
  const cache = cacheable && globalThis.caches?.default;
  const ttl = release ? 3600 : 60;
  const policy = `public, max-age=${ttl}`;
  if (cache) {
    const hit = await cache.match(request.url);
    if (hit && Number(hit.headers.get('Age')) < ttl) {
      // The zone's minimum browser TTL can replace max-age on a Cache API
      // hit. Keep the age but enforce the same lifetime as an origin response.
      const response = new Response(hit.body, hit);
      response.headers.set('Cache-Control', policy);
      return response;
    }
  }

  const rows = await readRows(env, ctx, query);
  const body = page(url, query, rows);
  const store = !privateRequest && rows.length > 0;
  const headers = query.filters.format === 'geojson' ? geoHeaders(body, query.download) : undefined;
  const response = json(request, body, store ? policy : 'no-store', 200, headers);
  if (cache && store) ctx.waitUntil(cache.put(request.url, response.clone()));
  return response;
}

export default {
  async fetch(request, env, ctx) {
    try {
      if (request.method === 'OPTIONS') return preflight(request);
      if (request.method !== 'GET' && request.method !== 'HEAD') {
        throw new HttpError(405, 'method_not_allowed', `Allowed methods: ${methods}.`, { Allow: methods });
      }
      const url = new URL(request.url);
      if (url.hostname === 'data.survey28.org') return await download(request, url, env.RELEASES);
      return await api(request, url, env, ctx);
    } catch (error) {
      return errorResponse(request, error);
    }
  },
};
