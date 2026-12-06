/** Controlled geometry, not a browser render or microphone-call test.
 * Execute the production follow edge and evaluate the production CSS offsets
 * against callDockRoom's real active/held/released lifecycle. */
import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import ts from 'typescript';
import { nextCallRoom, NO_CALL_ROOM } from '../layout/callDockRoom';

const source = readFileSync(resolve(process.cwd(), 'src/lib/components/chat/MessageArea.svelte'), 'utf8');
const css = source.slice(source.indexOf('<style>'));
function rule(selector: string, last = false): string {
	const start = last ? css.lastIndexOf(selector) : css.indexOf(selector);
	if (start < 0) throw new Error(`Missing CSS rule: ${selector}`);
	return css.slice(start, css.indexOf('}', start));
}
function property(block: string, name: string): string {
	const value = block.match(new RegExp(`\\b${name}:\\s*([^;]+);`))?.[1];
	if (!value) throw new Error(`Missing ${name}`);
	return value;
}
const queueBottom = property(rule('.tail-controls, .tail-error {'), 'bottom');
const errorBottom = property(rule('\n\t.tail-error {'), 'bottom');
const jumpBottom = property(rule('.jump-latest-layer, .selection-limit-layer {'), 'bottom');
const phoneJumpBottom = property(rule('.jump-latest-layer {', true), 'bottom');
const workingTop = property(rule('.tail-activity {'), 'top');

const followSource = source.slice(source.indexOf('function renderedFollowEnd()'), source.indexOf('function readingFloorReserve()'));
const followJs = ts.transpile(followSource, { target: ts.ScriptTarget.ES2022 });

describe('floating call dock clearance for MessageArea tail surfaces', () => {
	it('retains then releases call room through the actual producer lifecycle', () => {
		const held = nextCallRoom(NO_CALL_ROOM, { phone: true, callActive: true, dockHeight: 120, session: 'chat', streaming: false });
		const closed = nextCallRoom(held, { phone: true, callActive: false, dockHeight: 0, session: 'chat', streaming: false });
		expect(closed.room).toBe(120);
		expect(nextCallRoom(closed, { phone: true, callActive: false, dockHeight: 0, session: 'chat', streaming: true }).room).toBe(0);
		expect(nextCallRoom(held, { phone: false, callActive: true, dockHeight: 120, session: 'chat', streaming: false }).room).toBe(0);
	});
});
