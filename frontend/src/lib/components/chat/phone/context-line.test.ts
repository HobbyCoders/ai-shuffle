import { describe, expect, it } from 'vitest';
import { composerContextLine, type ComposerContextFacts } from './context-line';

const facts = { projectName: null, branch: null, agentName: 'Dev agent', workerName: 'Local' };
const texts = (f: ComposerContextFacts) => composerContextLine(f).map((part) => part.text);

describe('composerContextLine', () => {
	it('leaves the worker to the header on a new chat', () => {
		expect(texts({ ...facts, newChat: true })).toEqual(['Dev agent', 'No project']);
		expect(texts({ ...facts, newChat: true, projectName: 'Dev sandbox', branch: 'main' }))
			.toEqual(['Dev agent', 'Dev sandbox']);
	});

	it('still names a worker on a new chat when it is not the one in the header', () => {
		expect(texts({ ...facts, newChat: true, pickedWorkerName: 'Worker B' }))
			.toEqual(['Dev agent', 'No project', 'Worker B']);
	});

	it('keeps the worker in a chat with no project, where nothing else names it', () => {
		expect(texts(facts)).toEqual(['Dev agent', 'Local']);
	});

	it('says why Send waits in the agent\'s place when one must be chosen', () => {
		expect(texts({ ...facts, agentName: null, newChat: true, agentNeeded: 'Choose an agent to send' }))
			.toEqual(['Choose an agent to send', 'No project']);
		// A chosen agent is named even if a stale reason lingers.
		expect(texts({ ...facts, newChat: true, agentNeeded: 'Choose an agent to send' }))
			.toEqual(['Dev agent', 'No project']);
	});
});
