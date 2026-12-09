import { vi } from 'vitest';

// A signed-in backend for ChatInput tests. Import it before ChatInput so no
// component request reaches a real backend.
vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
	const url = String(input);
	const data = url.includes('/auth/status')
		? { authenticated: true, has_any_credential: true, onboarding_complete: true }
		: url.includes('/commands') ? { commands: [] } : [];
	return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
}));
