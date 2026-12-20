// node --test scripts/perf/stats.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { normalizePath, parseArgs as journeyArgs } from './journeys.mjs';
import { parseArgs } from './chat-journeys.mjs';
import { main as startupMain } from './startup-repeat.mjs';

test('startup rejects unsafe configuration before spawning anything', async () => {
	await assert.rejects(startupMain(['--runs', '0']), /Invalid startup flags/);
	await assert.rejects(startupMain(['--out', '/tmp/x.json', '--session', 'https://secret']), /session/);
});

test('CLI cannot accept access URLs/files and rejects invalid measurement counts', () => {
	assert.throws(() => parseArgs(['--access', 'secret']), /Unknown flag/);
	assert.throws(() => parseArgs(['--accessFile', 'file']), /Unknown flag/);
	assert.throws(() => parseArgs(['--runs', '0']), /positive integer/);
	assert.throws(() => parseArgs(['--platform', 'phone-size']), /platform must/);
	const args = parseArgs(['--journeys', 'remote', '--remote', 'remote-1,remote-2',
		'--small', 'local-1', '--runs', '1', '--out', '/tmp/result.json', '--field']);
	assert.equal(args.field, true);
	assert.equal(args.remote, 'remote-1,remote-2');
});

test('journey --platform measures only the launch cells it labels', () => {
	assert.equal(journeyArgs(['--journeys', 'launch', '--platform', 'mobile', '--runs', '3']).platform, 'mobile');
	assert.throws(() => journeyArgs(['--journeys', 'launch', '--platform', 'phone']), /platform must be desktop or mobile/);
	// The default journeys include open, which would run the desktop shell unthrottled.
	assert.throws(() => journeyArgs(['--platform', 'mobile']), /only --journeys launch; drop --journeys launch,open/);
	for (const extra of [['--probe', 'launch.mobile.cold'], ['--small', 's1'], ['--large', 'l1'], ['--other', 'o1'],
		['--viewport', '390x844'], ['--sends', '1'], ['--sendSession', 'x'], ['--probePaths', '/api/v1/x']]) {
		assert.throws(() => journeyArgs(['--journeys', 'launch', '--platform', 'mobile', ...extra]),
			new RegExp(`drop ${extra[0]}`), extra[0]);
	}
	assert.throws(() => journeyArgs(['--journeys', 'launch,open', '--platform', 'desktop', '--small', 's1']),
		/drop --journeys launch,open, --small/);
	// Without --platform nothing changes.
	assert.equal(journeyArgs(['--probe', 'launch.deeplink.cold', '--small', 's1']).probe, 'launch.deeplink.cold');
});

test('normalizePath groups ids, project git paths and hashed assets', () => {
	assert.equal(
		normalizePath('http://h:1/api/v1/sessions/0b0e3a52-1111-4222-8333-944445555666/live?since_update_id=3&include_messages=1'),
		'/api/v1/sessions/:id/live?since_update_id&include_messages'
	);
	assert.equal(normalizePath('http://h:1/api/v1/projects/ai-shuffle/git/status?session_id=x'), '/api/v1/projects/:p/git/status?session_id');
	assert.equal(normalizePath('http://h:1/_app/immutable/chunks/Abc123.js'), 'static:js');
	assert.equal(normalizePath('http://h:1/api/v1/x?token=secret&a=1'), '/api/v1/x?a');
});
