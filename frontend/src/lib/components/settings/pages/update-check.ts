/**
 * When a "Check for updates" request counts as answered. Settings > Updates
 * (updates-state.svelte.ts) and the sidebar's manual check
 * (DesktopUpdateButton.svelte) share these rules so both wait for the same
 * workers for the same time.
 */

export const CHECK_POLL_MS = 2_000;
export const CHECK_TIMEOUT_MS = 90_000;
/** An idle worker this long after the request has finished (or never started) its check. */
export const CHECK_IDLE_SETTLE_MS = 10_000;

/** A worker that has not answered may still: the kept reading of a peer can hide its answer this long. */
export const CHECK_ANSWER_MS = 45_000;

/** Phases that already say how a check ended. */
export const OUTCOME_PHASES = new Set(['available', 'ready', 'error', 'image-required', 'unsupported', 'downloading']);

/**
 * A worker's refusal while its own check or download runs
 * (app/core/update_workers.py IN_PROGRESS_REASON). That worker is waited for
 * like one that accepted, and its own result is shown, not the refusal.
 */
export const IN_PROGRESS_REASON = 'An update is already in progress';
