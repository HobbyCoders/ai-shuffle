import { describe, it, expect } from 'vitest';
import { normalizePaste, pasteLineCount, pasteLines, pasteNeedsConfirm, pasteConfirmLabel, pasteRefusal, escClearKeys } from './paste';
import { terminalAccess, blockAccess, cwdProblem, type ProbeState } from './gating';
import { mayTakeFocus } from './focus';
import { closeAction, MAX_RECONNECTS } from './socket-policy';
import type { CommandBlock } from './commands';

const ready: ProbeState = {
	status: 'ready', supported: true, reason: null, worker: 'ServerWorker', shells: ['bash', 'sh'],
	defaultShell: 'bash', folder: '/workspace/app', folderSource: 'project', open: 1, limit: 8,
};
const block = (over: Partial<CommandBlock> = {}): CommandBlock => ({ command: 'ls', cwd: null, shell: null, on: null, host: false, ...over });

describe('paste', () => {
	it('normalizes line ends and drops trailing newlines', () => {
		expect(normalizePaste('a\r\nb\r\n\n')).toBe('a\nb');
	});
	it('counts lines and asks before more than one', () => {
		expect(pasteLineCount('')).toBe(0);
		expect(pasteLineCount('ls\n')).toBe(1);
		expect(pasteNeedsConfirm('ls\n')).toBe(false);
		const six = 'a\nb\nc\nd\ne\nf\n';
		expect(pasteNeedsConfirm(six)).toBe(true);
		expect(pasteConfirmLabel(six)).toBe('Paste 6 lines?');
	});
	it('turns Esc into the clear keys only while a paste waits', () => {
		expect(escClearKeys('\x1b', 'bracketed')).toBe('\x05\x15');
		expect(escClearKeys('\x1b', 'plain')).toBe('\x15');
		expect(escClearKeys('\x1b', null)).toBeNull();
		expect(escClearKeys('a', 'bracketed')).toBeNull();
		expect(escClearKeys('\x1b[A', 'bracketed')).toBeNull();
	});
	it('counts a lone CR, a vertical tab and NEL as line breaks', () => {
		expect(pasteLineCount('echo a\recho b')).toBe(2);
		expect(pasteLineCount('echo a\x0becho b')).toBe(2);
		expect(pasteLineCount('echo a\u0085echo b')).toBe(2);
		expect(pasteLineCount('a\x0cb\u2028c\u2029d')).toBe(4);
		expect(pasteNeedsConfirm('echo a\x0becho b')).toBe(true);
		expect(pasteNeedsConfirm('echo a\u0085echo b')).toBe(true);
		expect(pasteLineCount('ls\x0b\u0085\n')).toBe(1); // trailing breaks add nothing
		expect(pasteLines('a\u0085b')).toEqual(['a', 'b']);
	});
	it('refuses several lines for any shell but bash', () => {
		expect(pasteRefusal('a\nb', 'bash')).toBeNull();
		expect(pasteRefusal('a', 'sh')).toBeNull();
		expect(pasteRefusal('a\nb', 'sh')).toMatch(/^sh can take one line at a time/);
		expect(pasteRefusal('a\x0bb', 'sh')).not.toBeNull();
		expect(pasteRefusal('a\nb', null)).not.toBeNull();
	});
});

describe('terminalAccess', () => {
	it('hides controls until the probe answers, and for a refused viewer', () => {
		expect(terminalAccess({ status: 'idle' }).kind).toBe('hidden');
		expect(terminalAccess({ status: 'loading' }).kind).toBe('hidden');
		expect(terminalAccess({ status: 'denied' }).kind).toBe('hidden');
		expect(terminalAccess({ status: 'error', code: 'network', message: 'x' }).kind).toBe('hidden');
	});
	it('disables with the reason for an unsupported worker or a chat elsewhere', () => {
		expect(terminalAccess({ ...ready, supported: false, reason: 'Windows shells come later.' } as ProbeState))
			.toEqual({ kind: 'disabled', reason: 'Windows shells come later.' });
		expect(terminalAccess({ status: 'error', code: 'chat_on_other_worker', message: 'That chat runs on DesktopWorker.' }))
			.toEqual({ kind: 'disabled', reason: 'That chat runs on DesktopWorker.' });
	});
});

