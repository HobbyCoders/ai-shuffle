import { describe, expect, it } from 'vitest';
import {
	BYPASS,
	knobFraction,
	slideAnswer,
	stepValue
} from '$lib/components/chat/phone/quick-controls';

const ACCESS = ['default', 'auto', 'acceptEdits', BYPASS];

describe('sideways steps on the quick bar', () => {
	it('never lands on Bypass', () => {
		expect(stepValue(ACCESS, 'acceptEdits', 200, BYPASS)).toBe('acceptEdits');
		expect(stepValue(['default', 'acceptEdits', BYPASS], 'acceptEdits', 200, BYPASS)).toBe('acceptEdits');
		expect(stepValue(ACCESS, 'auto', 200, BYPASS)).toBe('acceptEdits');
	});
});

describe('slide to answer', () => {
	it('answers only near the ends', () => {
		expect(slideAnswer(knobFraction(140, 150))).toBe('approve');
		expect(slideAnswer(knobFraction(-140, 150))).toBe('deny');
		expect(slideAnswer(knobFraction(100, 150))).toBeNull();
		expect(knobFraction(400, 150)).toBe(1);
		expect(knobFraction(10, 0)).toBe(0);
	});
});
