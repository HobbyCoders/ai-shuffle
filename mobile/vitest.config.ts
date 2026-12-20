import { defineConfig } from 'vitest/config';
import { svelte } from '@sveltejs/vite-plugin-svelte';
import { fileURLToPath } from 'node:url';
import { appVersion } from '../frontend/app-version.js';
import { svelteOptions } from '../frontend/svelte-options.js';
import { lucideIcons } from '../frontend/scripts/vitest-lucide-icons.js';

// Tests here exercise the mobile shell: same build flag as `vite build`.
process.env.VITE_SHUFFLE_SHELL = 'mobile';

const lib = fileURLToPath(new URL('../frontend/src/lib', import.meta.url));
const stubs = fileURLToPath(new URL('../frontend/src/lib/test-stubs', import.meta.url));

// Same list as ../frontend/vitest.config.ts: a change to any of these runs
// every test, including in CI's changed-only PR runs.
const FULL_RUN_TRIGGERS = [
	'**/package.json/**',
	'**/{vitest,vite}.config.*/**',
	'**/package-lock.json',
	'**/svelte-options.js',
	'**/tsconfig.json',
	'**/app-version.js',
	'**/src/lib/test-stubs/**',
	'**/scripts/vitest-changed.mjs',
	'**/scripts/vitest-lucide-icons.js',
	'**/.github/workflows/ci-frontend.yml'
];

export default defineConfig({
	cacheDir: '.svelte-kit/vitest-cache',
	// SvelteKit 3 has no svelte.config.js for the plugin to find: pass the options.
	// Each test file loads only the lucide icons it names (see the plugin).
	plugins: [lucideIcons(), svelte({ ...svelteOptions, hot: !process.env.VITEST })],
	define: {
		__APP_VERSION__: JSON.stringify(appVersion)
	},
	test: {
		globals: true,
		environment: 'jsdom',
		include: ['src/**/*.{test,spec}.{js,ts}'],
		exclude: ['node_modules', 'build', '.svelte-kit'],
		forceRerunTriggers: FULL_RUN_TRIGGERS,
		// Mirrors ../frontend/vitest.config.ts: `$lib` is the shared library and
		// the SvelteKit virtual modules are stubbed.
		alias: [
			{ find: /^\$lib\/(.*)$/, replacement: `${lib}/$1` },
			{ find: /^\$lib$/, replacement: lib },
			{ find: /^\$app\/env$/, replacement: `${stubs}/app-env.ts` },
			{ find: /^\$app\/navigation$/, replacement: `${stubs}/app-navigation.ts` },
			{ find: /^\$app\/state$/, replacement: `${stubs}/app-state.svelte.ts` }
		]
	},
	// Shared components and their assets load from ../frontend;
	// mirrors server.fs.allow in vite.config.js.
	server: {
		fs: { allow: ['..'] }
	},
	resolve: {
		conditions: ['browser']
	}
});
