import assert from 'node:assert/strict';
import test from 'node:test';

const API = 'https://api.survey28.org';
const FILES = 'https://data.survey28.org';
const datasets = '/v1/datasets';
const observations = '/v1/observations';
const exportsPath = '/v1/exports';
const slug = /^[a-z0-9][a-z0-9-]{0,95}$/;

function url(path, params = {}) {
  const target = new URL(path, API);
  for (const [key, value] of Object.entries(params)) target.searchParams.set(key, value);
  return target;
}

function apiLink(href) {
  const link = new URL(href);
  assert.equal(link.origin, API);
  return link;
}

async function request(target, status = 200, method = 'GET', headers = {}) {
  const response = await fetch(target, {
    method,
    headers: { Origin: 'https://example.org', ...headers },
    redirect: 'error',
    signal: AbortSignal.timeout(20_000),
  });
  if (response.status !== status) {
    // Do not consume a full object if the server ignored Range.
    await response.body?.cancel();
    assert.equal(response.status, status, `${method} ${target}: expected ${status}, got ${response.status}`);
  }
  assert.equal(response.headers.get('access-control-allow-origin'), '*', `CORS on ${target}`);
  return response;
}

async function json(target, status, method) {
  const response = await request(target, status, method);
  assert.match(response.headers.get('content-type'), /^application\/json\b/i);
  return response.json();
}

async function failure(target, status = 400, code = 'invalid_request', method) {
  const { error } = await json(target, status, method);
  assert.equal(error.code, code, String(target));
  assert.ok(error.message.trim(), `Missing error message on ${target}`);
}

async function preflight(target, requestedHeaders) {
  const headers = { 'Access-Control-Request-Method': 'GET' };
  if (requestedHeaders) headers['Access-Control-Request-Headers'] = requestedHeaders;
  const response = await request(target, 204, 'OPTIONS', headers);
  assert.match(response.headers.get('access-control-allow-methods'), /\bGET\b/);
  if (requestedHeaders) assert.match(response.headers.get('access-control-allow-headers'), /\brange\b|\*/i);
}

async function page(target) {
  const response = await request(target, 200, 'GET', { 'Cache-Control': 'no-store' });
  assert.match(response.headers.get('content-type'), /^application\/json\b/i);
  const { data, next } = await response.json();
  const limit = Number(target.searchParams.get('limit') ?? 50);
  assert.ok(Array.isArray(data) && data.length <= limit, `Invalid page for ${target}`);
  if (next === null) return { data, next };
  const link = apiLink(next);
  assert.equal(link.pathname, target.pathname);
  assert.ok(link.searchParams.get('cursor'));
  assert.notEqual(link.searchParams.get('cursor'), target.searchParams.get('cursor'));
  assert.equal(data.length, limit);
  return { data, next: link };
}

async function geojson(target) {
  const response = await request(target);
  assert.match(response.headers.get('content-type'), /^application\/geo\+json\b/i);
  assert.match(response.headers.get('access-control-expose-headers'), /\bLink\b/i);
  const result = await response.json();
  const { dataset, release, pinned, metadata, next, links, features } = result;
  assert.equal(result.type, 'FeatureCollection');
  assert.equal(dataset, target.searchParams.get('dataset'));
  assert.match(release, /^[0-9a-f]{16}$/);
  if (target.searchParams.has('release')) assert.equal(release, target.searchParams.get('release'));
  assert.equal(metadata, `${API}${datasets}/${dataset}?release=${release}`);
  const self = apiLink(pinned);
  assert.equal(self.pathname, observations);
  assert.equal(self.searchParams.get('release'), release);
  for (const [key, value] of target.searchParams) assert.equal(self.searchParams.get(key), value);
  const download = target.searchParams.get('download') === 'true';
  const limit = download ? 1000 : Number(target.searchParams.get('limit') ?? 50);
  assert.ok(Array.isArray(features) && features.length <= limit);
  assert.equal(result.numberReturned, features.length);
  const expected = [
    { rel: 'self', href: pinned, type: 'application/geo+json' },
    { rel: 'describedby', href: metadata, type: 'application/json' },
  ];
  if (next !== null) {
    assert.ok(!download && features.length === limit);
    const link = apiLink(next);
    assert.ok(link.searchParams.get('cursor'));
    assert.notEqual(link.searchParams.get('cursor'), self.searchParams.get('cursor'));
    self.searchParams.set('cursor', link.searchParams.get('cursor'));
    assert.equal(link.href, self.href);
    expected.push({ rel: 'next', href: next, type: 'application/geo+json' });
  }
  assert.deepEqual(links, expected);
  const header = response.headers.get('link');
  for (const { rel, href } of expected) assert.ok(header.includes(`<${href}>; rel="${rel}"`));
  assert.equal(header.includes('rel="next"'), next !== null);
  if (download) assert.equal(response.headers.get('content-disposition'),
    `attachment; filename="${dataset}-${release}.geojson"`);
  for (const key of ['bbox', 'near', 'reference']) {
    if (target.searchParams.has(key)) assert.equal(response.headers.get('cache-control'), 'no-store');
  }
  return result;
}

function regionalFeature(feature, row) {
  const { dataset, release, id, bbox, properties, references } = row;
  assert.equal(feature.type, 'Feature');
  assert.equal(feature.id, `${dataset}@${release}:${id}`);
  assert.deepEqual(feature.bbox, bbox);
  const [w, s, e, n] = bbox;
  assert.deepEqual(feature.geometry, {
    type: 'Polygon', coordinates: [[[w, s], [e, s], [e, n], [w, n], [w, s]]],
  });
  const { s28_dataset, s28_release, s28_id, s28_metadata, s28_references, ...fields } = feature.properties;
  assert.deepEqual([s28_dataset, s28_release, s28_id], [dataset, release, id]);
  assert.equal(s28_metadata, `${API}${datasets}/${dataset}?release=${release}`);
  assert.deepEqual(JSON.parse(s28_references), references);
  assert.ok(Object.values(fields).every(value => value === null || typeof value !== 'object'));
  assert.deepEqual(fields, properties);
}

function bounds(box) {
  assert.ok(Array.isArray(box) && box.length === 4 && box.every(Number.isFinite));
  const [w, s, e, n] = box;
  assert.ok(-180 <= w && w < e && e <= 180 && -90 <= s && s < n && n <= 90);
}

