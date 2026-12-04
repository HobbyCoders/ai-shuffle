import type { On } from 'claude-code'
import { describe, expect, mock, test } from 'claude-code/testing'
import { COMPACT_TIMEOUT_MS, compactedRows, compactionAnswer, compactionBridge, mounted, postedRows } from '../hooks/mechanical.ts'

const START = { cwd: '/work', surface: null, isInteractive: false }
const ROWS = [
  { role: 'user' as const, text: 'Original task', toolUses: [], handle: 'user-1' },
  { role: 'assistant' as const, text: 'Working', toolUses: [], handle: 'assistant-1' },
]
// A parallel group as the engine lists it: each call and each result its own
// row, every outcome repeated under the call and beside the result.
const call = (id: string) => ({ role: 'assistant' as const, text: '', handle: `c-${id}`, toolUses: [
  { tool_use_id: id, tool: 'Read', input: { file_path: `${id}.py` }, result: { file: 'x'.repeat(500) }, text: 'x'.repeat(500) }] })
const result = (id: string) => ({ role: 'user' as const, text: '', handle: `r-${id}`, toolUses: [],
  toolResults: [{ tool_use_id: id, text: 'x'.repeat(500), isError: false, result: { file: 'x'.repeat(500) } }] })
const GROUP = [ROWS[0], call('a'), call('b'), result('a'), result('b'), ROWS[1]]
const THREE = [ROWS[0], call('a'), call('b'), call('c'), result('a'), result('b'), result('c'), ROWS[1]]
const BUILT = [{ role: 'user' as const, text: 'Recovered through HistoryExpand("node_abc")', toolUses: [] }]
const NOTHING_MORE = { skip: 'Nothing more to compact: the context is already as small as it gets' }
const ENV = { FLUID_CLAUDE_MOD_URL: 'http://127.0.0.1:50123/claude-mod/usage',
  FLUID_CLAUDE_MOD_TOKEN: 'mod-token', FLUID_CLAUDE_MOD_COMPACT_URL: 'http://127.0.0.1:50123/claude-mod/compact' }
function engine(on: On, log: () => void = () => {}) {
  const calls: unknown[] = []
  on('session.start', (_$, e) => ({ cwd: e.cwd }))
  on('session.compact', (_$, e) => { calls.push(e); return { messages: ROWS } })
  on('env.set', () => ({ value: undefined }))
  on('ui.log', () => { log(); return { value: undefined } })
  return calls
}

