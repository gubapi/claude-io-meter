// Claude I/O Meter mod
//
// Claude Code's status line feeds the meter, but a status line only runs in the
// terminal. This mod sends the same figures from the places it doesn't run: the
// Code tab of the Claude desktop app, the VS Code extension and `claude -p`.
// In a terminal session it does nothing, because the status line already reports.
//
// What it sends: the plan's 5-hour and 7-day limits, the context window's fill, the
// session's cost estimate, the model's name, the session id and the project's folder
// name. Never prompts, replies, file contents or full paths.
//
// Where it sends them: the Claude I/O Meter server this profile was connected to.
// It finds it through the status line command that claude-io-meter's setup wrote,
// whose --config file holds the server's address, the key and the account name.
// A profile that isn't connected makes the mod do nothing.

const RECHECK_MS = 60 * 1000  // re-read the config now and then: the server may move

let target = null             // { url, token, account }, or null when not connected
let checkedAt = -Infinity
let lastSent = ''

// The --config path in a status line command that claude-io-meter wrote
export function configPath(command) {
  if (typeof command !== 'string' || !/statusline\.py/.test(command)) return null
  const m = /--config\s+(?:"([^"]+)"|'([^']+)'|(\S+))/.exec(command)
  return m ? (m[1] || m[2] || m[3]) : null
}

// The last part of a path, so the server learns the project's name and nothing more
export function folderName(path) {
  if (typeof path !== 'string') return null
  const parts = path.split(/[\\/]+/).filter(Boolean)
  return parts.length ? parts[parts.length - 1] : null
}

// session.measure figures, in the shape of Claude Code's status line JSON
export function payload(measure, extra) {
  const limits = {}
  for (const w of (measure && measure.rateLimits) || []) {
    if (!w || typeof w.kind !== 'string' || typeof w.percentUsed !== 'number') continue
    const at = typeof w.resetsAt === 'string' ? Date.parse(w.resetsAt) : NaN
    limits[w.kind] = { used_percentage: w.percentUsed }
    if (Number.isFinite(at)) limits[w.kind].resets_at = Math.round(at / 1000)
  }
  const ctx = (measure && measure.context) || {}
  const context = {}
  if (typeof ctx.percent === 'number') context.used_percentage = ctx.percent
  if (typeof ctx.window === 'number' && ctx.window > 0) context.context_window_size = ctx.window
  if (typeof ctx.tokens === 'number' && ctx.tokens > 0) context.total_input_tokens = ctx.tokens
  const body = {
    session_id: extra.sessionId,
    source: extra.source,
    context_window: context,
  }
  if (extra.model) body.model = { display_name: extra.model }
  if (extra.folder) body.workspace = { project_dir: extra.folder }
  if (Object.keys(limits).length) body.rate_limits = limits
  if (measure && measure.cost && typeof measure.cost.usd === 'number') {
    body.cost = { total_cost_usd: measure.cost.usd }
  }
  if (extra.account) body.account = extra.account
  return body
}

async function findTarget($) {
  const now = await $.clock.now()
  if (now - checkedAt < RECHECK_MS) return target
  checkedAt = now
  target = null
  const settings = await $.settings.read()
  const path = configPath(settings && settings.statusLine && settings.statusLine.command)
  if (!path) return null
  const cfg = JSON.parse(await $.fs.read(path))
  if (cfg && typeof cfg.url === 'string' && /^https?:\/\//.test(cfg.url)) {
    target = {
      url: cfg.url.replace(/\/+$/, ''),
      token: typeof cfg.token === 'string' ? cfg.token : '',
      account: typeof cfg.account === 'string' ? cfg.account : '',
    }
  }
  return target
}

async function report($, measure) {
  const surfaces = await $.session.surfaces()
  if (surfaces.includes('terminal')) return  // the status line reports there
  const t = await findTarget($)
  if (!t) return
  const body = payload(measure, {
    sessionId: await $.session.id(),
    model: await $.session.model(),
    folder: folderName(await $.session.cwd()),
    account: t.account,
    source: 'mod:' + (surfaces[0] || 'headless'),
  })
  const json = JSON.stringify(body)
  if (json === lastSent) return
  const headers = { 'content-type': 'application/json' }
  if (t.token) headers.authorization = 'Bearer ' + t.token
  const r = await $.http.fetch(t.url + '/ingest/statusline', {
    method: 'POST', headers, body: json, timeoutMs: 5000,
  })
  if (r.ok) lastSent = json
  else if (r.status === 401 || r.status === 403 || r.status === 404) checkedAt = -Infinity
}

export function register(on) {
  // Fires after each turn and whenever a limit moves a whole point
  on('session.measure', async ($, e, next) => {
    const out = await next(e)
    try {
      await report($, e)
    } catch (err) {
      checkedAt = -Infinity
      $.ui.log('io-meter: ' + ((err && err.message) || String(err)), { to: 'debug' })
    }
    return out
  })
}
