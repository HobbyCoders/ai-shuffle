// Uploads one pass record per area that passed, all at the same time.
//
// Each record is its own artifact, because a later run finds it by name
// (scripts/ci/plan.py), and actions/upload-artifact makes one artifact per
// step: a full run spent 9 to 13 s uploading them one after another while the
// pull request waited. This starts that same action's program once per record,
// from a checkout of it. Run by actions/github-script, because GitHub gives the
// upload token to actions only, never to a `run` step.
//
// A lost record only loses a shortcut, so the step may fail (ci.yml
// continue-on-error); the failure is named so that it is not lost silently.
'use strict';
const { spawn } = require('node:child_process');

// Areas whose shard receipts the CI job checks itself: recorded only when that check passed.
const RECEIPTS = { backend: 'BACKEND_RECEIPTS', windows: 'WINDOWS_RECEIPTS' };

/** [area, artifact name] for every `pass-<area>` output of the verdict step that may be recorded. */
function records(env) {
	return Object.entries(JSON.parse(env.VERDICT || '{}'))
		.filter(([key, name]) => key.startsWith('pass-') && name)
		.map(([key, name]) => [key.slice('pass-'.length), name])
		.filter(([area]) => !(area in RECEIPTS) || env[RECEIPTS[area]] === 'success');
}

function upload(program, name, env) {
	// Only this upload's inputs: github-script's own (its script and token) are not passed on.
	const own = Object.fromEntries(Object.entries(env).filter(([key]) => !key.startsWith('INPUT_')));
	const inputs = {
		'INPUT_NAME': name, 'INPUT_PATH': 'pass.txt', 'INPUT_IF-NO-FILES-FOUND': 'error',
		'INPUT_RETENTION-DAYS': '7', 'INPUT_COMPRESSION-LEVEL': '6', 'INPUT_OVERWRITE': 'true',
		'INPUT_INCLUDE-HIDDEN-FILES': 'false',
		// Nothing reads these uploads' outputs, and they would share one file.
		'GITHUB_OUTPUT': '/dev/null'
	};
	return new Promise((resolve) => {
		const child = spawn(process.execPath, [program], { env: { ...own, ...inputs }, stdio: ['ignore', 'pipe', 'pipe'] });
		let output = '';
		child.stdout.on('data', (chunk) => { output += chunk; });
		child.stderr.on('data', (chunk) => { output += chunk; });
		child.on('error', (error) => resolve({ name, code: 1, output: String(error) }));
		child.on('close', (code) => resolve({ name, code, output }));
	});
}

module.exports = async function recordPasses({ core, env = process.env, program = '.upload-artifact/dist/upload/index.js' }) {
	const results = await Promise.all(records(env).map(([, name]) => upload(program, name, env)));
	for (const { name, code, output } of results) {
		core.info(`${code === 0 ? 'recorded' : 'NOT recorded'} ${name}`);
		if (code !== 0) core.info(output);
	}
	const lost = results.filter(({ code }) => code !== 0).map(({ name }) => name);
	if (lost.length) core.setFailed(`These areas passed but could not be recorded, so a later run repeats them: ${lost.join(', ')}`);
};
