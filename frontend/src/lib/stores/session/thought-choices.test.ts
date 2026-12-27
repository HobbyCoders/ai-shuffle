import { afterEach, expect, it } from 'vitest';
import { CHATS_MAX, thoughtChoices } from './thought-choices';

afterEach(() => thoughtChoices.clear());

it('keeps the choices of the chats seen last', () => {
	for (const chat of ['a', 'b']) thoughtChoices.of(chat).views.set('thought', 'pill');
	for (let i = 0; i < CHATS_MAX - 2; i++) thoughtChoices.of(`other-${i}`);
	thoughtChoices.of('a');
	thoughtChoices.of('one more');
	expect(thoughtChoices.of('a').views.get('thought')).toBe('pill');
	expect(thoughtChoices.of('b').views.size).toBe(0);
});

it('drops them with the chat', () => {
	thoughtChoices.of('a').closedTurn = 't1';
	thoughtChoices.of('b').closedTurn = 't1';
	thoughtChoices.forget('a');
	expect(thoughtChoices.of('a').closedTurn).toBeNull();
	expect(thoughtChoices.of('b').closedTurn).toBe('t1');
});
