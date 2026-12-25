/**
 * The Vite config of `npm run build:cached`: the app's own vite.config.js (web
 * or mobile, whichever folder Vite runs in) plus the Svelte compile cache.
 * Releases and CI never load this file (docs/internal/dev-loop.md).
 */
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { compileCache } from './scripts/compile-cache.mjs';

const { default: config } = await import(pathToFileURL(resolve('vite.config.js')).href);

export default { ...config, plugins: [...config.plugins, compileCache()] };
