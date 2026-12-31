// Use a direct research-only login, not a release publisher. No remote work is sent.
// Exercise overlapping wakes, a crashed scanner, stale/duplicate reports, a depleted
// budget and abandoned handoffs on real citations. Always roll back the exercise.
import assert from 'node:assert/strict';
import test from 'node:test';
import postgres from 'postgres';
import { claim, finish, assign, report } from '../research/queue.mjs';
import worker from '../research/index.mjs';

test('public callers and single-use receipt tokens cannot reserve work', async () => {
  const secret = 'ab'.repeat(32);
  for (const [method, auth, expected] of [
    ['GET', secret, 404],
    ['POST', '', 401],
    ['POST', crypto.randomUUID(), 401],
    ['POST', 'ab'.repeat(31) + 'aa', 401],
  ]) {
    const request = new Request('https://research.survey28.org/claim', {
      method, headers: { Authorization: `Bearer ${auth}` },
    });
    assert.equal((await worker.fetch(request, { RESEARCH_KEY: secret })).status, expected);
  }
  const disabled = new Request('https://research.survey28.org/claim', { method: 'POST' });
  assert.equal((await worker.fetch(disabled, {})).status, 401);
});

const rollback = new Error('expected rollback');

test('one scanner per lease and one accepted receipt per current assignment', async () => {
  assert.ok(process.env.RESEARCH_DATABASE_URL, 'set RESEARCH_DATABASE_URL to the restricted research role');
  const db = postgres(process.env.RESEARCH_DATABASE_URL, { max: 1, ssl: 'verify-full' });
  try {
    const [access] = await db`select has_table_privilege('datasets','UPDATE') as publish,
      has_table_privilege('observations','INSERT') as ingest`;
    assert.deepEqual({ ...access }, { publish: false, ingest: false });
    await assert.rejects(db.begin(async sql => {
      await sql`select * from research.control for update`;
      await sql`update research.control set enabled=true, next_dispatch=now(), next_scan=now(),
        next_seed=now(),dispatch_errors=0`;
      await sql`update research.jobs set due=now(),sent=null,received=null,token=null,attempts=0,
        failures=0,verdict=null,lease=null`;
      await sql`update research.jobs j set due=now()+interval '1 day'
        from research.current c where (j.dataset,j.release)=(c.id,c.release)
          and (c.source like 'https://catalogue.data.wa.gov.au/%' or c.publisher ilike '%British Columbia%'
            or c.license like '%British Columbia%')`;
      const batch = await claim(sql);
      assert.ok(batch.length >= 2);
      assert.deepEqual([...(await claim(sql))], []);
      const [a, b] = batch;
      await sql`update research.jobs set due=now()-interval '1 hour' where dataset=${a.id} and release=${a.release}`;
      await sql`update research.control set next_scan=now()`;
      const recovered = (await claim(sql)).find(x => x.id === a.id);
      assert.ok(recovered && recovered.lease !== a.lease);
      const finding = { decision: 'candidate', reason: 'data_resource', evidence: a.source, resources: 1, formats: ['CSV'] };
      assert.equal(await finish(sql, a, finding), false);
      assert.equal(await finish(sql, recovered, finding), true);
      assert.equal(await finish(sql, b, null), true);
      const [retry] = await sql`select failures, due > now() as delayed from research.jobs where dataset=${b.id} and release=${b.release}`;
      assert.equal(retry.failures, 1);
      assert.equal(retry.delayed, true);
      // Include the real backlog, including higher-priority duplicates, in
      // the routing check. This transaction never hands jobs to analysts.
      await sql`update research.jobs set verdict='candidate',due=now()+interval '1 day'`;
      const tracks = await assign(sql);
      assert.deepEqual(tracks.map(job => job.track).sort(), ['chemistry', 'coverage']);
      await sql`update research.jobs set attempts=0,sent=null,token=null,
        verdict=case when dataset=${a.id} then 'candidate' else 'hold' end`;
      await sql`update research.control set next_dispatch=now(),last_dispatch=null`;
      const [first] = await assign(sql);
      assert.equal(first.id, a.id);
      assert.deepEqual([...(await assign(sql))], []);
      await sql`update research.control set next_dispatch=now()`;
      await sql`update research.jobs set sent=now()-interval '1 day' where dataset=${a.id} and release=${a.release}`;
      const [second] = await assign(sql);
      assert.notEqual(first.token, second.token);
      const result = { decision: 'shortlist', note: 'Check the sample method against the data dictionary before import.' };
      assert.equal(await report(sql, first.token, result), false);
      assert.equal(await report(sql, second.token, result), true);
      assert.equal(await report(sql, second.token, result), false);
      const [saved] = await sql`select result from research.jobs where dataset=${a.id} and release=${a.release}`;
      assert.deepEqual(saved.result, result);
      await sql`update research.control set next_dispatch=now()`;
      assert.deepEqual([...(await assign(sql))], []);
      await sql`update research.jobs set attempts=0,sent=null,received=null where dataset=${a.id}`;
      await sql`update research.control set dispatch_errors=2,last_dispatch=now()-interval '7 hours'`;
      await sql`update research.jobs set sent=now()-interval '7 hours',attempts=1 where dataset=${a.id}`;
      assert.deepEqual([...(await assign(sql))], []);
      const [paused] = await sql`select dispatch_errors from research.control`;
      assert.equal(paused.dispatch_errors, 3);
      await sql`update research.control set next_scan=now(),dispatch_errors=0,enabled=false`;
      assert.deepEqual([...(await assign(sql))], []);
      assert.deepEqual([...(await claim(sql))], []);
      throw rollback;
    }), err => err === rollback);
  } finally {
    await db.end();
  }
});
