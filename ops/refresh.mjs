// Execute only reviewed adapters. This machine transfers code and a short-lived
// job configuration; source files and data processing stay on Colab.
import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, renameSync, writeFileSync, rmSync } from 'node:fs'
import { createHash, randomBytes } from 'node:crypto'
import { homedir, tmpdir } from 'node:os'
import { join } from 'node:path'
import { parseArgs } from 'node:util'

const { values, positionals } = parseArgs({ options: {
  publish: { type: 'boolean', default: false }, org: { type: 'string' }, session: { type: 'string' },
  automatic: { type: 'string' }, review: { type: 'boolean', default: false }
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
const scheduled = values.automatic !== undefined
const root = join(homedir(), 'Library/Application Support/Survey28/Ingestion')
const names = sources.map(([name]) => name)
if (values.review && (!scheduled || values.publish)) throw new Error('Discovery requires a separate, read-only scheduled run')
if (scheduled) {
  const allowed = new Set(values.review ? Object.keys(JSON.parse(readFileSync('ops/surveys.json'))) :
    ['seismicity', 'catalog', ...Object.keys(JSON.parse(readFileSync('ops/approved.json')))])
  if (process.cwd() !== join(root, 'app') || staged || names.length > 4 ||
      !/^s28-[0-9a-f]{12}$/.test(values.automatic) || names.some(name => !allowed.has(name))) {
    throw new Error('Unexpected scheduled request')
  }
}
const runId = values.automatic ?? 's28-' + randomBytes(6).toString('hex')
const session = values.session ?? runId
const temp = mkdtempSync(join(tmpdir(), 'survey28-'))
const file = (name, value) => {
  const path = join(temp, name)
  writeFileSync(path, JSON.stringify(value), { mode: 0o600 })
  return path
}
const run = (cmd, args, input) => execFileSync(cmd, args, {
  input, stdio: ['pipe', 'inherit', 'inherit'], timeout: scheduled ? (args.includes('exec') ? 750000 : 150000) : 0
})
const colab = (action, args = [], input) => run('uvx', ['--from', 'google-colab-cli==0.8.1', 'colab', action, '-s', session, ...args], input)
const execute = code => colab('exec', ['--timeout', scheduled ? '720' : '2400'], code)
const pscale = (...args) => JSON.parse(execFileSync('pscale', [...args, '--org', values.org, '--format', 'json'],
  { encoding: 'utf8', timeout: 60000 }))

function authorize() {
  if (scheduled && existsSync(join(root, 'STOP'))) throw new Error('Scheduled intake stopped')
  const role = pscale('role', 'create', 'survey28', 'main', runId, '--ttl', scheduled ? '30m' : '2h')
  roleId = role.id
  const url = new URL(role.database_url)
  // PlanetScale's login name includes a routing suffix; resolve the actual
  // role using a verified connection, without putting the password in argv.
  const name = execFileSync('psql', ['-XAtc', 'SELECT current_user'], { encoding: 'utf8', env: {
    ...process.env, PGHOST: url.hostname, PGPORT: url.port || '5432', PGDATABASE: 'postgres', PGCONNECT_TIMEOUT: '15',
    PGSSLMODE: 'verify-full', PGSSLROOTCERT: 'system', PGUSER: role.username, PGPASSWORD: role.password
  } }).trim()
  if (!/^pscale_api_[a-z0-9]+$/.test(name)) throw new Error('Unexpected publisher role name')
  pscale('sql', 'survey28', 'main', '--role', 'admin', '--query',
    `GRANT SELECT, INSERT ON releases, observations, datasets TO ${name};
     GRANT UPDATE(adapter, release, refreshed) ON datasets TO ${name};` +
    (scheduled ? `GRANT USAGE ON SCHEMA research TO ${name}; GRANT SELECT(enabled) ON research.control TO ${name};` : '') +
    (scheduled && names.some(name => !['catalog', 'seismicity'].includes(name))
      ? `GRANT SELECT(dataset,release,verdict,failures,lease,due,sent,result) ON research.jobs TO ${name};` : ''))
  const token = randomBytes(32).toString('hex')
  const secrets = file('upload.json', { TOKEN: token, EXPIRES: String(Date.now() + (scheduled ? 1800000 : 7200000)) })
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
// A single upload host rotates its token per run. shlock checks that the owner
// is alive, including across an interrupted scheduler tick or manual refresh.
if (values.publish && process.platform === 'darwin') {
  mkdirSync(root, { recursive: true, mode: 0o700 })
  const lock = join(root, 'publisher.lock')
  execFileSync('/usr/bin/shlock', ['-p', String(process.pid), '-f', lock])
  process.on('exit', () => rmSync(lock, { force: true }))
}
// One clean CPU per batch. Never make a credential available before every
// acquisition process has exited. One source's rejection is not a batch veto.
function prepare(source) {
  if (existsSync(join(root, 'STOP'))) throw new Error('Scheduled intake stopped')
  const receipt = join(root, source + '.json')
  if (!values.publish && !values.review) {
    colab('upload', [receipt, `/content/${source}.json`])
    return true
  }
  if (source === 'seismicity') {
    // Only this public policy page is checked from the director. The remote
    // adapter still requires the exact affirmative statement on every build.
    const terms = join(temp, 'usgs-terms.html')
    const status = execFileSync('/usr/bin/curl', ['-qfsS', '--max-time', '35', '--max-filesize', '1048576',
      '-A', 'Survey28/1.0 (+https://survey28.org)', '-o', terms, '-w', '%{http_code}',
      'https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits'], { encoding: 'utf8' })
    if (status !== '200') throw new Error('USGS terms unavailable')
    colab('upload', [terms, '/content/usgs-terms.html'])
  }
  execute(`from pathlib import Path
try:
    run_module('ingest.intake', '${source}'${values.review ? ", 'review'" : ''})
except subprocess.CalledProcessError:
    Path('${source}.json').write_text('null')`)
  const path = join(temp, source + '.json')
  colab('download', [`/content/${source}.json`, path])
  const rows = JSON.parse(readFileSync(path))
  if (!Array.isArray(rows) || rows.length > 40 || rows.some(d =>
    !/^[a-z0-9-]{1,96}$/.test(d.id) || !/^[0-9a-f]{16}$/.test(d.release) ||
    !Number.isSafeInteger(d.count) || d.count < 0)) throw new Error('Invalid scheduled receipt')
  if (values.review) {
    if (rows.some(d => !d.count || !/^[a-f0-9]{64}$/.test(d.sha256) || !d.sha256.startsWith(d.release))) {
      throw new Error('Invalid review metadata')
    }
    const report = join(root, `review-${source}.verified`)
    writeFileSync(report + '.tmp', JSON.stringify(rows), { mode: 0o600 })
    renameSync(report + '.tmp', report)
    return false
  }
  writeFileSync(receipt + '.tmp', JSON.stringify(rows), { mode: 0o600 })
  renameSync(receipt + '.tmp', receipt)
  if (!rows.length) markVerified(source)
  return rows.length > 0
}

function markVerified(source) {
  renameSync(join(root, source + '.json'), join(root, source + '.verified'))
}

function attempt(source, action) {
  try {
    return action(source)
  } catch (error) {
    // With an ambiguous remote process state, tear down the entire runtime.
    if (error.signal || error.code === 'ETIMEDOUT' ||
        (action === prepare && error.cmd?.startsWith('uvx '))) throw error
    console.error(source, 'failed during', action.name, error.status ?? error.name)
    process.exitCode = 1
    return false
  }
}

let ready = names
let allocating = false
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
      ...(scheduled ? ['ingest/intake.py', 'ops/watch.py', 'ops/approved.json', 'ops/surveys.json', 'test/verify.py'] : []),
      ...available.map(name => `ingest/sources/${name}.py`)])
    allocating = true
    colab('new')
    allocating = false
    active = true
    colab('upload', [bundle, '/content/code.zip'])
    execute(`${runner}
import zipfile
zipfile.ZipFile('code.zip').extractall()
run_module('pip', 'install', '-q', '-r', 'requirements.txt')`)
    if (!scheduled) {
      for (const [name] of sources) execute(`run_module('ingest.release', '${name}', 'work/${name}')`)
    } else {
      ready = names.filter(source => attempt(source, prepare))
    }
  }
  if (values.publish && ready.length) {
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
    for source in ${JSON.stringify(ready)}:
        try:
            run_module('ingest.publish', '${staged ? '' : 'work/'}'+source, env=env)
        except subprocess.CalledProcessError:
            if not ${scheduled ? 'True' : 'False'}:
                raise
            print(source, 'not published', flush=True)
publish_reviewed()`)
  }
  if (scheduled) {
    for (const name of ready) attempt(name, function verify(source) {
      execute(`run_module('ingest.intake', '${source}', 'verify')`)
      markVerified(source)
    })
  }
} catch (error) {
  if (!scheduled || !allocating) throw error
  // No source ran. Report a temporary infrastructure failure, not a failed edition.
  console.error('CPU allocation failed:', error.message)
  process.exitCode = 75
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
