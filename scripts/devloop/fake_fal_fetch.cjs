// Sends every fal.ai request of a dev-loop Node process to the fake fal server.
//
// Loaded with `node --require` by the `node` shim scripts/devloop/fake_fal.py
// writes into a dev instance's own scratch directory, never by the app. It
// fails closed: a request to any other non-loopback host is refused, so a dev
// instance started with --fake-fal cannot reach (or pay) the real fal.ai.
'use strict';

const base = process.env.DEVLOOP_FAKE_FAL_URL;
const FAL_HOST = /(^|\.)(fal\.run|fal\.ai|fal\.media)$/;
const LOOPBACK = new Set(['127.0.0.1', 'localhost', '[::1]']);

if (base) {
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (input, init) => {
    // Like the real fetch: only a Request has a url; anything else is a string.
    const url = new URL(input instanceof Request ? input.url : String(input));
    if (FAL_HOST.test(url.hostname)) {
      return realFetch(`${base}/${url.hostname}${url.pathname}${url.search}`, init);
    }
    if (url.protocol === 'data:' || LOOPBACK.has(url.hostname)) return realFetch(input, init);
    throw new Error(`devloop fake fal: refused a request to ${url.hostname}`);
  };
}