describe('mechanical compaction', () => {
  test('pins the compaction path for both transports, not another authorized use', () => {
    expect(compactionBridge({ url: ENV.FLUID_CLAUDE_MOD_URL, token: 't' })).toEqual({
      url: 'http://127.0.0.1:50123/claude-mod/compact', token: 't',
    })
    expect(compactionBridge({ url: 'http://localhost/claude-mod/usage', token: 't', socketPath: '/tmp/b.sock' })).toEqual({
      url: 'http://localhost/claude-mod/compact', token: 't', socketPath: '/tmp/b.sock',
    })
    expect(compactionBridge({ url: 'http://127.0.0.1:50123/other', token: 't' })).toBe(null)
    expect(compactionBridge({ url: 'https://example.com/claude-mod/usage', token: 't' })).toBe(null)
  })

  test('only this bridge\'s own pinned route counts as mounted', () => {
    const tcp = { url: ENV.FLUID_CLAUDE_MOD_URL, token: 't' }
    const unix = { url: 'http://localhost/claude-mod/usage', token: 't', socketPath: '/tmp/b.sock' }
    expect(mounted(tcp, ENV.FLUID_CLAUDE_MOD_COMPACT_URL)).toBe(true)
    expect(mounted(unix, 'http://localhost/claude-mod/compact')).toBe(true)
    expect(mounted(tcp, undefined)).toBe(false)
    expect(mounted(tcp, '')).toBe(false)
    expect(mounted(tcp, 'http://127.0.0.1:50124/claude-mod/compact')).toBe(false)
    expect(mounted(tcp, 'http://localhost/claude-mod/compact')).toBe(false)
    expect(mounted(null, ENV.FLUID_CLAUDE_MOD_COMPACT_URL)).toBe(false)
  })

  test('posts only what Fluid reads: one copy of each outcome, handles kept', () => {
    const rows = postedRows(GROUP)
    expect(rows[1]).toEqual({ role: 'assistant', text: '', handle: 'c-a',
      toolUses: [{ tool_use_id: 'a', tool: 'Read', input: { file_path: 'a.py' } }] })
    expect(rows[3]).toEqual({ role: 'user', text: '', handle: 'r-a', toolUses: [],
      toolResults: [{ tool_use_id: 'a', text: 'x'.repeat(500), isError: false }] })
    expect(rows[0]).toEqual(ROWS[0])
    expect(JSON.stringify(rows).length).toBeLessThan(JSON.stringify(GROUP).length / 2)
  })

  test('a kept row is answered as the engine\'s row, a rebuilt one as Fluid sent it', () => {
    const rows = postedRows(GROUP)
    const built = { role: 'user' as const, text: 'Fluid digest', toolUses: [] }
    const answer = compactionAnswer({ messages: [built, rows[1], rows[2], rows[3], rows[4], rows[5]] }, rows, GROUP)
    expect(answer).toEqual({ messages: [built, GROUP[1], GROUP[2], GROUP[3], GROUP[4], GROUP[5]] })
  })

  test('a group with one call rebuilt (its old input shortened) goes back as one row', () => {
    const rows = postedRows(THREE)
    const { handle: _cut, ...shortened } = rows[2]
    shortened.toolUses = [{ ...shortened.toolUses[0], input: { file_path: 'b.py', limit: 1 } }]
    const answer = compactionAnswer({ messages: [rows[0], rows[1], shortened, rows[3], ...rows.slice(4)] }, rows, THREE)
    expect(answer).toEqual({ messages: [THREE[0], { role: 'assistant', text: '', toolUses: [
      rows[1].toolUses[0], shortened.toolUses[0], rows[3].toolUses[0]] }, ...THREE.slice(4)] })
  })

  test('a parallel group kept as the engine\'s own rows is accepted, calls then results', () => {
    const rows = postedRows(GROUP)
    const answer = [rows[0], rows[1], rows[2], rows[3], rows[4], rows[5]]
    expect(compactedRows({ messages: answer }, rows)).toEqual(answer)
  })

  const NOTE = { role: 'user' as const, text: 'Earlier context continues below.', toolUses: [] }
  for (const [name, answer] of [
    ['a user message between a call and its result', (r: typeof THREE) => [r[0], r[1], NOTE]],
    ['a new call after part of the results', (r: typeof THREE) => [r[0], r[1], r[2], r[4], r[3], r[5], r[6], r[7]]],
    ['a result left open', (r: typeof THREE) => [r[0], r[1], r[2], r[4]]],
    ['two user rows outside a tool group', (r: typeof THREE) => [r[0], NOTE]],
  ] as const) {
    test(`an answer with ${name} is refused`, () => {
      const rows = postedRows(THREE)
      expect(compactedRows({ messages: rows }, rows)).toEqual(rows)
      expect(() => compactedRows({ messages: answer(rows) }, rows)).toThrow()
    })
  }

  test('the hook posts and checks the slim rows, and hands kept rows back as the engine\'s own', async ($, on) => {
    const calls = engine(on)
    mock.env(on, ENV)
    mock.clock(on, { now: 0 })
    let body = ''
    const kept = postedRows(GROUP)
    on('http.fetch', (_$, e) => {
      body = (e as { init: { body: string } }).init.body
      return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ messages: kept }) } }
    })
    await $.session.start(START)
    // Claude Code keeps a row's messages only when the row equals its own;
    // the slim copy would be rebuilt, one message per call.
    expect(await $.session.compact({ trigger: 'manual', messages: GROUP })).toEqual({ messages: GROUP })
    expect(calls.length).toBe(0)
    expect(body).not.toContain('"result"')
    expect(JSON.parse(body)).toEqual({ v: 1, trigger: 'manual', messages: kept })
  })

  test('the bridge is captured before the engine can compact during session.start', async ($, on) => {
    const cleared: string[] = []
    let readyAtStart = false
    on('session.start', (_$, e) => {
      readyAtStart = cleared.includes('FLUID_CLAUDE_MOD_TOKEN') && cleared.includes('FLUID_CLAUDE_MOD_COMPACT_URL')
      return { cwd: e.cwd }
    })
    on('env.set', (_$, e) => { cleared.push(e.name); return { value: undefined } })
    mock.env(on, ENV)
    await $.session.start(START)
    expect(readyAtStart).toBe(true)
  })

  test('an oversized resume can compact before session.start', async ($, on) => {
    const calls = engine(on)
    mock.env(on, ENV)
    mock.clock(on, { now: 0 })
    on('http.fetch', () => ({ value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ messages: BUILT }) } }))
    expect(await $.session.compact({ trigger: 'manual', messages: ROWS })).toEqual({ messages: BUILT })
    await $.session.start(START)
    expect(await $.session.compact({ trigger: 'auto', messages: ROWS })).toEqual({ messages: BUILT })
    expect(calls.length).toBe(0)
  })

  test('posts the exact rows and handles, and bypasses the summarizer', async ($, on) => {
    const calls = engine(on)
    mock.env(on, ENV)
    mock.clock(on, { now: 0 })
    let posted: unknown
    on('http.fetch', (_$, e) => {
      posted = e
      return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ messages: BUILT }) } }
    })
    await $.session.start(START)
    expect(await $.session.compact({ trigger: 'auto', messages: ROWS })).toEqual({ messages: BUILT })
    expect(calls.length).toBe(0)
    const post = posted as { url: string; init: { body: string; headers: Record<string, string> } }
    expect(post.url).toBe('http://127.0.0.1:50123/claude-mod/compact')
    expect(post.init.headers.authorization).toBe('Bearer mod-token')
    expect(JSON.parse(post.init.body)).toEqual({ v: 1, trigger: 'auto', messages: ROWS })
  })

  for (const response of [
    { status: 500, ok: false, headers: {}, text: '' },
    { status: 200, ok: true, headers: {}, text: 'bad json' },
    { status: 200, ok: true, headers: {}, text: '{"messages":[]}' },
    { status: 200, ok: true, headers: {}, text: JSON.stringify({ messages: [{ ...ROWS[0], handle: 'foreign' }] }) },
    { status: 200, ok: true, headers: {}, text: JSON.stringify({ messages: [{ ...ROWS[0], text: 'changed' }] }) },
    { status: 200, ok: true, headers: {}, text: JSON.stringify({ messages: [{ role: 'user', text: '', toolUses: [], toolResults: [{ tool_use_id: 'orphan', text: '' }] }] }) },
  ]) {
    test(`falls back unchanged on a rejected response ${response.text}`, async ($, on) => {
      let logs = 0
      const calls = engine(on, () => { logs++ })
      mock.env(on, ENV)
      mock.clock(on, { now: 0 })
      on('http.fetch', () => ({ value: response }))
      await $.session.start(START)
      const event = { trigger: 'auto' as const, messages: ROWS }
      expect(await $.session.compact(event)).toEqual({ messages: ROWS })
      expect(calls).toEqual([event])
      expect(logs).toBe(1)
    })
  }

  for (const route of [undefined, '', 'http://127.0.0.1:50124/claude-mod/compact', 'http://127.0.0.1:50123/claude-mod/usage', '1']) {
    test(`no mounted route (${route}) preserves the old note-only bytes`, async ($, on) => {
      const calls = engine(on)
      const { FLUID_CLAUDE_MOD_COMPACT_URL: _mounted, ...usageOnly } = ENV
      mock.env(on, route === undefined ? usageOnly : { ...usageOnly, FLUID_CLAUDE_MOD_COMPACT_URL: route })
      let posts = 0
      on('http.fetch', () => { posts++; return { deny: 'unexpected post' } })
      await $.session.start(START)
      await $.session.compact({ trigger: 'manual', instructions: 'Keep the task.\n', messages: ROWS })
      const event = calls[0] as { instructions: string; messages: unknown }
      expect(event.instructions).toBe('Keep the task.\n\nAI Shuffle puts its own reminders back after this summary: saved memory, the environment note, Away mode and the session ledger. Do not restate them. Quote the user\'s most recent request word for word, and keep open questions, decisions and promised follow-ups.')
      expect(event.messages).toEqual(ROWS)
      expect(posts).toBe(0)
    })
  }

  test('precompute does not start Claude Code summarization', async ($, on) => {
    const calls = engine(on)
    mock.env(on, ENV)
    await $.session.start(START)
    expect(await $.session.compact({ trigger: 'precompute', messages: ROWS })).toEqual({
      skip: 'Fluid compacts mechanically at the threshold',
    })
    expect(calls.length).toBe(0)
  })

  test('a hung bridge times out and logs once', async ($, on) => {
    let logs = 0
    const calls = engine(on, () => { logs++ })
    mock.env(on, ENV)
    const clock = mock.clock(on, { now: 0 })
    on('http.fetch', () => new Promise(() => {}))
    await $.session.start(START)
    const event = { trigger: 'auto' as const, messages: ROWS }
    const pending = $.session.compact(event)
    await clock.settle()
    await clock.advance(COMPACT_TIMEOUT_MS)
    expect(await pending).toEqual({ messages: ROWS })
    expect(calls).toEqual([event])
    expect(logs).toBe(1)
  })

  test('subagent compactions do not post, even when on', async ($, on) => {
    const calls = engine(on)
    mock.env(on, ENV)
    let posts = 0
    on('http.fetch', () => { posts++; throw new Error('unexpected') })
    await $.session.start(START)
    await $.session.compact({ trigger: 'auto', agentId: 'subagent', messages: ROWS })
    expect(posts).toBe(0)
    expect(calls.length).toBe(1)
  })

  for (const trigger of ['manual', 'auto', 'precompute'] as const) {
    test(`a subagent's ${trigger} compaction reaches Claude Code unchanged when mounted`, async ($, on) => {
      let host = 0
      const calls = engine(on, () => { host++ })
      mock.env(on, ENV)
      on('http.fetch', () => { host++; throw new Error('unexpected') })
      await $.session.start(START)
      const event = { trigger, agentId: 'agent-1', instructions: 'Theirs.', messages: ROWS }
      expect(await $.session.compact(event)).toEqual({ messages: ROWS })
      expect(calls).toEqual([event])
      expect(host).toBe(0)
    })
  }

  test("a subagent's compaction passes before the bridge is read, even when reading it fails", async ($, on) => {
    let host = 0
    const calls = engine(on, () => { host++ })
    on('env.get', () => { host++; throw new Error('environment unavailable') })
    const event = { trigger: 'manual' as const, agentId: 'agent-1', messages: ROWS }
    expect(await $.session.compact(event)).toEqual({ messages: ROWS })
    expect(calls).toEqual([event])
    expect(host).toBe(0)
  })

  test('an automatic compaction falls back to the unchanged next event on a transport failure', async ($, on) => {
    const calls = engine(on)
    mock.env(on, ENV)
    mock.clock(on, { now: 0 })
    on('http.fetch', () => { throw new Error('connection refused') })
    await $.session.start(START)
    const event = { trigger: 'auto' as const, instructions: 'Keep this', messages: ROWS }
    await $.session.compact(event)
    expect(calls).toEqual([event])
  })

  const NOTHING = { skip: 'Nothing more to compact: the context is already as small as it gets' }

  test('a manual compaction Fluid cannot shrink is a no-op, never the summarizer', async ($, on) => {
    let logs = 0
    const calls = engine(on, () => { logs++ })
    mock.env(on, ENV)
    mock.clock(on, { now: 0 })
    on('http.fetch', () => ({ value: { status: 200, ok: true, headers: {}, text: JSON.stringify(NOTHING) } }))
    await $.session.start(START)
    expect(await $.session.compact({ trigger: 'manual', messages: ROWS })).toEqual(NOTHING)
    expect(calls.length).toBe(0)
    expect(logs).toBe(0)
  })

  test('an automatic compaction Fluid cannot shrink falls back to Claude Code', async ($, on) => {
    let logs = 0
    const calls = engine(on, () => { logs++ })
    mock.env(on, ENV)
    mock.clock(on, { now: 0 })
    on('http.fetch', () => ({ value: { status: 200, ok: true, headers: {}, text: JSON.stringify(NOTHING) } }))
    await $.session.start(START)
    const event = { trigger: 'auto' as const, messages: ROWS }
    expect(await $.session.compact(event)).toEqual({ messages: ROWS })
    expect(calls).toEqual([event])
    expect(logs).toBe(1)
  })

  for (const [name, fetch] of [
    ['a transport failure', () => { throw new Error('connection refused') }],
    ['a refused request', () => ({ value: { status: 400, ok: false, headers: {}, text: '' } })],
    ['an invalid answer', () => ({ value: { status: 200, ok: true, headers: {}, text: '{"messages":[]}' } })],
    ['an invalid skip', () => ({ value: { status: 200, ok: true, headers: {}, text: '{"skip":""}' } })],
  ] as const) {
    test(`a manual compaction is left as it is on ${name}, never summarized`, async ($, on) => {
      let logs = 0
      const calls = engine(on, () => { logs++ })
      mock.env(on, ENV)
      mock.clock(on, { now: 0 })
      on('http.fetch', fetch)
      await $.session.start(START)
      const answer = await $.session.compact({ trigger: 'manual', instructions: 'Keep this', messages: ROWS })
      expect(calls.length).toBe(0)
      expect(logs).toBe(1)
      expect('skip' in answer && answer.skip.startsWith('Fluid could not compact the conversation (')).toBe(true)
    })
  }

  test('a bridge that fails to initialize never summarizes a manual compaction', async ($, on) => {
    let logs = 0
    const calls = engine(on, () => { logs++ })
    on('env.get', () => { throw new Error('environment unavailable') })
    // Before session.start: the bridge is initialized lazily, and fails.
    const manual = await $.session.compact({ trigger: 'manual', messages: ROWS })
    expect(calls.length).toBe(0)
    expect('skip' in manual && manual.skip.startsWith('Fluid could not compact the conversation (')).toBe(true)
    // At the limit Claude Code may still summarize, so the chat cannot overflow.
    await $.session.compact({ trigger: 'auto', messages: ROWS })
    expect(calls.length).toBe(1)
    expect(logs).toBe(2)
  })

  test('the answer is rows that validate or a bounded skip', () => {
    const rows = postedRows(ROWS)
    expect(compactionAnswer({ messages: rows }, rows)).toEqual({ messages: rows })
    expect(compactionAnswer(NOTHING, rows)).toEqual(NOTHING)
    expect(() => compactionAnswer({ skip: 'x'.repeat(501) }, rows)).toThrow()
    expect(() => compactionAnswer({ skip: 1 }, rows)).toThrow()
    expect(() => compactionAnswer({ skip: 'both', messages: rows }, rows)).toThrow()
    expect(compactionAnswer({ fallback: 'emergency' }, rows)).toEqual({ fallback: 'emergency' })
    expect(() => compactionAnswer({ fallback: '' }, rows)).toThrow()
    expect(() => compactionAnswer({ fallback: 'x'.repeat(501) }, rows)).toThrow()
    expect(() => compactionAnswer({ fallback: 'both', messages: rows }, rows)).toThrow()
    expect(() => compactionAnswer({ fallback: 'both', skip: 'both' }, rows)).toThrow()
  })

  test('the host\'s emergency fallback lets Claude Code summarize even a manual compaction', async ($, on) => {
    let logs = 0
    const calls = engine(on, () => { logs++ })
    mock.env(on, ENV)
    mock.clock(on, { now: 0 })
    on('http.fetch', () => ({
      value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ fallback: 'emergency at the context limit' }) },
    }))
    await $.session.start(START)
    const event = { trigger: 'manual' as const, messages: ROWS }
    expect(await $.session.compact(event)).toEqual({ messages: ROWS })
    expect(calls).toEqual([event])
    expect(logs).toBe(1)
  })
})

