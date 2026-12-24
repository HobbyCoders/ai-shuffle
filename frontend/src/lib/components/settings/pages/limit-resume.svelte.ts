/**
 * The "Resume when the limit resets" and "Compact before resuming" switches
 * (#1831), as Settings > Usage > Usage limits shows them. One shared system
 * setting that applies to every provider.
 */
import {
	getLimitResume,
	updateLimitResume,
	type LimitResumeSettings,
	type LimitResumeSwitches
} from '$lib/api/limit-resume';
import { SettingsRecord } from './settings-record.svelte';

export const LIMIT_RESUME_DEFAULTS: LimitResumeSwitches = {
	resume_on_reset: false,
	compact_before_resume: true
};

export class LimitResume extends SettingsRecord<LimitResumeSettings, Partial<LimitResumeSwitches>> {
	constructor() {
		super(() => getLimitResume(), (patch) => updateLimitResume(patch), 'usage limit settings', 'usage');
	}

	get settings(): LimitResumeSettings | null {
		return this.value;
	}

	get switches(): LimitResumeSwitches {
		const s = this.settings;
		const fallback = s?.defaults ?? LIMIT_RESUME_DEFAULTS;
		return {
			resume_on_reset:
				typeof s?.resume_on_reset === 'boolean' ? s.resume_on_reset : fallback.resume_on_reset,
			compact_before_resume:
				typeof s?.compact_before_resume === 'boolean' ? s.compact_before_resume : fallback.compact_before_resume
		};
	}

	async save(patch: Partial<LimitResumeSwitches>): Promise<void> {
		await this.write(patch);
	}
}
