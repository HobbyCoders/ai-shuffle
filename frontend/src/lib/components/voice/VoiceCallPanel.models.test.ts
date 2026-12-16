import { render, screen } from '@testing-library/svelte';
import { beforeEach, expect, it, vi } from 'vitest';
import { writable } from 'svelte/store';
const api = vi.hoisted(() => ({ getVoiceCallState: vi.fn() }));
vi.mock('$lib/api/voice', async (original) => ({...await original<typeof import('$lib/api/voice')>(), ...api}));
vi.mock('$lib/services/voiceCall', () => ({
 voiceCallState: writable({sessionId:'call', status:'live', model:'gpt-live-1', startedAt:null,
  micMuted:false, agentMuted:false, agentSpeaking:false, userSpeaking:false, level:0}),
 hangup: vi.fn(), toggleMic: vi.fn(), toggleAgent: vi.fn(), MIC_PROBLEM_LABEL: 'Microphone not reaching the call',
}));
import { voiceCallState } from '$lib/services/voiceCall';
import VoiceCallPanel from './VoiceCallPanel.svelte';
beforeEach(() => { api.getVoiceCallState.mockReset(); });
it.each([
 ['gpt-live-1', 'GPT Live 1', 'Conversation + your chat agent', false],
 ['grok-voice-latest', 'Grok Voice', 'Conversation + your chat agent', false],
 ['grok-voice-supergrok', 'Grok voice (SuperGrok subscription)', 'Conversation + your chat agent', false],
 ['gpt-realtime-2.1', 'GPT Realtime 2.1', 'Realtime agent tools', true],
 ['gpt-realtime-2.1-mini', 'GPT Realtime 2.1 Mini', 'Realtime agent tools', true],
 ['gpt-realtime', 'GPT Realtime (legacy)', 'Realtime agent tools', true],
 ['fal-ai/personaplex/realtime', 'PersonaPlex', 'Full-duplex conversation', false],
])('shows the pinned %s engine and only its telemetry', async (model, label, mode, polls) => {
 voiceCallState.update(s => ({...s, model, sessionId:'call', status:'live'}));
 api.getVoiceCallState.mockResolvedValue({estimated_cost_usd:0.2,active_tasks:2});
 render(VoiceCallPanel, {sessionId:'call',compact:true});
 expect(screen.getByRole('heading', {name:label})).toBeTruthy();
 expect(screen.getByText(mode)).toBeTruthy();
 if (polls) {
  await screen.findByText(/2 agents working/);
  expect(api.getVoiceCallState).toHaveBeenCalledOnce();
 } else {
  expect(api.getVoiceCallState).not.toHaveBeenCalled();
  expect(screen.queryByText(/agents working/)).toBeNull();
 }
 if (model.startsWith('fal-ai/')) expect(screen.getByText('Audio connected')).toBeTruthy();
 else expect(screen.getByRole('status').textContent).toBe('Listening');
 expect(screen.getByRole('button', {name:'Mute mic'})).toBeTruthy();
 expect(screen.getByRole('button', {name:'Mute agent audio'})).toBeTruthy();
});
it('shows what Astra receives and how it replies, without a playback toggle', async () => {
 voiceCallState.update(s => ({...s, model:'gpt-6.3-astra', sessionId:'call', status:'live', computerControl:true}));
 render(VoiceCallPanel, {sessionId:'call',compact:true});
 expect(screen.getByRole('status').textContent).toMatch(/PC control · Listening.*screen snapshots and hears your speech.*Replies appear as text in chat/s);
 expect(screen.getByRole('button', {name:'End call and stop PC control'})).toBeTruthy();
 expect(screen.queryByRole('button', {name:'Mute agent audio'})).toBeNull();
 expect(api.getVoiceCallState).not.toHaveBeenCalled();
 voiceCallState.update(s => ({...s, micMuted:true}));
 await screen.findByText('Astra sees screen snapshots. Replies appear as text in chat.');
 voiceCallState.update(s => ({...s, micMuted:false, computerControl:false}));
});
it('never shows a healthy call while the microphone is not reaching it', async () => {
 voiceCallState.update(s => ({...s, model:'gpt-live-1', sessionId:'call', status:'live', micMuted:false, micProblem:true}));
 render(VoiceCallPanel, {sessionId:'call'});
 expect(screen.getByRole('status').textContent).toBe('Microphone not reaching the call');
 expect(screen.queryByText('Listening')).toBeNull();
 voiceCallState.update(s => ({...s, micProblem:false}));
 await screen.findByText('Listening');
});