function dataset(d, indexed) {
  assert.match(d.id, slug);
  assert.match(d.release, /^[0-9a-f]{16}$/);
  for (const key of ['title', 'description', 'publisher', 'topic', 'region', 'license', 'methodology']) {
    assert.ok(d[key].trim(), `${d.id}: missing ${key}`);
  }
  assert.equal(new URL(d.source).protocol, 'https:');
  if (indexed || d.license_url !== '') assert.equal(new URL(d.license_url).protocol, 'https:');
  assert.ok(Number.isFinite(Date.parse(d.retrieved)));
  if (d.published !== null) assert.match(d.published, /^\d{4}-\d\d-\d\d$/);
  assert.ok(Number.isSafeInteger(d.count) && d.count >= 0);
  assert.equal(d.count > 0, indexed);
  if (!indexed) {
    assert.deepEqual(d.fields, {});
    for (const key of ['bbox', 'download', 'bytes', 'sha256']) assert.equal(d[key], null);
    return;
  }
  bounds(d.bbox);
  assert.ok(Object.keys(d.fields).length);
  for (const field of Object.values(d.fields)) {
    assert.ok(field.description.trim());
    assert.ok(field.unit === null || typeof field.unit === 'string');
  }
  assert.equal(d.download, `${FILES}/v1/${d.id}/${d.release}.parquet`);
  assert.ok(Number.isSafeInteger(d.bytes) && d.bytes > 12);
  assert.match(d.sha256, /^[0-9a-f]{64}$/);
  assert.equal(d.release, d.sha256.slice(0, 16));
}

test('Public contract, browser access and structured client errors', async () => {
  const service = await json(url('/v1'));
  const spec = await json(apiLink(service.openapi));
  assert.match(spec.openapi, /^3\.1\./);
  await preflight(url(datasets));
  const head = await request(url(datasets, { limit: 1 }), 200, 'HEAD');
  assert.match(head.headers.get('content-type'), /^application\/json\b/i);
  await failure(url(datasets), 405, 'method_not_allowed', 'POST');
  await failure(url(`${datasets}/survey28-nonexistent-dataset`), 404, 'not_found');
  await failure(url(`${datasets}/survey28-nonexistent-dataset/releases`), 404, 'not_found');
  for (const query of [
    'limit=0', 'limit=201', 'limit=1&limit=2', 'indexed=1', 'q=%20', 'cursor=!',
    'bbox=0,0,1', 'bbox=0,0,0,1', 'bbox=180,0,-180,1', 'bbox=-1,-1,1,1&indexed=false',
    'symbol=cu', 'symbol=Cu&indexed=false', 'symbol=Cu&symbol=Zn',
    'relation=interior', 'bbox=0,0,1,1&relation=contains',
  ]) {
    await failure(url(`${datasets}?${query}`));
  }
  await failure(url('/v1/facets?limit=1'));
  for (const query of [
    '', 'bbox=0,0,1', 'bbox=180,-10,-180,10', 'bbox=-10,5,10,5', 'near=181,0',
    'near=0,0&bbox=-10,-10,10,10', 'near=0,0&radius_km=501',
    'dataset=nt-drilling&radius_km=1', 'bbox=-10,-10,10,10&release=0000000000000000',
    'near=0,0&relation=interior', 'bbox=0,0,1,1&relation=interior&relation=intersects',
  ]) await failure(url(`${observations}?${query}`));
});

test('GeoJSON pins the release before paging and preserves the native regional records', async () => {
  const target = url(observations, { dataset: 'nt-drilling', format: 'geojson', limit: 1 });
  await preflight(target);
  const first = await geojson(target);
  assert.ok(first.next);
  const pinned = apiLink(first.pinned);
  assert.deepEqual(await geojson(pinned), first);
  const head = await request(pinned, 200, 'HEAD');
  assert.match(head.headers.get('content-type'), /^application\/geo\+json\b/i);
  assert.ok(head.headers.get('link').includes(`<${first.next}>; rel="next"`));
  assert.equal(head.body, null);
  const next = apiLink(first.next);
  const second = await geojson(url(next, { limit: 2 }));
  assert.deepEqual(await geojson(apiLink(second.pinned)), second);
  const plain = url(observations, { dataset: first.dataset, release: first.release, limit: 3 });
  const { data } = await page(plain);
  const features = [...first.features, ...second.features];
  assert.equal(features.length, 3);
  for (const [i, feature] of features.entries()) regionalFeature(feature, data[i]);

  const jsonNext = (await page(url(plain, { limit: 1 }))).next;
  await failure(url(jsonNext, { format: 'geojson' }));
  for (const key of ['format', 'release']) {
    const changed = new URL(next);
    changed.searchParams.delete(key);
    await failure(changed);
  }
  for (const override of [{ release: '0000000000000000' }, { symbol: 'Cu' }, { download: true }]) {
    await failure(url(next, override));
  }

  const empty = await geojson(url(observations, { dataset: first.dataset, format: 'geojson', bbox: '0,0,1,1' }));
  assert.deepEqual(empty.features, []);
  assert.equal(empty.next, null);
  assert.deepEqual(await geojson(apiLink(empty.pinned)), empty);
  const meta = await json(apiLink(empty.metadata));
  assert.equal(meta.release, empty.release);
  dataset(meta, true);
});

test('GeoJSON downloads include every matching cell or return an actionable error', async () => {
  const scope = { dataset: 'us-soil-geochemistry', release: '37106c572f7cbd44', symbol: 'Cu' };
  const args = { ...scope, bbox: '-123.9,38.1,-122.1,39.9' };
  const { data, next } = await page(url(observations, args));
  assert.equal(next, null);
  assert.equal(data.length, 1);
  const file = { format: 'geojson', download: true };
  const selection = await geojson(url(observations, { ...args, ...file }));
  assert.equal(selection.features.length, data.length);
  regionalFeature(selection.features[0], data[0]);
  const near = await geojson(url(observations, { ...scope, ...file, near: '-123,39', radius_km: 1 }));
  assert.deepEqual(near.features, selection.features);
  const excess = await json(url(observations, { dataset: 'emag2', release: '24ff4c5a93f32c65', ...file }), 400);
  assert.equal(excess.error.code, 'invalid_request');
  assert.match(excess.error.message, /GeoParquet/);
  for (const query of [
    'format=geojson&bbox=-10,-10,10,10', 'format=geojson&reference=sigeom:GM%2062155',
    'dataset=nt-drilling&format=csv', 'dataset=nt-drilling&format=geojson&format=geojson',
    'dataset=nt-drilling&download=true', 'dataset=nt-drilling&format=geojson&download=yes',
    'dataset=nt-drilling&format=geojson&download=true&limit=1', 'dataset=nt-drilling&format=geojson&limit=201',
  ]) await failure(url(`${observations}?${query}`));
  await failure(url(observations, { dataset: 'survey28-nonexistent-dataset', ...file }), 404, 'not_found');
  await failure(url(observations, { ...scope, ...file, release: '0000000000000000' }), 404, 'not_found');
});

