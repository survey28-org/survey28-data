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
const reviews = Object.keys(JSON.parse(readFileSync('ops/surveys.json'))).map(name => 'review-' + name)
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
  const rows = sql(`SELECT d.id,d.release,d.adapter,r.count,r.sha256,coalesce(j.verdict='candidate' AND j.failures=0
      AND j.lease IS NULL AND j.due>now() AND (j.sent IS NULL OR j.result->>'decision'='shortlist'),false) AS eligible
    FROM datasets d LEFT JOIN releases r ON (d.id,d.release)=(r.dataset,r.release)
    LEFT JOIN research.jobs j ON (d.id,d.release)=(j.dataset,j.release)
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

function collect(source, job) {
  const file = join(root, source + '.verified')
  if (!existsSync(file)) return false
  const review = reviews.includes(source)
  const rows = JSON.parse(readFileSync(file))
  job.receipt = rows.map(({ id, release, count }) => ({ id, release, count }))
  job.verified = now()
  job.status = !rows.length ? 'no change' : review ? 'qualified' : 'verified'
  job.failures = 0
  save(source)
  if (review) renameSync(file, join(root, source + '.json'))
  else rmSync(file)
  console.log(job.verified, source, job.status, job.receipt.length)
  return true
}

function plan(source, job) {
  const pins = approvals[source]
  const file = join(root, source + '.json')
  if (existsSync(file)) {
    const pending = JSON.parse(readFileSync(file))
    if (pending.length) {
      const live = current(pending.map(d => d.id))
      if (pending.every(d => live[d.id]?.release === d.release)) return 'verify'
    }
  } else if (complete(source, job, pins)) return
  if (pins) {
    const ids = Object.keys(pins)
    const live = current(ids)
    // A reviewed release may already have been promoted by an operator.
    if (ids.every(id => live[id]?.adapter === source && live[id].sha256 === pins[id][1])) {
      const rows = ids.map(id => ({ id, release: live[id].release, count: live[id].count }))
      writeFileSync(file + '.tmp', JSON.stringify(rows))
      renameSync(file + '.tmp', file)
      return 'verify'
    }
    if (ids.some(id => {
      const parent = pins[id][0]
      if (parent === null) return Boolean(live[id]) // including retired IDs
      return live[id]?.adapter !== 'catalog' || live[id].release !== parent || !live[id].eligible
    })) {
      job.status = 'waiting for eligible citations'
      return
    }
  }
  return 'build'
}

function tick() {
  if (state.session) {
    if (colab('sessions').includes(`[${state.session}]`)) colab('stop', '-s', state.session)
    delete state.session
  }
  state.starts = state.starts.filter(ts => Date.now() - Date.parse(ts) < day)
  const due = { verify: [], build: [], review: [] }
  if (existsSync(join(root, 'STOP'))) return save('paused')
  if (!sql('SELECT enabled FROM research.control')[0]?.enabled) return save('paused by research control')
  for (const source of [...Object.keys(approvals), 'seismicity', 'catalog', ...reviews]) {
    const job = state.jobs[source] ??= { failures: 0 }
    collect(source, job)
    if (job.failures >= 2 || (job.failures && Date.now() - Date.parse(job.started) < 3600000)) continue
    const action = reviews.includes(source) ? !complete(source, job) && 'review' : plan(source, job)
    if (!action) continue
    job.status = 'queued for ' + action
    due[action].push(source)
  }
  // Never share an acquisition runtime with a survey review.
  const action = Object.keys(due).find(k => due[k].length)
  if (!action) return save('idle')
  const batch = due[action].slice(0, 4)
  if (state.starts.length >= 6) return save('daily limit')
  const usage = colab('usage')
  const balance = Number(/Current balance: ([\d.]+) compute units/.exec(usage)?.[1])
  const active = Number(/Active assignments: (\d+)/.exec(usage)?.[1])
  if (!(balance >= 10 && active < 2)) return save('compute reserve or capacity')
  if (existsSync(join(root, 'STOP'))) return save('paused')
  state.session = 's28-' + randomBytes(6).toString('hex')
  const started = now()
  state.starts.push(started)
  for (const source of batch) {
    const job = state.jobs[source]
    job.started = started
    job.failures++
    job.status = { verify: 'verifying', build: 'building', review: 'qualifying' }[action]
  }
  save(batch.join(', '))
  console.log(started, state.activity, state.session)
  let failure
  try {
    const args = action === 'review' ? ['--review', ...batch.map(key => key.slice('review-'.length))] :
      ['--org', org, ...(action === 'build' ? ['--publish'] : []), ...batch]
    execFileSync(process.execPath, ['ops/refresh.mjs', '--automatic', state.session, ...args], { stdio: 'inherit' })
    delete state.session
  } catch (error) {
    failure = error
  }
  for (const source of batch) {
    const job = state.jobs[source]
    if (collect(source, job)) continue
    if (failure?.status === 75) {
      job.failures--
      job.status = 'waiting for compute'
    } else {
      job.status = job.failures >= 2 ? 'review required' : 'backoff'
    }
  }
  save(!failure ? 'idle' : failure.status === 75 ? 'waiting for compute' : 'batch incomplete')
  if (failure && failure.status !== 75) throw failure
}

tick()
