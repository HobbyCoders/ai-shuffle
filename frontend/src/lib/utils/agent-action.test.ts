import { describe, expect, it } from 'vitest';
import type { AgentAction } from '$lib/api/owner-agent';
import {
	approveLabel,
	cardView,
	editableBodyKey,
	editedPayload,
	isLongBody,
	kindLabel,
	outcomeLine,
	proposedActions,
	waitedFor
} from './agent-action';

const HASH = 'a'.repeat(64);
const email = {
	type: 'email', kind: 'mail.reply', account: 'Support inbox', from: 'support@example.com',
	to: ['Dana <dana@example.com>'], cc: [], bcc: ['audit@example.com'], subject: 'Re: License key',
	body: 'Hi Dana,\n\nFixed.', in_reply_to: { from: 'dana@example.com', subject: 'License key' }, note: null
};

function action(over: Partial<AgentAction> = {}): AgentAction {
	return {
		id: 'act-1', agent_id: 'a1', code: '4821', kind: 'mail.reply', provider: 'gmail_connector',
		status: 'waiting', summary: 'Reply to Dana', why: null, rule: 'ask',
		payload: { body: 'Hi Dana,\n\nFixed.', to: ['dana@example.com'] }, payload_hash: HASH,
		original_payload: null, edited: false, post_id: 'p1', replaces_id: null, depends_on: null,
		decision: null, decided_via: null, attempts: 0, result: null, error: null,
		decided_at: null, executed_at: null, created_at: '2026-12-09T10:02:00Z', updated_at: '2026-12-09T10:02:00Z',
		card: email, ...over
	};
}

describe('proposedActions', () => {
	it('keeps well-formed items once, in order, and drops the rest', () => {
		const items = proposedActions({
			proposed_actions: [
				{ action_id: 'x', code: '1111', kind: 'mail.send', summary: 'One', card: email, payload_hash: HASH },
				{ action_id: 'x', code: '1111', kind: 'mail.send', summary: 'Dup', card: email, payload_hash: HASH },
				{ action_id: 'y', payload_hash: 'not-a-hash' },
				null,
				{ action_id: 'z', code: '2222', kind: 'money.refund', summary: 'Refund', card: 'odd', payload_hash: HASH }
			]
		});
		expect(items.map((i) => i.action_id)).toEqual(['x', 'z']);
		expect(items[1].card).toEqual({});
		expect(proposedActions({ proposed_actions: null })).toEqual([]);
		expect(proposedActions(undefined)).toEqual([]);
	});
});

describe('cardView', () => {
	it('draws an email with every recipient line it has, the subject and the whole body', () => {
		const view = cardView(email);
		expect(view.layout).toBe('email');
		expect(view.account).toBe('Support inbox');
		expect(view.addresses).toEqual([
			{ label: 'From', value: 'support@example.com' },
			{ label: 'To', value: 'Dana <dana@example.com>' },
			{ label: 'Bcc', value: 'audit@example.com' }
		]);
		expect(view.subject).toBe('Re: License key');
		expect(view.body).toBe('Hi Dana,\n\nFixed.');
		expect(view.inReplyTo).toBe('dana@example.com · License key');
		expect(view.rows).toEqual([]);
	});

	it('lists any field it does not know, so nothing that goes out is hidden', () => {
		const view = cardView({ ...email, attachments: ['invoice.pdf'], reply_to: 'x@example.com' });
		expect(view.rows).toEqual([
			{ label: 'Attachments', value: 'invoice.pdf' },
			{ label: 'Reply to', value: 'x@example.com' }
		]);
	});

	it('draws one message to Trash, and a hand-off and an unknown kind as their fields', () => {
		const trash = cardView({ type: 'trash', kind: 'mail.trash', account: 'Support', from: 'support@example.com',
			message: { from: 'offers@seo.example.com', subject: 'Rank #1', date: 'Tue 8 Dec' }, note: null });
		expect(trash.layout).toBe('trash');
		expect(trash.addresses).toEqual([
			{ label: 'Mailbox', value: 'support@example.com' }, { label: 'From', value: 'offers@seo.example.com' }
		]);
		expect(trash.subject).toBe('Rank #1');
		expect(trash.rows).toEqual([{ label: 'Date', value: 'Tue 8 Dec' }]);
		const handoff = cardView({ type: 'handoff', fields: { amount: '$49', customer: 'leo@example.com' } });
		expect(handoff.layout).toBe('handoff');
		expect(handoff.rows).toEqual([{ label: 'Amount', value: '$49' }, { label: 'Customer', value: 'leo@example.com' }]);
		expect(cardView({ type: 'unavailable', fields: { text: 'hi' } }).rows).toEqual([{ label: 'Text', value: 'hi' }]);
	});
});

describe('editing', () => {
	it('offers the body only, never a recipient, even when the envelope names one', () => {
		expect(editableBodyKey(email, { body: 'x', to: ['a'] })).toBe('body');
		expect(editableBodyKey({ ...email, editable: ['to', 'body'] }, { body: 'x', to: ['a'] })).toBe('body');
		expect(editableBodyKey({ ...email, editable: ['to'] }, { body: 'x', to: ['a'] })).toBeNull();
		expect(editableBodyKey({ type: 'trash', message: {} }, { message_id: 'm' })).toBeNull();
		expect(editableBodyKey(email, null)).toBeNull();
	});

	it('changes only that key', () => {
		const payload = { body: 'old', to: ['dana@example.com'], subject: 'S' };
		expect(editedPayload(payload, 'body', 'new')).toEqual({ body: 'new', to: ['dana@example.com'], subject: 'S' });
		expect(payload.body).toBe('old');
	});
});

