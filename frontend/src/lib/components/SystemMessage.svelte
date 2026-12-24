<script lang="ts">
	import type { ChatMessage } from '$lib/stores/types';
	import {
		isLiveConnectionDropRetry,
		isLivePreContentRetry,
		isPreContentRetry,
		isTransientProviderRetry,
		supersededAttempt
	} from '$lib/utils/provider-retry';
	import { describeFailure, isRefusalFailure, isRefusalRetry, refusalRetryText } from '$lib/utils/provider-failure';
	import { Marked } from 'marked';
	import { sanitizeHtml } from '$lib/utils/sanitize';
	import { parseSwarm } from '$lib/utils/swarm';
	import { Webhook, ChevronDown } from 'lucide-svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { platform } from '$lib/stores/platform.svelte';
	import { vaultSummary } from '$lib/stores/vault';
	import { notify } from '$lib/stores/notifications';
	import { resumeSession } from '$lib/api/sessions';
	import { LIMIT_RESUME_SUBTYPE, pausedLabel } from '$lib/components/chat/limit-resume';
	import { formatTokenCount } from '$lib/components/chat/context-usage';
	import { guardrailNoteView } from '$lib/utils/guardrail';
	import { fastOutcomeNoteView } from '$lib/utils/fast-outcome';

	// Create a local marked instance to avoid mutating global config
	const localMarked = new Marked({ breaks: true, gfm: true });

	interface Props {
		message: ChatMessage;
	}

	let { message }: Props = $props();

	/**
	 * A failed turn shown as one plain-language line: what happened, what to do,
	 * and the provider's own words folded underneath (``detail``).
	 */
	interface FailureView {
		headline: string;
		advice: string;
		detail?: string;
		/** The provider's "try again after" time the advice names (epoch ms). */
		retryAtMs?: number | null;
	}

	// Ticks only while a retry is waiting out a rate limit or server error, so
	// its "retrying in Ns" counts down.
	let nowMs = $state(Date.now());
	const refusalRetryLive = $derived(
		isLivePreContentRetry(message) &&
			isRefusalRetry(message.systemData as Record<string, unknown> | undefined)
	);
	$effect(() => {
		if (!refusalRetryLive) return;
		nowMs = Date.now();
		const timer = setInterval(() => (nowMs = Date.now()), 500);
		return () => clearInterval(timer);
	});

	/** When this row's failure was logged (epoch ms), or undefined. */
	function failedAtMs(): number | undefined {
		const at = Date.parse(message.timestamp ?? '');
		return Number.isFinite(at) ? at : undefined;
	}

	/** Seconds left of a live retry's wait (clamped against clock skew). */
	function retryWaitLeft(data: Record<string, unknown>): number {
		const delay = typeof data.delay_seconds === 'number' && data.delay_seconds > 0 ? data.delay_seconds : 0;
		const started = Date.parse(message.timestamp ?? '');
		const elapsed = Number.isFinite(started) ? Math.max(0, (nowMs - started) / 1000) : 0;
		return Math.min(delay, Math.max(0, delay - elapsed));
	}

	// ─── Hook event (SDK 0.1.81 hook pipeline) ────────────────────────────
	// Detect the hook_event subtype before falling through to the generic
	// system-message renderer. Hook events render as a collapsed chrome row
	// (mirrors compact_boundary) so noisy PreToolUse hooks don't dominate
	// the chat.
	const isHookEvent = $derived(message.systemSubtype === 'hook_event');

	// Provider safety checks (docs/internal/guardrail-contract.md): a
	// `model_rerouted` / `guardrail_blocked` note is one compact line.
	const guardrailNote = $derived(
		guardrailNoteView(
			message.systemSubtype,
			message.systemData as Record<string, unknown> | undefined,
			message.content
		)
	);

	// How a turn really ran against Fast mode: one quiet line (app/core/fast_outcome.py).
	const fastOutcomeNote = $derived(
		fastOutcomeNoteView(
			message.systemSubtype,
			message.systemData as Record<string, unknown> | undefined,
			message.content
		)
	);

	type HookEventData = {
		hook_event_name: string | null;
		matcher: string | null;
		decision: string | null;
		reason: string | null;
		system_message: string | null;
		tool_name: string | null;
		timestamp: string;
	};

	const hookEventData = $derived<HookEventData | null>(
		isHookEvent && message.systemData
			? {
					hook_event_name:
						((message.systemData as Record<string, unknown>).hook_event_name as string | null) ??
						((message.systemData as Record<string, unknown>).hookEventName as string | null) ??
						null,
					matcher: ((message.systemData as Record<string, unknown>).matcher as string | null) ?? null,
					decision: ((message.systemData as Record<string, unknown>).decision as string | null) ?? null,
					reason: ((message.systemData as Record<string, unknown>).reason as string | null) ?? null,
					system_message:
						((message.systemData as Record<string, unknown>).system_message as string | null) ?? null,
					tool_name:
						((message.systemData as Record<string, unknown>).tool_name as string | null) ?? null,
					timestamp:
						((message.systemData as Record<string, unknown>).timestamp as string) ??
						new Date().toISOString(),
				}
			: null
	);

	let hookExpanded = $state(false);

	function formatHookTime(iso: string): string {
		try {
			const d = new Date(iso);
			if (Number.isNaN(d.getTime())) return '';
			return d.toLocaleTimeString('en-US', {
				hour: 'numeric',
				minute: '2-digit',
				hour12: true,
			});
		} catch {
			return '';
		}
	}

	function getDecisionBadgeClasses(decision: string | null): string {
		switch (decision) {
			case 'allow':
				return 'bg-success/15 text-success border-success/30';
			case 'deny':
				return 'bg-destructive/15 text-destructive border-destructive/30';
			case 'defer':
				return 'bg-warning/15 text-warning border-warning/30';
			default:
				return 'bg-muted text-muted-foreground border-border';
		}
	}

	function toggleHookExpanded() {
		hookExpanded = !hookExpanded;
	}

	function onHookKeydown(e: KeyboardEvent) {
		if (e.key === 'Enter' || e.key === ' ') {
			e.preventDefault();
			toggleHookExpanded();
		}
	}

	const hasHookDetails = $derived(
		!!hookEventData &&
			(!!hookEventData.reason ||
				!!hookEventData.system_message ||
				!!hookEventData.tool_name ||
				(!!hookEventData.matcher && hookEventData.matcher.length > 32))
	);

	// Check if content should be rendered as markdown
	function isMarkdownContent(subtype: string | undefined): boolean {
		return ['local_command'].includes(subtype || '');
	}

	function renderMarkdown(content: string): string {
		return localMarked.parse(content, { breaks: true }) as string;
	}

	// Format a task-notification duration into a compact human string (m/s).
	function formatDurationMs(v: unknown): string {
		const ms = Number(v);
		if (!Number.isFinite(ms) || ms <= 0) return '';
		const totalSec = Math.round(ms / 1000);
		const m = Math.floor(totalSec / 60);
		const s = totalSec % 60;
		return m > 0 ? `${m}m ${s}s` : `${s}s`;
	}

	// Build the compact trailing usage line for a task-notification card, e.g.
	// "— 88,851 tokens · 57 tool uses · 5m 12s". Returns '' when no usage present.
	function formatTaskUsage(usage: Record<string, unknown> | undefined): string {
		if (!usage) return '';
		const parts: string[] = [];
		const numOrRaw = (v: unknown): string => {
			const n = Number(v);
			return Number.isFinite(n) ? n.toLocaleString('en-US') : String(v);
		};
		const tokens = usage.subagent_tokens;
		if (tokens !== undefined && tokens !== null && tokens !== '') {
			parts.push(`${numOrRaw(tokens)} tokens`);
		}
		const toolUses = usage.tool_uses;
		if (toolUses !== undefined && toolUses !== null && toolUses !== '') {
			parts.push(`${numOrRaw(toolUses)} tool uses`);
		}
		const durationMs = usage.duration_ms;
		if (durationMs !== undefined && durationMs !== null && durationMs !== '') {
			const human = formatDurationMs(durationMs);
			if (human) parts.push(human);
		}
		return parts.length ? `— ${parts.join(' · ')}` : '';
	}

	// Shared status → badge-color mapping for task-notification cards/chips
	// (own card and quiet-pump chip). Keeps 'stopped' → amber consistent.
	// 'cancelled'/'stopped' mean somebody stopped this on purpose — the user's
	// Stop, an agent's own TaskStop of a service it no longer needs. That is not
	// a failure and must not be dressed as one; 'killed'/'error' still are.
	const TASK_STOPPED_STATUSES = ['stopped', 'cancelled'];

	function taskStatusColor(status: string): string {
		return status === 'failed' ? 'red'
			: status === 'completed' ? 'green'
			: TASK_STOPPED_STATUSES.includes(status) ? 'amber'
			: 'gray';
	}

	// Get formatted content based on subtype
	const settledLine = $derived(platform.isMobile && message.systemSubtype === 'session_settled');

	function getFormattedContent(): { title: string; content: string; badge?: string; badgeColor?: string; hidden?: boolean; compact?: boolean; collapsible?: boolean; rawOutput?: string; rawInput?: string; taskStatus?: string; failure?: FailureView } {
		const subtype = message.systemSubtype || 'system';
		const data: Record<string, unknown> = message.systemData || {};

		// The phone app: a chat that was put away is one quiet line. The web UI
		// keeps its card.
		if (settledLine) return { title: 'Chat settled', content: '', badgeColor: 'gray', compact: true };

		switch (subtype) {
			case 'status': {
				const status = data.status as string | null;
				const permissionMode = data.permissionMode as string | undefined;

				if (status === 'compacting') {
					return {
						title: 'Auto Compacting',
						content: 'Context is being automatically compacted to free up space...',
						badge: 'compacting',
						badgeColor: 'amber'
					};
				}

				// Permission mode change
				if (permissionMode) {
					const modeLabels: Record<string, string> = {
						default: 'Default Mode',
						auto: 'Auto Mode',
						acceptEdits: 'Accept Edits',
						bypassPermissions: 'Bypass Permissions',
						delegate: 'Delegate Mode',
						dontAsk: 'Deny Unapproved'
					};
					const label = modeLabels[permissionMode] || permissionMode;
					return {
						title: label,
						content: `Switched to ${label.toLowerCase()}.`,
						badge: permissionMode,
						badgeColor: 'blue'
					};
				}

				// status: null with no permissionMode = clearing status (e.g., compaction ended)
				// Hide these since they carry no useful information
				if (!status) {
					return {
						title: 'Status Cleared',
						content: 'Previous status has been cleared.',
						badge: 'cleared',
						badgeColor: 'green',
						hidden: true
					};
				}

				// Hide no-op SDK telemetry status values. The SDK emits
				// subtype=status with status="requesting" on every stream_request_start
				// (once per model API call). These carry no user-relevant info and
				// clutter the chat between tool messages. Also hides older persisted
				// rows from before the backend filter was added.
				const NOOP_STATUS_VALUES = new Set([
					'requesting',
					'completed',
					'idle'
				]);
				if (NOOP_STATUS_VALUES.has(status)) {
					return {
						title: 'Status',
						content: status,
						badge: status,
						badgeColor: 'blue',
						hidden: true
					};
				}

				return {
					title: 'Status',
					content: status,
					badge: status,
					badgeColor: 'blue'
				};
			}

			case 'compact_boundary': {
				// The adapter normalizes native and delegated boundaries to snake_case.
				// Older CLI JSONL also retains its original camelCase metadata.
				const metadata = (data.compact_metadata || data.compactMetadata || {}) as Record<string, unknown>;
				const legacy = (data.compactMetadata || {}) as Record<string, unknown>;
				const trigger = metadata.trigger || legacy.trigger;
				const knownTokens = (value: unknown): string | null =>
					typeof value === 'number' && Number.isFinite(value) && value > 0
						? formatTokenCount(value) : null;
				// A native card's sizes (#753): 'measured' is the provider's count
				// before, with "after" scaled from it (that view is not measured
				// yet); 'estimate' means both are chars/4 estimates.
				const basis = metadata.token_basis;
				const approx = (value: string | null, estimated: boolean) =>
					value && estimated ? `~${value}` : value;
				const before = approx(knownTokens(metadata.pre_tokens ?? metadata.preTokens ?? legacy.preTokens),
					basis === 'estimate');
				// A Claude CLI card's post_tokens counts the summary alone;
				// context_post_tokens adds the fixed overhead, so "after" reads
				// what the context meter shows right after the compaction.
				const meterAfter = knownTokens(metadata.context_post_tokens);
				const after = meterAfter ?? approx(knownTokens(metadata.post_tokens ?? metadata.postTokens ?? legacy.postTokens),
					basis === 'estimate' || basis === 'measured');
				const window = knownTokens(metadata.context_window ?? metadata.contextWindow ?? legacy.contextWindow);
				let size = before && after ? `${before} → ${after}`
					: before ? `${before} before` : after ? `${after} after` : '';
				if (window) size += `${size ? ' of ' : 'Window: '}${window}`;
				if (after && !meterAfter && metadata.post_tokens_basis === 'history') {
					size += ' (after: conversation only)';
				}
				if ((before || after) && basis === 'estimate') size += ' (estimated)';

				// An idle-near-limit /compact also reads "manual" from the CLI.
				const appRequested = metadata.requested_by === 'app';
				let content = trigger === 'auto'
					? `Context compacted automatically${size ? `: ${size}` : '.'}`
					: appRequested
						? 'AI Shuffle asked the agent to compact the context because the session was idle near the limit.'
						: trigger === 'manual'
							? 'Context was compacted manually (/compact).'
							: 'Context was compacted.';
				if (trigger !== 'auto' && size) content += ` ${size}.`;

				return {
					title: 'Context Compacted',
					content,
					badge: trigger === 'auto' ? 'auto' : appRequested ? 'app' : trigger === 'manual' ? 'manual' : undefined,
					badgeColor: 'green'
				};
			}

			case 'compact_failed': {
				// Nothing left to reclaim is a no-op, not a failure: the chat is
				// left as it is and nothing summarized it.
				if (data.nothing_to_compact === true) {
					return {
						title: 'Nothing More to Compact',
						content:
							'The context is already as small as compaction can make it while keeping the current work as it is, so it was left unchanged. Nothing was summarized.',
						badge: 'no change',
						badgeColor: 'gray'
					};
				}
				// A /compact the agent did not carry out. No "compacted" card
				// is shown for it; this one says so, with the CLI's reason.
				const reason = typeof data.reason === 'string' ? data.reason.trim() : '';
				const who = data.requested_by === 'app'
					? 'AI Shuffle asked the agent to compact the context, but it did not.'
					: 'The agent did not compact the context.';
				// Nothing was summarized either way; a message queued behind the
				// compaction still goes, on the conversation as it was.
				const after =
					'Nothing was summarized and the conversation is unchanged; a message queued after it is still sent.';
				const because = reason ? ` Reason: ${reason}${/[.!?]$/.test(reason) ? '' : '.'}` : '';
				return {
					title: 'Compaction Failed',
					content: `${who}${because} ${after}`,
					badge: 'not compacted',
					badgeColor: 'red'
				};
			}

			case 'microcompact_boundary': {
				const metadata = data.microcompactMetadata as Record<string, unknown> || {};
				const trigger = metadata.trigger as string || 'auto';
				const tokensSaved = metadata.tokensSaved as number;

				let content = 'Context was microcompacted.';
				if (tokensSaved) {
					const formatTokens = (n: number) => {
						if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
						return n.toLocaleString();
					};
					content += ` Saved ${formatTokens(tokensSaved)} tokens.`;
				}

				return {
					title: 'Microcompacted',
					content,
					badge: trigger,
					badgeColor: 'green'
				};
			}

			case 'context': {
				// Format /context output from our custom handler
				const contextData = data as Record<string, unknown>;
				const lines: string[] = [];

				if (contextData.profile) {
					lines.push(`Profile: ${contextData.profile}`);
				}
				if (contextData.project) {
					lines.push(`Project: ${contextData.project}`);
				}
				if (contextData.working_directory) {
					lines.push(`Working Directory: ${contextData.working_directory}`);
				}
				if (contextData.model) {
					lines.push(`Model: ${contextData.model}`);
				}
				if (contextData.tools_available) {
					lines.push(`Tools: ${contextData.tools_available === 'all' ? 'All available' : `${contextData.tools_available} tools`}`);
				}
				if (contextData.session_id) {
					lines.push(`Session ID: ${contextData.session_id}`);
				}
				if (contextData.sdk_session_id) {
					lines.push(`SDK Session ID: ${contextData.sdk_session_id}`);
				}
				if (contextData.system_prompt_preview) {
					lines.push(`\nSystem Prompt Preview:\n${contextData.system_prompt_preview}`);
				}

				return {
					title: 'Current Context',
					content: lines.length > 0 ? lines.join('\n') : 'No context information available',
					badge: 'info',
					badgeColor: 'purple'
				};
			}

			case 'local_command': {
				// Output from SDK slash commands like /context, /compact
				// The SDK returns markdown-formatted content
				const content = (data.content as string) || message.content || '';

				// Determine the command type from content
				let title = 'Command Output';
				let badge = 'output';
				let badgeColor = 'blue';

				if (content.includes('Context Usage') || content.includes('**Model:**')) {
					title = 'Context Usage';
					badge = '/context';
					badgeColor = 'purple';
				} else if (content.includes('Compacted') || content.toLowerCase().includes('compact')) {
					title = 'Compacted';
					badge = '/compact';
					badgeColor = 'green';
				}

				return {
					title,
					content: content || 'Command executed',
					badge,
					badgeColor
				};
			}

			case 'informational': {
				// General informational messages from the SDK
				const content = (data.content as string) || message.content || 'Info';
				const level = data.level as string || 'info';
				return {
					title: 'Info',
					content,
					badge: level,
					badgeColor: level === 'warning' ? 'amber' : 'blue'
				};
			}

			case 'hook_started': {
				// Hook launch events — hidden because hook_response follows with full info
				const hookName = (data.hook_name as string) || (data.hookName as string) || (data.name as string) || '';
				const hookType = (data.hook_type as string) || (data.hookType as string) || (data.type as string) || '';
				const parts = [hookName, hookType].filter(Boolean);
				return {
					title: 'Hook Started',
					content: parts.length > 0 ? parts.join(' \u00b7 ') : 'hook executing',
					badge: hookType || 'hook',
					badgeColor: 'gray',
					hidden: true,
					compact: true
				};
			}

			case 'hook_response': {
				// Hook completion — collapsible with raw input + output
				const exitCode = (data.exitCode as number) ?? (data.exit_code as number) ?? null;
				// Default to success if no explicit error indicators
				const hasError = exitCode !== null && exitCode !== 0;
				const explicitFail = (data.success as boolean) === false;
				const success = !hasError && !explicitFail;
				const errMsg = (data.error as string) || (data.stderr as string) || '';
				const outMsg = (data.output as string) || (data.stdout as string) || (data.message as string) || '';
				const hookNameResp = (data.hook_name as string) || (data.hookName as string) || (data.name as string) || '';
				const rawOutput = errMsg || outMsg;

				// Build input summary. Hook events can carry the command that ran,
				// the stdin payload, the matcher, and/or the event name. Surface
				// whichever fields the SDK provided so users can see what was sent
				// to the hook (mirrors the Input/Output layout of tool messages).
				const command = (data.command as string) || (data.hook_command as string) || '';
				const matcher = (data.matcher as string) || (data.hook_matcher as string) || '';
				const eventName = (data.hook_event_name as string) || (data.hookEventName as string) || (data.event as string) || '';
				const source = (data.source as string) || '';
				const hookInputRaw =
					(data.hook_input as unknown) ??
					(data.hookInput as unknown) ??
					(data.input as unknown) ??
					(data.stdin as unknown) ??
					null;

				const inputParts: string[] = [];
				if (command) inputParts.push(command);
				const trigger = [eventName, source || matcher].filter(Boolean).join(':');
				if (trigger && trigger !== hookNameResp) inputParts.push(`trigger: ${trigger}`);
				if (hookInputRaw !== null && hookInputRaw !== undefined) {
					try {
						const stdinStr =
							typeof hookInputRaw === 'string'
								? hookInputRaw
								: JSON.stringify(hookInputRaw, null, 2);
						if (stdinStr && stdinStr !== '{}' && stdinStr !== '""') {
							inputParts.push(stdinStr);
						}
					} catch {
						// Ignore stringify failures.
					}
				}

				// Fallback: if no recognized input field was present, surface any
				// remaining metadata fields so the Input box is not empty when the
				// SDK/CLI emits a non-standard schema. Excludes the fields already
				// rendered elsewhere on the card (title/badge/output).
				if (inputParts.length === 0) {
					const CONSUMED_KEYS = new Set([
						'output', 'stdout', 'stderr', 'error', 'message',
						'exitCode', 'exit_code', 'success',
						'hook_name', 'hookName', 'name',
						'command', 'hook_command',
						'matcher', 'hook_matcher',
						'hook_event_name', 'hookEventName', 'event', 'source',
						'hook_input', 'hookInput', 'input', 'stdin'
					]);
					const remaining: Record<string, unknown> = {};
					for (const [key, value] of Object.entries(data)) {
						if (CONSUMED_KEYS.has(key)) continue;
						if (value === null || value === undefined || value === '') continue;
						remaining[key] = value;
					}
					if (Object.keys(remaining).length > 0) {
						try {
							inputParts.push(JSON.stringify(remaining, null, 2));
						} catch {
							// Ignore stringify failures.
						}
					}
				}
				const rawInput = inputParts.join('\n\n');

				// Short summary for header — hook name + truncated first line
				const firstLine = rawOutput.split('\n')[0] || '';
				const shortSnippet = firstLine.length > 60 ? firstLine.slice(0, 60) + '\u2026' : firstLine;
				const headerParts = [hookNameResp, shortSnippet].filter(Boolean);
				return {
					title: 'Hook',
					content: headerParts.length > 0 ? headerParts.join(' \u00b7 ') : (success ? 'completed' : 'failed'),
					badge: success ? 'success' : 'failed',
					badgeColor: success ? 'green' : 'red',
					collapsible: true,
					rawInput: rawInput || undefined,
					rawOutput: rawOutput || undefined
				};
			}

			case 'turn_duration': {
				// Turn timing info - hide these as they're internal metrics
				const durationMs = (data.durationMs as number) || 0;
				const seconds = (durationMs / 1000).toFixed(1);
				return {
					title: 'Turn Duration',
					content: `Turn completed in ${seconds}s.`,
					badge: `${seconds}s`,
					badgeColor: 'gray',
					hidden: true,
					compact: true
				};
			}

			case 'task_started': {
				// A background task (Monitor shell or sub-agent) is now RUNNING.
				// Rendered as the running twin of the `task_updated` chip below —
				// same 'Task' header, same status badge — so a long-lived shell
				// (a dev server, a watcher) has a visible affordance for as long
				// as it runs, instead of surfacing only when it dies.
				const startedDescription =
					(data.description as string) ||
					(data.summary as string) ||
					message.content ||
					((data.task_id as string) || '').slice(0, 8);
				const startedStatus = (data.status as string) || 'running';
				let startedRaw: string | undefined;
				try {
					startedRaw = JSON.stringify(data, null, 2);
				} catch {
					startedRaw = undefined;
				}
				return {
					title: 'Task',
					content: startedDescription,
					badge: startedStatus,
					badgeColor: taskStatusColor(startedStatus),
					taskStatus: startedStatus,
					collapsible: true,
					rawOutput: startedRaw
				};
			}

			case 'task_progress': {
				// Task/subagent progress updates - hide as they're internal SDK metrics
				return {
					title: 'Task Progress',
					content: (data.description as string) || message.content || '',
					badge: 'task_progress',
					badgeColor: 'gray',
					hidden: true,
					compact: true
				};
			}

			case 'thinking_tokens': {
				// Live thinking-token estimates: the backend drops them and
				// they are never a card. Defensive guard so any persisted rows
				// that slip through reload stay hidden.
				return {
					title: 'Thinking Tokens',
					content: `${(data.estimated_tokens as number) ?? ''}`,
					badge: 'thinking_tokens',
					badgeColor: 'gray',
					hidden: true,
					compact: true
				};
			}

			case 'agent_message':
				return {
					title: 'Agent message', content: String(data.content || ''),
					badge: data.delivery === 'delivered' ? 'Delivered automatically' : 'Agent message',
					badgeColor: 'gray', compact: true,
				};

			case 'task_updated':
			case 'task_notification': {
				// Quiet-pump step notification: an internal step of a still-RUNNING
				// background agent, surfaced only so the model can react. Render an
				// ultra-compact, collapsed-by-default chip — muted "background step"
				// with the status, the result tucked behind the collapse, and NO
				// usage line. Distinct from an own notification's full 'Task' card.
				if (subtype === 'task_notification' && data.kind === 'pump') {
					const pumpStatus = (data.status as string) || '';
					const pumpResult =
						typeof data.result === 'string' && data.result.trim()
							? data.result
							: undefined;
					return {
						title: 'background step',
						content: pumpStatus,
						badge: pumpStatus || subtype,
						badgeColor: taskStatusColor(pumpStatus),
						taskStatus: pumpStatus || subtype,
						collapsible: true,
						rawOutput: pumpResult
					};
				}

				// Swarm wake turns carry their complete snapshot as the summary.
				// The original tool row renders its stages/results; this notification
				// needs only a human-readable outcome, not a second raw JSON dump.
				const swarm = parseSwarm(data.summary) ?? parseSwarm(data.result);
				if (swarm && swarm.id === data.task_id) {
					const completed = swarm.tasks.filter((task) => task.status === 'completed').length;
					const progress = `${completed} of ${swarm.tasks.length} tasks completed`;
					return {
						title: 'Swarm',
						content: swarm.title && swarm.title !== 'Swarm' ? `${swarm.title} · ${progress}` : progress,
						badge: swarm.status,
						badgeColor: taskStatusColor(swarm.status),
						taskStatus: swarm.status,
						compact: true
					};
				}

				// SDK task state patches (status changes, timing, usage).
				// Internal telemetry — keep collapsible so users can inspect
				// the raw patch without a huge JSON card dominating the chat.
				const patch = (data.patch as Record<string, unknown>) || {};
				const taskId = (data.task_id as string) || '';
				const status =
					(patch.status as string) ||
					(data.status as string) ||
					'';
				const description =
					(patch.description as string) ||
					(data.description as string) ||
					(data.summary as string) ||
					(data.subject as string) ||
					'';

				const statusColor = taskStatusColor(status);

				let rawOutput: string | undefined;
				const resultText =
					typeof data.result === 'string' && data.result.trim() ? data.result : '';
				if (resultText) {
					// task_notification card: show the sub-agent's result markdown as
					// the expanded pane, with a compact usage line appended.
					rawOutput = resultText;
					const usageLine = formatTaskUsage(data.usage as Record<string, unknown> | undefined);
					if (usageLine) rawOutput += `\n\n${usageLine}`;
				} else {
					try {
						rawOutput = JSON.stringify(data, null, 2);
					} catch {
						rawOutput = undefined;
					}
				}

				return {
					// Header name label matches a tool card: a stable 'Task' label,
					// with the live status carried by the chip (badge) and the task's
					// description as the truncated summary.
					title: 'Task',
					content: description || (taskId ? taskId.slice(0, 8) : ''),
					badge: status || subtype,
					badgeColor: statusColor,
					taskStatus: status || subtype,
					collapsible: true,
					rawOutput
				};
			}

			case 'stop_hook_summary': {
				// Stop hook completion summary
				const hookCount = data.hookCount as number || 0;
				const hasOutput = data.hasOutput as boolean;
				return {
					title: 'Hook Summary',
					content: `${hookCount} hook${hookCount !== 1 ? 's' : ''} executed.${hasOutput ? ' Output was produced.' : ''}`,
					badge: `${hookCount} hooks`,
					badgeColor: 'gray',
					hidden: true,
					compact: true
				};
			}

			case 'agent_launched': {
				// Background agent was launched successfully
				return {
					title: 'Background Agent Launched',
					content: message.content || 'Agent is now running in the background.',
					badge: 'background',
					badgeColor: 'green'
				};
			}

			case 'agent_error': {
				// Background agent launch failed
				return {
					title: 'Agent Launch Failed',
					content: message.content || 'Failed to launch background agent.',
					badge: 'error',
					badgeColor: 'amber'
				};
			}

			case 'api_error': {
				// API error messages from Claude SDK (e.g., max output tokens exceeded)
				// Content may be in message.content (from JSONL parser) or data.content
				// (from streaming path via live_session_store)
				const apiErrorContent = message.content || (data.content as string) || 'An API error occurred';
				return {
					title: 'API Error',
					content: apiErrorContent,
					badge: 'api',
					badgeColor: 'red'
				};
			}

			case 'provider_retry': {
				// Keep automatic retries silent, including recovered history rows.
				if (isTransientProviderRetry(message)) {
					return { title: '', content: '', badge: '', badgeColor: '', hidden: true };
				}
				const maxAttempts = data.max_attempts ?? '?';
				const retryModel = typeof data.model === 'string' ? data.model : '';
				if (isLiveConnectionDropRetry(message)) {
					// The provider dropped the connection mid-reply and the engine
					// re-sent the request. Shown as live work until the reply arrives.
					const lowered = typeof data.lowered_effort === 'string' ? data.lowered_effort : '';
					let resent = lowered
						? `Reconnecting with lower effort after the provider cut a long response (${lowered}, attempt ${data.attempt ?? '?'} of ${maxAttempts})`
						: `Provider connection dropped. Request re-sent (attempt ${data.attempt ?? '?'} of ${maxAttempts})`;
					if (retryModel) resent += ` · ${retryModel}`;
					return {
						title: 'Reconnecting',
						content: resent,
						badge: 'retry',
						badgeColor: 'amber',
						compact: true
					};
				}
				if (isPreContentRetry(message) && !data.exhausted && isRefusalRetry(data)) {
					// The provider refused the request (rate limit or server
					// error) and the client is waiting before it sends again.
					const live = isLivePreContentRetry(message);
					const text = refusalRetryText(data, live ? retryWaitLeft(data) : null, live);
					return {
						title: text.title,
						content: retryModel ? `${text.content} · ${retryModel}` : text.content,
						badgeColor: 'amber',
						compact: true
					};
				}
				if (isPreContentRetry(message) && !data.exhausted) {
					// The provider failed before replying (an error in place of
					// content, or only heartbeats for too long) and the request
					// was re-sent. Kept after the reply arrives: the wait before
					// it can be minutes, and this row is where that time went.
					const why = typeof data.reason === 'string' && data.reason ? ` (${data.reason})` : '';
					const live = isLivePreContentRetry(message);
					let note = `Provider failed before replying${why}. Request re-sent (attempt ${data.attempt ?? '?'} of ${maxAttempts})`;
					if (retryModel) note += ` · ${retryModel}`;
					return {
						title: live ? 'Retrying' : 'Retried',
						content: note,
						badge: 'retry',
						badgeColor: 'amber',
						compact: true
					};
				}
				const superseded = supersededAttempt(message);
				if (superseded && !data.exhausted) {
					// The reply arrived. What the dropped attempt had streamed is
					// kept here, collapsed, instead of above the new reply.
					const toolNote = superseded.tools.length
						? `Not run: ${superseded.tools.join(', ')}`
						: '';
					return {
						title: 'Response interrupted — retried',
						content: superseded.text ? 'partial reply hidden' : toolNote,
						collapsible: true,
						rawOutput: [superseded.text, toolNote].filter(Boolean).join('\n\n') || undefined
					};
				}
				if (data.exhausted && isRefusalFailure(data)) {
					// The retries waited out a rate limit or server error. The
					// wording comes from how the turn finally failed, never from the
					// earlier refusals: a last attempt that timed out is not a rate
					// limit. Say which, and when to try again if the provider said.
					const error = typeof data.error === 'string' ? data.error : '';
					const wording = describeFailure({ ...data, message: error, failed_at_ms: data.failed_at_ms ?? failedAtMs() }, nowMs);
					const firstLine = error.split('\n')[0].trim();
					const headline = wording?.headline
						?? (firstLine ? `${firstLine.slice(0, 157)}${firstLine.length > 157 ? '…' : ''}` : 'Turn failed');
					let advice = `Gave up after ${maxAttempts} retries. ${wording?.advice ?? 'Try again in a moment.'}`;
					if (data.recovered) advice = `Recovered after a retry.`;
					else if (data.superseded) advice = `Gave up after ${maxAttempts} retries.`;
					return {
						title: headline,
						content: advice,
						badgeColor: data.recovered ? 'green' : 'red',
						failure: { headline, advice, detail: error || undefined, retryAtMs: wording?.retryAtMs ?? null }
					};
				}
				if (data.exhausted) {
					// The cap was reached and the turn died. The card stops
					// counting and becomes the failure notice — plus the way
					// back, via the Retry button on the row.
					let spent = `Empty response from the provider ${maxAttempts} times in a row. Fix the issue, then retry from here.`;
					if (retryModel) spent += ` · ${retryModel}`;
					// The card only leaves the failure state two ways: a resume
					// that actually got an answer back, or the user typing
					// something else instead.
					if (data.recovered) spent += ' · recovered';
					else if (data.superseded) spent += ' · superseded';
					return {
						title: 'Retry failed',
						content: spent,
						badge: 'failed',
						badgeColor: 'red',
						compact: true
					};
				}
				return { title: '', content: '', badge: '', badgeColor: '', hidden: true };
			}

			case 'plugin_warning': {
				// Plugin hook stderr output (security warnings, etc.)
				const metadataPlugin = message.metadata?.plugin;
				const pluginName: string =
					(typeof data.plugin === 'string' ? data.plugin : null) ||
					(typeof metadataPlugin === 'string' ? metadataPlugin : null) ||
					'Plugin';
				const warningContent: string =
					(typeof data.message === 'string' ? data.message : null) ||
					(typeof message.content === 'string' ? message.content : null) ||
					'Plugin warning';
				return {
					title: pluginName,
					content: warningContent,
					badge: 'warning',
					badgeColor: 'amber'
				};
			}

			case LIMIT_RESUME_SUBTYPE: {
				// A resume after a usage limit (#1831): scheduled, moved, run,
				// cancelled or dropped. A row with task_id is about a worker.
				const status = typeof data.status === 'string' ? data.status : '';
				const at = typeof data.resume_at === 'number' ? data.resume_at : null;
				const text = typeof data.content === 'string' ? data.content : message.content || '';
				const open = (status === 'scheduled' || status === 'deferred') && at !== null;
				const body = open ? pausedLabel(at) + (status === 'deferred' ? '. The limit was still in force.' : '') : text;
				return {
					title: data.task_id ? 'Worker usage limit' : 'Usage limit',
					content: body,
					badge: status || 'usage limit',
					badgeColor: status === 'resumed' ? 'green' : open ? 'amber' : 'gray',
					compact: true
				};
			}

			case 'away_decision': {
				// Away mode answered a question or deferred an action for the
				// owner (DECISION_SUBTYPE in app/core/away_mode.py).
				const kind = typeof data.kind === 'string' ? data.kind : '';
				return {
					title: 'Away Decision',
					content: (typeof data.content === 'string' && data.content) || message.content || '',
					badge: kind === 'answered' ? 'answered' : kind === 'deferred' ? 'deferred' : 'away',
					badgeColor: kind === 'deferred' ? 'amber' : 'blue'
				};
			}

			case 'rewind_warning': {
				// Rewind partial success warning (chat rewound but file restore unavailable)
				return {
					title: 'Rewind Notice',
					content: message.content || 'Chat was rewound but file restoration was unavailable.',
					badge: 'partial',
					badgeColor: 'amber'
				};
			}

			case 'error':
			case 'exception':
			case 'validation_error':
			case 'permission_error':
			case 'timeout_error': {
				// SDK errors and exceptions. A provider refusal reads as what
				// happened and what to do; its raw text is folded underneath.
				const errorMessage = (data.message as string) || (data.error as string) || message.content || 'An error occurred';
				const wording = describeFailure({ ...data, message: errorMessage, failed_at_ms: failedAtMs() }, nowMs);
				if (wording) {
					return {
						title: wording.headline,
						content: wording.advice,
						badgeColor: 'red',
						failure: { headline: wording.headline, advice: wording.advice, detail: errorMessage, retryAtMs: wording.retryAtMs }
					};
				}
				// Nothing recognisable: the message itself is the line, and only a
				// long one is folded (a short one would just repeat).
				const headline = subtype === 'timeout_error' ? 'Timed out' : 'Turn failed';
				const firstLine = errorMessage.split('\n')[0];
				const long = errorMessage.length > 160 || firstLine !== errorMessage;
				const advice = long ? `${firstLine.slice(0, 157)}${firstLine.length > 157 ? '…' : ''}` : errorMessage;
				return {
					title: headline,
					content: advice,
					badgeColor: 'red',
					failure: { headline, advice, detail: long ? errorMessage : undefined }
				};
			}

			default: {
				// For unknown subtypes, try to extract a meaningful field before falling back to JSON
				const isError = subtype.includes('error') || subtype.includes('fail') || subtype.includes('exception');
				let defaultContent: string;
				if (typeof data === 'object' && data !== null) {
					// Try common meaningful fields first
					const meaningful = (data.content as string) || (data.message as string) || (data.description as string) || (data.error as string) || (data.output as string) || (data.text as string);
					if (meaningful) {
						defaultContent = String(meaningful);
					} else {
						// Fall back to JSON, but truncate
						const json = JSON.stringify(data, null, 2);
						defaultContent = json.length > 200 ? json.slice(0, 200) + '\u2026' : json;
					}
				} else {
					defaultContent = String(data);
				}
				return {
					title: subtype.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase()),
					content: defaultContent,
					// Never show the internal subtype name itself (#1346).
					badge: subtype.replace(/_/g, ' '),
					badgeColor: isError ? 'red' : 'gray'
				};
			}
		}
	}

	const formatted = $derived(getFormattedContent());

	// A failure row that names a time to try again after redraws once that time
	// passes, so a chat left open does not keep naming yesterday's time.
	$effect(() => {
		const at = formatted.failure?.retryAtMs;
		if (!at) return;
		const timer = setTimeout(() => (nowMs = Date.now()), Math.min(Math.max(0, at - Date.now()) + 50, 2 ** 31 - 1));
		return () => clearTimeout(timer);
	});

	// Background-task state patches render their collapsed header with the
	// tool-card convention (three-way status icon + bot icon + status chip)
	// rather than the generic hook lightning-bolt row.
	const isTaskSubtype = $derived(
		message.systemSubtype === 'task_started' ||
			message.systemSubtype === 'task_updated' ||
			message.systemSubtype === 'task_notification'
	);
	// A settled task's tick or cross already says completed / failed, so its
	// chip would only repeat it. Running, pending, stopped and killed keep theirs.
	const TASK_SETTLED_STATUSES = ['completed', 'failed', 'error'];
	const taskChipRedundant = $derived(
		isTaskSubtype && TASK_SETTLED_STATUSES.includes(formatted.taskStatus ?? '')
	);

	// Only exhausted retries show a failure row and a manual Retry button.
	const retryExhausted = $derived(
		message.systemSubtype === 'provider_retry' &&
			!!(message.systemData as Record<string, unknown> | undefined)?.exhausted
	);
	// A resume launched from this card is in flight. The provider can stay
	// silent for a minute or two, so the row keeps spinning and the button
	// says "Retrying…" instead of vanishing.
	const retryResuming = $derived(
		retryExhausted && !!(message.systemData as Record<string, unknown> | undefined)?.resuming
	);
	// A reply actually came back — the failure is history, so the row takes the
	// green check and the button is gone for good.
	const retryRecovered = $derived(
		retryExhausted && !!(message.systemData as Record<string, unknown> | undefined)?.recovered
	);
	// The user typed something else instead of retrying. The card retires
	// without claiming the new turn's answer as its own.
	const retrySuperseded = $derived(
		retryExhausted && !!(message.systemData as Record<string, unknown> | undefined)?.superseded
	);

	// The way back stays on offer until the session genuinely recovers, or the
	// user moves on. A resume that fails again re-arms it.
	// A spent usage allowance is left to the composer's limit banner (#1831):
	// it says when the chat resumes, or to send a message once the limit
	// resets. A Retry here would only meet the limit, and could cancel a
	// resume already scheduled for the reset.
	const canRetry = $derived(
		retryExhausted &&
			!retryRecovered &&
			!retrySuperseded &&
			(message.systemData as Record<string, unknown> | undefined)?.usage_limit !== true
	);

	// The phone docks what waits on the reader right under the transcript. An old
	// failure's Retry beside it reads as a second answer, so it waits its turn.
	const promptWaiting = $derived(
		platform.isMobile &&
			(!!$activeSession.pendingPermissions?.length ||
				!!$activeSession.pendingQuestions?.length ||
				(!!$vaultSummary?.pending && $vaultSummary.sessionId === $activeSession.sessionId))
	);

	// Covers the gap between the click and turn.started arriving; from then on
	// the reducer's `resuming` drives the disabled state.
	let retrying = $state(false);
	const retryInFlight = $derived(retrying || retryResuming);
	// A reconnect after a dropped provider connection is work in flight too.
	const reconnecting = $derived(
		isLiveConnectionDropRetry(message) || isLivePreContentRetry(message)
	);
	$effect(() => {
		if (retryResuming) retrying = false;
	});

	async function handleRetry() {
		const sessionId = $activeSession.sessionId;
		if (!sessionId || retryInFlight) return;
		retrying = true;
		try {
			await resumeSession(sessionId);
			// Leave the button disabled: turn.started stamps `resuming` and the
			// row keeps showing the work until a reply lands.
		} catch (e) {
			retrying = false;
			notify.error(
				`Couldn't retry — ${e instanceof Error ? e.message : 'please try again'}.`
			);
		}
	}

	// Badge color classes
	function getBadgeClasses(color: string): string {
		switch (color) {
			case 'amber': return 'bg-warning/20 text-warning';
			case 'green': return 'bg-success/20 text-success';
			case 'blue': return 'bg-info/20 text-info';
			case 'purple': return 'bg-primary/20 text-primary';
			case 'red': return 'bg-destructive/20 text-destructive';
			default: return 'bg-muted text-muted-foreground';
		}
	}