// Every way out of the mounted branch, for every trigger: only an automatic
// compaction at the context limit reaches Claude Code's summarizer, and then
// with the event exactly as the CLI made it. Anything the owner started
// (/compact, the app's Compact, a plugin's request) is skipped instead.
describe('only an automatic compaction reaches the summarizer when Fluid cannot compact', () => {
  const ok = (text: string) => () => ({ value: { status: 200, ok: true, headers: {}, text } })
  const failures: { name: string; fetch?: () => unknown; hang?: true; initError?: true; messages?: unknown }[] = [
    { name: 'a bridge that fails to initialize', initError: true },
    { name: 'a transport failure', fetch: () => { throw new Error('connection refused') } },
    { name: 'HTTP 500', fetch: () => ({ value: { status: 500, ok: false, headers: {}, text: '' } }) },
    { name: 'HTTP 400', fetch: () => ({ value: { status: 400, ok: false, headers: {}, text: '' } }) },
    { name: 'a body that is not JSON', fetch: ok('bad json') },
    { name: 'an empty answer', fetch: ok('{"messages":[]}') },
    { name: 'a foreign handle', fetch: ok(JSON.stringify({ messages: [{ ...ROWS[0], handle: 'foreign' }] })) },
    { name: 'an empty skip', fetch: ok('{"skip":""}') },
    { name: 'a hung bridge', hang: true },
    { name: 'rows it cannot read', fetch: ok(JSON.stringify({ messages: BUILT })),
      messages: [{ role: 'user', text: 'no tool list' }] },
    { name: 'nothing more to compact', fetch: ok(JSON.stringify(NOTHING_MORE)) },
  ]
  for (const failure of failures) {
    for (const trigger of ['manual', 'plugin', 'auto'] as const) {
      test(`${trigger}: ${failure.name}`, async ($, on) => {
        const calls = engine(on)
        const clock = mock.clock(on, { now: 0 })
        if (failure.initError) {
          on('env.get', () => { throw new Error('environment unavailable') })
        } else {
          mock.env(on, ENV)
          on('http.fetch', failure.hang ? () => new Promise(() => {}) : failure.fetch!)
          await $.session.start(START)
        }
        const event = { trigger, instructions: 'Keep this', messages: failure.messages ?? ROWS }
        const pending = $.session.compact(event as Parameters<typeof $.session.compact>[0])
        if (failure.hang) {
          await clock.settle()
          await clock.advance(COMPACT_TIMEOUT_MS)
        }
        const answer = await pending
        if (trigger === 'auto') {
          expect(calls).toEqual([event])
          expect(answer).toEqual({ messages: ROWS })
        } else {
          expect(calls).toEqual([])
          expect('skip' in answer && typeof answer.skip === 'string' && answer.skip.length > 0).toBe(true)
        }
      })
    }
  }
})
