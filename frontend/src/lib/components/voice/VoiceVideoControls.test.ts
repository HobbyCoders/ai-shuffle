import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import { tick } from 'svelte';
const video = vi.hoisted(() => ({ state: null as any, supported: { camera: true, screen: true } as Record<string, boolean>, startVideo: vi.fn(), stopVideo: vi.fn(), dismissVideoNotice: vi.fn() }));
vi.mock('$lib/services/voiceVideo', () => ({
	voiceVideoState: video.state, startVideo: video.startVideo, stopVideo: video.stopVideo, dismissVideoNotice: video.dismissVideoNotice,
	videoSourceSupported: (source: string) => video.supported[source],
}));
const OFF = { offer: 'available', reason: null, phase: 'off', source: null, stream: null, notice: null };
video.state = writable({ ...OFF });
beforeEach(() => {
	vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => { vi.unstubAllGlobals(); });
vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
const { default: VoiceVideoControls } = await import('./VoiceVideoControls.svelte');
afterEach(() => { cleanup(); vi.clearAllMocks(); video.state.set({ ...OFF }); video.supported = { camera: true, screen: true }; });

describe('call video controls', () => {
	it('offers Camera and Share screen only on a live call the server offers video on', async () => {
		video.state.set({ ...OFF, offer: 'none' });
		const { rerender } = render(VoiceVideoControls, { live: true });
		expect(screen.queryByTestId('voice-video')).toBeNull();
		video.state.set({ ...OFF });
		await rerender({ live: false });
		expect(screen.queryByRole('button', { name: /Camera/ })).toBeNull();
		await rerender({ live: true });
		await fireEvent.click(screen.getByRole('button', { name: 'Camera' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Share screen' }));
		expect(video.startVideo.mock.calls).toEqual([['camera'], ['screen']]);
	});
	it('shows no control a surface cannot use', () => {
		video.supported = { camera: true, screen: false };
		render(VoiceVideoControls, { live: true });
		expect(screen.getByRole('button', { name: 'Camera' })).toBeTruthy();
		expect(screen.queryByRole('button', { name: 'Share screen' })).toBeNull();
		cleanup();
		video.supported = { camera: false, screen: false };
		render(VoiceVideoControls, { live: true });
		expect(screen.queryByRole('button')).toBeNull();
		expect(screen.getByText(/can’t be shared from this app or browser/)).toBeTruthy();
	});
	it('says clearly when the call has no video', () => {
		video.state.set({ ...OFF, offer: 'unavailable', reason: 'Not on ChatGPT subscription calls yet' });
		render(VoiceVideoControls, { live: true });
		expect(screen.getByTestId('voice-video-unavailable').textContent).toBe('Video isn’t available on this call: Not on ChatGPT subscription calls yet');
		expect(screen.queryByRole('button')).toBeNull();
	});
	it('lets a pending permission be cancelled, and never claims sharing before the server confirms', async () => {
		video.state.set({ ...OFF, phase: 'requesting', source: 'camera' });
		render(VoiceVideoControls, { live: true });
		expect(screen.getByRole('status').textContent).toContain('Waiting for camera permission');
		expect((screen.getByRole('button', { name: 'Share screen' }) as HTMLButtonElement).disabled).toBe(true);
		await fireEvent.click(screen.getByRole('button', { name: 'Cancel camera request' }));
		expect(video.stopVideo).toHaveBeenCalledOnce();
		const stream = { getTracks: () => [] } as unknown as MediaStream;
		video.state.set({ ...OFF, phase: 'starting', source: 'screen', stream });
		await tick();
		expect(screen.getByRole('status').textContent).toContain('Starting screen video');
		expect(screen.getByLabelText('Preview of your screen').tagName).toBe('VIDEO');
		expect(screen.queryByRole('button', { name: 'Share screen' })).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Camera instead' }));
		expect(video.startVideo).toHaveBeenCalledWith('camera');
		video.state.set({ ...OFF, phase: 'sharing', source: 'screen', stream });
		await tick();
		expect(screen.getByRole('status').textContent).toContain('Your screen is being sent to the call');
		await fireEvent.click(screen.getByRole('button', { name: 'Stop sharing screen' }));
		expect(video.stopVideo).toHaveBeenCalledTimes(2);
	});
	it('keeps Stop and the notice visible while the call reconnects', async () => {
		video.state.set({ ...OFF, phase: 'sharing', source: 'camera', stream: { getTracks: () => [] } });
		const height = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(188);
		try {
			render(VoiceVideoControls, { live: false });
			await tick();
		} finally {
			height.mockRestore();
		}
		expect(screen.getByRole('button', { name: 'Stop camera' })).toBeTruthy();
		expect(screen.queryByRole('button', { name: /instead/ })).toBeNull();
		video.state.set({ ...OFF, offer: 'none', notice: 'Video stopped because the connection dropped.' });
		await tick();
		expect(screen.getByRole('alert').textContent).toContain('connection dropped');
		expect(screen.getByTestId('voice-video').style.minHeight).toBe('188px');
		expect(screen.queryByLabelText('Preview of your camera')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Dismiss video message' }));
		expect(video.dismissVideoNotice).toHaveBeenCalledOnce();
	});
});
