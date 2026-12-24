/**
 * Connections settings: list states, per-row actions (toggle / test / logs /
 * delete with automation-dependency guard), create and edit payloads, and the
 * 15 s status poll.
 */
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import type { Connector, ConnectorTypeInfo } from '$lib/api/connectors';

const conn = vi.hoisted(() => ({
	getConnectors: vi.fn(),
	getConnectionDependencies: vi.fn(),
	createConnector: vi.fn(),
	updateConnector: vi.fn(),
	deleteConnector: vi.fn(),
	testConnector: vi.fn(),
	activateConnector: vi.fn(),
	deactivateConnector: vi.fn(),
	getConnectorTypes: vi.fn(),
	getConnectorEvents: vi.fn(),
	getConnectorLogs: vi.fn(),
	getConnectorSenders: vi.fn(),
	discoverDiscord: vi.fn()
}));
vi.mock('$lib/api/connectors', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/connectors')>()),
	...conn
}));
const getApiUsers = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/apiUsers', () => ({ getApiUsers }));
const apiGet = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/client', () => ({ api: { get: apiGet } }));
const listInstalls = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/installs', () => ({ listInstalls }));
const notify = vi.hoisted(() => vi.fn());
vi.mock('$lib/stores/notifications', () => ({ notify }));
const watchResources = vi.hoisted(() => vi.fn());
vi.mock('$lib/services/watch-resources', () => ({ watchResources }));
vi.mock('$lib/components/plugins/GoogleConnection.svelte', () => ({ default: () => {} }));
vi.mock('$lib/components/plugins/PlaidConnection.svelte', () => ({ default: () => {} }));
const usesSubscription = vi.hoisted(() => vi.fn(() => false));
vi.mock('$lib/constants/model-picker', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/constants/model-picker')>()),
	selectionUsesSubscription: usesSubscription
}));

import ConnectorManager from './ConnectorManager.svelte';

const connector = (over: Partial<Connector> = {}): Connector => ({
	id: 'c1', type: 'telegram', name: 'Family bot', api_user_id: 'u1', config: { bot_token: '****abcd' },
	events: ['message'], is_active: true, status: 'connected', status_message: null,
	last_connected_at: null, last_event_at: null, failure_count: 0, runner_id: null,
	created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z', ...over
});
const telegram: ConnectorTypeInfo = {
	type: 'telegram', name: 'Telegram', description: 'Chat with your agent from Telegram',
	config_fields: [{ key: 'bot_token', label: 'Bot Token', type: 'password', required: true, placeholder: '123:ABC' }],
	triggers: [], actions: [], tools: []
} as ConnectorTypeInfo;
const webhook: ConnectorTypeInfo = {
	type: 'webhook', name: 'Webhook', description: 'Send events to a URL',
	config_fields: [{ key: 'url', label: 'URL', type: 'text', required: true, placeholder: 'https://' }],
	triggers: [], actions: [], tools: []
} as ConnectorTypeInfo;
const agents = [{ id: 'a1', name: 'Helper' }, { id: 'a2', name: 'Planner' }];

