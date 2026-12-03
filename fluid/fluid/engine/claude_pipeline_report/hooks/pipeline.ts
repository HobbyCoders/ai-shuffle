// Reports a failed pipeline stage hidden behind the last one on Claude Code's
// own Bash tool (`pytest | tail -20` exits 0 when the tests failed).
//
// Claude Code runs `eval '<command>'` and then commands of its own, so the
// check has to be inside the command text, while permission checks, hooks, the
// transcript and the chat keep the command the model wrote. Fluid's PreToolUse
// judges that original and, when it lets the call through, writes the command
// with the check appended (fluid.tools.shell.pipeline_report_command, the one
// place the rule lives) to `<dir>/<tool_use_id>` (FLUID_PIPELINE_REPORT_DIR in
// fluid/engine/delegated.py). `tool.run` fires only once the call is allowed
// and cannot rewrite it, so the hook re-issues the call with that text; Fluid
// recognises the nested call and does not judge or report it again.

/** The receipt this module writes into the folder once its hooks loaded. */
export const READY = '.ready'
const TOOL_USE_ID = /^[A-Za-z0-9_-]{1,128}$/
// Claude Code's id for a plugin's own `$.tool.call`: never offered one.
const PLUGIN_CALL = 'toolu_plugin_'

/** Where Fluid left the offer for this call, or null when it cannot have. */
export function offerPath(dir: unknown, toolUseId: unknown): string | null {
  if (typeof dir !== 'string' || dir === '' || typeof toolUseId !== 'string') return null
  if (!TOOL_USE_ID.test(toolUseId) || toolUseId.startsWith(PLUGIN_CALL)) return null
  return `${dir.replace(/[\\/]+$/, '')}/${toolUseId}`
}

/** The offered command, only when it is the allowed command with more after it. */
export function acceptedOffer(offer: unknown, command: unknown): string | null {
  if (typeof offer !== 'string' || typeof command !== 'string') return null
  return offer.length > command.length + 1 && offer.startsWith(`${command}\n`) ? offer : null
}

type Ran = { deny?: unknown; isError?: unknown; text?: unknown; result?: unknown } | null | undefined

/**
 * The model's answer from the re-issued call, or null to run the call as
 * allowed instead (the re-issue was refused before it ran). A failed run's
 * result is a string the tool's output shape refuses, so it goes back as the
 * call's error: the model reads the same text a failed Bash call gives it.
 */
export function answerFrom<T extends Ran>(ran: T): T | { deny: string } | null {
  if (ran === null || typeof ran !== 'object' || ran.deny !== undefined) return null
  if (ran.isError === true) {
    return { deny: typeof ran.text === 'string' ? ran.text : String(ran.result ?? '') }
  }
  return ran
}
