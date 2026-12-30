import postgres from 'postgres';
import { timingSafeEqual } from 'node:crypto';
import { inspect as ckan } from './ckan.mjs';
import { inspect as doi } from './doi.mjs';
import { assign, claim, finish, report, status } from './queue.mjs';
import { get, json } from './registry.mjs';

async function tick(sql) {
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
    return withDB(env, ctx, tick);
  },
  async fetch(request, env, ctx) {
    const { pathname, search } = new URL(request.url);
    if (search) return empty(404);
    if (request.method === 'GET' && pathname === '/status') {
      const cache = caches.default;
      const cached = await cache.match(request);
      if (cached) return cached;
      const data = await withDB(env, ctx, status);
      const response = Response.json({ ...data, agent_dispatch: Boolean(env.RESEARCH_KEY) &&
        data.enabled && data.dispatch_errors < 3 }, { headers: { 'Cache-Control': 'public, max-age=60' } });
      ctx.waitUntil(cache.put(request, response.clone()));
      return response;
    }
    if (request.method !== 'POST') return empty(404);
    const auth = request.headers.get('authorization');
    if (pathname === '/claim') {
      const key = auth?.match(/^Bearer ([0-9a-f]{64})$/)?.[1];
      if (!key || !/^[0-9a-f]{64}$/.test(env.RESEARCH_KEY) ||
          !timingSafeEqual(Buffer.from(key), Buffer.from(env.RESEARCH_KEY))) return empty(401);
      const jobs = await withDB(env, ctx, sql => sql.begin(assign));
      return Response.json(jobs, { headers: { 'Cache-Control': 'no-store' } });
    }
    if (pathname !== '/report') return empty(404);
    const token = auth?.match(/^Bearer ([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})$/)?.[1];
    if (!token) return empty(401);
    const data = await json(request, 4096).catch(() => null);
    if (!['hold', 'shortlist'].includes(data?.decision) || typeof data.note !== 'string' ||
        data.note.trim().length < 20 || data.note.length > 1000 || /[\x00-\x1f]/.test(data.note)) return empty(400);
    const result = { decision: data.decision, note: data.note };
    const accepted = await withDB(env, ctx, sql => report(sql, token, result));
    return empty(accepted ? 204 : 409);
  },
};