beforeEach(() => {
	vi.clearAllMocks();
	conn.getConnectors.mockResolvedValue([connector()]);
	conn.getConnectorTypes.mockResolvedValue([telegram, webhook]);
	conn.getConnectorEvents.mockResolvedValue(['message', 'error']);
	conn.getConnectorLogs.mockResolvedValue([]);
	conn.getConnectionDependencies.mockResolvedValue([]);
	conn.createConnector.mockResolvedValue(connector({ id: 'c2' }));
	conn.updateConnector.mockResolvedValue(connector());
	conn.deleteConnector.mockResolvedValue(undefined);
	conn.activateConnector.mockResolvedValue(connector());
	conn.deactivateConnector.mockResolvedValue(connector({ is_active: false }));
	conn.testConnector.mockResolvedValue({ success: true, response_time_ms: 42 });
	getApiUsers.mockResolvedValue([]);
	apiGet.mockResolvedValue(agents);
	listInstalls.mockResolvedValue({ self_instance_id: 'self', installs: [] });
	usesSubscription.mockImplementation(() => false);
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

// jsdom has no Web Animations; the views fade/slide. Finish every animation at once.
const proto = Element.prototype as unknown as { animate?: unknown };
const hadAnimate = 'animate' in proto;
beforeAll(() => {
	if (hadAnimate) return;
	proto.animate = () => {
		let done: (() => void) | null = null;
		return {
			cancel() {}, finish() {}, play() {}, pause() {}, currentTime: 0, effect: null,
			get onfinish() { return done; },
			set onfinish(fn: (() => void) | null) { done = fn; if (fn) queueMicrotask(() => { if (done === fn) fn(); }); }
		};
	};
});
afterAll(() => { if (!hadAnimate) delete proto.animate; });

async function loaded() {
	render(ConnectorManager);
	await screen.findByText('Family bot');
}

describe('ConnectorManager list', () => {
	it('blocks deletion while automations still use the connection', async () => {
		conn.getConnectionDependencies.mockResolvedValue([{ id: 'x', name: 'Morning digest', is_enabled: false, uses: ['trigger', 'action'] }]);
		await loaded();
		await fireEvent.click(screen.getByRole('button', { name: 'Delete Family bot' }));
		expect(await screen.findByText('Morning digest — trigger, action (paused)')).toBeTruthy();
		const confirm = screen.getByRole('button', { name: 'Delete' }) as HTMLButtonElement;
		expect(confirm.disabled).toBe(true);
		await fireEvent.click(confirm);
		expect(conn.deleteConnector).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
		expect(screen.getByText('Family bot')).toBeTruthy();
	});

	it('blocks deletion when the dependency check fails', async () => {
		conn.getConnectionDependencies.mockRejectedValue(new Error('boom'));
		await loaded();
		await fireEvent.click(screen.getByRole('button', { name: 'Delete Family bot' }));
		expect((await screen.findByRole('alert')).textContent).toMatch('Could not check automation dependencies');
		expect((screen.getByRole('button', { name: 'Delete' }) as HTMLButtonElement).disabled).toBe(true);
	});

	it('shows the saved switch and the reason when turning an account on fails', async () => {
		conn.getConnectors.mockResolvedValueOnce([connector({ is_active: false, status: 'disconnected' })]);
		conn.getConnectors.mockResolvedValue([connector({ status: 'error' })]); // saved as on, then the start failed
		conn.activateConnector.mockRejectedValue({ detail: 'Failed to start connector: Sign in to this account again.' });
		await loaded();
		await fireEvent.click(screen.getByRole('switch', { name: 'Activate Family bot' }));
		expect((await screen.findByRole('switch', { name: 'Deactivate Family bot' })).getAttribute('aria-checked')).toBe('true');
		expect(notify).toHaveBeenCalledWith('Failed to start connector: Sign in to this account again.', { severity: 'error' });
	});

	it('deletes after confirmation and reports a failure', async () => {
		const onChanged = vi.fn();
		render(ConnectorManager, { props: { onChanged } });
		await screen.findByText('Family bot');
		await fireEvent.click(screen.getByRole('button', { name: 'Delete Family bot' }));
		await waitFor(() => expect((screen.getByRole('button', { name: 'Delete' }) as HTMLButtonElement).disabled).toBe(false));
		await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
		await waitFor(() => expect(conn.deleteConnector).toHaveBeenCalledWith('c1'));
		await waitFor(() => expect(onChanged).toHaveBeenCalledOnce()); // the page around it counts the accounts

		conn.deleteConnector.mockRejectedValue({ detail: 'in use' });
		await fireEvent.click(await screen.findByRole('button', { name: 'Delete Family bot' }));
		await waitFor(() => expect((screen.getByRole('button', { name: 'Delete' }) as HTMLButtonElement).disabled).toBe(false));
		await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
		await waitFor(() => expect(notify).toHaveBeenCalledWith('in use', { severity: 'error' }));
		expect(onChanged).toHaveBeenCalledOnce();
	});
});

describe('ConnectorManager create and edit', () => {
	it('creates a chat connector with the chosen agent and returns to the list', async () => {
		const onChanged = vi.fn();
		render(ConnectorManager, { props: { onChanged } });
		await screen.findByText('Family bot');
		await fireEvent.click(screen.getByRole('button', { name: 'Connect account' }));
		await fireEvent.click(screen.getByRole('button', { name: /Telegram/ }));
		await fireEvent.input(screen.getByLabelText(/Connector Name/), { target: { value: 'Work bot' } });
		await fireEvent.input(screen.getByLabelText(/Bot Token/), { target: { value: '123:ABC' } });
		await fireEvent.change(screen.getByLabelText(/^Agent/), { target: { value: 'a2' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Create Connector' }));

		await waitFor(() => expect(conn.createConnector).toHaveBeenCalledOnce());
		expect(conn.createConnector).toHaveBeenCalledWith({
			name: 'Work bot', type: 'telegram', config: { bot_token: '123:ABC' }, events: [], profile_ids: ['a2']
		});
		expect(onChanged).toHaveBeenCalledOnce();
		expect(await screen.findByRole('button', { name: 'Connect account' })).toBeTruthy();
	});

	it('keeps the form and shows the worker error when creation fails', async () => {
		conn.createConnector.mockRejectedValue({ detail: 'Invalid bot token' });
		await loaded();
		await fireEvent.click(screen.getByRole('button', { name: 'Connect account' }));
		await fireEvent.click(screen.getByRole('button', { name: /Webhook/ }));
		await fireEvent.input(screen.getByLabelText(/^URL/), { target: { value: 'https://hooks.example.com' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Create Connector' }));
		expect(await screen.findByText('Invalid bot token')).toBeTruthy();
		expect((screen.getByLabelText(/^URL/) as HTMLInputElement).value).toBe('https://hooks.example.com');
		// Outbound webhooks run no agent, so none was asked for.
		expect(conn.createConnector.mock.calls[0][0]).not.toHaveProperty('profile_ids');
	});

	it('updates an existing connector with its id, name, config and events', async () => {
		await loaded();
		await fireEvent.click(screen.getByRole('button', { name: 'Edit Family bot' }));
		expect(screen.getByText('Editing Family bot')).toBeTruthy();
		await fireEvent.input(screen.getByLabelText(/Connector Name/), { target: { value: 'Family chat' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Update Connector' }));
		await waitFor(() => expect(conn.updateConnector).toHaveBeenCalledWith('c1', {
			name: 'Family chat', config: { bot_token: '****abcd' }, events: ['message']
		}));
		expect(await screen.findByRole('button', { name: 'Connect account' })).toBeTruthy();
	});
});

describe('subscription sign-ins are the owner\'s own', () => {
	it('warns on a connection whose API user is set to a subscription model', async () => {
		getApiUsers.mockResolvedValue([
			{ id: 'u1', name: 'connector:telegram', is_active: true, subscription_warning: 'refused' }
		]);
		conn.getConnectors.mockResolvedValue([connector(), connector({ id: 'c2', name: 'Other bot', api_user_id: 'u2' })]);
		await loaded();
		const warnings = await screen.findAllByTestId('connector-subscription-warning');
		expect(warnings).toHaveLength(1);
		expect(warnings[0].textContent).toContain('Incoming messages are refused');
	});

	it('disables agents on a subscription in the Agent choice, with the reason', async () => {
		apiGet.mockResolvedValue([
			{ id: 'a1', name: 'Helper', config: { model: 'prov:codex:gpt-5' } },
			{ id: 'a2', name: 'Planner', config: { model: 'gpt-5', provider: 'oa' } }
		]);
		usesSubscription.mockImplementation((model?: string | null) => model === 'prov:codex:gpt-5');
		await loaded();
		await fireEvent.click(screen.getByRole('button', { name: 'Connect account' }));
		await fireEvent.click(screen.getByRole('button', { name: /Telegram/ }));
		const helper = screen.getByRole('option', { name: /Helper/ }) as HTMLOptionElement;
		const planner = screen.getByRole('option', { name: 'Planner' }) as HTMLOptionElement;
		expect(helper.disabled).toBe(true);
		expect(helper.textContent).toContain('(your subscription)');
		expect(planner.disabled).toBe(false);
		expect(screen.getByTestId('connector-agent-subscription-reason').textContent).toContain(
			"can't run for other people"
		);
	});
	it('lets a connection that knows your account save it, with recent senders to copy', async () => {
		conn.getConnectorTypes.mockResolvedValue([{ ...telegram, owner_sender: true }, webhook]);
		getApiUsers.mockResolvedValue([
			{ id: 'u1', name: 'connector:telegram', is_active: true, subscription_warning: 'refused' }
		]);
		conn.getConnectorSenders.mockResolvedValue([
			{ platform_user_id: '111', platform_user_name: 'Sam', last_seen: null }
		]);
		await loaded();
		expect((await screen.findByTestId('connector-subscription-warning')).textContent).toContain(
			'Add your own account below'
		);
		const field = screen.getByTestId('connector-owner-account');
		expect(field.textContent).toContain(
			'Your own account on this platform. Messages from it can use your subscriptions'
		);
		await fireEvent.click(screen.getByRole('button', { name: 'Recent senders' }));
		expect(conn.getConnectorSenders).toHaveBeenCalledWith('c1');
		await fireEvent.click(await screen.findByRole('button', { name: 'Sam · 111' }));
		const input = screen.getByLabelText('Your account') as HTMLInputElement;
		expect(input.value).toBe('111');
		await fireEvent.input(input, { target: { value: '111, 222 111' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
		await waitFor(() =>
			expect(conn.updateConnector).toHaveBeenCalledWith('c1', { config: { owner_sender_ids: ['111', '222'] } })
		);
	});

	it('offers no account field where the connection cannot recognise a sender', async () => {
		getApiUsers.mockResolvedValue([
			{ id: 'u1', name: 'connector:webhook', is_active: true, subscription_warning: 'refused' }
		]);
		conn.getConnectors.mockResolvedValue([connector({ type: 'webhook' })]);
		await loaded();
		expect((await screen.findByTestId('connector-subscription-warning')).textContent).not.toContain(
			'Add your own account'
		);
		expect(screen.queryByTestId('connector-owner-account')).toBeNull();
	});

	it('allows a subscription agent where only your own messages will use it', async () => {
		conn.getConnectorTypes.mockResolvedValue([{ ...telegram, owner_sender: true }, webhook]);
		apiGet.mockResolvedValue([{ id: 'a1', name: 'Helper', config: { model: 'prov:codex:gpt-5' } }]);
		usesSubscription.mockImplementation((model?: string | null) => model === 'prov:codex:gpt-5');
		await loaded();
		await fireEvent.click(screen.getByRole('button', { name: 'Connect account' }));
		await fireEvent.click(screen.getByRole('button', { name: /Telegram/ }));
		const helper = screen.getByRole('option', { name: /Helper/ }) as HTMLOptionElement;
		expect(helper.disabled).toBe(false);
		expect(helper.textContent).toContain('your messages only');
		expect(screen.getByTestId('connector-agent-subscription-reason').textContent).toContain(
			'answers only your own account'
		);
	});
});
