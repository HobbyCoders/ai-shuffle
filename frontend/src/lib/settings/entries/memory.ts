/**
 * Memory: everything agents remember between chats (what you said, what an
 * agent saved and what was learned from your corrections), how learning runs,
 * and the worker's own health check (the Memory health item, formerly on System).
 *
 * Only the page and its fixed rows are searchable. Memory text can be
 * sensitive, so it never enters the Settings search index (no
 * `searchSource` here).
 */
import type { SettingEntry } from '../types';

/** The list item that holds the health check. */
export const MEMORY_HEALTH_ITEM = 'health';
/** The list item that holds the learning switch, its limit and recent passes. */
export const LEARNING_ITEM = 'learning';
/** The list item that shows the guidance the app ships. */
export const GUIDANCE_ITEM = 'guidance';

const LEARNING = { category: 'memory', section: 'Setup', item: LEARNING_ITEM } as const;

export const entries: SettingEntry[] = [
	{
		id: 'memory.list',
		category: 'memory',
		section: 'Memory',
		label: 'Memory',
		keywords: ['memories', 'remember', 'recall', 'forget', 'saved facts', 'long-term memory', 'edit memory', 'delete memory', 'learned behaviour', 'learned behavior', 'behaviour rules', 'corrections', 'how agents work']
	},
	{
		...LEARNING,
		id: 'memory.learning',
		label: 'Learn from chats',
		keywords: ['learner on', 'learner off', 'disable learner', 'turn off learning', 'stop learning', 'save tokens', 'frustration'],
		default: true
	},
	{
		...LEARNING,
		id: 'memory.learningCalls',
		label: 'Daily learning calls',
		hint: '0 picks a limit for your provider',
		keywords: ['learner budget', 'learning cost', 'daily calls', 'token budget', 'learner limit'],
		default: 0
	},
	{
		id: 'memory.health',
		category: 'memory',
		section: 'Latest check',
		item: MEMORY_HEALTH_ITEM,
		label: 'Memory health',
		hint: 'Checks itself every hour',
		help: 'This worker checks saved facts every hour without using a model. It can move unused or duplicate facts into an archive that Recall can search. Older facts may later be permanently deleted when that archive fills or they expire; Recall cannot find deleted facts. Facts you asked to keep are excluded from automatic archive cleanup. There is no retention setting yet.',
		keywords: ['long-term memory', 'saved facts', 'remember', 'recall', 'learner', 'duplicates', 'prune', 'archive']
	}
];
