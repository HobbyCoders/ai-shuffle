/**
 * What an approval prompt says will happen, shared by the desktop prompt
 * (PermissionRequest.svelte) and the phone dock (MobilePromptDock).
 *
 * This is a security surface: the person approves what the headline says, so
 * a headline that hides or softens what runs is worse than the raw input. The
 * rules:
 *
 * - The headline is built only from the input the call actually executes
 *   (the command, the code, the path), never from a label the model wrote
 *   about it (a Bash `description`, a subagent's `description`).
 * - When the headline holds the whole input verbatim (a short one-line shell
 *   command, a file path), the exact input is folded underneath.
 * - When it cannot say everything faithfully (a long, multi-line or chained
 *   command, code, a subagent's instructions, an unknown tool's arguments,
 *   characters that display differently from what runs), it says so and the
 *   full input is shown open.
 * - The input is never cut: the prompt scrolls instead.
 */
import { displayToolName } from '$lib/utils/tool-icons';

export interface ApprovalSummaryInput {
	tool_name: string;
	tool_input?: Record<string, unknown> | null;
	title?: string;
	display_name?: string;
	description?: string;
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
	/** The exact input, in full; null when the tool has none worth showing. */
	body: string | null;
	/** What the body is ("Command", "Code to run", "Instructions", ...). */
	bodyLabel: string;
	/** True: show the body open. False: the headline already holds all of it, fold it. */
	bodyOpen: boolean;
	/** True when the body is code or a command (monospace, `$ ` prompt for a shell). */
	shell: boolean;
	/** A safety note the producer attached (a Python cell's), shown outside the code. */
	note: string | null;
	/** True when the prompt's `description` was used here, so it is not shown again as a subhead. */
	usesDescription: boolean;
}

/** MCP servers that are the app's own; any other server is named in the label. */
const APP_SERVERS = new Set(['fluid_bundled', 'builtins']);
/** The longest command or path the headline repeats verbatim. */
const HEADLINE_MAX = 100;
/**
 * Characters that make text display differently from what runs: control
 * characters, bidirectional overrides and isolates, zero-width characters.
 */
// eslint-disable-next-line no-control-regex
const DECEPTIVE = /\r(?!\n)|[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f​-‏‪-‮⁠-⁤⁦-⁩﻿]/;
const DECEPTIVE_ALL = new RegExp(DECEPTIVE.source, 'g');
const HIDDEN_CAUTION = 'It contains hidden or control characters, shown below as <U+…>.';

/**
 * The text with each character that displays differently from what runs
 * written out as its code point, so the prompt shows what will run.
 */
export function revealHidden(text: string): string {
	return text.replace(DECEPTIVE_ALL, (ch) => `<U+${ch.codePointAt(0)!.toString(16).toUpperCase().padStart(4, '0')}>`);
}

/** The MCP server a tool comes from, when it is not one of the app's own. */
function foreignServer(toolName: string): string | null {
	let name = toolName ?? '';
	if (name.startsWith('mcp__fluid_bundled__')) name = name.slice('mcp__fluid_bundled__'.length);
	if (!name.startsWith('mcp__')) return null;
	const server = name.split('__')[1] ?? '';
	return server && !APP_SERVERS.has(server) ? server : null;
}

function str(value: unknown): string {
	return typeof value === 'string' ? value : '';
}

/**
 * Why a command or path cannot be repeated verbatim in one line, or null when
 * it can. `chained` also flags shell composition (`;`, `&&`, `|`, `$(…)`,
 * backticks, a trailing `&`).
 */
