/**
 * Tests for ws-connection.ts — WebSocket lifecycle module.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { createWsConnection, type WsConnectionConfig } from './ws-connection';

// ─── Mock WebSocket ─────────────────────────────────────────────────────────

class MockWebSocket {
	static readonly CONNECTING = 0;
	static readonly OPEN = 1;
	static readonly CLOSING = 2;
	static readonly CLOSED = 3;

	url: string;
	readyState = MockWebSocket.CONNECTING;
	onopen: ((e: Event) => void) | null = null;
	onclose: ((e: CloseEvent) => void) | null = null;
	onerror: ((e: Event) => void) | null = null;
	onmessage: ((e: MessageEvent) => void) | null = null;
	sentMessages: string[] = [];

	constructor(url: string) {
		this.url = url;
	}

	send(data: string) {
		this.sentMessages.push(data);
	}

	close(code?: number, _reason?: string) {
		this.readyState = MockWebSocket.CLOSING;
		// Simulate async close
		setTimeout(() => {
			this.readyState = MockWebSocket.CLOSED;
			this.onclose?.({
				code: code ?? 1000,
				reason: _reason ?? '',
				target: this,
				wasClean: true
			} as unknown as CloseEvent);
		}, 0);
	}

	// Test helpers
	simulateOpen() {
		this.readyState = MockWebSocket.OPEN;
		this.onopen?.({} as Event);
	}

	simulateClose(code = 1000, reason = '') {
		this.readyState = MockWebSocket.CLOSED;
		this.onclose?.({
			code,
			reason,
			target: this,
			wasClean: code === 1000
		} as unknown as CloseEvent);
	}

	simulateMessage(data: Record<string, unknown>) {
		this.onmessage?.({
			data: JSON.stringify(data)
		} as unknown as MessageEvent);
	}
}

// ─── Test Helpers ───────────────────────────────────────────────────────────

function createMockConfig(overrides?: Partial<WsConnectionConfig>): WsConnectionConfig {
	return {
		getAuthToken: () => 'test-token',
		getDeviceId: () => 'device-123',
		onMessage: vi.fn(),
		onConnected: vi.fn(),
		onDisconnected: vi.fn(),
		isStreaming: () => false,
		hasPendingTools: () => false,
		onMaxReconnectAttempts: vi.fn(),
		onVisibilityHidden: vi.fn(),
		onVisibilityVisible: vi.fn(),
		...overrides
	};
}

// ─── Tests ──────────────────────────────────────────────────────────────────

describe('ws-connection', () => {
	let originalWebSocket: typeof globalThis.WebSocket;
	let createdSockets: MockWebSocket[];

	beforeEach(() => {
		vi.useFakeTimers();
		vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
		createdSockets = [];
		originalWebSocket = globalThis.WebSocket;

		// Mock WebSocket constructor
		(globalThis as unknown as Record<string, unknown>).WebSocket = class extends MockWebSocket {
			constructor(url: string) {
				super(url);
				createdSockets.push(this);
			}
		};
		// Copy static fields
		(globalThis.WebSocket as unknown as Record<string, number>).OPEN = MockWebSocket.OPEN;
		(globalThis.WebSocket as unknown as Record<string, number>).CLOSED = MockWebSocket.CLOSED;
		(globalThis.WebSocket as unknown as Record<string, number>).CLOSING = MockWebSocket.CLOSING;
		(globalThis.WebSocket as unknown as Record<string, number>).CONNECTING = MockWebSocket.CONNECTING;
	});

	afterEach(() => {
		globalThis.WebSocket = originalWebSocket;
		vi.restoreAllMocks();
		vi.useRealTimers();
	});

	describe('connect()', () => {
		it('should create WebSocket with correct URL including device_id and token', () => {
			const config = createMockConfig({
				getAuthToken: () => 'my-auth-token',
				getDeviceId: () => 'my-device-id'
			});
			const conn = createWsConnection(config);
			conn.connect();

			expect(createdSockets).toHaveLength(1);
			expect(createdSockets[0].url).toContain('ws/chat');
			expect(createdSockets[0].url).toContain('device_id=my-device-id');
			expect(createdSockets[0].url).toContain('token=my-auth-token');

			conn.destroy();
		});

		it('should omit token from URL when auth returns null', () => {
			const config = createMockConfig({ getAuthToken: () => null });
			const conn = createWsConnection(config);
			conn.connect();

			expect(createdSockets[0].url).not.toContain('token=');

			conn.destroy();
		});

		it('should not create duplicate WebSocket if already connected', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);

			conn.connect();
			createdSockets[0].simulateOpen();

			conn.connect(); // second call — should be no-op

			expect(createdSockets).toHaveLength(1);

			conn.destroy();
		});
	});

	describe('disconnect()', () => {
		it('should set intentional flag so onDisconnected gets wasClean=true', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);

			conn.connect();
			createdSockets[0].simulateOpen();
			conn.disconnect();

			// Manually fire close since our mock close is async
			createdSockets[0].simulateClose(1000);

			expect(config.onDisconnected).toHaveBeenCalledWith(1000, '', true);

			conn.destroy();
		});

		it('should not attempt to reconnect after intentional disconnect', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);

			conn.connect();
			createdSockets[0].simulateOpen();
			conn.disconnect();

			// disconnect() calls ws.close(1000) which queues an async onclose in the mock.
			// Advance by 1ms to let the mock's setTimeout(0) fire the close event.
			vi.advanceTimersByTime(1);

			// Wait well past any reconnect delay
			vi.advanceTimersByTime(60000);

			// Should still be just 1 socket (no reconnect)
			expect(createdSockets).toHaveLength(1);

			conn.destroy();
		});
	});

	describe('send()', () => {
		it('should return true and send JSON when connected', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);

			conn.connect();
			createdSockets[0].simulateOpen();

			const result = conn.send({ type: 'query', prompt: 'hello' });

			expect(result).toBe(true);
			// startPing uses setInterval(30000) — no immediate pong, only our message
			expect(createdSockets[0].sentMessages).toHaveLength(1);
			const sentMessage = JSON.parse(createdSockets[0].sentMessages[0]);
			expect(sentMessage.type).toBe('query');

			conn.destroy();
		});

		it('should return false when not connected', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);

			const result = conn.send({ type: 'test' });

			expect(result).toBe(false);

			conn.destroy();
		});
	});

	describe('message parsing', () => {
		it('should parse and forward JSON messages to onMessage', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);

			conn.connect();
			createdSockets[0].simulateOpen();
			createdSockets[0].simulateMessage({ type: 'history', messages: [] });

			expect(config.onMessage).toHaveBeenCalledWith({ type: 'history', messages: [] });

			conn.destroy();
		});
	});

	describe('reconnection', () => {
		it('should respect MAX_RECONNECT_ATTEMPTS and call onMaxReconnectAttempts', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);

			conn.connect();
			createdSockets[0].simulateOpen();

			// Exhaust reconnect attempts
			for (let i = 0; i < 50; i++) {
				const lastSocket = createdSockets[createdSockets.length - 1];
				lastSocket.simulateClose(1006);
				vi.advanceTimersByTime(60000); // Always enough to pass any backoff
			}

			// After 50 failures, the 51st close should trigger onMaxReconnectAttempts
			const lastSocket = createdSockets[createdSockets.length - 1];
			lastSocket.simulateClose(1006);

			expect(config.onMaxReconnectAttempts).toHaveBeenCalled();

			conn.destroy();
		});

		it('should not reconnect on auth failure (code 4001)', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);

			conn.connect();
			createdSockets[0].simulateOpen();
			createdSockets[0].simulateClose(4001, 'Authentication failed');

			vi.advanceTimersByTime(60000);

			// Should not have created a second WebSocket
			expect(createdSockets).toHaveLength(1);

			conn.destroy();
		});
	});

	describe('destroy()', () => {
		it('connects again only after explicit reactivation and restores one set of listeners', () => {
			const config = createMockConfig();
			const conn = createWsConnection(config);
			conn.connect();
			const first = createdSockets[0];
			first.simulateOpen();
			conn.destroy();
			vi.advanceTimersByTime(1);
			document.dispatchEvent(new Event('visibilitychange'));
			window.dispatchEvent(new Event('online'));
			conn.connect();
			expect(createdSockets).toHaveLength(1);

			conn.activate();
			conn.activate();
			conn.connect();
			const second = createdSockets[1];
			second.simulateOpen();
			first.simulateOpen();
			expect(config.onConnected).toHaveBeenCalledTimes(2);
			first.simulateClose(1006, 'Stale close');
			expect(config.onDisconnected).not.toHaveBeenCalled();
			document.dispatchEvent(new Event('visibilitychange'));
			expect(config.onVisibilityVisible).toHaveBeenCalledOnce();
			second.simulateMessage({ type: 'ping' });
			second.simulateClose(1006, 'Network lost');
			vi.advanceTimersByTime(2_001);
			expect(createdSockets).toHaveLength(3);
			conn.destroy();
		});
	});

	describe('manual reconnect', () => {
		it('recovers after a send fails without replaying the user command', () => {
			const conn = createWsConnection(createMockConfig());
			conn.connect();
			const socket = createdSockets[0];
			socket.simulateOpen();
			vi.spyOn(socket, 'send').mockImplementation(() => { throw new Error('Transport lost'); });
			vi.spyOn(socket, 'close').mockImplementation(() => {});
			expect(conn.send({ type: 'query', prompt: 'hello' })).toBe(false);
			expect(conn.isConnected()).toBe(false);
			vi.advanceTimersByTime(2_001);
			expect(createdSockets).toHaveLength(2);
			createdSockets[1].simulateOpen();
			expect(createdSockets[1].sentMessages).toEqual([]);
			conn.destroy();
		});

		it('cancels a pending handshake and ignores resume events after intentional disconnect', () => {
			const conn = createWsConnection(createMockConfig());
			conn.connect();
			conn.disconnect();
			window.dispatchEvent(new Event('online'));
			document.dispatchEvent(new Event('visibilitychange'));
			vi.advanceTimersByTime(60_000);
			expect(createdSockets).toHaveLength(1);
			conn.destroy();
		});

		it('cancels a pending automatic retry, including before an auth refusal', () => {
			const conn = createWsConnection(createMockConfig());
			conn.connect();
			createdSockets[0].simulateClose(1006);
			conn.reconnect();
			createdSockets[1].simulateOpen();
			createdSockets[1].simulateClose(4001, 'Authentication failed');
			vi.advanceTimersByTime(60_000);
			expect(createdSockets).toHaveLength(2);
			conn.destroy();
		});

		it.each([MockWebSocket.CONNECTING, MockWebSocket.OPEN, MockWebSocket.CLOSING])(
			'replaces a stuck socket in state %s without waiting for its close event', (state) => {
				const config = createMockConfig();
				const conn = createWsConnection(config);
				conn.connect();
				const first = createdSockets[0];
				first.readyState = state;
				vi.spyOn(first, 'close').mockImplementation(() => { first.readyState = MockWebSocket.CLOSING; });
				conn.reconnect();
				expect(createdSockets).toHaveLength(2);
				createdSockets[1].simulateOpen();
				first.simulateClose(1006, 'Late close');
				expect(conn.isConnected()).toBe(true);
				expect(config.onConnected).toHaveBeenCalledOnce();
				createdSockets[1].simulateClose(1006);
				vi.advanceTimersByTime(2_001);
				expect(createdSockets).toHaveLength(3);
				conn.destroy();
			}
		);

		it('reports a manual attempt that closes before opening, then keeps retrying', () => {
			const config = createMockConfig({ onManualReconnectFailed: vi.fn() });
			const conn = createWsConnection(config);
			conn.connect();
			createdSockets[0].simulateClose(1006);
			expect(conn.reconnect()).toBe(true);
			expect(config.onManualReconnectFailed).not.toHaveBeenCalled();
			createdSockets[1].simulateClose(1006, 'Refused');
			expect(config.onManualReconnectFailed).toHaveBeenCalledExactlyOnceWith(1006, 'Refused');
			// The automatic schedule picks up again from a fresh backoff.
			vi.advanceTimersByTime(2_001);
			expect(createdSockets).toHaveLength(3);
			createdSockets[2].simulateClose(1006);
			expect(config.onManualReconnectFailed).toHaveBeenCalledOnce();
			conn.destroy();
		});

		it('reports a manual attempt refused with 4001 and stays stopped', () => {
			const config = createMockConfig({ onManualReconnectFailed: vi.fn() });
			const conn = createWsConnection(config);
			conn.reconnect();
			createdSockets[0].simulateClose(4001, 'Authentication failed');
			expect(config.onManualReconnectFailed).toHaveBeenCalledExactlyOnceWith(4001, 'Authentication failed');
			vi.advanceTimersByTime(60_000);
			expect(createdSockets).toHaveLength(1);
			// A tap after the refusal is never a no-op: it opens a new socket.
			conn.reconnect();
			expect(createdSockets).toHaveLength(2);
			conn.destroy();
		});

		it('reports a manual socket refused with 4001 after it opened (server accepts before auth)', () => {
			const config = createMockConfig({ onManualReconnectFailed: vi.fn() });
			const conn = createWsConnection(config);
			conn.reconnect();
			createdSockets[0].simulateOpen();
			createdSockets[0].simulateClose(4001, 'Authentication failed');
			expect(config.onManualReconnectFailed).toHaveBeenCalledExactlyOnceWith(4001, 'Authentication failed');
			conn.destroy();
		});

		it('does not report a 4001 after the manual socket received a message', () => {
			const config = createMockConfig({ onManualReconnectFailed: vi.fn() });
			const conn = createWsConnection(config);
			conn.reconnect();
			createdSockets[0].simulateOpen();
			createdSockets[0].simulateMessage({ type: 'ping' });
			createdSockets[0].simulateClose(4001, 'Revoked');
			expect(config.onManualReconnectFailed).not.toHaveBeenCalled();
			conn.destroy();
		});

		it('does not report a manual socket that opened and later dropped', () => {
			const config = createMockConfig({ onManualReconnectFailed: vi.fn() });
			const conn = createWsConnection(config);
			conn.reconnect();
			createdSockets[0].simulateOpen();
			expect(config.onConnected).toHaveBeenCalledOnce();
			createdSockets[0].simulateClose(1006);
			expect(config.onManualReconnectFailed).not.toHaveBeenCalled();
			conn.destroy();
		});

		it('does not report a superseded or intentionally closed manual attempt', () => {
			const config = createMockConfig({ onManualReconnectFailed: vi.fn() });
			const conn = createWsConnection(config);
			conn.reconnect();
			vi.spyOn(createdSockets[0], 'close').mockImplementation(() => {});
			conn.reconnect();
			createdSockets[0].simulateClose(1006, 'Late close');
			conn.disconnect();
			vi.advanceTimersByTime(60_000);
			expect(config.onManualReconnectFailed).not.toHaveBeenCalled();
			conn.destroy();
		});

		it('does not report automatic attempts', () => {
			const config = createMockConfig({ onManualReconnectFailed: vi.fn() });
			const conn = createWsConnection(config);
			conn.connect();
			createdSockets[0].simulateClose(1006);
			vi.advanceTimersByTime(2_001);
			createdSockets[1].simulateClose(1006);
			expect(config.onManualReconnectFailed).not.toHaveBeenCalled();
			conn.destroy();
		});
	});
});
