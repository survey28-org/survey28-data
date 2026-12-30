import postgres from 'postgres';
import { inspect as ckan } from './ckan.mjs';
import { inspect as doi } from './doi.mjs';
import { assign, claim, finish, report, status } from './queue.mjs';

const registries = new Set(['open.canada.ca', 'data.gov.ie', 'catalogue.data.wa.gov.au', 'api.datacite.org']);
const receiptURL = 'https://research.survey28.org/report';

async function json(message, limit) {
  if (!message.headers.get('content-type')?.toLowerCase().includes('application/json') || !message.body) {
    throw new Error('Expected JSON');
  }
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let size = 0;
  let text = '';
  for await (const chunk of message.body) {
    size += chunk.byteLength;
    if (size > limit) throw new Error('Oversize response');
    text += decoder.decode(chunk, { stream: true });
  }
  return JSON.parse(text + decoder.decode());
}

async function get(url) {
  const target = new URL(url);
  if (target.protocol !== 'https:' || !registries.has(target.host)) throw new Error('Unknown registry');
  const response = await fetch(target, {
    headers: { Accept: 'application/json', 'User-Agent': 'Survey28/1.0 (+https://survey28.org)' },
    redirect: 'manual', signal: AbortSignal.timeout(12000),
  });
  if (!response.ok) {
    await response.body?.cancel();
    if (response.status === 404 && target.host === 'api.datacite.org') return null;
    throw new Error(`Registry HTTP ${response.status}`);
  }
  return json(response, 2 * 1024 * 1024);
}

async function tick(sql, webhook) {
  const batch = await sql.begin(claim);
  // Sequential inside each origin, so even a large backlog can't flood a publisher.
  const groups = Map.groupBy(batch, job => new URL(job.source).host);
  let completed = 0;
  await Promise.all([...groups.values()].map(async jobs => {
    for (const job of jobs) {
      const inspect = job.id.startsWith('ckan-') ? ckan : doi;
      let finding;
      try {
        finding = await inspect(job, get);
      } catch (error) {
        const code = /^Registry HTTP \d{3}$/.test(error.message) ? error.message : error.name;
        console.warn('Registry unavailable or invalid', job.id, code);
      }
      if (await finish(sql, job, finding) && finding) completed++;
    }
  }));
  if (completed) await sql`update research.control set last_scan=now()`;
  if (batch.length && !completed) throw new Error('All registry lookups failed; jobs rescheduled');
  if (!webhook) return;
  const jobs = await sql.begin(assign);
  if (!jobs.length) return;
  // Only immutable IDs and single-job receipt capabilities leave the service.
  // No publisher-supplied text, credentials or arbitrary URLs in prompts.
  try {
    const response = await fetch(webhook, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jobs, report: receiptURL }), redirect: 'manual', signal: AbortSignal.timeout(10000),
    });
    await response.body?.cancel();
    if (!response.ok) throw new Error('Delivery failed');
  } catch {
    await sql`update research.control set dispatch_errors=dispatch_errors+1`;
    throw new Error('Research dispatch failed');
  }
  await sql`update research.control set dispatch_errors=0`;
}

async function withDB(env, ctx, fn) {
  const sql = postgres(env.HYPERDRIVE.connectionString, { max: 1, fetch_types: false, connect_timeout: 5 });
  try {
    return await fn(sql);
  } finally {
    ctx.waitUntil(sql.end());
  }
}

const empty = status => new Response(null, { status, headers: { 'Cache-Control': 'no-store' } });

export default {
  scheduled(event, env, ctx) {
    return withDB(env, ctx, sql => tick(sql, env.CLOUDROOM_WEBHOOK));
  },
  async fetch(request, env, ctx) {
    const { pathname, search } = new URL(request.url);
    if (search) return empty(404);
    if (request.method === 'GET' && pathname === '/status') {
      const cache = caches.default;
      const cached = await cache.match(request);
      if (cached) return cached;
      const data = await withDB(env, ctx, status);
      const response = Response.json({ ...data, agent_dispatch: Boolean(env.CLOUDROOM_WEBHOOK) &&
        data.enabled && data.dispatch_errors < 3 }, { headers: { 'Cache-Control': 'public, max-age=60' } });
      ctx.waitUntil(cache.put(request, response.clone()));
      return response;
    }
    if (request.method !== 'POST' || pathname !== '/report') return empty(404);
    const token = request.headers.get('authorization')?.match(/^Bearer ([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})$/)?.[1];
    if (!token) return empty(401);
    const data = await json(request, 4096).catch(() => null);
    if (!['hold', 'proposed'].includes(data?.decision) || typeof data.note !== 'string' ||
        data.note.trim().length < 20 || data.note.length > 1000 || /[\x00-\x1f]/.test(data.note)) return empty(400);
    const result = { decision: data.decision, note: data.note };
    if (result.decision === 'proposed') {
      if (!Number.isSafeInteger(data.pr) || data.pr < 1) return empty(400);
      result.pr = data.pr;
    }
    const accepted = await withDB(env, ctx, sql => report(sql, token, result));
    return empty(accepted ? 204 : 409);
  },
};
