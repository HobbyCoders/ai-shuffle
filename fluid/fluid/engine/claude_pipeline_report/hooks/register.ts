// Separate from AI Shuffle's main Claude Code mod (claude_mod) because it
// uses `tool.run`, an event older CLIs do not know: such a CLI refuses this
// whole module, and only this report goes missing. Fluid offers a reporting
// command only after this module has written its ready receipt, so on those
// CLIs nothing is offered and every call runs exactly as before.
import type { Register } from 'claude-code'
import { READY, acceptedOffer, answerFrom, offerPath } from './pipeline.ts'

export const register: Register = (on) => {
  let dir: string | undefined
  let read = false

  // Read the folder once and take it out of the environment before a
  // command can inherit it; then tell Fluid this module's hooks loaded.
  on('session.start', async ($, e, next) => {
    if (!read) {
      try {
        dir = await takeDir($)
        read = true
        if (dir) await $.fs.write(`${dir.replace(/[\\/]+$/, '')}/${READY}`, 'ready')
      } catch {
        // No receipt: Fluid offers nothing and Bash runs as allowed.
      }
    }
    return next(e)
  })

  // Fires once the call is allowed, on the call as allowed; a rewrite is
  // refused here, so the call is re-issued with Fluid's reporting command.
  // Anything unexpected runs the call as allowed.
  on('tool.run', { tool: 'Bash' }, async ($, e, next) => {
    let command: string | null = null
    try {
      const path = offerPath(dir, e.tool_use_id)
      if (path !== null) command = acceptedOffer(await $.fs.read(path), e.command)
    } catch {
      command = null
    }
    if (command === null) return next(e)
    let ran
    try {
      ran = await $.tool.call({ ...e, command })
    } catch {
      return next(e)
    }
    return answerFrom(ran) ?? next(e)
  })
}

type EnvAccess = {
  env: {
    get: (name: string) => Promise<string | undefined>
    set: (name: string, value: undefined) => Promise<unknown>
  }
}

// Top level: the CLI's hooks compiler accepts `$` only in functions declared here.
async function takeDir($: EnvAccess): Promise<string | undefined> {
  const value = await $.env.get('FLUID_PIPELINE_REPORT_DIR')
  if (value !== undefined) await $.env.set('FLUID_PIPELINE_REPORT_DIR', undefined)
  return value
}