</script>

{#if isHookEvent && hookEventData}
	<!--
		Hook event row — collapsed chrome by default. Mirrors the visual
		restraint of compact_boundary; never as loud as a full system card.
		Whole row is the tap target (>=44px) so mobile users can expand
		on touch.
	-->
	<div class="w-full hook-event-row sys-flat">
		<div
			class="hook-event-summary sys-row w-full flex items-center gap-2 min-w-0 cursor-pointer select-none"
			role="button"
			tabindex="0"
			aria-expanded={hookExpanded}
			aria-label={`Hook event ${hookEventData.hook_event_name ?? ''}${hookEventData.decision ? ' decision ' + hookEventData.decision : ''}`}
			onclick={toggleHookExpanded}
			onkeydown={onHookKeydown}
		>
			<!-- Hook icon -->
			<Webhook class="w-4 h-4 text-primary/80 shrink-0" strokeWidth={2} />

			<!-- Primary label -->
			<span class="text-sm font-medium text-foreground truncate min-w-0">
				{hookEventData.hook_event_name ?? 'hook'}
			</span>

			<!-- Matcher chip -->
			{#if hookEventData.matcher}
				<span class="hook-matcher-chip shrink-0 px-1.5 py-0.5 text-[10px] font-mono rounded-sm bg-muted/60 text-muted-foreground border border-border/50 truncate max-w-[140px]"
					title={hookEventData.matcher}
				>
					{hookEventData.matcher}
				</span>
			{/if}

			<!-- Decision badge -->
			{#if hookEventData.decision}
				<span class="shrink-0 px-1.5 py-0.5 text-[10px] uppercase tracking-wide font-semibold rounded-sm border {getDecisionBadgeClasses(hookEventData.decision)}">
					{hookEventData.decision}
				</span>
			{/if}

			<!-- Spacer pushes time + chevron to the right -->
			<div class="flex-1 min-w-0"></div>

			<!-- Time chip -->
			{#if hookEventData.timestamp}
				<span class="hidden sm:inline text-[10px] text-muted-foreground/70 shrink-0 font-mono tabular-nums">
					{formatHookTime(hookEventData.timestamp)}
				</span>
			{/if}

			<!-- Chevron (only when there's something to expand) -->
			{#if hasHookDetails}
				<ChevronDown
					class="w-3.5 h-3.5 text-muted-foreground/70 shrink-0 transition-transform duration-150 {hookExpanded ? 'rotate-180' : ''}"
				/>
			{/if}
		</div>

		{#if hookExpanded && hasHookDetails}
			<div class="px-3 pb-3 pt-1 border-t border-border/40 bg-muted/20 space-y-2">
				{#if hookEventData.tool_name}
					<div class="hook-detail-row flex items-baseline gap-2">
						<span class="text-[10px] uppercase tracking-wider text-muted-foreground/70 w-20 shrink-0">Tool</span>
						<span class="text-xs font-mono text-foreground break-all">{hookEventData.tool_name}</span>
					</div>
				{/if}
				{#if hookEventData.matcher}
					<div class="hook-detail-row flex items-baseline gap-2">
						<span class="text-[10px] uppercase tracking-wider text-muted-foreground/70 w-20 shrink-0">Matcher</span>
						<span class="text-xs font-mono text-foreground break-all">{hookEventData.matcher}</span>
					</div>
				{/if}
				{#if hookEventData.reason}
					<div class="hook-detail-row flex items-baseline gap-2">
						<span class="text-[10px] uppercase tracking-wider text-muted-foreground/70 w-20 shrink-0">Reason</span>
						<span class="text-xs text-foreground whitespace-pre-wrap wrap-break-word">{hookEventData.reason}</span>
					</div>
				{/if}
				{#if hookEventData.system_message}
					<div class="hook-detail-row flex items-baseline gap-2">
						<span class="text-[10px] uppercase tracking-wider text-muted-foreground/70 w-20 shrink-0">Message</span>
						<span class="text-xs text-muted-foreground whitespace-pre-wrap wrap-break-word">{hookEventData.system_message}</span>
					</div>
				{/if}
				<!-- Time visible on mobile only when expanded -->
				<div class="sm:hidden hook-detail-row flex items-baseline gap-2">
					<span class="text-[10px] uppercase tracking-wider text-muted-foreground/70 w-20 shrink-0">Time</span>
					<span class="text-xs font-mono text-muted-foreground tabular-nums">{formatHookTime(hookEventData.timestamp)}</span>
				</div>
			</div>
		{/if}
	</div>
{:else if !formatted.hidden}
	{#if formatted.failure}
		{@const failure = formatted.failure}
		{#snippet failureRow()}
			{#if retryResuming}
				<svg class="w-4 h-4 mt-0.5 text-primary animate-spin shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
				</svg>
			{:else if retryRecovered}
				<svg class="w-4 h-4 mt-0.5 text-green-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
				</svg>
			{:else}
				<svg class="w-4 h-4 mt-0.5 text-red-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
				</svg>
			{/if}
			<span class="flex-1 min-w-0 flex flex-col">
				<span class="text-sm font-medium text-foreground wrap-anywhere" data-testid="provider-failure-headline">{failure.headline}</span>
				<span class="text-sm text-muted-foreground whitespace-normal wrap-anywhere" data-testid="provider-failure-advice">{failure.advice}</span>
			</span>
			{#if failure.detail}
				<svg class="w-4 h-4 mt-0.5 text-muted-foreground shrink-0 transition-transform group-open/fail:rotate-180" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7" />
				</svg>
			{/if}
		{/snippet}
		<!--
			A failed turn: one plain line for what happened and what to do, the
			provider's own words folded underneath, and Retry when this chat can
			re-run the failed turn (a spent provider-retry card on a Fluid chat).
		-->
		<div class="w-full sys-flat" data-testid="provider-failure">
			<div class="fail-line flex items-start gap-2 min-w-0" class:phone={platform.isMobile}>
				{#if failure.detail}
					<details class="group/fail flex-1 min-w-0">
						<summary class="fail-summary sys-row w-full flex items-start gap-2 min-w-0 cursor-pointer list-none">
							{@render failureRow()}
						</summary>
						<div class="sys-body">
							<div class="text-xs text-muted-foreground/70 mb-1 font-medium">What the provider said</div>
							<pre class="text-xs text-muted-foreground overflow-x-auto max-h-48 whitespace-pre-wrap wrap-break-word font-mono" data-testid="provider-failure-detail">{failure.detail}</pre>
						</div>
					</details>
				{:else}
					<div class="fail-summary sys-row flex-1 flex items-start gap-2 min-w-0">
						{@render failureRow()}
					</div>
				{/if}
				{#if canRetry && !promptWaiting}
					<button
						type="button"
						class="retry-chip shrink-0"
						data-testid="provider-retry-button"
						disabled={retryInFlight}
						onclick={handleRetry}
					>
						{retryInFlight ? 'Retrying…' : 'Retry'}
					</button>
				{/if}
			</div>
		</div>
	{:else if formatted.collapsible}
		<!-- Collapsible rendering for hook responses — styled like tool messages -->
		<div class="w-full sys-flat">
			<details class="group/hook">
				<summary class="hook-summary sys-row w-full flex items-center gap-2 min-w-0 cursor-pointer list-none">
					{#if isTaskSubtype}
						<!-- Status icon — three-way, matching ToolUseMessage's convention -->
						{#if formatted.taskStatus === 'running' || formatted.taskStatus === 'pending'}
							<svg class="w-4 h-4 text-primary animate-spin shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
								<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
							</svg>
						{:else if formatted.taskStatus === 'failed' || formatted.taskStatus === 'error' || formatted.taskStatus === 'killed'}
							<svg class="w-4 h-4 text-red-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
								<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
							</svg>
						{:else if TASK_STOPPED_STATUSES.includes(formatted.taskStatus ?? '')}
							<!-- Deliberately stopped: a stop square, not a failure cross and
							     not a success tick. -->
							<svg class="w-4 h-4 text-amber-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
								<rect x="6" y="6" width="12" height="12" rx="2" stroke-width="2" />
							</svg>
						{:else}
							<svg class="w-4 h-4 text-green-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
								<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
							</svg>
						{/if}
						<!-- Task icon (bot) — matches ToolUseMessage's Task entry -->
						<svg class="w-4 h-4 text-primary shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
							<rect x="3" y="11" width="18" height="10" rx="2"/>
							<circle cx="12" cy="5" r="2"/>
							<path d="M12 7v4"/>
							<line x1="8" y1="16" x2="8" y2="16"/>
							<line x1="16" y1="16" x2="16" y2="16"/>
						</svg>
					{:else}
						<!-- Status icon -->
						{#if formatted.badgeColor === 'green'}
							<svg class="w-4 h-4 text-green-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
								<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
							</svg>
						{:else if formatted.badgeColor === 'red'}
							<svg class="w-4 h-4 text-red-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
								<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
							</svg>
						{:else}
							<svg class="w-4 h-4 text-muted-foreground shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
								<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
							</svg>
						{/if}
						<!-- Hook icon (lightning bolt) -->
						<svg class="w-4 h-4 text-primary shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
							<path stroke-linecap="round" stroke-linejoin="round" d="M13 10V3L4 14h7v7l9-11h-7z" />
						</svg>
					{/if}
					<!-- Title -->
					<span class="text-sm font-medium text-foreground shrink-0">{formatted.title}</span>
					<!-- Status chip (task subtypes only) — muted pill, matching a tool card -->
					{#if isTaskSubtype && formatted.badge}
						{#if taskChipRedundant}
							<span class="sr-only">{formatted.badge}</span>
						{:else}
							<span data-testid="task-status-chip" class="text-[10px] font-medium px-1.5 py-0.5 rounded-sm border border-border bg-muted text-muted-foreground shrink-0 uppercase tracking-wide">{formatted.badge}</span>
						{/if}
					{/if}
					<!-- Content summary -->
					{#if formatted.content}
						<span class="text-muted-foreground shrink-0">&bull;</span>
						<span class="text-sm text-muted-foreground truncate min-w-0" title={formatted.content}>{formatted.content}</span>
					{/if}
					<!-- Chevron -->
					<svg class="w-4 h-4 text-muted-foreground ml-auto shrink-0 transition-transform group-open/hook:rotate-180" fill="none" stroke="currentColor" viewBox="0 0 24 24">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7" />
					</svg>
				</summary>
				{#if formatted.rawInput || formatted.rawOutput}
					<div class="sys-body space-y-2">
						{#if formatted.rawInput}
							<div class="p-2 bg-muted/50 rounded-sm border border-zinc-500/20">
								<div class="text-xs text-muted-foreground/70 mb-1 font-medium">Input</div>
								<pre class="text-xs text-muted-foreground overflow-x-auto max-h-48 whitespace-pre-wrap wrap-break-word font-mono">{formatted.rawInput}</pre>
							</div>
						{/if}
						{#if formatted.rawOutput}
							<div class="p-2 bg-muted/50 rounded-sm border border-zinc-500/20">
								<div class="text-xs text-muted-foreground/70 mb-1 font-medium">Output</div>
								<pre class="text-xs text-muted-foreground overflow-x-auto max-h-48 whitespace-pre-wrap wrap-break-word font-mono">{formatted.rawOutput}</pre>
							</div>
						{/if}
					</div>
				{/if}
			</details>
		</div>
	{:else if fastOutcomeNote}
		<div class="w-full sys-flat" data-testid="fast-outcome-note" data-outcome={fastOutcomeNote.outcome}>
			<div class="sys-row fast-outcome-note flex items-start gap-2 min-w-0">
				<svg class="w-4 h-4 mt-0.5 shrink-0 fo-icon" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 2 3 14h9l-1 8 10-12h-9l1-8z" />
				</svg>
				<p class="m-0 min-w-0 text-sm leading-snug whitespace-normal wrap-anywhere text-muted-foreground">{fastOutcomeNote.text}</p>
			</div>
		</div>
	{:else if guardrailNote}
		<div class="w-full sys-flat" data-testid="guardrail-note" data-kind={guardrailNote.kind}>
			<div class="sys-row guardrail-note flex items-start gap-2 min-w-0" title={guardrailNote.detail}>
				{#if guardrailNote.kind === 'rerouted'}
					<svg class="w-4 h-4 mt-0.5 shrink-0 gn-icon" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M16 3h5v5M21 3l-7 7M8 21H3v-5M3 21l7-7" />
					</svg>
				{:else}
					<svg class="w-4 h-4 mt-0.5 shrink-0 gn-icon" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 3l7 3v5c0 4.5-3 8.3-7 10-4-1.7-7-5.5-7-10V6l7-3z" />
						{#if guardrailNote.kind === 'continued'}
							<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 12l2 2 4-4" />
						{:else}
							<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9.5 9.5l5 5m0-5l-5 5" />
						{/if}
					</svg>
				{/if}
				<p class="m-0 min-w-0 text-sm leading-snug whitespace-normal wrap-anywhere">
					<span class="font-medium text-foreground">{guardrailNote.title}</span>
					<span class="text-muted-foreground"> · {guardrailNote.text}</span>
				</p>
			</div>
		</div>
	{:else if message.systemSubtype === 'compact_boundary'}
		<div class="w-full sys-flat" data-testid="compaction-card">
			<div class="sys-row flex flex-wrap items-center gap-x-2 gap-y-1 min-w-0">
				<svg class="w-4 h-4 text-primary shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
				</svg>
				<span class="text-sm font-medium text-foreground">{formatted.title}</span>
				{#if formatted.badge}
					<span class="px-1.5 py-0.5 text-[10px] rounded-sm {getBadgeClasses(formatted.badgeColor || 'gray')}">{formatted.badge}</span>
				{/if}
				<p class="basis-full pl-6 text-sm text-muted-foreground whitespace-normal wrap-anywhere min-w-0" data-testid="compaction-content">{formatted.content}</p>
			</div>
		</div>
	{:else if formatted.compact}
		<!-- Compact single-line rendering for hooks — styled like tool messages -->
		<div class="w-full sys-flat">
			<div class="compact-summary sys-row w-full flex items-center gap-2 min-w-0" class:phone-retry={platform.isMobile && message.systemSubtype === 'provider_retry'}>
				<!-- Status icon matching tool message pattern -->
				{#if retryResuming || reconnecting}
					<!-- Still in flight: spinner, not a settled check/cross. A
					     spent card whose resume is running spins again so the
					     wait for the provider is visible, and so does a
					     reconnect after a dropped connection. -->
					<svg class="w-4 h-4 text-primary animate-spin shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
					</svg>
				{:else if retryRecovered || formatted.badgeColor === 'green'}
					<svg class="w-4 h-4 text-green-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
					</svg>
				{:else if formatted.badgeColor === 'red'}
					<svg class="w-4 h-4 text-red-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
					</svg>
				{:else}
					<!-- Static icon for non-terminal states (not spinner) -->
					<svg class="w-4 h-4 text-muted-foreground shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
					</svg>
				{/if}
				{#if !settledLine}
					<!-- Hook icon (lightning bolt) -->
					<svg class="w-4 h-4 text-primary shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
						<path stroke-linecap="round" stroke-linejoin="round" d="M13 10V3L4 14h7v7l9-11h-7z" />
					</svg>
				{/if}
				<!-- Title -->
				<span class="text-sm font-medium text-foreground shrink-0">{formatted.title}</span>
				<!-- Badge chip (a settled swarm's tick or cross already says it) -->
				{#if formatted.badge && taskChipRedundant && (formatted.badgeColor === 'green' || formatted.badgeColor === 'red')}
					<span class="sr-only">{formatted.badge}</span>
				{:else if formatted.badge}
					<span class="px-1.5 py-0.5 text-[10px] rounded-sm shrink-0 {getBadgeClasses(formatted.badgeColor || 'gray')}">
						{formatted.badge}
					</span>
				{/if}
				<!-- Content summary -->
				{#if formatted.content}
					<span class="text-muted-foreground shrink-0">&bull;</span>
					<span class="text-sm text-muted-foreground truncate min-w-0" title={formatted.content}>{formatted.content}</span>
				{/if}
				<!--
					Retry — resume the loop from the same head node, no new
					message. It stays on the card, disabled while a resume runs,
					until the session actually gets a reply back or the user
					sends something else.
				-->
				{#if canRetry && !promptWaiting}
					<button
						type="button"
						class="retry-chip ml-auto shrink-0"
						data-testid="provider-retry-button"
						disabled={retryInFlight}
						onclick={handleRetry}
					>
						{retryInFlight ? 'Retrying…' : 'Retry'}
					</button>
				{/if}
			</div>
		</div>
	{:else}
		<!--
			Generic system message. Also a row in the work log, not a stacked
			panel: icon, title, badge chip, one-line summary, chevron — the
			body lives behind a collapse and is closed by default.
		-->
		<div class="w-full sys-flat">
			<details class="group/sys">
				<summary class="sys-summary sys-row w-full flex items-center gap-2 min-w-0 cursor-pointer list-none">
					<svg class="w-4 h-4 text-primary shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
					</svg>
					<span class="text-sm font-medium text-foreground shrink-0">{formatted.title}</span>
					{#if formatted.badge}
						<span class="px-1.5 py-0.5 text-[10px] rounded-sm shrink-0 {getBadgeClasses(formatted.badgeColor || 'gray')}">
							{formatted.badge}
						</span>
					{/if}
					{#if formatted.content}
						<span class="text-muted-foreground shrink-0">&bull;</span>
						<span class="text-sm text-muted-foreground truncate min-w-0" title={formatted.content}>{formatted.content}</span>
					{/if}
					<svg class="w-4 h-4 text-muted-foreground ml-auto shrink-0 transition-transform group-open/sys:rotate-180" fill="none" stroke="currentColor" viewBox="0 0 24 24">
						<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7" />
					</svg>
				</summary>
				<div class="sys-body">
					{#if isMarkdownContent(message.systemSubtype)}
						<div class="prose prose-sm prose-invert max-w-none system-message-content">
							{@html sanitizeHtml(renderMarkdown(formatted.content))}
						</div>
					{:else}
						<pre class="text-xs text-muted-foreground overflow-x-auto whitespace-pre-wrap wrap-break-word font-mono">{formatted.content}</pre>
					{/if}
				</div>
			</details>
		</div>
	{/if}
{/if}

<style>
	/* Flat-row idiom, shared with the work log: every system event is a step in
	   the log, not a stacked panel. */
	.sys-flat {
		min-width: 0;
		margin: 0 -8px;
	}

	.sys-row {
		padding: 6px 8px;
		border-radius: 8px;
		transition: background-color 130ms ease;
	}

	.sys-row:hover {
		background: var(--scrim);
	}

	/* Fast-mode notes: the icon carries the tone, the sentence stays quiet. */
	.fast-outcome-note .fo-icon {
		color: var(--muted-foreground);
	}

	[data-outcome='fast'] .fo-icon,
	[data-outcome='ultrafast'] .fo-icon {
		color: var(--primary);
	}

	[data-outcome='partial'] .fo-icon,
	[data-outcome='standard'] .fo-icon {
		color: color-mix(in oklab, var(--warning) 70%, var(--muted-foreground));
	}

	/* Safety-check notes: the theme's warning tone on the icon only; a
	   continued turn reads calmer than a stopped one. */
	.guardrail-note .gn-icon {
		color: var(--warning);
	}

	.guardrail-note[title] {
		cursor: default;
	}

	[data-kind='continued'] .gn-icon,
	[data-kind='rerouted'] .gn-icon {
		color: color-mix(in oklab, var(--warning) 70%, var(--muted-foreground));
	}

	.sys-body {
		margin: 2px 0 4px 14px;
		padding-left: 12px;
		border-left: 1px solid var(--border);
	}

	/* Retry chip on a spent provider-retry row. Outlined like the rest of the
	   transcript's small controls — a hover scrim, never an opaque fill. */
	.retry-chip {
		min-height: 44px;
		padding: 0 12px;
		font-size: 0.75rem;
		font-weight: 500;
		color: var(--foreground);
		background: transparent;
		border: 1px solid var(--border);
		border-radius: 8px;
		cursor: pointer;
		transition: background-color 130ms ease;
	}
	/* The phone app: the words take the row, Retry stands under them. */
	.fail-line.phone { flex-direction: column; gap: 4px; }
	.fail-line.phone > :first-child { width: 100%; }
	.fail-line.phone > .retry-chip { min-width: 96px; margin-left: 32px; font-size: 14px; }
	.phone-retry { flex-wrap: wrap; }
	.phone-retry > .truncate { flex: 1 1 100%; padding-left: 24px; white-space: normal; }
	.phone-retry > .text-muted-foreground:not(.truncate, svg) { display: none; }
	.retry-chip:hover:not(:disabled) {
		background: var(--scrim);
	}
	.retry-chip:disabled {
		opacity: 0.6;
		cursor: default;
	}
	.retry-chip:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}

	/* Failed-turn row: the same tap target as the other rows. */
	.fail-summary {
		min-height: 44px;
	}
	.fail-summary::-webkit-details-marker {
		display: none;
	}
	.fail-summary:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}

	/* Generic system row: same tap target as the hook row. */
	.sys-summary {
		min-height: 44px; /* CLAUDE.md mandate: touch targets >= 44px */
	}
	.sys-summary::-webkit-details-marker {
		display: none;
	}
	.sys-summary:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}

	/* Hook event row — collapsed chrome, restrained styling, mobile tap target */
	.hook-event-summary {
		min-height: 44px; /* CLAUDE.md mandate: touch targets >= 44px */
	}
	.hook-event-summary:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}
	.hook-matcher-chip {
		letter-spacing: 0.02em;
	}

	.hook-summary::-webkit-details-marker {
		display: none;
	}

	/* Custom styles for system message markdown content */
	.system-message-content :global(h2) {
		font-size: 1rem;
		font-weight: 600;
		margin-top: 0;
		margin-bottom: 0.5rem;
		color: var(--foreground);
	}
	.system-message-content :global(h3) {
		font-size: 0.875rem;
		font-weight: 600;
		margin-top: 0.75rem;
		margin-bottom: 0.25rem;
		color: var(--foreground);
	}
	.system-message-content :global(p) {
		font-size: 0.75rem;
		margin-bottom: 0.5rem;
		color: var(--muted-foreground);
	}
	.system-message-content :global(strong) {
		color: var(--foreground);
	}
	.system-message-content :global(table) {
		font-size: 0.75rem;
		width: 100%;
		border-collapse: collapse;
		margin: 0.5rem 0;
	}
	.system-message-content :global(th),
	.system-message-content :global(td) {
		padding: 0.25rem 0.5rem;
		text-align: left;
		border-bottom: 1px solid var(--border);
	}
	.system-message-content :global(th) {
		color: var(--foreground);
		font-weight: 600;
	}
	.system-message-content :global(td) {
		color: var(--muted-foreground);
	}
	.system-message-content :global(ul),
	.system-message-content :global(ol) {
		font-size: 0.75rem;
		padding-left: 1.25rem;
		margin: 0.25rem 0;
		color: var(--muted-foreground);
	}
	.system-message-content :global(li) {
		margin: 0.125rem 0;
	}
</style>
