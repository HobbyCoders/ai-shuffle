/**
 * What an approval prompt says will happen, shared by the desktop prompt
 * (PermissionRequest.svelte) and the phone dock (MobilePromptDock).
 *
 * This is a security surface: the person approves what the headline says, so
 * a headline that hides or softens what runs is worse than the raw input. The
 * rules:
 *
 * - The headline is built only from the tool and the input the call actually
 *   executes (the command, the code, the path), never from a label someone
 *   wrote about it (a Bash `description`, a subagent's `description`, a
 *   request title). Those are shown as context, not as the action.
 * - When the headline holds the whole input verbatim (a short one-line shell
 *   command with no other settings, a file path), the input is folded
 *   underneath.
 * - When it cannot say everything faithfully (a long, multi-line or chained
 *   command, unusual spacing, settings such as a working directory, code, a
 *   subagent's instructions, an unknown tool's arguments, characters that
 *   display differently from what runs), it says so and the full input is
 *   shown open.
 * - The input is never cut: the prompt scrolls instead. A request relayed
 *   from another worker carries only a shortened, redacted copy; the prompt
 *   says so, shows it open and never calls it exact.
 */
import { displayToolName } from '$lib/utils/tool-icons';

export interface ApprovalSummaryInput {
	tool_name: string;
	tool_input?: Record<string, unknown> | null;
	title?: string;
	display_name?: string;
	description?: string;
	provider_agent?: { worker_name?: string | null; remote_approval_id?: string | null } | null;
}

export interface ApprovalSummary {
	/** One plain line saying what will happen. */
	headline: string;
	/** The tool's friendly name (the tool-card name, plus the MCP server when it is not the app's own). */
	toolLabel: string;
	/** The raw tool id, for a tooltip. */
	toolId: string;
	/** Why the headline does not say everything, when it does not. */
	caution: string | null;
	/** The input, in full (or the relayed copy); null when the tool has none worth showing. */
	body: string | null;
	/** What the body is ("Command", "Code to run", "Instructions", ...). */
	bodyLabel: string;
	/** True: show the body open. False: the headline already holds all of it, fold it. */
	bodyOpen: boolean;
	/** True when the body is code or a command (monospace, `$ ` prompt for a shell). */
	shell: boolean;
	/** A safety note the producer attached (a Python cell's), shown outside the code. */
	note: string | null;
	/** The request's own title, when it says something the headline does not. */
	context: string | null;
	/** True when the prompt's `description` was used here, so it is not shown again as a subhead. */
	usesDescription: boolean;
	/** True when the input is a shortened, redacted copy relayed from another worker. */
	relayed: boolean;
}

/** MCP servers that are the app's own; any other server is named in the label and gets only the generic arguments view. */
const APP_SERVERS = new Set(['fluid_bundled', 'builtins']);
/** The longest command or path the headline repeats verbatim. */
const HEADLINE_MAX = 100;
/**
 * Characters that make text display differently from what runs: control
 * characters, bidirectional marks, overrides and isolates, zero-width and
 * other invisible characters, line separators and tag characters.
 */
const DECEPTIVE =
	// eslint-disable-next-line no-control-regex
	/\r(?!\n)|[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u2069\u3164\ufeff\uffa0\u{e0000}-\u{e007f}]/u;
const DECEPTIVE_ALL = new RegExp(DECEPTIVE.source, 'gu');
const HIDDEN_CAUTION = 'It contains hidden or control characters, shown below as <U+…>.';

/**
 * The text with each character that displays differently from what runs
 * written out as its code point, so the prompt shows what will run.
 */
export function revealHidden(text: string): string {
	return text.replace(DECEPTIVE_ALL, (ch) => `<U+${ch.codePointAt(0)!.toString(16).toUpperCase().padStart(4, '0')}>`);
}

/** Whether any text in a request's input displays differently from what runs. */
export function inputHasHidden(value: unknown): boolean {
	if (typeof value === 'string') return DECEPTIVE.test(value);
	if (Array.isArray(value)) return value.some(inputHasHidden);
	if (value && typeof value === 'object') {
		return Object.entries(value).some(([key, v]) => DECEPTIVE.test(key) || inputHasHidden(v));
	}
	return false;
}

