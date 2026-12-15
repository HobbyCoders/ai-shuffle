import { api } from './client';

export interface LiveSnapshot {
	available: boolean;
	reason: string;
	active: boolean;
	phase: 'off' | 'pick' | 'ready' | 'thinking' | 'approval' | 'acting' | 'answer' | 'paused' | 'error';
	target: string;
	mode: 'guide' | 'assist';
	message: string;
	revision: number;
	shortcut: string;
	model: string;
	session: string;
	latency_ms: number | null;
}

// Approval belongs exclusively to the Windows bar. Requests that can replace
// a pending action must address the exact state the person saw.
export type LiveCommand =
	| { action: 'open' }
	| { action: 'ask'; session: string; revision: number; prompt: string; mode: LiveSnapshot['mode'] }
	| { action: 'clear'; session: string; revision: number }
	| { action: 'stop' | 'close'; session: string };

export function requestLive(deviceId: string, signal: AbortSignal, command?: LiveCommand) {
	const path = '/computer-use/live' + (deviceId ? `?device_id=${encodeURIComponent(deviceId)}` : '');
	return command
		? api.post<LiveSnapshot>(path, command, { signal })
		: api.get<LiveSnapshot>(path, { signal, cache: 'no-store' });
}