test('Export manifests pin mixed editions and keep empty layers, file digests and exact GIS selections', async () => {
  const picks = 'us-soil-geochemistry@37106c572f7cbd44,emag2';
  const filters = { bbox: '-124,38,-122,40', relation: 'interior', symbol: 'Cu' };
  const target = url(exportsPath, { datasets: picks, ...filters });
  await preflight(target);
  const head = await request(target, 200, 'HEAD');
  assert.equal(head.headers.get('cache-control'), 'no-store');
  assert.equal(head.body, null);
  const response = await request(target);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  const result = await response.json();
  const { layers, totals } = result;
  assert.deepEqual(result.bbox, [-124, 38, -122, 40]);
  assert.equal(result.relation, filters.relation);
  assert.equal(result.symbol, filters.symbol);
  assert.deepEqual(layers.map(l => l.dataset.id), ['us-soil-geochemistry', 'emag2']);
  assert.equal(layers[0].dataset.release, '37106c572f7cbd44');
  // Only one copper record has positive area. A map is not an assay.
  assert.deepEqual(layers.map(l => l.matched), [1, 0]);
  assert.deepEqual(totals, {
    matched: 1, count: layers[0].dataset.count + layers[1].dataset.count,
    bytes: layers[0].dataset.bytes + layers[1].dataset.bytes,
  });
  const pinned = apiLink(result.pinned);
  assert.equal(pinned.pathname, exportsPath);
  assert.equal(pinned.searchParams.get('datasets'), layers.map(l => `${l.dataset.id}@${l.dataset.release}`).join(','));
  assert.deepEqual(await json(pinned), result);
  for (const { dataset: d, matched, metadata, observations: rows, geojson: links } of layers) {
    dataset(d, true);
    assert.equal(metadata, `${API}${datasets}/${d.id}?release=${d.release}`);
    assert.deepEqual(await json(apiLink(metadata)), d);
    for (const href of [rows, links.page, links.download]) {
      const link = apiLink(href);
      assert.equal(link.pathname, observations);
      for (const [key, value] of Object.entries({ ...filters, dataset: d.id, release: d.release })) {
        assert.equal(link.searchParams.get(key), value);
      }
    }
    const { data, next } = await page(apiLink(rows));
    assert.equal(next, null);
    assert.equal(data.length, matched);
    const file = await geojson(apiLink(links.download));
    assert.equal(apiLink(links.download).searchParams.get('download'), 'true');
    assert.equal(file.numberReturned, matched);
    assert.deepEqual((await geojson(apiLink(links.page))).features, file.features);
    for (const [i, feature] of file.features.entries()) regionalFeature(feature, data[i]);
  }
  const full = layers[0].dataset;
  const { headers } = await request(full.download, 200, 'HEAD');
  assert.equal(headers.get('content-length'), String(full.bytes));
  assert.equal(headers.get('accept-ranges'), 'bytes');
});

test('Interior searches exclude seam, edge and corner contacts without losing a wrapped interval', async () => {
  const bbox = '179,-40,180,-39';
  const catalog = await page(url(datasets, { bbox, relation: 'interior', limit: 200 }));
  const magnetic = catalog.data.find(d => d.id === 'emag2');
  const picks = `${magnetic.id}@${magnetic.release}`;
  const target = url(exportsPath, { datasets: picks, bbox });
  const inclusive = await json(target);
  assert.equal(inclusive.relation, 'intersects');
  const all = await page(apiLink(inclusive.layers[0].observations));
  assert.equal(all.next, null);
  assert.equal(inclusive.totals.matched, all.data.length);
  assert.ok(all.data.some(row => row.bbox[0] === -180));
  const expected = all.data.filter(({ bbox: [w, s, e, n] }) => w < 180 && e > 179 && s < -39 && n > -40);
  assert.ok(expected.length && expected.length < all.data.length);
  assert.equal(magnetic.matched, expected.length);
  const strict = await json(url(target, { relation: 'interior' }));
  assert.equal(strict.totals.matched, expected.length);
  assert.deepEqual((await page(apiLink(strict.layers[0].observations))).data, expected);
  const wrapped = await json(url(strict.pinned, { bbox: '179,-40,-179,-39' }));
  const file = await geojson(apiLink(wrapped.layers[0].geojson.download));
  assert.equal(file.numberReturned, wrapped.totals.matched);
  assert.ok(file.features.some(f => f.bbox[0] === -180));
  assert.ok(file.features.some(f => f.bbox[2] === 180));
  assert.ok(file.features.every(({ bbox: [w, s, e, n] }) => (w < -179 || e > 179) && s < -39 && n > -40));
});

test('Oversize exports provide pinned continuations, not a truncated GIS file', async () => {
  const result = await json(url(exportsPath, {
    datasets: 'emag2@24ff4c5a93f32c65', bbox: '-180,-90,180,90', relation: 'interior',
  }));
  const [layer] = result.layers;
  assert.ok(layer.matched > 1000);
  assert.equal(layer.matched, layer.dataset.count);
  assert.equal(layer.geojson.download, null);
  const first = await geojson(url(apiLink(layer.geojson.page), { limit: 1 }));
  const second = await geojson(apiLink(first.next));
  assert.equal(second.release, layer.dataset.release);
  assert.notEqual(first.features[0].id, second.features[0].id);
  await failure(url(first.next, { relation: 'intersects' }));
});

