// launchd serializes ticks. A receipt left behind by a crash is verified, not republished.
import { execFileSync } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { existsSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { parseArgs } from 'node:util'

process.umask(0o077)
const { values: { org } } = parseArgs({ options: { org: { type: 'string' } } })
const root = join(homedir(), 'Library/Application Support/Survey28/Ingestion')
if (!org || process.cwd() !== join(root, 'app')) throw new Error('Use node ops/install.mjs --org ORGANIZATION')
const approvals = JSON.parse(readFileSync('ops/approved.json'))
const status = join(root, 'status.json')
const state = existsSync(status) ? JSON.parse(readFileSync(status)) : { starts: [], jobs: {} }
const day = 86400000
const now = () => new Date().toISOString()
function save(activity) {
  state.activity = activity
  state.updated = now()
  writeFileSync(status + '.tmp', JSON.stringify(state, null, 2) + '\n')
  renameSync(status + '.tmp', status)
}
function output(command, args) {
  return execFileSync(command, args, { encoding: 'utf8', timeout: 60000 })
}
const colab = (...args) => output('uvx', ['--from', 'google-colab-cli==0.8.1', 'colab', ...args])
const sql = query => JSON.parse(output('pscale', ['sql', 'survey28', 'main', '--org', org, '--role', 'reader',
  '--format', 'json', '--query', query])).rows ?? []

// No publisher or model text enters a command. Only installed approvals and
// validated release identifiers are used in read-only scheduling decisions.
function current(ids) {
  if (!ids.length || !ids.every(id => /^[a-z0-9-]{1,96}$/.test(id))) throw new Error('Invalid intake IDs')
  const rows = sql(`SELECT d.id,d.release,d.adapter,coalesce(j.verdict='candidate' AND j.failures=0
      AND j.lease IS NULL AND j.due>now() AND (j.sent IS NULL OR j.result->>'decision'='shortlist'),false) AS eligible
    FROM datasets d LEFT JOIN research.jobs j ON (d.id,d.release)=(j.dataset,j.release)
    WHERE d.id IN ('${ids.join("','")}')`)
  return Object.fromEntries(rows.map(row => [row.id, row]))
}

function complete(source, job, pins) {
  if (!job.verified) return false
  if (pins) return job.receipt.length === Object.keys(pins).length &&
    job.receipt.every(d => pins[d.id]?.[1].startsWith(d.release))
  if (source === 'seismicity') return job.verified.slice(0, 7) === now().slice(0, 7)
  return Date.now() - Date.parse(job.verified) < 7 * day
}

function tick() {
  if (state.session) {
    if (colab('sessions').includes(`[${state.session}]`)) colab('stop', '-s', state.session)
    delete state.session
  }
  for (const source of [...Object.keys(approvals), 'seismicity', 'catalog']) {
    if (existsSync(join(root, 'STOP'))) return save('paused')
    const job = state.jobs[source] ??= { failures: 0 }
    const pins = approvals[source]
    const file = join(root, source + '.json')
    const pending = existsSync(file) && JSON.parse(readFileSync(file))
    if (job.failures >= 2 || (job.failures && Date.now() - Date.parse(job.started) < 3600000)) continue
    if (!pending && complete(source, job, pins)) continue
    state.starts = state.starts.filter(ts => Date.now() - Date.parse(ts) < day)
    if (state.starts.length >= 6) return save('daily limit')
    if (!sql('SELECT enabled FROM research.control')[0]?.enabled) return save('paused by research control')
    let verifyOnly = false
    if (pending?.length) {
      const live = current(pending.map(d => d.id))
      verifyOnly = pending.every(d => live[d.id]?.release === d.release)
    }
    if (pins && !verifyOnly) {
      const live = current(Object.keys(pins))
      if (Object.entries(pins).some(([id, [parent]]) => live[id]?.adapter !== 'catalog' ||
          live[id].release !== parent || !live[id].eligible)) {
        job.status = 'waiting for eligible citations'
        continue
      }
    }
    const usage = colab('usage')
    const balance = Number(/Current balance: ([\d.]+) compute units/.exec(usage)?.[1])
    const active = Number(/Active assignments: (\d+)/.exec(usage)?.[1])
    if (!(balance >= 10 && active < 2)) return save('compute reserve or capacity')
    state.session = 's28-' + randomBytes(6).toString('hex')
    job.started = now()
    state.starts.push(job.started)
    job.failures++ // Charged before allocation, including interrupted runs.
    job.status = verifyOnly ? 'verifying' : 'building'
    save(source)
    console.log(job.started, source, job.status, state.session)
    try {
      execFileSync(process.execPath, ['ops/refresh.mjs', '--automatic', state.session, '--org', org,
        ...(verifyOnly ? [] : ['--publish']), source], { stdio: 'inherit' })
      job.receipt = JSON.parse(readFileSync(file))
      job.verified = now()
      job.status = job.receipt.length ? 'verified' : 'no change'
      job.failures = 0
      delete state.session
      save(source)
      rmSync(file)
      console.log(job.verified, source, job.status, job.receipt.length)
    } catch (error) {
      if (error.status === 75) {
        // Keep the allocation attempt in the daily budget. Try on a later
        // tick, not in a loop while the provider has no free CPU capacity.
        job.failures--
        job.status = 'waiting for compute'
        return save(job.status)
      }
      job.status = job.failures >= 2 ? 'review required' : 'backoff'
      save(job.status)
      throw error
    }
  }
  save('idle')
}

tick()
