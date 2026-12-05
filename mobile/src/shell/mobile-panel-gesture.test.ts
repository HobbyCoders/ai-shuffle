import { describe, expect, it } from 'vitest';
import { createPanelGesture, finishPanelGesture, updatePanelGesture } from '$lib/components/chat/phone/mobile-panel-gesture';

const start = { x: 100, y: 100, time: 0 };
const point = (x: number, y: number, time = 500) => ({ x, y, time });

describe('panel dismiss gesture ownership', () => {
	it('dismisses a deliberate downward pull that starts with every container at top', () => {
		const gesture = createPanelGesture({ ...start, eligible: true });
		expect(updatePanelGesture(gesture, point(103, 145))).toEqual({ mode: 'dismiss', offset: 45 });
		expect(finishPanelGesture(gesture, point(103, 180, 900), 240)).toBe(true);
	});
});
