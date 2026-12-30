// Execute only reviewed adapters. This machine transfers code and a short-lived
// job configuration; all publisher requests and data processing happen on Colab.
import { execFileSync } from 'node:child_process'
import { mkdtempSync, readdirSync, readFileSync, writeFileSync, rmSync } from 'node:fs'
import { createHash, randomBytes } from 'node:crypto'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { parseArgs } from 'node:util'

const { values, positionals } = parseArgs({ options: {
  publish: { type: 'boolean', default: false }, org: { type: 'string' }, session: { type: 'string' }
}, allowPositionals: true })
const available = readdirSync('ingest/sources').filter(name => /^[a-z]+\.py$/.test(name)).map(n => n.slice(0, -3))
const staged = values.session !== undefined
const sources = positionals.map(value => value.split('@'))
if (!sources.length || (staged && !/^[a-zA-Z0-9][a-zA-Z0-9_-]*$/.test(values.session)) ||
    sources.some(parts => !available.includes(parts[0]) || parts.length !== (staged ? 2 : 1) ||
      (staged && !/^[0-9a-f]{64}$/.test(parts[1]))) || (values.publish && !values.org) ||
    new Set(sources.map(([name]) => name)).size !== sources.length) {
  throw new Error('Usage: node ops/refresh.mjs [--publish --org ORGANIZATION] (SOURCE ... | --session SESSION SOURCE@SHA256 ...)')
}
const runId = 's28-' + randomBytes(6).toString('hex')
const session = values.session ?? runId
const temp = mkdtempSync(join(tmpdir(), 'survey28-'))
const file = (name, value) => {
  const path = join(temp, name)
  writeFileSync(path, JSON.stringify(value), { mode: 0o600 })
  return path
}
const run = (cmd, args, input) => execFileSync(cmd, args, { input, stdio: ['pipe', 'inherit', 'inherit'] })
const colab = (action, args = [], input) => run('uvx', ['--from', 'google-colab-cli==0.8.1', 'colab', action, '-s', session, ...args], input)
const execute = code => colab('exec', ['--timeout', '2400'], code)
const pscale = (...args) => JSON.parse(execFileSync('pscale', [...args, '--org', values.org, '--format', 'json'], { encoding: 'utf8' }))

function authorize() {
  const role = pscale('role', 'create', 'survey28', 'main', runId, '--ttl', '2h')
  roleId = role.id
  const url = new URL(role.database_url)
  // PlanetScale's login name includes a routing suffix; resolve the actual
  // role using a verified connection, without putting the password in argv.
  const name = execFileSync('psql', ['-XAtc', 'SELECT current_user'], { encoding: 'utf8', env: {
    ...process.env, PGHOST: url.hostname, PGPORT: url.port || '5432', PGDATABASE: 'postgres',
    PGSSLMODE: 'verify-full', PGSSLROOTCERT: 'system', PGUSER: role.username, PGPASSWORD: role.password
  } }).trim()
  if (!/^pscale_api_[a-z0-9]+$/.test(name)) throw new Error('Unexpected publisher role name')
  pscale('sql', 'survey28', 'main', '--role', 'admin', '--query',
    `GRANT SELECT, INSERT ON releases, observations, datasets TO ${name}; GRANT UPDATE(adapter, release, refreshed) ON datasets TO ${name};`)
  const token = randomBytes(32).toString('hex')
  const secrets = file('upload.json', { TOKEN: token, EXPIRES: String(Date.now() + 7200000) })
  run('node_modules/.bin/wrangler', ['deploy', '-c', 'upload/wrangler.jsonc', '--var', `RUN:${runId}`, '--secrets-file', secrets])
  uploading = true
  const job = file('job.json', { S28_DATABASE: url.href, S28_TOKEN: token,
    S28_UPLOAD: 'https://ingest.survey28.org', S28_RUN: runId })
  colab('upload', [job, `/content/${runId}.json`])
}

