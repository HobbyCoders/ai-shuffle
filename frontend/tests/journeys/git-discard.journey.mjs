// Journey: discarding a new entry in Review changes never deletes another
// checkout (#2437).
//
// Git lists a new folder as one entry, whatever else is inside it, and lists a
// checkout nested in an ordinary folder as an entry of its own. Discarding
// either deleted those checkouts, unsaved work included.
//
// Cases:
//   other-checkouts  the Dev other project holds a new project skill beside an
//                    ignored chat checkout, and a linked worktree in an
//                    ordinary folder. Discarding `.fluid/` removes the skill
//                    only; discarding `experiment/` is refused in the panel.
//
//   node tests/journeys/git-discard.journey.mjs [--list]
import { appendFileSync, existsSync, mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { runJourney } from './runner.mjs';
import { expect, openNewChat, scriptTag, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { PROJECT_NAME, git, repoPaths, restoreRepo } from './lib/git-repo.mjs';

const CHECKOUTS = ['.fluid/worktrees/journey-child', 'experiment'];
const SKILL = '.fluid/skills/journey-demo/SKILL.md';

function put(path, content) {
	mkdirSync(dirname(path), { recursive: true });
	writeFileSync(path, content);
}

/** Remove what a run of this journey added, then the seed's state again. */
function restore(status) {
	const { repo } = repoPaths(status);
	for (const rel of CHECKOUTS) {
		if (existsSync(join(repo, rel, '.git'))) git(repo, 'worktree', 'remove', '--force', rel);
	}
	git(repo, 'worktree', 'prune');
	restoreRepo(status);
}

runJourney({
	name: 'git-discard',
	cases: [
		{
			name: 'other-checkouts',
			throttles: ['fast'],
			setup: async (ctx) => {
				const { page, status, variant } = ctx;
				restore(status);
				const { repo } = repoPaths(status);
				appendFileSync(join(repo, '.git/info/exclude'), '\n.fluid/worktrees/\n');
				for (const rel of CHECKOUTS) {
					git(repo, 'worktree', 'add', '-q', '--detach', rel);
					put(join(repo, rel, 'unsaved.txt'), 'unsaved work\n');
				}
				put(join(repo, SKILL), 'demo\n');
				// The panel lists each file of a new folder, but falls back to Git's
				// own single `.fluid/` entry when that listing fails or times out.
				await page.route(/\/git\/changed-files/, async (route) => {
					const response = await route.fetch();
					const body = await response.json();
					const inFluid = (f) => f.file.startsWith('.fluid/');
					const folder = body.files?.find(inFluid);
					if (folder) body.files = [{ ...folder, file: '.fluid/' }, ...body.files.filter((f) => !inFluid(f))];
					await route.fulfill({ response, json: body });
				});
				await openNewChat(ctx, { project: PROJECT_NAME });
				await typeAndSend(page, `${scriptTag(variant, 'default')} git discard ${uniq()}`);
				await waitTurnSettled(page, { messagesAtLeast: 2, hold: 800 });
				await page.getByRole('button', { name: /^Git actions/ }).click();
				await page.getByRole('dialog', { name: 'Git actions' })
					.getByRole('button', { name: /^(Review all|See changes)/ }).click();
				ctx.review = page.getByRole('dialog', { name: 'Review changes' });
				await ctx.review.getByRole('button', { name: /experiment\/ \(untracked\)$/ }).waitFor({ timeout: 30_000 });
				await page.waitForTimeout(800);
			},
			act: async ({ page, mark, review, status, log }) => {
				const { repo } = repoPaths(status);
				const work = (rel) => existsSync(join(repo, rel, 'unsaved.txt'));
				const row = (entry) => review.getByRole('button', { name: new RegExp(`(Collapse|Expand) ${entry.replaceAll('.', '\\.')} \\(untracked\\)$`) });
				const asked = [];
				const discard = async (entry) => {
					await mark(`discard ${entry}`);
					await row(entry).click();
					await review.getByRole('button', { name: 'Decline' }).click();
					asked.push(await page.getByText(/^Discard all changes to /).innerText({ timeout: 5000 }));
					await page.getByRole('button', { name: 'Discard', exact: true }).click();
				};
				try {
					await discard('.fluid/');
					await row('.fluid/').waitFor({ state: 'detached', timeout: 20_000 });
					expect(!existsSync(join(repo, SKILL)), 'the new skill is discarded');
					expect(work(CHECKOUTS[0]), "the chat's checkout under .fluid/worktrees keeps its unsaved file");

					await discard('experiment/');
					await review.getByRole('alert').getByText(/experiment is a separate Git checkout/).waitFor({ timeout: 20_000 });
					expect(work(CHECKOUTS[1]), 'the checkout in an ordinary folder keeps its unsaved file');
					expect(await row('experiment/').isVisible(), 'the kept checkout is still listed');
					expect(asked[0].includes('.fluid/?') && asked[1].includes('experiment/?'), `each question names its folder (${asked.join(' | ')})`);
				} finally {
					// The panel reads the list on a timer: no answer of ours may outlive the page.
					await page.unrouteAll({ behavior: 'ignoreErrors' });
					log(`on disk after: skill=${existsSync(join(repo, SKILL))} ${CHECKOUTS.map((rel) => `${rel}=${work(rel)}`).join(' ')}`);
					try { restore(status); } catch (error) { log(`restore failed: ${error.message}`); }
				}
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
