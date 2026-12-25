/**
 * The call card's aura is the caller's meter between the agent's turns.
 * Phone report: speech was transcribed while the meter never moved, because
 * it only animated for the agent and never read `level`.
 */
import { render, screen } from '@testing-library/svelte';
import { beforeEach, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import { writable } from 'svelte/store';
const api = vi.hoisted(() => ({ getVoiceCallState: vi.fn() }));
vi.mock('$lib/api/voice', async (original) => ({ ...await original<typeof import('$lib/api/voice')>(), ...api }));
const IDLE = vi.hoisted(() => ({ sessionId: 'call', status: 'live', model: 'grok-voice-supergrok', startedAt: null,
	micMuted: false, agentMuted: false, agentSpeaking: false, userSpeaking: false, level: 0 }));
vi.mock('$lib/services/voiceCall', () => ({
	voiceCallState: writable({ ...IDLE }),
	hangup: vi.fn(), toggleMic: vi.fn(), toggleAgent: vi.fn(), MIC_PROBLEM_LABEL: 'Microphone not reaching the call',
}));
/** What the card hands the aura: its mode, and the level it reads each frame. */
const aura = vi.hoisted(() => ({ props: null as null | { mode: string; level: () => number } }));
vi.mock('./VoiceAura.svelte', () => ({ default: (_anchor: unknown, props: { mode: string; level: () => number }) => { aura.props = props; } }));
import { voiceCallState } from '$lib/services/voiceCall';
import VoiceCallPanel from './VoiceCallPanel.svelte';

const mode = () => aura.props!.mode;
const level = () => aura.props!.level();

beforeEach(() => { voiceCallState.set({ ...IDLE } as never); });

it('follows the caller level while speech reaches the call', async () => {
	render(VoiceCallPanel, { sessionId: 'call', compact: true });
	expect([mode(), level()]).toEqual(['listening', 0]);
	voiceCallState.update(s => ({ ...s, level: 0.3 }));
	await tick();
	const quiet = level();
	expect(quiet).toBeGreaterThan(0);
	voiceCallState.update(s => ({ ...s, level: 0.6, userSpeaking: true }));
	await tick();
	expect(level()).toBeGreaterThan(quiet);
	expect(mode()).toBe('listening');
	expect(screen.getByRole('status').textContent).toBe('Hearing you…');
});

it('rests while muted, while the agent speaks, and for another session', async () => {
	render(VoiceCallPanel, { sessionId: 'call' });
	voiceCallState.update(s => ({ ...s, level: 0.7, userSpeaking: true, micMuted: true }));
	await tick();
	expect([mode(), level()]).toEqual(['muted', 0]);
	voiceCallState.update(s => ({ ...s, micMuted: false, agentSpeaking: true }));
	await tick();
	expect([mode(), level()]).toEqual(['speaking', 0]);
	voiceCallState.update(s => ({ ...s, agentSpeaking: false, sessionId: 'other' }));
	await tick();
	expect([mode(), level()]).toEqual(['off', 0]);
});

it('sweeps while the chat agent works, and gives way to the caller', async () => {
	render(VoiceCallPanel, { sessionId: 'call', working: true });
	expect(mode()).toBe('thinking');
	voiceCallState.update(s => ({ ...s, level: 0.5, userSpeaking: true }));
	await tick();
	expect(mode()).toBe('listening');
});
