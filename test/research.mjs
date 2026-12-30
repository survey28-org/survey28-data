// Use a direct research-only login, not a release publisher. No remote work is sent.
// Exercise overlapping wakes, a crashed scanner, stale/duplicate reports, a depleted
// budget and abandoned handoffs on real citations. Always roll back the exercise.
import assert from 'node:assert/strict';
import test from 'node:test';
import postgres from 'postgres';
import { claim, finish, assign, report } from '../research/queue.mjs';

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
      await sql`update research.jobs set verdict='hold' where dataset<>${a.id}`;
      const [first] = await assign(sql);
      assert.equal(first.id, a.id);
      assert.deepEqual([...(await assign(sql))], []);
      await sql`update research.control set next_dispatch=now()`;
      await sql`update research.jobs set sent=now()-interval '1 day' where dataset=${a.id} and release=${a.release}`;
      const [second] = await assign(sql);
      assert.notEqual(first.token, second.token);
      const result = { decision: 'hold', note: 'No machine-readable locations in this release.' };
      assert.equal(await report(sql, first.token, result), false);
      assert.equal(await report(sql, second.token, result), true);
      assert.equal(await report(sql, second.token, result), false);
      await sql`update research.control set next_dispatch=now()`;
      assert.deepEqual([...(await assign(sql))], []);
      await sql`update research.control set next_scan=now(), enabled=false`;
      assert.deepEqual([...(await claim(sql))], []);
      throw rollback;
    }), err => err === rollback);
  } finally {
    await db.end();
  }
});
