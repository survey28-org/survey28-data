// Execute only reviewed adapters. This machine transfers code and a short-lived
// job configuration; all publisher requests and data processing happen on Colab.
import { execFileSync } from 'node:child_process'
import { mkdtempSync, readdirSync, writeFileSync, rmSync } from 'node:fs'
import { randomBytes } from 'node:crypto'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { parseArgs } from 'node:util'

const { values, positionals } = parseArgs({ options: {
  publish: { type: 'boolean', default: false }, org: { type: 'string' }
}, allowPositionals: true })
const available = readdirSync('ingest/sources').filter(name => /^[a-z]+\.py$/.test(name)).map(n => n.slice(0, -3))
if (!positionals.length || positionals.some(name => !available.includes(name)) || (values.publish && !values.org)) {
  throw new Error(`Usage: node ops/refresh.mjs [--publish --org ORGANIZATION] SOURCE ... (${available.join(', ')})`)
}
const session = 's28-' + randomBytes(6).toString('hex')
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
  const role = pscale('role', 'create', 'survey28', 'main', session, '--ttl', '2h')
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
  run('node_modules/.bin/wrangler', ['deploy', '-c', 'upload/wrangler.jsonc', '--var', `RUN:${session}`, '--secrets-file', secrets])
  uploading = true
  const job = file('job.json', { S28_DATABASE: url.href, S28_TOKEN: token,
    S28_UPLOAD: 'https://ingest.survey28.org', S28_RUN: session })
  colab('upload', [job, '/content/job.json'])
}

let active = false
let uploading = false
try {
  const bundle = join(temp, 'code.zip')
  run('zip', ['-q', bundle, 'requirements.txt', 'ingest/release.py', 'ingest/publish.py', 'ingest/rr2.py',
    ...available.map(name => `ingest/sources/${name}.py`)])
  colab('new')
  active = true
  colab('upload', [bundle, '/content/code.zip'])
  execute(`import subprocess, sys, zipfile
zipfile.ZipFile('code.zip').extractall()
def run_module(*args, env=None):
    result = subprocess.run([sys.executable, '-m', *args], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    print(result.stdout, flush=True)
    result.check_returncode()
run_module('pip', 'install', '-q', '-r', 'requirements.txt')`)
  for (const source of new Set(positionals)) {
    execute(`run_module('ingest.release', '${source}', 'work/${source}')`)
  }
  if (values.publish) {
    authorize()
    execute(`import json, os
from pathlib import Path
job = Path('job.json')
env = os.environ | json.loads(job.read_bytes())
job.unlink()
for source in ${JSON.stringify([...new Set(positionals)])}:
    run_module('ingest.publish', 'work/'+source, env=env)`)
  }
} finally {
  rmSync(temp, { recursive: true, force: true })
  try {
    if (uploading) run('node_modules/.bin/wrangler', ['secret', 'put', 'EXPIRES', '-c', 'upload/wrangler.jsonc'], '0')
  } finally {
    if (active) colab('stop')
  }
}