describe('words', () => {
	const now = new Date('2026-12-09T15:00:00Z');
	it('says what happened, and who decided it and where', () => {
		const sent = outcomeLine(action({ status: 'done', decision: 'approve', decided_via: 'app', executed_at: '2026-12-09T14:41:00Z', decided_at: '2026-12-09T14:41:00Z' }), now);
		expect(sent.text).toMatch(/^Sent exactly as approved, /);
		expect(sent.by).toBe('Approved in the app');
		expect(outcomeLine(action({ status: 'done', decision: 'approve', edited: true, decided_via: 'chat_app' }), now))
			.toMatchObject({ text: 'Sent with your edits', by: 'Approved from the chat app' });
		expect(outcomeLine(action({ status: 'unsure', decision: 'approve' }), now).text).toBe('Could not tell whether this was sent: check Sent');
		expect(outcomeLine(action({ status: 'skipped', decision: 'skip', decided_via: 'typed' }), now))
			.toMatchObject({ text: 'Skipped', by: 'Skipped in the conversation' });
		expect(outcomeLine(action({ status: 'replaced' }), now)).toMatchObject({ text: 'Replaced by a newer version', by: '' });
		expect(outcomeLine(action({ status: 'failed', decision: 'approve', error: 'Gmail refused it.' }), now).text).toBe('Not sent: Gmail refused it.');
		expect(outcomeLine(action({ status: 'done', decision: 'done', kind: 'money.refund' }), now).text).toBe('Done by you');
		expect(outcomeLine(action({ status: 'skipped', decision: 'dismiss' }), now).text).toBe('Dismissed');
		expect(outcomeLine(action({ status: 'done', decision: 'approve', kind: 'mail.trash' }), now).text).toBe('Moved to Trash exactly as approved');
	});

	it('names a coding session and folds only a long prompt', () => {
		expect(kindLabel('session.start')).toBe('Coding session');
		expect(approveLabel('session.start', null)).toBe('Approve and start');
		expect(approveLabel('runs.start', { type: 'session.start' })).toBe('Approve and start');
		expect(isLongBody('short')).toBe(false);
		expect(isLongBody('x'.repeat(1201))).toBe(true);
		expect(isLongBody(Array(20).fill('a').join('\n'))).toBe(true);
		const view = cardView({ type: 'session.start', project: { id: 'p9' }, prompt: 'Go', model: 'model-x', extra: 'kept' });
		expect(view).toMatchObject({ layout: 'session', bodyLabel: 'Prompt', body: 'Go' });
		expect(view.addresses).toEqual([{ label: 'Project', value: 'p9' }, { label: 'Model', value: 'model-x' }]);
		expect(view.rows).toEqual([{ label: 'Extra', value: 'kept' }]);
		expect(editableBodyKey({ type: 'session.start', editable: ['prompt', 'body'] }, { body: 'x', prompt: 'y' })).toBeNull();
		expect(outcomeLine(action({ kind: 'session.start', status: 'executing', decision: 'approve' }), now).text).toBe('Starting now…');
		expect(outcomeLine(action({ kind: 'session.start', status: 'failed', decision: 'approve', error: 'No such project.' }), now).text).toBe('Not started: No such project.');
		expect(outcomeLine(action({ kind: 'session.start', status: 'done', decision: 'approve' }), now).text).toMatch(/^Started exactly as approved/);
		expect(outcomeLine(action({ kind: 'mail.send', status: 'executing', decision: 'approve' }), now).text).toBe('Sending now…');
	});

	it('says what the owner found for an unsure send, and that a resend is going', () => {
		expect(outcomeLine(action({ status: 'done', decision: 'done', decided_via: 'app', result: { owner: 'confirmed_sent' } }), now))
			.toMatchObject({ text: expect.stringMatching(/^You checked: it was sent/), by: 'Checked in the app' });
		expect(outcomeLine(action({ status: 'skipped', decision: 'dismiss', result: { owner: 'did_not_go' } }), now).text)
			.toMatch(/^You said it didn't go.*Nothing more will be sent\.$/);
		expect(outcomeLine(action({ status: 'approved', decision: 'resend', decided_via: 'app' }), now))
			.toMatchObject({ text: expect.stringMatching(/^Sending again/), by: 'Sent again in the app' });
	});

	it('labels the approve button by kind', () => {
		expect(approveLabel('mail.reply', email)).toBe('Approve and send');
		expect(approveLabel('mail.trash', { type: 'trash' })).toBe('Move to Trash');
		expect(approveLabel('chat.post', {})).toBe('Approve and post');
	});

	it('says how long something has waited', () => {
		const t = Date.parse('2026-12-09T15:00:00Z');
		expect(waitedFor('2026-12-09T10:22:00Z', t)).toBe('4 h 38 min');
		expect(waitedFor('2026-12-09T14:48:00Z', t)).toBe('12 min');
		expect(waitedFor('2026-12-07T14:00:00Z', t)).toBe('2 days');
		expect(waitedFor(null, t)).toBe('');
	});
});