/** The MCP server a tool comes from, when it is not one of the app's own. */
function foreignServer(toolName: string): string | null {
	let name = toolName ?? '';
	if (name.startsWith('mcp__fluid_bundled__')) name = name.slice('mcp__fluid_bundled__'.length);
	if (!name.startsWith('mcp__')) return null;
	const server = name.split('__')[1] ?? '';
	return server && !APP_SERVERS.has(server) ? server : null;
}

/**
 * The app's own tool a request names (`Bash`, `Task`…), whichever server
 * prefix the harness used; null for a tool from any other MCP server.
 */
export function appToolName(toolName: string): string | null {
	return foreignServer(toolName) ? null : displayToolName(toolName ?? '');
}

function str(value: unknown): string {
	return typeof value === 'string' ? value : '';
}

/**
 * Why a command or path cannot be repeated verbatim in one line, or null when
 * it can. `shell` also flags anything that may compose commands (`;`, `&&`,
 * `|`, `$(…)`, backticks, a trailing `&`), quoted or not.
 */
function unsummarisable(text: string, { shell = false } = {}): string | null {
	if (DECEPTIVE.test(text)) return HIDDEN_CAUTION;
	const lines = text.trim().split('\n').length;
	if (lines > 1) return `It is ${lines} lines long.`;
	// A headline collapses runs of spaces and drops edge spaces; the input
	// keeps them, so it must be read as it is.
	if (/^\s|\s$|\t| {2}/.test(text)) return 'Its spacing would not show in one line.';
	if (shell) {
		// File-descriptor redirections (2>&1, &>out) are not composition.
		const bare = text.replace(/[0-9]*[<>]&[0-9-]*|&>>?/g, ' ');
		if (/[;&|`]|\$\(|[<>]\(/.test(bare)) return 'It may run more than one command.';
	}
	if (text.length > HEADLINE_MAX) return 'It is too long to repeat here.';
	return null;
}

/** Input fields other than `known`: settings the headline does not mention. */
function extraFields(input: Record<string, unknown>, known: string[]): string[] {
	return Object.keys(input).filter((key) => !known.includes(key) && input[key] !== undefined && input[key] !== null && input[key] !== false);
}

/** The note and the code of a Python cell prompt, split apart. */
function pythonCell(input: Record<string, unknown>, description: string | undefined) {
	const code = str(input.code);
	const desc = (description ?? '').replace(/^(?:[ \t]*\r?\n)+/, '').trimEnd();
	if (!code.trim()) {
		// No code in the input: the description is all there is (the old shape).
		return { code: desc || null, note: null, usesDescription: Boolean(desc) };
	}
	// The producer leads with a safety paragraph, then a preview of the code
	// (cut at 20 lines / 1,500 characters). The full code from the input
	// replaces the preview; the paragraph before it is the note. Only split
	// when the rest really starts like this code; otherwise the description is
	// left to show as it is.
	let note: string | null = null;
	const gap = desc.search(/\r?\n[ \t]*\r?\n/);
	if (gap > 0) {
		const head = desc.slice(0, gap).trim();
		const restFirst = desc.slice(gap).trim().split(/\r?\n/)[0].trim();
		const codeFirst = code.trim().split(/\r?\n/)[0].trim();
		const n = Math.min(80, codeFirst.length);
		if (head && n > 0 && restFirst.slice(0, n) === codeFirst.slice(0, n)) note = head;
	}
	return { code, note, usesDescription: note !== null || !desc };
}

export function approvalSummary(request: ApprovalSummaryInput): ApprovalSummary {
	const relayedId = request.provider_agent?.remote_approval_id;
	const relayed = Boolean(relayedId);
	const summary = summarise(request);
	// A relayed request's arguments are a copy: show what arrived, even where
	// the local view would show none (a Read's path is only in the headline).
	if (relayed && summary.body === null && request.tool_name !== 'ModelSwitch' && Object.keys(request.tool_input ?? {}).length) {
		summary.body = JSON.stringify(request.tool_input, null, 2);
		summary.bodyLabel = 'Arguments';
	}
	const title = request.title?.trim() ?? '';
	// Wherever it came from, nothing on the prompt may display differently
	// from what runs: hidden characters are written out, and a body that had
	// any is shown open with the reason.
	const hidden = summary.body !== null && DECEPTIVE.test(summary.body);
	let caution = hidden ? summary.caution ?? HIDDEN_CAUTION : summary.caution;
	let headline = summary.headline;
	if (relayed && summary.body !== null) {
		// remote_task_approvals.summarize_input: secrets replaced, long values
		// and extra fields cut. What runs on the other worker is the original.
		const worker = request.provider_agent?.worker_name?.trim() || 'another worker';
		const copy = `This is a shortened copy sent from ${worker}: secrets are hidden and long values cut, so what runs there may be longer.`;
		caution = caution ? `${copy} ${caution}` : copy;
		headline = headline.replace(/: read it in full below$/, ': read the copy below');
	}
	const context = title && title !== summary.headline ? revealHidden(title) : null;
	return {
		...summary,
		headline: revealHidden(headline),
		toolLabel: revealHidden(summary.toolLabel),
		note: summary.note === null ? null : revealHidden(summary.note),
		body: summary.body === null ? null : revealHidden(summary.body),
		caution,
		bodyOpen: summary.body !== null && (summary.bodyOpen || hidden || relayed),
		context,
		relayed
	};
}

/** A watch the owner is asked to create (app/core/watches.py CONFIRM_TOOL).
 *  The exact id only: a tool server's mcp__x__ConfirmWatch is not the host. */
export const CONFIRM_WATCH = 'ConfirmWatch';

export function isWatchConfirmation(request: { tool_name?: string | null }): boolean {
	return request.tool_name === CONFIRM_WATCH;
}

/** Requests Allow All never answers: only their own card's Approve does. A used
 *  reset cannot be given back (app/core/agent_usage_reset.py PROMPT_TOOL). */
export function needsOwnCard(request: { tool_name?: string | null }): boolean {
	return isWatchConfirmation(request) || request.tool_name === 'UsageReset';
}

const LIVE_CONTROL = 'Allow live screen capture and mouse and keyboard control across apps for this task?';
function liveControl(request: ApprovalSummaryInput): boolean {
	return request.tool_name === 'mcp__computer-use__request_access' && request.title === LIVE_CONTROL
		&& !request.provider_agent;
}

/** What a watch confirmation's or a usage reset's own prompt showed as its
 *  headline: the whole server-written scope. Sent with an Approve, since the
 *  server approves one only from a surface that showed all of it
 *  (permission_handler.scope_was_shown); undefined for any other request. */
export function shownScope(request: ApprovalSummaryInput): string | undefined {
	return needsOwnCard(request) || liveControl(request) ? approvalSummary(request).headline : undefined;
}

type Summary = Omit<ApprovalSummary, 'context' | 'relayed'>;

function summarise(request: ApprovalSummaryInput): Summary {
	const toolId = request.tool_name ?? '';
	const bare = displayToolName(toolId);
	const server = foreignServer(toolId);
	// A code-mode cell has no tool card of its own; the work log calls it Python.
	const friendly = bare === 'run_python' && !server ? 'Python' : bare;
	const toolLabel = server ? `${friendly} · ${server}` : friendly;
	const fromServer = server ? ` (from the ${server} tool server)` : '';
	const input = (request.tool_input ?? {}) as Record<string, unknown>;
	const base = { toolLabel, toolId, caution: null, note: null, usesDescription: false, shell: false };
	const allArgs = JSON.stringify(input, null, 2);
	if (liveControl(request)) {
		return { ...base, headline: LIVE_CONTROL, body: allArgs, bodyLabel: 'Requested access', bodyOpen: true,
			note: 'Approve individually on this PC or in its call. Use Stop computer use to take back control, or press Esc when the indicator shows it.' };
	}

	if (!server) {
		// A shell command, in the foreground or as a background watch.
		if ((bare === 'Bash' || bare === 'Monitor') && str(input.command)) {
			const command = str(input.command);
			// A service keeps running with no deadline, so it gets its own words.
			const service = bare === 'Monitor' && input.serves === true;
			const background = bare === 'Monitor' || input.run_in_background === true;
			const what = service
				? 'Start a service that keeps running'
				: background
					? 'Run a shell command in the background'
					: 'Run a shell command';
			const why = unsummarisable(command, { shell: true });
			// Settings such as a working directory change what the command does.
			// Only fields the headline accounts for (`description` is the model's
			// label, not something that runs); a timeout or a directory opens it,
			// and so does a flag the headline above did not read.
			const known = ['command', 'description'];
			if (bare === 'Bash' && typeof input.run_in_background === 'boolean') known.push('run_in_background');
			if (bare === 'Monitor' && typeof input.serves === 'boolean') known.push('serves');
			const extra = extraFields(input, known);
			const also = extra.length ? `It also sets ${extra.join(', ')}.` : null;
			return {
				...base,
				headline: why ? `${what}: read it in full below` : `${what}: ${command}`,
				caution: [why, also].filter(Boolean).join(' ') || null,
				body: also ? allArgs : command,
				bodyLabel: also ? 'Arguments' : 'Command',
				bodyOpen: Boolean(why || also),
				shell: true
			};
		}

		// A code-mode Python cell: the code is what runs, so it is always open.
		if (bare === 'run_python') {
			const cell = pythonCell(input, request.description);
			const extra = extraFields(input, ['code']);
			return {
				...base,
				headline: 'Run Python code',
				caution: !cell.code ? 'The code was not sent with this request.' : extra.length ? `It also sets ${extra.join(', ')}.` : null,
				body: extra.length ? allArgs : cell.code,
				bodyLabel: extra.length ? 'Arguments' : 'Code to run',
				bodyOpen: true,
				shell: true,
				note: cell.note,
				usesDescription: cell.usesDescription
			};
		}

		const path = str(input.file_path) || str(input.notebook_path) || str(input.path);
		const fileVerb: Record<string, string> = {
			Read: 'Read file',
			Write: 'Write file',
			Edit: 'Edit file',
			MultiEdit: 'Edit file',
			NotebookEdit: 'Edit notebook'
		};
		if (fileVerb[bare] && path) {
			const why = unsummarisable(path);
			// The fields each folded body accounts for; anything else (Edit's
			// replace_all, say) is shown open with every argument.
			// MultiEdit's edits and a notebook's cell, source and edit mode (a
			// delete, say) are not in the headline, so they always open.
			const known: Record<string, string[]> = {
				Read: ['file_path'],
				Write: ['file_path', 'content'],
				Edit: ['file_path', 'old_string', 'new_string'],
				MultiEdit: ['file_path'],
				NotebookEdit: ['notebook_path']
			};
			const extra = known[bare] ? extraFields(input, known[bare]) : [];
			const content =
				!known[bare] || extra.length
					? allArgs
					: bare === 'Write'
						? str(input.content)
						: bare === 'Edit'
							? `Replace:\n${str(input.old_string)}\n\nWith:\n${str(input.new_string)}`
							: '';
			const also = extra.length ? `It also sets ${extra.join(', ')}.` : null;
			return {
				...base,
				headline: why ? `${fileVerb[bare]}: read the path below` : `${fileVerb[bare]} ${path}`,
				caution: [why, also].filter(Boolean).join(' ') || null,
				// Quoted, so edge spaces and the like are visible.
				body: why ? `Path: ${JSON.stringify(path)}${content ? `\n\n${content}` : ''}` : content || null,
				bodyLabel: !known[bare] || extra.length ? 'Arguments' : bare === 'Write' ? 'New contents' : bare === 'Read' ? 'Path' : 'Change',
				bodyOpen: Boolean(why || also),
				shell: true
			};
		}
		const oneLine: Record<string, [string, string]> = {
			WebFetch: ['Fetch a web page:', str(input.url)],
			WebSearch: ['Search the web for:', str(input.query)],
			Glob: ['Find files matching', str(input.pattern)],
			Grep: ['Search file contents for', str(input.pattern)]
		};
		if (oneLine[bare] && oneLine[bare][1]) {
			const [verb, value] = oneLine[bare];
			const search = bare === 'Glob' || bare === 'Grep';
			const folder = search ? str(input.path) : '';
			// A pattern and a folder are quoted apart, so "TODO in src" as the
			// pattern does not read like TODO searched in src.
			const quoteMarks = search && /[“”]/.test(value + folder) ? 'It contains quote marks that would blur the headline.' : null;
			const why = unsummarisable(value) || (folder ? unsummarisable(folder) : null) || quoteMarks;
			const where = folder ? ` in “${folder}”` : '';
			const shown = search ? `“${value}”` : value;
			const headline = why ? `${verb.replace(/:$/, '')}: read it in full below` : `${verb} ${shown}${where}`;
			// Folded only when the headline holds every argument.
			const known = bare === 'Glob' || bare === 'Grep' ? ['pattern', 'path'] : bare === 'WebFetch' ? ['url'] : ['query'];
			const extra = extraFields(input, known);
			const also = extra.length ? `It also sets ${extra.join(', ')}.` : null;
			return { ...base, headline, caution: [why, also].filter(Boolean).join(' ') || null, body: allArgs, bodyLabel: 'Request', bodyOpen: Boolean(why || also), shell: true };
		}
		// Starting a subagent: its instructions are what it will act on, and a
		// model-written description of them is not shown as the headline. A
		// Swarm call that does not start one (status, cancel) is left to the
		// generic arguments view below.
		if (['Task', 'Agent', 'StartSession'].includes(bare) || (bare === 'Swarm' && input.action === 'start')) {
			const agent = str(input.agent) || str(input.subagent_type);
			const worker = str(input.worker);
			const headline = bare === 'Swarm' ? 'Start a group of subagents' : `Start a subagent${agent ? ` (${agent})` : ''}${worker ? ` on ${worker}` : ''}`;
			const instructions = str(input.prompt);
			const extra = extraFields(input, ['prompt', 'agent', 'subagent_type', 'worker', 'description', 'label']);
			const plainPrompt = instructions && !extra.length;
			return {
				...base,
				headline,
				body: plainPrompt ? instructions : allArgs,
				bodyLabel: plainPrompt ? 'Instructions' : 'Request',
				bodyOpen: true,
				shell: false
			};
		}
		// A model switch and a usage reset each ask their own question
		// (app/core/model_override.py, app/core/agent_usage_reset.py).
		if (bare === 'ModelSwitch' || bare === 'UsageReset') {
			const question = request.title?.trim() || request.description?.trim() || (bare === 'ModelSwitch' ? 'Switch model' : 'Use a usage reset');
			return { ...base, headline: question, body: null, bodyLabel: 'Request', bodyOpen: false, usesDescription: question === request.description?.trim() };
		}
		// A watch the owner is asked to create (app/core/watches.py). No model
		// tool has this name. The title is the host-written scope (trigger,
		// action, access, cost, worker), so it is the headline, which wraps and is
		// never cut. The description is that scope followed by the agent's own
		// words, which are shown after it as a note.
		if (toolId === CONFIRM_WATCH) {
			const scope = request.title?.trim() || 'Create a watch';
			const desc = request.description?.trim() ?? '';
			const words = desc.startsWith(scope) ? desc.slice(scope.length).trim() : desc;
			return {
				...base,
				toolLabel: 'Watch',
				headline: scope,
				note: words || null,
				body: null,
				bodyLabel: 'Request',
				bodyOpen: false,
				usesDescription: true
			};
		}
		// A paid generation above the price limit: the server writes the
		// question, including when the total has no upper bound
		// (app/core/generation_confirmations.py), so it is the headline and
		// never folded away. The request it approves stays below.
		if (bare === 'ApproveGenerationSpend') {
			const question = request.title?.trim() || request.description?.trim() || 'Approve a paid generation';
			const hasInput = Object.keys(input).length > 0;
			return {
				...base,
				toolLabel: 'Approve spend',
				headline: question,
				body: hasInput ? allArgs : null,
				bodyLabel: 'Request',
				bodyOpen: false,
				usesDescription: question === request.description?.trim()
			};
		}
	}

	// Anything else (an MCP tool, a tool this table does not know): the
	// headline names it, and its full arguments are shown open. The request's
	// title and description stay as context, never as the action.
	const hasInput = Object.keys(input).length > 0;
	return {
		...base,
		headline: `Use ${friendly || 'a tool'}${fromServer}`,
		body: hasInput ? allArgs : null,
		bodyLabel: 'Arguments',
		bodyOpen: true,
		shell: true
	};
}