test('Malformed, ambiguous or missing export selections never produce a partial manifest', async () => {
  const bbox = '0,0,1,1';
  const picks = 'emag2,nt-drilling';
  for (const args of [
    { bbox }, { datasets: picks }, { bbox, datasets: 'emag2,' }, { bbox, datasets: 'emag2@' },
    { bbox, datasets: 'emag2@24ff4c5a93f32c65@bad' }, { bbox, datasets: 'emag2,emag2@24ff4c5a93f32c65' },
    { bbox, datasets: Array.from({ length: 13 }, (_, i) => `selection-${i}`).join(',') },
    { bbox, datasets: picks, limit: 1 }, { bbox, datasets: picks, relation: 'nearest' },
    { bbox, datasets: picks, release: '24ff4c5a93f32c65' },
  ]) await failure(url(exportsPath, args));
  await failure(url(`${exportsPath}?bbox=${bbox}&datasets=emag2&datasets=nt-drilling`));
  for (const missing of ['survey28-nonexistent-dataset', 'nt-drilling@0000000000000000']) {
    await failure(url(exportsPath, { bbox, datasets: `emag2,${missing}` }), 404, 'not_found');
  }
});

test('Follow exact archive citations across releases without inferring dates or sites', async () => {
  const reference = 'sigeom:GM 62155';
  const dataset = 'ckan-6cc7468b-c687-4eca-a3ae-cdd1e63d90b4';
  const release = 'd51fa1230e5c43ea';
  const assays = { dataset, release, reference, symbol: 'Cu' };
  const first = await page(url(observations, { ...assays, limit: 1 }));
  assert.equal(first.data[0].properties.reports, 'GM 62155');
  assert.deepEqual(first.data[0].references, [reference]);
  assert.equal(first.data[0].properties.symbol, 'Cu');
  const second = await page(first.next);
  assert.equal(second.data[0].properties.reports, 'GM 62155');
  const mapped = await geojson(url(observations, { ...assays, format: 'geojson', limit: 1 }));
  regionalFeature(mapped.features[0], first.data[0]);
  regionalFeature((await geojson(apiLink(mapped.next))).features[0], second.data[0]);
  await failure(url(mapped.next, { reference: 'sigeom:GM 62156' }));
  assert.notEqual(first.data[0].id, second.data[0].id);
  await failure(url(first.next, { reference: 'sigeom:GM 62156' }));
  for (const override of [
    { reference: 'sigeom:GM 6215' }, { reference: 'sigeom:GM 62155-A' },
    { reference: 'bcgs:GM 62155' }, { bbox: '100,-20,110,-10' }, { through: 2020 },
  ]) assert.deepEqual((await page(url(observations, { ...assays, ...override }))).data, []);

  const archive = 'quebec-examine-history';
  const linked = await page(url(datasets, { reference }));
  const cohort = linked.data.find(d => d.id === archive);
  assert.equal(cohort.matched, 1);
  assert.ok(linked.data.some(d => d.id === dataset));
  const records = await page(url(observations, { reference, through: 2006 }));
  assert.equal(records.data.length, 1);
  const [year] = records.data;
  assert.equal(year.dataset, archive);
  assert.equal(year.properties.available_year, 2006);
  const annual = { dataset: archive, release: year.release, format: 'geojson', reference };
  const query = url(exportsPath, { datasets: `${archive}@${year.release}`, bbox: year.bbox, reference, through: 2006 });
  const manifest = await json(query);
  assert.equal(manifest.totals.matched, 1);
  regionalFeature((await geojson(apiLink(manifest.layers[0].geojson.download))).features[0], year);
  const before = await json(url(manifest.pinned, { through: 2005 }));
  assert.equal(before.totals.matched, 0);
  assert.deepEqual((await page(apiLink(before.layers[0].observations))).data, []);
  regionalFeature((await geojson(url(observations, { ...annual, through: 2006 }))).features[0], year);
  assert.deepEqual((await geojson(url(observations, { ...annual, through: 2005 }))).features, []);
  assert.ok(year.references.includes(reference));
  assert.equal(year.references.length, year.properties.reports);
  assert.equal(new Set(year.references).size, year.properties.reports);
  assert.ok(year.properties.positions >= 5);
  assert.deepEqual((await page(url(observations, { reference, through: 2005 }))).data, []);
  const byYear = await page(url(observations, { through: 1980, limit: 1 }));
  assert.ok(byYear.data[0].properties.available_year <= 1980);
  await failure(url(byYear.next, { through: 1979 }));
  assert.deepEqual((await page(url(datasets, { reference, through: 2006 }))).data.map(d => d.id), [archive]);
  for (const name of [datasets, observations]) {
    for (const query of ['reference=GM', 'reference=sigeom:', 'reference=bad:GM', 'through=17', 'through=1980.5']) {
      await failure(url(`${name}?${query}`));
    }
  }
  await failure(url(datasets, { reference, indexed: false }));
  await failure(url(datasets, { through: 1990, indexed: false }));
});

test('Survey histories preserve separate sources and legend codes stay local to a map', async () => {
  const dataset = 'ckan-3424abc1-8da0-41ee-a14d-d8e82ad9e94f';
  const { data: [sample] } = await page(url(observations, { dataset, limit: 1 }));
  const reports = sample.properties.reports.split('; ');
  assert.ok(reports.length > 1);
  assert.deepEqual(sample.references, reports.map(key => `ygs:${key}`));
  const matches = await page(url(observations, { reference: sample.references[1], limit: 3 }));
  assert.ok(matches.data.length && matches.data.every(row => row.properties.reports.split('; ').includes(reports[1])));
  const legend = 'legend:gsj-japan-seamless-v2:C13-P1_vbs_o_J1';
  const units = await page(url(observations, { reference: legend, limit: 3 }));
  assert.ok(units.data.length && units.data.every(row =>
    row.dataset === 'gsj-japan-seamless-v2' && row.properties.unit_code === 'C13-P1_vbs_o_J1'));
  assert.deepEqual((await page(url(observations, { dataset: 'sgc-atlas-geologico-colombia', reference: legend }))).data, []);
});

