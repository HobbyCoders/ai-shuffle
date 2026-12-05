// Offline checks for the mod's summarizer line: `claude plugin test <this mod>`.
// The test's own `session.compact` hook stands for Claude Code's compaction
// beneath the mod: it records the instructions the summarizer would get and
// answers as the CLI would.
import type { On } from 'claude-code'
import { describe, expect, mock, test } from 'claude-code/testing'
import { FLUID_SUMMARY_NOTE, withFluidNote } from '../hooks/compact.ts'

const TRANSCRIPT = [
  { role: 'user' as const, text: 'Fix the failing test.', toolUses: [] },
  { role: 'assistant' as const, text: 'Looking at it.', toolUses: [] },
]
const SUMMARY = [{ role: 'user' as const, text: 'Summary: the user asked to fix the failing test.', toolUses: [] }]
const KEPT = { messages: SUMMARY, tokensBefore: 150000, tokensAfter: 9000 }

/** Claude Code's compaction beneath the mod; collects what it was told. */
function engine(on: On, answer: unknown = KEPT) {
  mock.env(on, {}) // The default-off path, including compaction before start.
  const told: (string | undefined)[] = []
  on('session.compact', (_$, e) => {
    told.push(e.instructions)
    return answer as typeof KEPT
  })
  return told
}

describe('withFluidNote', () => {
  test("keeps the user's own text first", () => {
    expect(withFluidNote('Keep the migration plan.\n')).toBe('Keep the migration plan.\n\n' + FLUID_SUMMARY_NOTE)
  })

  test('adds the line once', () => {
    const once = withFluidNote('Keep the plan.')
    expect(withFluidNote(once)).toBe(once)
  })
})

describe('through the hooks', () => {
  for (const trigger of ['manual', 'auto', 'plugin', 'precompute'] as const) {
    test(`the main conversation's ${trigger} compaction tells the summarizer`, async ($, on) => {
      const told = engine(on)
      await $.session.compact({ trigger, messages: TRANSCRIPT })
      expect(told).toEqual([FLUID_SUMMARY_NOTE])
    })
  }

  test("a subagent's compaction is left alone", async ($, on) => {
    const told = engine(on)
    await $.session.compact({ trigger: 'auto', agentId: 'agent-1', messages: TRANSCRIPT })
    await $.session.compact({ trigger: 'auto', agentId: 'agent-1', instructions: 'Theirs.', messages: TRANSCRIPT })
    expect(told).toEqual([undefined, 'Theirs.'])
  })

  test('a skip passes through', async ($, on) => {
    engine(on, { skip: 'blocked by a PreCompact hook' })
    const answer = await $.session.compact({ trigger: 'manual', messages: TRANSCRIPT })
    expect(answer).toEqual({ skip: 'blocked by a PreCompact hook' })
  })

  test('the line carries nothing of the session, whatever the session says', async ($, on) => {
    const told = engine(on)
    // Template and shell syntax in the session's own text stays the user's.
    const other = [{ role: 'user' as const, text: 'Something else ${HOME} `pwd`', toolUses: [] }]
    await $.session.compact({ trigger: 'auto', messages: TRANSCRIPT })
    await $.session.compact({ trigger: 'manual', instructions: 'Keep ${PATH} and `id`.', messages: other })
    expect(told).toEqual([FLUID_SUMMARY_NOTE, 'Keep ${PATH} and `id`.\n\n' + FLUID_SUMMARY_NOTE])
  })

  test('without a mounted route no compaction is skipped or calls the host', async ($, on) => {
    // Every host call the mod currently makes anywhere; extend this list when
    // a hook starts using another one. After session.start has read the
    // environment, an unmounted compaction makes none of them.
    let started = false
    const host: string[] = []
    for (const name of ['env.get', 'env.set', 'http.fetch', 'ui.log', 'clock.now', 'clock.sleep',
      'tool.list', 'tool.check', 'session.messages']) {
      on(name as 'env.get', () => { if (started) host.push(name); return { value: undefined } })
    }
    on('session.start', (_$, e) => ({ cwd: e.cwd }))
    const told: (string | undefined)[] = []
    on('session.compact', (_$, e) => { told.push(e.instructions); return KEPT })
    await $.session.start({ cwd: '/work', surface: null, isInteractive: false })
    started = true
    for (const trigger of ['manual', 'auto', 'plugin', 'precompute'] as const) {
      expect(await $.session.compact({ trigger, messages: TRANSCRIPT })).toEqual(KEPT)
    }
    expect(told).toEqual([FLUID_SUMMARY_NOTE, FLUID_SUMMARY_NOTE, FLUID_SUMMARY_NOTE, FLUID_SUMMARY_NOTE])
    expect(host).toEqual([])
  })
})