// A field team can prepare data on a trusted, credential-free CPU runtime.
// Check all approvals before issuing a role. Never rebuild a reviewed snapshot
// from mutable URLs or send unreviewed originals from an attached workspace.
function checkStaged() {
  const hashes = Object.fromEntries(['requirements.txt', 'ingest/release.py', ...sources.map(([name]) =>
    `ingest/sources/${name}.py`)].map(path => [path, createHash('sha256').update(readFileSync(path)).digest('hex')]))
  execute(`import hashlib, json
from pathlib import Path
def check_staged(source, approved):
    work = Path(source)
    def digest(path):
        with path.open('rb') as f:
            return hashlib.file_digest(f, 'sha256').hexdigest()
    manifest = work / 'manifest.json'
    if digest(manifest) != approved or (work / 'raw').exists():
        raise ValueError('Unapproved manifest or originals for ' + source)
    data = json.loads(manifest.read_bytes())
    hashes = ${JSON.stringify(hashes)}
    for key in ('requirements.txt', 'ingest/release.py', f'ingest/sources/{source}.py'):
        if data['recipe'][key] != hashes[key] or digest(Path(key)) != hashes[key]:
            raise ValueError('Review changed recipe: ' + key)
    if data['source'] != source or not data['datasets']:
        raise ValueError('Unexpected source: ' + source)
    for record in data['datasets']:
        if record['file'] and digest(work / (record['id'] + '.parquet')) != record['sha256']:
            raise ValueError('Changed GeoParquet: ' + record['id'])
    print(source, len(data['datasets']), 'reviewed releases:', approved, flush=True)
for source, approved in ${JSON.stringify(sources)}:
    check_staged(source, approved)`)
}

const runner = `import subprocess, sys
def run_module(*args, env=None):
    result = subprocess.run([sys.executable, '-m', *args], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    print(result.stdout, flush=True)
    result.check_returncode()`
let active = false
let uploading = false
let roleId
try {
  if (staged) {
    checkStaged()
    if (values.publish) colab('upload', ['ingest/publish.py', '/content/ingest/publish.py'])
  } else {
    const bundle = join(temp, 'code.zip')
    run('zip', ['-q', bundle, 'requirements.txt', 'ingest/release.py', 'ingest/publish.py', 'ingest/rr2.py',
      ...available.map(name => `ingest/sources/${name}.py`)])
    colab('new')
    active = true
    colab('upload', [bundle, '/content/code.zip'])
    execute(`${runner}
import zipfile
zipfile.ZipFile('code.zip').extractall()
run_module('pip', 'install', '-q', '-r', 'requirements.txt')`)
    for (const [source] of sources) execute(`run_module('ingest.release', '${source}', 'work/${source}')`)
  }
  if (values.publish) {
    authorize()
    execute(`${runner}
import json, os, time
from pathlib import Path
import requests
def publish_reviewed():
    job = Path('${runId}.json')
    env = os.environ | json.loads(job.read_bytes())
    job.unlink()
    # Wait for this deployment at the importer's edge before opening the
    # parallel PUT streams. Only a stale run signals 503 with Retry-After.
    headers = {'Authorization': 'Bearer ' + env['S28_TOKEN'], 'X-Upload-Run': env['S28_RUN']}
    deadline = time.monotonic() + 90
    while True:
        response = requests.head(env['S28_UPLOAD'], headers=headers, timeout=10)
        if response.status_code == 204:
            break
        if (response.status_code != 503 or response.headers.get('Retry-After') != '5'
                or time.monotonic() + 5 > deadline):
            raise RuntimeError(f'Upload deployment not ready: HTTP {response.status_code}')
        time.sleep(5)
    for source in ${JSON.stringify(sources.map(([name]) => name))}:
        run_module('ingest.publish', '${staged ? '' : 'work/'}'+source, env=env)
publish_reviewed()`)
  }
} finally {
  rmSync(temp, { recursive: true, force: true })
  try {
    if (uploading) run('node_modules/.bin/wrangler', ['secret', 'put', 'EXPIRES', '-c', 'upload/wrangler.jsonc'], '0')
  } finally {
    try {
      // PlanetScale requires a successor even for grants to a temporary role.
      if (roleId) run('pscale', ['role', 'delete', 'survey28', 'main', roleId, '--org', values.org,
        '--successor', 'postgres', '--force'])
    } finally {
      if (active) colab('stop')
    }
  }
}
