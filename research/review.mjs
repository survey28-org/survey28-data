// The director alone holds the claim key and one-use receipts. Analysts get
// public metadata over stdin, with no shell, file, network or messaging tools.
import { execFile } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { inspect as ckan } from './ckan.mjs';
import { inspect as doi } from './doi.mjs';
import { get, json } from './registry.mjs';

const model = 'openai-codex/gpt-6.3-astra';
const instructions = readFileSync(new URL('director.md', import.meta.url), 'utf8');
const schema = JSON.stringify({ type: 'object', additionalProperties: false,
  required: ['decision', 'note'], properties: {
    decision: { type: 'string', enum: ['hold', 'shortlist'] },
    note: { type: 'string', minLength: 100, maxLength: 850 },
  } });
const request = (url, options) => fetch(url, { ...options, redirect: 'error', signal: AbortSignal.timeout(20000) });

async function post(path, credential, result) {
  const response = await request(`https://research.survey28.org/${path}`, {
    method: 'POST', headers: { Authorization: `Bearer ${credential}`, 'Content-Type': 'application/json' },
    body: JSON.stringify(result),
  });
  if (!response.ok) throw new Error(`${path} HTTP ${response.status}`);
  return response;
}

async function analyse(packet) {
  const cwd = mkdtempSync(join(tmpdir(), 's28-analyst-'));
  try {
    const { HOME, PATH, TMPDIR } = process.env;
    const run = promisify(execFile)('omp', ['-p', '--model', model, '--thinking', 'xhigh', '--offline',
      '--no-tools', '--no-prewalk', '--no-session', '--no-title', '--no-skills', '--no-rules',
      '--no-context-files', '--max-time', '5m', '--system-prompt', instructions, '--output-schema', schema],
    { cwd, env: { HOME, PATH, TMPDIR }, timeout: 330000, maxBuffer: 128 * 1024 });
    run.child.stdin.end(JSON.stringify(packet));
    const { stdout } = await run;
    const { decision, note } = JSON.parse(stdout);
    return { decision, note: note.trim().replace(/\s+/g, ' ') };
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
}

async function review({ id, release, token, track }) {
  if (!/^(ckan|doi)-[a-z0-9-]+$/.test(id) || !/^[a-f0-9]{16}$/.test(release)) throw new Error('Invalid citation');
  const response = await request(`https://api.survey28.org/v1/datasets/${id}`);
  if (!response.ok) throw new Error(`Catalog HTTP ${response.status}`);
  const record = await json(response, 65536);
  if (record.id !== id || record.release !== release || record.count !== 0) throw new Error('Stale citation');

  // Recheck the original registry and licence, not just yesterday's verdict.
  const inspect = id.startsWith('ckan-') ? ckan : doi;
  const evidence = await inspect(record, get);
  const { title, description, publisher, region, published, license } = record;
  const result = evidence.decision === 'candidate'
    ? await analyse({ track, title, description, publisher, region, published, license, evidence })
    : { decision: 'hold', note: `Current publisher metadata failed the eligibility check: ${evidence.reason}.` };
  await post('report', token, result);
  console.log(new Date().toISOString(), track, id, release, result.decision);
}

const key = readFileSync(new URL('../claim.key', import.meta.url), 'utf8').trim();
const jobs = await json(await post('claim', key), 4096);
if (jobs.length) {
  console.log(new Date().toISOString(), 'assigned', jobs.length, model, 'xhigh');
  const outcomes = await Promise.allSettled(jobs.map(review));
  for (const [i, outcome] of outcomes.entries()) {
    if (outcome.status === 'fulfilled') continue;
    // Never log a failed command, its prompt, credentials or raw model output.
    const error = outcome.reason;
    console.error(new Date().toISOString(), jobs[i].id, 'failed', error.name, error.code ?? '',
      /^(claim|report|Registry|Catalog) HTTP \d+$/.test(error.message) ? error.message : '');
    process.exitCode = 1;
  }
}
