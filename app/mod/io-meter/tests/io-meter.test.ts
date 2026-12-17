import { expect, mock, test } from 'claude-code/testing'
import { configPath, folderName, payload } from '../hooks/register.js'

const WIN_CMD = 'C:/Users/me/AppData/Local/Programs/claude-io-meter/python/python.exe ' +
  '"C:/Users/me/AppData/Local/Programs/claude-io-meter/app/statusline.py" ' +
  '--config "C:/Users/me/AppData/Local/Programs/claude-io-meter/data/clients/work.json"'
const CLIENT = { url: 'http://127.0.0.1:8787/', token: 'k-123', account: 'work' }

const MEASURE = {
  context: { window: 200000, tokens: 50000, percent: 25 },
  rateLimits: [
    { kind: 'five_hour', percentUsed: 41.5, resetsAt: '2026-12-17T23:00:00Z' },
    { kind: 'seven_day', percentUsed: 12 },
  ],
  cost: { usd: 1.25 },
  changed: ['context', 'rateLimits', 'cost'],
}

// Stubs for everything the mod asks Claude Code; returns the requests it sent
function setup(on, { surfaces = ['desktop'], command = WIN_CMD, client = CLIENT, status = 200 } = {}) {
  const sent = []
  const logs = []
  mock.clock(on, { now: 1000 })
  on('settings.read', () => ({ value: { statusLine: { type: 'command', command } } }))
  on('fs.read', ($, e) => ({ value: e.path.endsWith('/clients/work.json') ? JSON.stringify(client) : '' }))
  on('session.surfaces', () => ({ value: surfaces }))
  on('session.id', () => ({ value: 'sess-1' }))
  on('session.model', () => ({ value: 'claude-opus-5-5' }))
  on('session.cwd', () => ({ value: 'C:\\Users\\me\\src\\api-gateway' }))
  on('session.measure', ($, e) => ({ changed: e.changed }))
  on('http.fetch', ($, e) => {
    sent.push({ url: e.url, init: e.init, body: JSON.parse(e.init.body) })
    return status === 0 ? { deny: 'connection refused' }
      : { value: { status, ok: status < 300, headers: {}, text: '{}' } }
  })
  on('ui.log', ($, e) => {
    logs.push(e.text)
    return { value: undefined }
  })
  return { sent, logs }
}

test('reports limits, context and cost from the desktop app', async ($, on) => {
  const { sent } = setup(on)
  await $.session.measure(MEASURE)
  expect(sent).toHaveLength(1)
  expect(sent[0].url).toBe('http://127.0.0.1:8787/ingest/statusline')
  expect(sent[0].init.method).toBe('POST')
  expect(sent[0].init.headers.authorization).toBe('Bearer k-123')
  expect(sent[0].body).toEqual({
    session_id: 'sess-1',
    source: 'mod:desktop',
    context_window: { used_percentage: 25, context_window_size: 200000, total_input_tokens: 50000 },
    model: { display_name: 'claude-opus-5-5' },
    workspace: { project_dir: 'api-gateway' },
    rate_limits: {
      five_hour: { used_percentage: 41.5, resets_at: 1797548400 },
      seven_day: { used_percentage: 12 },
    },
    cost: { total_cost_usd: 1.25 },
    account: 'work',
  })
})

test('stays quiet in a terminal, where the status line reports', async ($, on) => {
  const { sent } = setup(on, { surfaces: ['terminal', 'mobile'] })
  await $.session.measure(MEASURE)
  expect(sent).toHaveLength(0)
})

test('reports from claude -p, which draws nowhere', async ($, on) => {
  const { sent } = setup(on, { surfaces: [] })
  await $.session.measure(MEASURE)
  expect(sent).toHaveLength(1)
  expect(sent[0].body.source).toBe('mod:headless')
})

test('does nothing for a profile that is not connected', async ($, on) => {
  const { sent } = setup(on, { command: 'npx ccstatusline' })
  await $.session.measure(MEASURE)
  expect(sent).toHaveLength(0)
})

test('sends unchanged figures once', async ($, on) => {
  const { sent } = setup(on)
  await $.session.measure(MEASURE)
  await $.session.measure(MEASURE)
  expect(sent).toHaveLength(1)
  await $.session.measure({ ...MEASURE, rateLimits: [{ kind: 'five_hour', percentUsed: 43 }] })
  expect(sent).toHaveLength(2)
})

test('an unreachable server is logged and tried again next time', async ($, on) => {
  const { sent, logs } = setup(on, { status: 0 })
  await $.session.measure(MEASURE)
  await $.session.measure(MEASURE)
  expect(sent).toHaveLength(2)
  expect(logs[0]).toMatch(/^io-meter: /)
})

test('helpers: config path, folder name, payload', () => {
  expect(configPath(WIN_CMD)).toBe('C:/Users/me/AppData/Local/Programs/claude-io-meter/data/clients/work.json')
  expect(configPath("/usr/bin/python3 /opt/io/statusline.py --config '/home/me/.local/share/claude-io-meter/data/clients/default.json'"))
    .toBe('/home/me/.local/share/claude-io-meter/data/clients/default.json')
  expect(configPath('/usr/bin/python3 /opt/io/statusline.py --config /tmp/c.json')).toBe('/tmp/c.json')
  expect(configPath('bash ~/.claude/my-statusline.sh')).toBe(null)
  expect(folderName('/home/me/src/web/')).toBe('web')
  expect(folderName('C:\\work\\api')).toBe('api')
  expect(payload({ rateLimits: [{ kind: 'five_hour' }] }, { sessionId: 's', source: 'x' }).rate_limits).toBe(undefined)
})
