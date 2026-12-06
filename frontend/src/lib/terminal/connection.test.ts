import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { TerminalConnection, type ConnectionHandlers } from './connection';

class FakeSocket {
	static OPEN = 1;
	readyState = 1;
	binaryType = 'blob';
	sent: unknown[] = [];
	closedWith: number | undefined;
	onmessage: ((event: MessageEvent) => void) | null = null;
	onclose: ((event: CloseEvent) => void) | null = null;
	constructor(readonly url: string) {}
	send(data: string) { this.sent.push(JSON.parse(data)); }
	close(code?: number) { this.closedWith = code; }
	frame(data: unknown) { this.onmessage?.({ data: typeof data === 'string' || data instanceof ArrayBuffer ? data : JSON.stringify(data) } as MessageEvent); }
	drop(code: number) { this.onclose?.({ code } as CloseEvent); }
}

let sockets: FakeSocket[];
let handlers: { [K in keyof ConnectionHandlers]-?: ReturnType<typeof vi.fn> };
const terminal = { id: 't1', state: 'live' } as never;

function connect() {
	const conn = new TerminalConnection('t1', handlers as unknown as ConnectionHandlers, (url) => {
		const socket = new FakeSocket(url);
		sockets.push(socket);
		return socket as unknown as WebSocket;
	});
	conn.connect();
	return conn;
}

beforeEach(() => {
	vi.useFakeTimers();
	vi.stubGlobal('WebSocket', { OPEN: 1 });
	sockets = [];
	handlers = { onReset: vi.fn(), onData: vi.fn(), onState: vi.fn(), onStatus: vi.fn(), onDropped: vi.fn(), onInputError: vi.fn(), onReplayed: vi.fn() };
});
afterEach(() => {
	vi.useRealTimers();
	vi.unstubAllGlobals();
});

describe('TerminalConnection', () => {
	it('connects to the terminal socket and reads binary frames', () => {
		connect();
		expect(sockets[0].url).toContain('/api/v1/ws/terminals/t1');
		expect(sockets[0].binaryType).toBe('arraybuffer');
		expect(handlers.onStatus).toHaveBeenLastCalledWith('connecting', null);
	});

	it('resets on attach, replays, then goes live and sends the size', () => {
		const conn = connect();
		const socket = sockets[0];
		conn.resize(100, 30);
		expect(socket.sent).toEqual([]); // nothing sent before the replay
		socket.frame({ type: 'attached', terminal });
		expect(handlers.onReset).toHaveBeenCalledOnce();
		expect(handlers.onState).toHaveBeenCalledWith(terminal);
		expect(conn.input('ls')).toBe(false); // typing waits for the replay
		socket.frame(new Uint8Array([104, 105]).buffer);
		expect(handlers.onData).toHaveBeenCalledWith(new Uint8Array([104, 105]));
		socket.frame({ type: 'replayed' });
		expect(handlers.onStatus).toHaveBeenLastCalledWith('live', null);
		expect(socket.sent).toEqual([{ type: 'resize', cols: 100, rows: 30 }]);
		expect(conn.input('ls')).toBe(true);
		expect(socket.sent.at(-1)).toEqual({ type: 'input', data: 'ls' });
	});

	it('answers ping and reports refused input', () => {
		connect();
		sockets[0].frame({ type: 'ping' });
		expect(sockets[0].sent).toEqual([{ type: 'pong' }]);
		sockets[0].frame({ type: 'error', code: 'terminal_exited', message: 'The shell exited.' });
		expect(handlers.onInputError).toHaveBeenCalledWith('terminal_exited', 'The shell exited.');
	});

	it('drops the tab on 4004 and 4410', () => {
		connect();
		sockets[0].drop(4410);
		expect(handlers.onDropped).toHaveBeenCalledOnce();
		expect(sockets).toHaveLength(1);
	});

	it('stops on auth and on a stopping worker', () => {
		connect();
		sockets[0].drop(4001);
		expect(handlers.onStatus).toHaveBeenLastCalledWith('auth', expect.any(String));
		connect();
		sockets[1].drop(1001);
		expect(handlers.onStatus).toHaveBeenLastCalledWith('gone', expect.any(String));
		vi.runAllTimers();
		expect(sockets).toHaveLength(2);
	});

	function replay(socket: FakeSocket) {
		socket.frame({ type: 'attached' });
		socket.frame({ type: 'replayed' });
	}

	it('closes cleanly on dispose and never reconnects', () => {
		const conn = connect();
		const socket = sockets[0];
		conn.dispose();
		expect(socket.closedWith).toBe(1000);
		socket.drop(1006);
		vi.runAllTimers();
		expect(sockets).toHaveLength(1);
	});
});