test('Publication edges include the superseded vintage, not just the latest table', async () => {
  const reference = 'usgs:mcs2025';
  const dataset = 'usgs-mcs-world-mine-production';
  const catalog = await page(url(datasets, { reference }));
  assert.ok(catalog.data.some(d => d.id === 'usgs-mcs-state-nonfuel-production' && d.matched === 50));
  assert.ok(catalog.data.some(d => d.id === dataset));
  const rows = await page(url(observations, { dataset, reference, limit: 200 }));
  const revision = rows.data.find(row => row.properties.prior_reports === 'mcs2025');
  assert.equal(revision.properties.reports, 'mcs2026');
  assert.equal(revision.properties.year, 2024);
  assert.ok(revision.references.includes(reference) && revision.references.includes('usgs:mcs2026'));
  for (const key of ['document', 'prior_document']) assert.match(revision.properties[key], /\.pdf#page=\d+$/);
  const copper = await page(url(observations, { reference: 'commodity:Copper', limit: 10 }));
  assert.ok(copper.data.length && copper.data.every(row => row.properties.commodity === 'Copper'));
});

test('Annual disclosure counts use complete supported cohorts and inclusive cutoffs', async () => {
  const path = '/v1/timeline';
  const dataset = 'quebec-examine-history';
  const release = 'e36c8d4938eae1bb';
  const target = url(path, { dataset, release, through: 1980 });
  const result = await json(target);
  assert.equal(result.dataset, dataset);
  assert.equal(result.release, release);
  assert.deepEqual(await json(apiLink(result.pinned)), result);
  const years = result.years.map(row => row.year);
  assert.deepEqual(years, [...new Set(years)].sort());
  assert.equal(years.at(-1), 1980);
  assert.equal(result.years.reduce((sum, row) => sum + row.reports, 0), 30206);

  const bbox = '-79.8,48.2,-79.2,48.8';
  const selection = { dataset, release, bbox, through: 1980 };
  const region = await json(url(path, selection));
  const rows = await page(url(observations, { ...selection, limit: 200 }));
  assert.ok(rows.data.length && !rows.next);
  assert.deepEqual(region.years, rows.data.map(({ properties }) =>
    ({ year: properties.available_year, reports: properties.reports, cells: 1 })));
  const exact = { ...selection, bbox: rows.data[0].bbox, relation: 'interior' };
  assert.deepEqual((await json(url(path, exact))).years, region.years);
  await failure(url(path, { dataset, relation: 'interior' }));
  assert.deepEqual((await json(url(path, { dataset, release, bbox: '0,0,1,1' }))).years, []);
  await failure(url(path));
  await failure(url(path, { dataset: 'nt-drilling' }));
  await failure(url(path, { dataset, reference: 'sigeom:GM 62155' }));
  await failure(url(path, { dataset, release: '0000000000000000' }), 404, 'not_found');
});

test('Chemical symbols constrain assay records, not accompanying maps', async () => {
  const facets = await request(url('/v1/facets'), 200, 'GET', { 'Cache-Control': 'no-store' });
  const { symbols } = await facets.json();
  assert.ok(symbols.includes('Cu') && symbols.includes('Zn'));
  // An assay in another part of the same release must not count. The count
  // is of records, including edge contacts, not distinct sites or cell areas.
  const window = { symbol: 'Cu', bbox: '-124,38,-122,40' };
  const copper = await page(url(datasets, window));
  assert.ok(copper.data.some(d => d.id === 'us-soil-geochemistry'));
  for (const d of copper.data) {
    const rows = await page(url(observations, { ...window, dataset: d.id, release: d.release, limit: 200 }));
    assert.ok(rows.data.length > 0);
    if (!rows.next) assert.equal(d.matched, rows.data.length);
    assert.ok(d.matched > 0 && d.matched <= d.count);
    assert.ok(rows.data.every(r => r.properties.symbol === 'Cu'));
  }
  const catalog = await page(url(datasets, { symbol: 'Cu', limit: 1 }));
  assert.ok(catalog.next);
  assert.equal(catalog.next.searchParams.get('symbol'), 'Cu');
  await failure(url(catalog.next, { symbol: 'Zn' }));
  assert.deepEqual(await page(url(datasets, { symbol: 'Xx' })), { data: [], next: null });
  const dataset = 'us-soil-geochemistry';
  const release = '37106c572f7cbd44';
  const bbox = '-124,38,-122,40';
  const { data, next } = await page(url(observations, { dataset, release, symbol: 'Cu', limit: 1 }));
  assert.equal(data[0].properties.symbol, 'Cu');
  assert.equal((await page(next)).data[0].properties.symbol, 'Cu');
  next.searchParams.set('symbol', 'Zn');
  await failure(next);
  await failure(url(observations, { dataset, symbol: 'copper' }));
  const signals = `${dataset}@${release}:surface_median_low,emag2@24ff4c5a93f32c65:median`;
  const result = await json(url('/v1/compare', { signals, bbox, symbol: 'Cu' }));
  const [soil, magnetic] = result.signals;
  assert.deepEqual(Object.keys(soil.cells), ['cu-056-128']);
  assert.equal(soil.cells['cu-056-128'].context.symbol, 'Cu');
  assert.equal(soil.cells['cu-056-128'].context.method, 'ICP-AES');
  assert.equal(Object.keys(magnetic.cells).length, 4);
  assert.equal(result.overlaps.length, 4);
  assert.deepEqual(await json(apiLink(result.pinned)), result);
  await failure(url('/v1/compare', { signals: 'emag2:median,nt-drilling:holes', bbox, symbol: 'Cu' }));

  const archive = 'doi-10-5066-p9z3xl6d@cd7881399043ee3e:median_low';
  const ore = 'doi-10-5066-p14wgq8v@a6275676077f0470:median_low';
  const regional = { bbox: '-120,35,-115,40', signals: `${archive},${ore}` };
  const paired = await json(url('/v1/compare', regional));
  const matches = paired.overlaps.map(([a, b]) => {
    const left = paired.signals[0].cells[a].context;
    const right = paired.signals[1].cells[b].context;
    assert.equal(left.symbol, right.symbol);
    return left.symbol;
  });
  assert.deepEqual(matches.sort(), Object.values(paired.signals[0].cells).map(c => c.context.symbol).sort());
  assert.ok(matches.includes('Cu') && matches.includes('Zn'));
  const raster = 'doi-10-5066-f7cr5rk7@02315e4049ad78db:advanced_argillic';
  const dense = { ...regional, signals: `${archive},${raster}` };
  await failure(url('/v1/compare', dense));
  const filtered = await json(url('/v1/compare', { ...dense, symbol: 'Cu' }));
  assert.equal(filtered.overlaps.length, 400);
  assert.ok(Object.values(filtered.signals[1].cells).every(c => c.context.sheet === 'southwest'));
});

test('Compare pinned surveys at native resolutions without counting shared borders', async () => {
  const path = '/v1/compare';
  const bbox = '118.5,-26.5,119,-26';
  const picks = [
    'ckan-0005259a-00a4-4639-b266-bfd4e6cd94b9@a02de7d855829ba4:fault_shear_km',
    'doi-10-4225-25-589c621eabc29@3114397e236ec556:median_nt',
    'ga-gravity-201063@181875d9a73bf023:bouguer_median',
    'global-mrds@b942ba763f3a7046:records',
  ];
  const target = url(path, { bbox, signals: picks.join(',') });
  await preflight(target);
  assert.equal((await request(target, 200, 'HEAD')).headers.get('cache-control'), 'no-store');
  const result = await json(target);
  assert.deepEqual(result.bbox, bbox.split(',').map(Number));
  assert.deepEqual(result.signals.map(s => Object.keys(s.cells).length), [4, 4, 4, 1]);
  assert.equal(result.overlaps.length, 4);
  assert.deepEqual(await json(apiLink(result.pinned)), result);
  for (const [i, { dataset: d, field, cells }] of result.signals.entries()) {
    dataset(d, true);
    assert.equal(`${d.id}@${d.release}:${field}`, picks[i]);
    const { data } = await page(url(observations, { dataset: d.id, release: d.release, bbox }));
    const expected = data.filter(({ bbox: [w, s, e, n] }) => w < 119 && e > 118.5 && s < -26 && n > -26.5);
    assert.deepEqual(Object.keys(cells).sort(), expected.map(row => row.id).sort());
    for (const row of expected) {
      assert.deepEqual(cells[row.id].bbox, row.bbox);
      assert.equal(cells[row.id].value, row.properties[field]);
      for (const [key, value] of Object.entries(cells[row.id].context)) assert.equal(row.properties[key], value);
    }
    assert.deepEqual(new Set(result.overlaps.map(row => row[i])), new Set(Object.keys(cells)));
  }
  for (const row of result.overlaps) {
    const boxes = row.map((id, i) => result.signals[i].cells[id].bbox);
    assert.deepEqual(boxes[0], boxes[1]);
    assert.deepEqual(boxes[1], boxes[2]);
    assert.deepEqual(boxes[3], [118, -27, 119, -26]);
  }

  const nullable = await json(url(path, { bbox: '-115.25,52,-115,52.25',
    signals: 'ckan-00d7bdbe-e110-4d15-85ef-be589e497db4@8845ffcfef640da9:depth_median,emag2:median' }));
  assert.equal(nullable.signals[0].cells['q461-208'].value, null);
  assert.equal(nullable.overlaps.length, 1);
  assert.deepEqual(await json(apiLink(nullable.pinned)), nullable);
  // Repeated surveys share bounds, not an observation ID or a matched date.
  const time = await json(url(path, { bbox: '-122.5,37.5,-122,38',
    signals: 'us-groundwater-depth@641bca4c2c87b509:depth_p50_m,us-groundwater-change@3d93b9ffdc60028b:change_p50_m' }));
  assert.deepEqual(new Set(time.overlaps.map(row => row.join('/'))),
    new Set(['2015', '2020', '2025'].flatMap(year =>
      ['2015-2020', '2015-2025', '2020-2025'].map(span => `${year}-115-255/${span}-115-255`))));
  assert.equal(time.signals[0].cells['2025-115-255'].value, 2.246);
  assert.deepEqual(time.signals[0].cells['2025-115-255'].context, { year: 2025 });
  const wrapped = await json(url(path, { bbox: '179,-40,-179,-37', signals: 'emag2:median,nt-drilling:holes' }));
  assert.deepEqual(wrapped.overlaps, []);
  const longitudes = Object.values(wrapped.signals[0].cells).map(c => c.bbox[0]);
  assert.ok(longitudes.includes(179) && longitudes.includes(-180));
  assert.deepEqual(wrapped.signals[1].cells, {});
  const pair = picks.slice(0, 2).join(',');
  for (const args of [
    { signals: pair }, { bbox }, { bbox: '0,0,10.01,5', signals: pair }, { bbox: '175,0,-174,1', signals: pair },
    { bbox, signals: picks[0] }, { bbox, signals: [...picks, 'emag2:median'].join(',') },
    { bbox, signals: 'emag2:median,emag2:iqr' }, { bbox, signals: 'emag2:bad_field,nt-drilling:holes' },
    { bbox, signals: 'emag2@bad:median,nt-drilling:holes' }, { bbox, signals: 'emag2:median,nt-drilling:holes:x' },
    { bbox, signals: pair, limit: 3 },
  ]) await failure(url(path, args));
  await failure(url(path, { bbox, signals: 'emag2@0000000000000000:median,nt-drilling:holes' }), 404, 'not_found');
});

test('A drilling date is distinct from the period covered by a report', async () => {
  const observations = [
    ['-78.99,47.26,-78.8,47.49', 'ckan-2f367972-7a55-47f9-aaa6-6d3939b7136f@b984fc278dc1f4d1',
      'cell-404-549', 'drill', 1944, 2021],
    ['118.05,-26.95,118.2,-26.8', 'ckan-b1fbb22b-bd3f-419f-a577-e2bcb9e6c90c@0078a738a9c6de8f',
      'cell-1192-252', 'period_end', 1997, 2026],
  ];
  for (const [bbox, edition, cell, clock, first, last] of observations) {
    const result = await json(url('/v1/compare', { bbox, signals: `${edition}:holes,emag2:median` }));
    const context = result.signals[0].cells[cell].context;
    assert.equal(context[`first_${clock}_year`], first);
    assert.equal(context[`last_${clock}_year`], last);
    const other = clock === 'drill' ? 'first_period_end_year' : 'first_drill_year';
    assert.ok(!Object.hasOwn(context, other));
  }
});

test('Current catalog, versioned regional evidence and GeoParquet delivery', async t => {
  // A CDN hit must not stretch the freshness period of a changing catalog
  // to hours, leaving totals behind recently promoted releases.
  const facetURL = url('/v1/facets');
  for (let i = 0; i < 2; i++) {
    const response = await request(facetURL);
    const age = response.headers.get('cache-control')?.match(/\bmax-age=(\d+)/);
    assert.ok(age && Number(age[1]) <= 300, 'Stale catalog policy');
    await response.body.cancel();
  }
  const stats = await request(facetURL, 200, 'GET', { 'Cache-Control': 'no-store' });
  const facets = await stats.json();
  assert.ok(Number.isSafeInteger(facets.total) && facets.total > facets.indexed);
  assert.ok(Number.isSafeInteger(facets.indexed) && facets.indexed > 0);
  for (const values of [facets.topics, facets.regions]) {
    assert.ok(values.length > 0 && values.every(value => value.trim()));
    assert.equal(new Set(values).size, values.length);
  }
  const indexed = [];
  let target = url(datasets, { indexed: true, limit: 200 });
  while (target) {
    const { data, next } = await page(target);
    for (const d of data) {
      dataset(d, true);
      assert.ok(facets.topics.includes(d.topic) && facets.regions.includes(d.region));
      indexed.push(d);
    }
    assert.ok(indexed.length <= facets.indexed);
    target = next;
  }
  assert.equal(indexed.length, facets.indexed);
  assert.deepEqual(indexed.map(d => d.id), [...new Set(indexed.map(d => d.id))].sort());
  const records = indexed.reduce((sum, d) => sum + d.count, 0);
  const bytes = indexed.reduce((sum, d) => sum + d.bytes, 0);
  t.diagnostic(`${facets.total} current datasets: ${indexed.length} regional indexes, ${facets.total - indexed.length} metadata pointers; ${facets.topics.length} topics, ${facets.regions.length} regions`);
  t.diagnostic(`${records} regional observations; ${bytes} advertised GeoParquet bytes across ${new Set(indexed.map(d => d.publisher)).size} indexed publishers`);

  const sample = indexed.find(d => d.id === 'nt-drilling');
  assert.ok(sample?.count >= 3, 'Published drilling example needs at least three regional observations');
  const detail = `${datasets}/${sample.id}`;
  const pin = { dataset: sample.id, release: sample.release };

  await t.test('Catalog cursors, text and exact filters, and metadata-only sources', async () => {
    const first = await page(url(datasets, { limit: 1 }));
    assert.ok(first.next);
    const second = await page(url(first.next, { limit: 2 }));
    assert.equal(second.data.length, Math.min(2, facets.total - 1));
    assert.ok(first.data[0].id < second.data[0].id);
    await failure(url(first.next, { indexed: true }));
    await failure(url(observations, { ...pin, cursor: first.next.searchParams.get('cursor') }));

    const pointers = await page(url(datasets, { indexed: false, limit: 2 }));
    assert.equal(pointers.data.length, Math.min(2, facets.total - indexed.length));
    for (const d of pointers.data) dataset(d, false);
    const empty = await page(url(observations, { dataset: pointers.data[0].id, limit: 1 }));
    assert.deepEqual(empty, { data: [], next: null });
    await failure(url(observations, { dataset: pointers.data[0].id, release: pointers.data[0].release, format: 'geojson' }));
    await failure(url(exportsPath, { datasets: `emag2,${pointers.data[0].id}@${pointers.data[0].release}`, bbox: '0,0,1,1' }));

    for (const [key, value] of [['topic', sample.topic], ['region', sample.region], ['q', sample.title.slice(0, 12).trim()], ['q', '%']]) {
      const needle = value.toLowerCase();
      const expected = indexed.filter(d => key === 'q'
        ? `${d.title} ${d.description} ${d.publisher}`.toLowerCase().includes(needle)
        : d[key].toLowerCase() === needle);
      const filtered = await page(url(datasets, { indexed: true, [key]: ` ${value.toUpperCase()} `, limit: 3 }));
      assert.deepEqual(filtered.data, expected.slice(0, 3));
      assert.equal(Boolean(filtered.next), expected.length > 3);
    }
  });

  await t.test('Catalog coverage matches actual cells, not the enclosing extent', async () => {
    // The well compilation spans the US and Guam; Europe is inside its
    // overall bounds but has no US well observations.
    const europe = await page(url(datasets, { bbox: '5,46,6,47', limit: 200 }));
    assert.ok(europe.data.some(d => d.id === 'emag2'));
    assert.ok(!europe.data.some(d => d.id === 'us-groundwater-depth'));
    assert.ok(europe.data.every(d => d.count > 0));
    const bbox = '177,-40,-177,-37';
    const inPacific = await page(url(datasets, { bbox, limit: 200 }));
    for (const box of [bbox, '-180,-40,-178,-37', '178,-40,180,-37']) {
      const area = box === bbox ? inPacific : await page(url(datasets, { bbox: box, limit: 200 }));
      const magnetic = area.data.find(d => d.id === 'emag2');
      const result = await page(url(observations, { dataset: magnetic.id, release: magnetic.release, bbox: box, limit: 200 }));
      assert.equal(result.next, null);
      assert.ok(result.data.length > 0);
      assert.equal(magnetic.matched, result.data.length);
      assert.equal(magnetic.count, indexed.find(d => d.id === magnetic.id).count);
    }

    const window = '130,-22,135,-18';
    const first = await page(url(datasets, { bbox: window, limit: 1 }));
    assert.ok(first.next);
    assert.equal(first.next.searchParams.get('bbox'), window);
    await failure(url(first.next, { bbox }));
    await failure(url(first.next, { relation: 'interior' }));
    const second = await page(url(first.next, { relation: 'intersects' }));
    assert.ok(second.data[0].id > first.data[0].id);
    const drills = await page(url(datasets, { bbox: window, topic: sample.topic, indexed: true }));
    assert.ok(drills.data.some(d => d.id === sample.id));
  });

  await t.test('Current, pinned and historical metadata agree on attribution and digest', async () => {
    assert.deepEqual(await json(url(detail)), sample);
    assert.deepEqual(await json(url(detail, { release: sample.release })), sample);
    const seen = new Set();
    let history = url(`${detail}/releases`, { limit: 2 });
    let prior;
    while (history) {
      const { data, next } = await page(history);
      for (const d of data) {
        dataset(d, d.count > 0);
        assert.equal(d.id, sample.id);
        assert.ok(!seen.has(d.release));
        seen.add(d.release);
        if (prior) {
          assert.ok(Date.parse(prior.retrieved) > Date.parse(d.retrieved) ||
            (prior.retrieved === d.retrieved && prior.release > d.release));
        }
        if (d.release === sample.release) assert.deepEqual(d, sample);
        prior = d;
      }
      history = next;
    }
    assert.ok(seen.has(sample.release));
  });

  await t.test('Pinned keyset pages and spatial intersections from a live regional bin', async () => {
    const current = await page(url(observations, { dataset: sample.id, limit: 3 }));
    const first = await page(url(observations, { ...pin, limit: 1 }));
    assert.ok(first.next);
    for (const [key, value] of Object.entries(pin)) assert.equal(first.next.searchParams.get(key), value);
    const second = await page(url(first.next, { limit: 2 }));
    const rows = [...first.data, ...second.data];
    assert.equal(rows.length, 3);
    assert.deepEqual(rows, current.data);
    assert.equal(Boolean(second.next), sample.count > 3);
    for (const [i, row] of rows.entries()) {
      assert.match(row.id, slug);
      if (i) assert.ok(rows[i - 1].id < row.id);
      assert.equal(row.dataset, sample.id);
      assert.equal(row.release, sample.release);
      bounds(row.bbox);
      assert.deepEqual(Object.keys(row.properties).sort(), Object.keys(sample.fields).sort());
    }
    const [w, s, e, n] = rows[0].bbox;
    const box = [w, s, e, n].join(',');
    const near = `${(w + e) / 2},${(s + n) / 2}`;
    await failure(url(first.next, { bbox: box }));
    const area = await page(url(observations, { bbox: box, limit: 3 }));
    assert.ok(area.data.length);
    for (const { bbox: [west, south, east, north] } of area.data) {
      assert.ok(west <= e && south <= n && east >= w && north >= s);
    }
    const nearby = await page(url(observations, { ...pin, near, limit: 3 }));
    const explicit = await page(url(observations, { ...pin, near, radius_km: 50, limit: 3 }));
    assert.deepEqual(nearby.data, explicit.data);
    assert.deepEqual(nearby.data[0], rows[0]);
    const distant = await page(url(observations, { ...pin, near: `0,${s > -80 ? -90 : 90}`, radius_km: 1, limit: 1 }));
    assert.notEqual(distant.data[0]?.id, rows[0].id);
  });

  await t.test('Small radius searches respect the straight latitude edges of a regional cell', async () => {
    const source = 'global-porphyry-copper';
    const bins = await page(url(observations, { dataset: source, bbox: '-180,35,-100,62', limit: 50 }));
    const bin = bins.data.find(({bbox: [w, , e]}) => e - w >= 4);
    assert.ok(bin, 'Expected a wide cell from the porphyry compilation');
    const [w, s, e, n] = bin.bbox;
    for (const [lat, inside] of [[s + 0.001, true], [n + 0.001, false]]) {
      const result = await page(url(observations, {
        dataset: source, near: `${(w + e) / 2},${lat}`, radius_km: 0.01,
      }));
      assert.equal(result.data.some(row => row.id === bin.id), inside);
    }
  });

  await t.test('EMAG2 returns regional evidence across the antimeridian', async () => {
    const global = indexed.find(d => d.id === 'emag2');
    assert.ok(global, 'Missing global EMAG2 release');
    const scope = { dataset: global.id, release: global.release, bbox: '179.5,-39.9,-179.5,-39.1' };
    const pacific = await geojson(url(observations, { ...scope, format: 'geojson', download: true }));
    const cells = await page(url(observations, scope));
    assert.equal(cells.next, null);
    assert.equal(pacific.features.length, cells.data.length);
    assert.ok(cells.data.some(row => row.bbox[0] === -180) && cells.data.some(row => row.bbox[2] === 180));
    for (const [i, row] of cells.data.entries()) regionalFeature(pacific.features[i], row);
    const wrapped = await page(url(observations, { dataset: global.id, bbox: '177,-40,-177,0', limit: 3 }));
    assert.ok(wrapped.data.length, 'No EMAG2 observations in the wrapped Pacific query');
    for (const row of wrapped.data) {
      assert.equal(row.dataset, global.id);
      assert.equal(row.release, global.release);
      bounds(row.bbox);
      const [west, south, east, north] = row.bbox;
      assert.ok((west <= -177 || east >= 177) && south <= 0 && north >= -40);
    }
  });

  await t.test('Public objects match manifest sizes; bounded reads validate Parquet header and footer', async t => {
    await preflight(sample.download, 'Range');
    let digests = 0;
    let etag;
    async function checkFile(d) {
      const { headers } = await request(d.download, 200, 'HEAD');
      assert.equal(headers.get('content-length'), String(d.bytes), d.id);
      assert.match(headers.get('content-type'), /^application\/vnd\.apache\.parquet\b/i);
      assert.equal(headers.get('accept-ranges'), 'bytes');
      assert.match(headers.get('access-control-expose-headers'), /\bContent-Range\b|\*/i);
      assert.match(headers.get('etag'), /^"[^"]+"$/);
      if (d.id === sample.id) etag = headers.get('etag');
      const digest = headers.get('repr-digest');
      if (digest !== null) {
        const encoded = /(?:^|,\s*)sha-256=:([a-zA-Z0-9+/]+=*):/.exec(digest);
        assert.ok(encoded, `Missing SHA-256 in Repr-Digest for ${d.id}`);
        assert.equal(Buffer.from(encoded[1], 'base64').toString('hex'), d.sha256, d.id);
        digests++;
      }
    }
    // Keep open connections bounded even for a catalog of thousands of files.
    const queue = indexed.values();
    await Promise.all(Array.from({ length: 6 }, async () => {
      for (const d of queue) await checkFile(d);
    }));
    await request(sample.download, 304, 'HEAD', { 'If-None-Match': etag });
    await request(sample.download, 412, 'HEAD', { 'If-Match': '"wrong-version"' });
    const size = sample.bytes;
    async function range(spec, start, end) {
      const response = await request(sample.download, 206, 'GET', { Range: `bytes=${spec}`, 'Accept-Encoding': 'identity' });
      assert.equal(response.headers.get('content-range'), `bytes ${start}-${end}/${size}`);
      assert.equal(response.headers.get('content-length'), String(end - start + 1));
      assert.equal(response.headers.get('etag'), etag);
      return Buffer.from(await response.arrayBuffer());
    }
    assert.equal((await range('0-3', 0, 3)).toString(), 'PAR1');
    const footer = await range('-8', size - 8, size - 1);
    assert.equal(footer.toString('ascii', 4), 'PAR1');
    assert.ok(footer.readUInt32LE() > 0 && footer.readUInt32LE() <= size - 12);
    const invalid = await request(sample.download, 416, 'GET', { Range: `bytes=${size}-` });
    assert.equal(invalid.headers.get('content-range'), `bytes */${size}`);
    assert.equal((await invalid.json()).error.code, 'range_not_satisfiable');
    t.diagnostic(`${indexed.length} object sizes and ${digests} HTTP SHA-256 digests matched; read only 12 object bytes, no full-file hash`);
    t.diagnostic(`${sample.id} ${sample.release}: ${sample.count} records; manifest SHA-256 ${sample.sha256}`);
  });
});