describe('blockAccess', () => {
	it('allows a plain block on this worker', () => {
		expect(blockAccess(block(), ready).kind).toBe('ready');
		expect(blockAccess(block({ on: 'serverworker' }), ready).kind).toBe('ready');
	});
	it('disables blocks for another worker, the host, a missing shell or a relative folder', () => {
		expect(blockAccess(block({ on: 'DesktopWorker' }), ready)).toEqual({ kind: 'disabled', reason: 'This command is for DesktopWorker. Terminals open on ServerWorker only for now.' });
		expect(blockAccess(block({ host: true }), ready).kind).toBe('disabled');
		expect(blockAccess(block({ shell: 'zsh' }), ready)).toEqual({ kind: 'disabled', reason: "zsh isn't available on ServerWorker." });
		expect(blockAccess(block({ cwd: 'src' }), ready).kind).toBe('disabled');
	});
	it('refuses a folder with . or .. parts, control or text-direction characters', () => {
		const refused = (cwd: string) => blockAccess(block({ cwd }), ready);
		for (const cwd of ['/etc/..', '/workspace/../etc', '/workspace/./app', '/./x', '/a/b/..']) {
			expect(refused(cwd)).toEqual({ kind: 'disabled', reason: 'The folder has . or .. in it. Use a plain full path.' });
		}
		for (const cwd of ['/tmp/\u202eppa', '/tmp/a\u2066b', '/tmp/\u200fx', '/tmp/\u200ex', '/tmp/\u2069', '/tmp/a\nb', '/tmp/a\tb', '/tmp/\x1b[31m', '/tmp/\u0085', '/tmp/\x7f']) {
			expect(refused(cwd)).toEqual({ kind: 'disabled', reason: "The folder has hidden or control characters, so it can't open from here." });
		}
		expect(cwdProblem('/workspace/app..old/.hidden')).toBeNull(); // dots inside a name are fine
		expect(cwdProblem('/workspace/app/')).toBeNull();
	});
	it('stays hidden for a denied viewer', () => {
		expect(blockAccess(block(), { status: 'denied' }).kind).toBe('hidden');
	});
});

describe('Windows folders', () => {
	it('allows drive and UNC paths but rejects relative and traversal paths', () => {
		for (const path of [String.raw`C:\Projects\app`, 'D:/Projects/app', String.raw`\\server\share\app`]) {
			expect(cwdProblem(path)).toBeNull();
		}
		for (const path of [String.raw`C:Projects`, String.raw`C:\Projects\..\other`, String.raw`\\server\share\.\app`]) {
			expect(cwdProblem(path)).not.toBeNull();
		}
	});
});

describe('socket policy', () => {
	it('maps every close code in the contract', () => {
		expect(closeAction(4004, 0).kind).toBe('drop');
		expect(closeAction(4410, 0).kind).toBe('drop');
		expect(closeAction(4001, 0).kind).toBe('auth');
		expect(closeAction(1001, 0).kind).toBe('gone');
		expect(closeAction(4400, 0).kind).toBe('fatal');
		expect(closeAction(4408, 0)).toEqual({ kind: 'retry', delay: 1000 });
		expect(closeAction(4408, 1)).toEqual({ kind: 'retry', delay: 1000 });
		expect(closeAction(4408, 3)).toEqual({ kind: 'retry', delay: 4000 });
		expect(closeAction(4429, 0)).toEqual({ kind: 'retry', delay: 2000 });
		expect(closeAction(1006, 1)).toEqual({ kind: 'retry', delay: 1000 });
		expect(MAX_RECONNECTS).toBeGreaterThan(0);
	});
});

describe('focus guard', () => {
	function setup() {
		document.body.innerHTML = '<input id="chat"><textarea id="box"></textarea><button id="btn"></button><section id="panel"><button id="inner"></button><input id="find" type="text"><div id="note" contenteditable="true"></div><input id="toggle" type="checkbox"><textarea id="term" class="xterm-helper-textarea"></textarea><textarea id="other"></textarea></section>';
		const $ = (id: string) => document.getElementById(id)!;
		return { chat: $('chat'), box: $('box'), button: $('btn'), panel: $('panel'), inner: $('inner'), term: $('term'),
			find: $('find'), note: $('note'), toggle: $('toggle'), other: $('other') };
	}
	it('never takes focus from a text field outside the panel', () => {
		const el = setup();
		expect(mayTakeFocus(el.chat, el.panel, el.button)).toBe(false);
		expect(mayTakeFocus(el.box, el.panel, el.button)).toBe(false);
	});
	it('takes it from the body, the clicked button, or inside the panel', () => {
		const el = setup();
		expect(mayTakeFocus(document.body, el.panel)).toBe(true);
		expect(mayTakeFocus(null, el.panel)).toBe(true);
		expect(mayTakeFocus(el.button, el.panel, el.button)).toBe(true);
		expect(mayTakeFocus(el.inner, el.panel)).toBe(true);
		expect(mayTakeFocus(el.term, el.panel)).toBe(true);
		expect(mayTakeFocus(el.toggle, el.panel)).toBe(true);
	});
	it('does not take it from some other button', () => {
		const el = setup();
		expect(mayTakeFocus(el.button, el.panel, null)).toBe(false);
	});
});