function unsummarisable(text: string, { shell = false } = {}): string | null {
	if (DECEPTIVE.test(text)) return HIDDEN_CAUTION;
	const lines = text.trim().split('\n').length;
	if (lines > 1) return `It is ${lines} lines long.`;
	if (shell) {
		// File-descriptor redirections (2>&1, &>out) are not composition.
		const bare = text.replace(/[0-9]*[<>]&[0-9-]*|&>>?/g, ' ');
		if (/[;&|`]|\$\(|[<>]\(/.test(bare)) return 'It runs several commands together.';
	}
	if (text.trim().length > HEADLINE_MAX) return 'It is too long to repeat here.';
	return null;
}

/** The note and the code of a Python cell prompt, split apart. */
function pythonCell(input: Record<string, unknown>, description: string | undefined) {
	const code = str(input.code);
	const desc = (description ?? '').replace(/^(?:[ \t]*\r?\n)+/, '').trimEnd();
	if (!code.trim()) {
		// No code in the input: the description is all there is (the old shape).
		return { code: desc || null, note: null };
	}
	// The producer leads with a safety paragraph, then a preview of the code.
	// The full code from the input replaces the preview; the paragraph before
	// it is the note. Only split when the rest really is this code's preview.
	let note: string | null = null;
	const gap = desc.search(/\r?\n[ \t]*\r?\n/);
	if (gap > 0) {
		const head = desc.slice(0, gap).trim();
		const rest = desc.slice(gap).trim();
		const firstCodeLine = code.trim().split(/\r?\n/)[0].trim();
		if (rest && firstCodeLine && rest.split(/\r?\n/)[0].trim() === firstCodeLine) note = head;
	}
	return { code, note };
}

export function approvalSummary(request: ApprovalSummaryInput): ApprovalSummary {
	const summary = summarise(request);
	// Wherever it came from, nothing on the prompt may display differently
	// from what runs: hidden characters are written out, and a body that had
	// any is shown open with the reason.
	const hidden = summary.body !== null && DECEPTIVE.test(summary.body);
	return {
		...summary,
		headline: revealHidden(summary.headline),
		toolLabel: revealHidden(summary.toolLabel),
		note: summary.note === null ? null : revealHidden(summary.note),
		body: summary.body === null ? null : revealHidden(summary.body),
		caution: hidden ? summary.caution ?? HIDDEN_CAUTION : summary.caution,
		bodyOpen: summary.bodyOpen || hidden
	};
}

function summarise(request: ApprovalSummaryInput): ApprovalSummary {
	const toolId = request.tool_name ?? '';
	const bare = displayToolName(toolId);
	const server = foreignServer(toolId);
	// A code-mode cell has no tool card of its own; the work log calls it Python.
	const friendly = bare === 'run_python' ? 'Python' : bare;
	const toolLabel = server ? `${friendly} · ${server}` : friendly;
	const fromServer = server ? ` (from the ${server} tool server)` : '';
	const input = (request.tool_input ?? {}) as Record<string, unknown>;
	const base = { toolLabel, toolId, caution: null, note: null, usesDescription: false, shell: false };

	// A shell command, in the foreground or as a background watch.
	if ((bare === 'Bash' || bare === 'Monitor') && !server && str(input.command)) {
		const command = str(input.command);
		const background = bare === 'Monitor' || input.run_in_background === true;
		const what = background ? 'Run a shell command in the background' : 'Run a shell command';
		const why = unsummarisable(command, { shell: true });
		return {
			...base,
			headline: why ? `${what}: read it in full below` : `${what}: ${command.trim()}`,
			caution: why,
			body: command,
			bodyLabel: 'Command',
			bodyOpen: Boolean(why),
			shell: true
		};
	}

	// A code-mode Python cell: the code is what runs, so it is always open.
	if (bare === 'run_python') {
		const cell = pythonCell(input, request.description);
		return {
			...base,
			headline: `Run Python code${fromServer}`,
			caution: cell.code ? null : 'The code was not sent with this request.',
			body: cell.code,
			bodyLabel: 'Code to run',
			bodyOpen: true,
			shell: true,
			note: cell.note,
			usesDescription: true
		};
	}

	if (!server) {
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
			const content =
				bare === 'Write'
					? str(input.content)
					: bare === 'Edit'
						? `Replace:\n${str(input.old_string)}\n\nWith:\n${str(input.new_string)}`
						: bare === 'Read'
							? ''
							: JSON.stringify(input, null, 2);
			return {
				...base,
				headline: why ? `${fileVerb[bare]}: read the path below` : `${fileVerb[bare]} ${path.trim()}`,
				caution: why,
				body: why ? `${path}${content ? `\n\n${content}` : ''}` : content || null,
				bodyLabel: bare === 'Write' ? 'New contents' : bare === 'Read' ? 'Path' : 'Change',
				bodyOpen: Boolean(why),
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
			const folder = bare === 'Glob' || bare === 'Grep' ? str(input.path) : '';
			const why = unsummarisable(value) || (folder ? unsummarisable(folder) : null);
			const where = folder ? ` in ${folder.trim()}` : '';
			const headline = why ? `${verb.replace(/:$/, '')}: read it in full below` : `${verb} ${value.trim()}${where}`;
			return {
				...base,
				headline,
				caution: why,
				body: JSON.stringify(input, null, 2),
				bodyLabel: 'Request',
				bodyOpen: Boolean(why),
				shell: true
			};
		}
		// Starting a subagent: its instructions are what it will act on, and a
		// model-written description of them is not shown as the headline.
		if (['Task', 'Agent', 'StartSession', 'Swarm'].includes(bare)) {
			const agent = str(input.agent) || str(input.subagent_type);
			const worker = str(input.worker);
			const headline = bare === 'Swarm' ? 'Start a group of subagents' : `Start a subagent${agent ? ` (${agent})` : ''}${worker ? ` on ${worker}` : ''}`;
			const instructions = str(input.prompt);
			return {
				...base,
				headline,
				caution: null,
				body: instructions || JSON.stringify(input, null, 2),
				bodyLabel: instructions ? 'Instructions' : 'Request',
				bodyOpen: true,
				shell: false
			};
		}
		// A model switch asks its own question.
		if (bare === 'ModelSwitch') {
			const question = request.title?.trim() || request.description?.trim() || 'Switch model';
			return { ...base, headline: question, body: null, bodyLabel: 'Request', bodyOpen: false, usesDescription: question === request.description?.trim() };
		}
	}

	// Anything else (an MCP tool, a tool this table does not know): the
	// headline names it, and its full arguments are shown open.
	const named = request.title?.trim() || request.display_name?.trim();
	const hasInput = Object.keys(input).length > 0;
	return {
		...base,
		headline: named && !server ? named : `Use ${bare || 'a tool'}${fromServer}`,
		caution: null,
		body: hasInput ? JSON.stringify(input, null, 2) : null,
		bodyLabel: 'Arguments',
		bodyOpen: true,
		shell: true
	};
}
