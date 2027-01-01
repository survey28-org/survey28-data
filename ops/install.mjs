// Install a reviewed snapshot outside Desktop. No checkout, model or stored account keys.
import { execFileSync } from 'node:child_process'
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readdirSync, renameSync, rmSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { parseArgs } from 'node:util'

const { values: { org } } = parseArgs({ options: { org: { type: 'string' } } })
if (process.platform !== 'darwin' || !org) throw new Error('Usage on macOS: node ops/install.mjs --org ORGANIZATION')
process.umask(0o077)
const root = join(homedir(), 'Library/Application Support/Survey28/Ingestion')
const label = 'org.survey28.ingestion'
const domain = `gui/${process.getuid()}`
const agents = join(homedir(), 'Library/LaunchAgents')
const plist = join(agents, label + '.plist')
const app = join(root, 'app')
const tools = ['uvx', 'pscale', 'psql'].map(command => execFileSync('/usr/bin/which', [command], { encoding: 'utf8' }).trim())
const path = [...new Set([process.execPath, ...tools].map(dirname)), '/usr/bin', '/bin'].join(':')
mkdirSync(root, { recursive: true })
mkdirSync(agents, { recursive: true })
const staged = mkdtempSync(join(root, 'install-'))
try {
  const scripts = folder => readdirSync(folder).filter(f => f.endsWith('.py')).map(f => join(folder, f))
  for (const file of ['package.json', 'package-lock.json', 'requirements.txt', 'ops/refresh.mjs', 'ops/schedule.mjs',
    'ops/approved.json', 'ops/surveys.json', 'ops/watch.py', 'test/verify.py', 'upload/index.mjs', 'upload/wrangler.jsonc',
    ...scripts('ingest'), ...scripts('ingest/sources')]) {
    mkdirSync(join(staged, dirname(file)), { recursive: true })
    copyFileSync(file, join(staged, file))
  }
  execFileSync('npm', ['ci', '--no-audit', '--no-fund', '--ignore-scripts'], { cwd: staged, stdio: 'inherit' })
  const config = {
    Label: label, RunAtLoad: true, StartInterval: 1800, ProcessType: 'Background',
    ProgramArguments: [process.execPath, 'ops/schedule.mjs', '--org', org],
    WorkingDirectory: app, EnvironmentVariables: { PATH: path, CI: 'true', WRANGLER_SEND_METRICS: 'false' },
    StandardOutPath: join(root, 'intake.log'), StandardErrorPath: join(root, 'intake.log'),
  }
  const job = execFileSync('launchctl', ['list'], { encoding: 'utf8' }).split('\n').find(s => s.endsWith(`\t${label}`))
  if (job && !job.startsWith('-\t')) throw new Error('Wait for active ingestion to finish before replacing the runtime')
  if (job) execFileSync('launchctl', ['bootout', `${domain}/${label}`])
  if (existsSync(app)) rmSync(app, { recursive: true })
  renameSync(staged, app)
  execFileSync('plutil', ['-convert', 'xml1', '-o', plist, '-'], { input: JSON.stringify(config) })
  execFileSync('launchctl', ['bootstrap', domain, plist])
  console.log(`Installed ${label}. Progress: ${root}/status.json`)
} finally {
  rmSync(staged, { recursive: true, force: true })
}
