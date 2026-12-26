import { describe, expect, it } from 'vitest';
import { knobFraction, slideApproves } from '$lib/components/chat/phone/quick-controls';

describe('slide to approve', () => {
	it('approves only near the end of the rail', () => {
		expect(slideApproves(knobFraction(140, 150))).toBe(true);
		expect(slideApproves(knobFraction(100, 150))).toBe(false);
		expect(knobFraction(-140, 150)).toBe(0);
		expect(knobFraction(400, 150)).toBe(1);
		expect(knobFraction(10, 0)).toBe(0);
	});
});
