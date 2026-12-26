<script lang="ts">
	import { tick, untrack } from 'svelte';
	import { ArrowUpRight, Check, SkipForward } from 'lucide-svelte';
	import ModelPickerPanel from '$lib/components/settings/ModelPickerPanel.svelte';
	import { buildModelPickerCatalog } from '$lib/constants/model-picker';
	import { getModelLabel } from '$lib/constants/models';

	export interface QuestionOption { label: string; description: string; }
	export interface Question {
		question: string; header: string; options: QuestionOption[]; multiSelect: boolean;
		/** Answer with this picker instead of options; 'model' answers a model id (#1827). */
		picker?: 'model';
	}
	export interface UserQuestionData {
		request_id: string;
		tool_use_id: string;
		questions: Question[];
		nonblocking?: boolean;
	}
	export interface QuestionResponse {
		request_id: string;
		tool_use_id: string;
		answers: Record<string, string | string[]>;
		dismissed?: boolean;
		skipped?: string[];
	}
	/** Everything typed, picked or skipped so far, for a host that unmounts the form. */
	export interface QuestionDraft {
		active: number;
		selections: Record<number, string[]>;
		written: Record<number, string>;
		skipped: Record<number, boolean>;
	}
	interface Props {
		data: UserQuestionData;
		onRespond?: (detail: QuestionResponse) => void;
		disabled?: boolean;
		/**
		 * A host that unmounts the form while an answer is on its way (the phone
		 * prompt dock, #899) hands the draft back here and keeps it from
		 * `onDraft`. Hosts that keep the form mounted need neither.
		 */
		draft?: QuestionDraft;
		onDraft?: (requestId: string, draft: QuestionDraft) => void;
		/** Phone layout: finger-sized controls, with Skip and Send pinned in view. */
		touch?: boolean;
	}
	let { data, onRespond, disabled = false, draft, onDraft, touch = false }: Props = $props();
	const id = $props.id();
	let active = $state(0);
	let selections = $state<Record<number, string[]>>({});
	let written = $state<Record<number, string>>({});
	let skipped = $state<Record<number, boolean>>({});
	let requestId = $state<string | null>(null);
	let form: HTMLFormElement | undefined = $state();
	// Arrow keys walk a radio group and fire `change` on every step: that moves
	// the choice, not the tray. A click or Space picks and moves on.
	let arrowStep = false;
	// Clicking the option that is already chosen (picked with the arrows) fires
	// no `change`, so the click itself moves on; this remembers it was chosen.
	let pressedChosen = false;
	// A pick just opened this question: the second click of a double-click
	// belongs to the previous one and must not answer this one unseen.
	let justMoved = false;

	// Hydration can replace an object without replacing the question. Keep drafts.
	$effect(() => {
		if (requestId === data.request_id) return;
		requestId = data.request_id;
		const saved = untrack(() => draft);
		active = saved?.active ?? 0;
		selections = saved ? structuredClone(saved.selections) : {};
		written = saved ? { ...saved.written } : {};
		skipped = saved ? { ...saved.skipped } : {};
	});
	// Report every change, keyed by the request it belongs to.
	$effect(() => {
		if (!onDraft || !requestId) return;
		const key = requestId;
		const snapshot = $state.snapshot({ active, selections, written, skipped });
		untrack(() => onDraft(key, snapshot));
	});
	const questions = $derived(data.questions ?? []);
	const current = $derived(questions[active]);
	const canSubmit = $derived(questions.length > 0 && questions.every((_, i) => skipped[i] || answer(i)));
	// A model question lists the owner's own models: every model this install can run.
	const picksModel = $derived(current?.picker === 'model');
	const catalog = $derived(picksModel ? buildModelPickerCatalog({}) : null);
	const pickedModel = $derived(picksModel ? (selections[active] ?? [])[0] ?? '' : '');

	function answer(index: number): string {
		return written[index]?.trim() || (selections[index] ?? []).join(', ');
	}
	function select(index: number, label: string, advance = true) {
		// The most recent input is the answer; never show two competing sources.
		written[index] = '';
		skipped[index] = false;
		const values = selections[index] ?? [];
		if (questions[index].multiSelect) {
			selections[index] = values.includes(label) ? values.filter(value => value !== label) : [...values, label];
			return;
		}
		selections[index] = [label];
		// One choice answers the question: move on to the next open one. The last
		// one stays put so the answers can be checked before they are sent.
		if (advance && index === active) {
			const next = nextOpen(index);
			if (next === -1) return;
			active = next;
			justMoved = true;
			// The picked radio goes with its question; keep focus in the tray.
			void tick().then(() => form?.querySelector<HTMLElement>('fieldset input, textarea')?.focus());
		}
	}
	function guardDoubleClick(event: MouseEvent) {
		if (justMoved && event.detail > 1) event.preventDefault();
		else justMoved = false;
	}
	// After choosing with the arrows, Space on the chosen option moves on (it
	// fires no `change` of its own once the radio is already checked).
	function radioKey(event: KeyboardEvent & { currentTarget: HTMLInputElement }, label: string) {
		if (event.key.startsWith('Arrow')) arrowStep = true;
		else if (event.key === ' ' && event.currentTarget.checked) {
			event.preventDefault();
			select(active, label);
		}
	}
	/** The first unanswered, unskipped question after `from`, wrapping round; -1 when none. */
	function nextOpen(from: number): number {
		for (let step = 1; step < questions.length; step++) {
			const i = (from + step) % questions.length;
			if (!skipped[i] && !answer(i)) return i;
		}
		return -1;
	}
	function writeAnswer(index: number, value: string) {
		written[index] = value;
		selections[index] = [];
		skipped[index] = false;
	}
	// Skipping moves on: to the next open question, or, when none is left, it
	// sends the request so the tray closes instead of waiting for another click.
	function toggleSkip() {
		if (skipped[active]) { skipped[active] = false; return; }
		skipped[active] = true;
		selections[active] = [];
		written[active] = '';
		const next = questions.findIndex((_, i) => !skipped[i] && !answer(i));
		if (next === -1) send();
		else active = next;
	}
	function pickModel(value: string) {
		selections[active] = value ? [value] : [];
		written[active] = '';
		skipped[active] = false;
	}
	function dismiss() {
		if (disabled) return;
		onRespond?.({ request_id: data.request_id, tool_use_id: data.tool_use_id, answers: {}, dismissed: true });
	}
	function submit(event: SubmitEvent) {
		event.preventDefault();
		send();
	}
	function send() {
		if (disabled || !canSubmit) return;
		const answers: Record<string, string> = {};
		const skippedKeys: string[] = [];
		questions.forEach((q, i) => {
			const key = q.question || q.header || `question_${i}`;
			if (skipped[i]) skippedKeys.push(key);
			else answers[key] = answer(i);
		});
		// Report the final state now: sending can unmount this form in the same
		// tick (the phone dock hides a sent question), before the effect above runs.
		if (onDraft && requestId) onDraft(requestId, $state.snapshot({ active, selections, written, skipped }));
		onRespond?.({ request_id: data.request_id, tool_use_id: data.tool_use_id, answers, skipped: skippedKeys });
	}
</script>

{#snippet sendButton()}
	<button class="submit-btn" type="submit" disabled={disabled || !canSubmit}>
		{questions.length > 1 ? 'Send answers' : 'Send answer'}<ArrowUpRight size={touch ? 16 : 14} />
	</button>
{/snippet}
{#snippet skipButton()}
	<button type="button" class="skip" aria-pressed={Boolean(skipped[active])} onclick={toggleSkip} {disabled}>
		<SkipForward size={touch ? 15 : 12} />{skipped[active] ? 'Skipped — undo' : 'Skip this question'}
	</button>
{/snippet}

<form bind:this={form} class="question-form" class:touch onsubmit={submit} aria-label="Answer questions">
	{#if questions.length > 1}
		<div class="question-tabs" role="group" aria-label="Questions in this request">
			{#each questions as question, index}
				<button type="button" class:chosen={active === index} aria-pressed={active === index} onclick={() => active = index}>
					<span>{question.header || `Question ${index + 1}`}</span>
					{#if skipped[index] || answer(index)}<Check size={12} aria-label="Answer ready" />{/if}
				</button>
			{/each}
		</div>
	{/if}
	{#if current}
		<h3 id={`${id}-question`}>{current.question}</h3>
		{#if picksModel && catalog}
			<p class="picker-hint">Saved as the subagent default for every agent without a model of its own. You can change it later on the Agents page.</p>
			{#if catalog.options.length}
				<div class="model-panel" role="group" aria-labelledby={`${id}-question`}>
					<ModelPickerPanel groups={catalog.groups} options={catalog.options} value={pickedModel}
						onSelect={pickModel} ariaLabel="Subagent model" />
				</div>
			{:else}
				<p class="picker-empty">No models are available yet. Connect a provider in Settings, then delegate again.</p>
			{/if}
			<div class="picker-actions">
				<span class="picked" aria-live="polite">
					{#if pickedModel}Subagents will run on <strong>{getModelLabel(pickedModel)}</strong>{:else}Choose a model above{/if}
				</span>
				<button type="button" class="not-now" onclick={dismiss} {disabled}>Not now</button>
				<button class="submit-btn picker-submit" type="submit" disabled={disabled || !pickedModel}>
					Use this model<ArrowUpRight size={14} />
				</button>
			</div>
		{:else}
		{#if current.multiSelect}<p class="selection-hint">Choose one or more.</p>{/if}
		<!-- Fresh inputs per question: a reused radio keeps the browser's own
		     checked state from the click that moved on, and clicking it again
		     fires no `change`. -->
		{#key active}
		<fieldset aria-labelledby={`${id}-question`}>
			<legend class="sr-only">{current.multiSelect ? 'Select all that apply' : 'Choose one answer'}</legend>
			<div class="choices">
				{#each current.options ?? [] as option}
					<label class:selected={(selections[active] ?? []).includes(option.label)} onclickcapture={guardDoubleClick}
						onpointerdown={() => { pressedChosen = !current.multiSelect && (selections[active] ?? []).includes(option.label); }}>
						{#if current.multiSelect}
							<input type="checkbox" checked={(selections[active] ?? []).includes(option.label)} onchange={() => select(active, option.label)} {disabled} />
						{:else}
							<input type="radio" name={`${id}-${active}`} checked={(selections[active] ?? []).includes(option.label)} onchange={() => { pressedChosen = false; select(active, option.label, !arrowStep); }}
								onclick={() => { if (pressedChosen && !arrowStep) select(active, option.label); pressedChosen = false; }}
								onkeydown={(event) => radioKey(event, option.label)}
								onkeyup={() => { arrowStep = false; }} {disabled} />
						{/if}
						<span>{option.label}{#if option.description}<small>{option.description}</small>{/if}</span>
					</label>
				{/each}
			</div>
		</fieldset>
		{/key}
		<div class="answer-row">
			<div class="written-answer">
				<label for={`${id}-written`}>{current.options?.length ? 'Or write your own answer' : 'Your answer'}</label>
				<textarea id={`${id}-written`} rows="1" value={written[active] ?? ''} {disabled}
					oninput={(event) => writeAnswer(active, event.currentTarget.value)}
					placeholder="Your answer…"></textarea>
			</div>
			{#if !touch}{@render sendButton()}{/if}
		</div>
		{#if touch}
			{#if questions.length > 1}<p class="touch-hint">{canSubmit ? 'Ready to send.' : 'Answer or skip each question before sending.'}</p>{/if}
			<div class="touch-actions" role="group" aria-label="Answer actions">
				{@render skipButton()}
				{@render sendButton()}
			</div>
		{:else}
			<div class="question-footer">
				<span>{written[active]?.trim() && current.options?.length ? 'Your written answer will be sent.' : questions.length > 1 ? 'Answer or skip each question before sending.' : 'You can keep using the chat.'}</span>
				{@render skipButton()}
			</div>
		{/if}
		{/if}
	{/if}
</form>

<style>
	.question-form { padding: 0.75rem; color: var(--foreground); }
	h3 { margin: 0 0 0.75rem; font-size: var(--fs-body); line-height: 1.5; font-weight: 600; overflow-wrap: anywhere; }
	fieldset { border: 0; padding: 0; margin: 0; min-width: 0; }
	.choices { display: flex; flex-wrap: wrap; gap: 0.5rem; }
	.choices label { display: flex; flex: 1 1 9rem; align-items: flex-start; gap: 0.5rem; padding: 0.625rem; border: 1px solid var(--border); border-radius: calc(var(--radius, 10px) - 4px); font-size: var(--fs-body); line-height: 1.4; cursor: pointer; min-width: 0; }
	.choices label:hover { background: var(--muted); }
	.choices label.selected { border-color: var(--border-strong); background: var(--muted); }
	.choices input { margin: 2px 0 0; accent-color: var(--foreground); flex-shrink: 0; }
	.choices span { overflow-wrap: anywhere; }
	.choices small { display: block; color: var(--muted-foreground); margin-top: 3px; font-size: var(--fs-small); }
	.answer-row { display: flex; align-items: flex-end; gap: 0.625rem; margin-top: 0.75rem; }
	.written-answer { flex: 1; min-width: 0; }
	.written-answer label { display: block; font-size: var(--fs-label); color: var(--muted-foreground); margin-bottom: 5px; }
	textarea { display: block; width: 100%; min-height: 34px; max-height: 7rem; resize: vertical; padding: 7px 9px; border: 1px solid var(--border); border-radius: calc(var(--radius, 10px) - 4px); background: var(--background); color: var(--foreground); font: inherit; font-size: var(--fs-body); line-height: 1.5; }
	textarea::placeholder { color: var(--muted-foreground); }
	button { font: inherit; cursor: pointer; }
	.submit-btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-height: 34px; padding: 7px 10px; border: 1px solid var(--border-strong); border-radius: calc(var(--radius, 10px) - 4px); background: var(--foreground); color: var(--background); font-size: var(--fs-small); white-space: nowrap; }
	button:disabled { opacity: 0.45; cursor: not-allowed; }
	.question-footer { display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; margin-top: 0.625rem; font-size: var(--fs-label); color: var(--muted-foreground); }
	.skip { display: inline-flex; align-items: center; gap: 4px; padding: 3px 0; flex-shrink: 0; background: none; color: var(--muted-foreground); border: 0; font-size: var(--fs-label); }
	.skip:hover { color: var(--foreground); }
	.selection-hint { color: var(--muted-foreground); font-size: var(--fs-label); margin: -0.375rem 0 0.625rem; }
	.question-tabs { display: flex; gap: 0.375rem; flex-wrap: wrap; margin-bottom: 0.75rem; }
	.question-tabs button { display: inline-flex; align-items: center; gap: 5px; border: 1px solid transparent; border-radius: 4px; background: none; color: var(--muted-foreground); font-size: var(--fs-label); padding: 4px 7px; }
	.question-tabs button.chosen { color: var(--foreground); background: var(--muted); border-color: var(--border); }
	button:focus-visible, input:focus-visible, textarea:focus-visible { outline: 2px solid var(--ring, var(--foreground)); outline-offset: 2px; }
	.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0; }
	.picker-hint { margin: -0.375rem 0 0.625rem; color: var(--muted-foreground); font-size: 0.6875rem; line-height: 1.45; }
	.picker-empty { margin: 0; padding: 0.75rem; border: 1px dashed var(--border); border-radius: calc(var(--radius, 10px) - 4px); color: var(--muted-foreground); font-size: 0.75rem; }
	/* A fixed-height panel: picking a model never moves the buttons below it. */
	.model-panel { --mpp-width: 100%; --mpp-height: clamp(150px, 24dvh, 216px); border: 1px solid var(--border); border-radius: calc(var(--radius, 10px) - 4px); overflow: hidden; background: var(--popover, var(--background)); }
	/* Pinned to the bottom of the tray's scroll box: the answer buttons stay
	   in view on a short screen while the list scrolls above them. */
	.picker-actions { position: sticky; bottom: 0; z-index: 1; display: flex; align-items: center; gap: 0.5rem; margin: 0.625rem 0 -0.75rem; padding: 0.5rem 0 0.75rem; background: var(--q-surface, var(--card)); }
	.picked { flex: 1; min-width: 0; font-size: 0.6875rem; color: var(--muted-foreground); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	.picked strong { color: var(--foreground); font-weight: 600; }
	.not-now { min-height: 44px; padding: 0 0.875rem; border: 1px solid var(--border); border-radius: calc(var(--radius, 10px) - 4px); background: none; color: var(--foreground); font-size: 0.75rem; flex-shrink: 0; }
	.not-now:hover:not(:disabled) { background: var(--muted); }
	.picker-submit { min-height: 44px; padding: 0 0.875rem; font-size: 0.75rem; flex-shrink: 0; }
	@media (max-width: 480px) {
		.picker-actions { flex-wrap: wrap; }
		.picked { flex-basis: 100%; }
		.not-now, .picker-submit { flex: 1 1 0; }
	}
	@media (max-width: 480px) { .choices label { flex-basis: 100%; } .question-footer { align-items: flex-start; } }

	/* The desktop tray: the question large, its answers as plain rows. */
	.question-form:not(.touch) { padding: 0 1.25rem 1rem; }
	.question-form:not(.touch) h3 { font-size: 1.3rem; line-height: 1.3; letter-spacing: -0.015em; }
	.question-form:not(.touch) .choices { flex-direction: column; gap: 2px; margin: 0 -0.75rem; }
	.question-form:not(.touch) .choices label { flex: none; min-height: 44px; padding: 0.625rem 0.75rem; border: 0; border-radius: var(--radius, 10px); font-size: 0.9375rem; }
	.question-form:not(.touch) .choices label:hover { background: var(--hover-overlay); }
	.question-form:not(.touch) .choices label.selected { background: var(--muted); }
	.question-form:not(.touch) .choices input { margin-top: 3px; }
	.question-form:not(.touch) textarea { min-height: 44px; padding: 0.625rem 0.75rem; border-color: transparent; border-radius: var(--radius, 10px); background: var(--muted); }
	.question-form:not(.touch) .submit-btn { min-height: 44px; padding: 0 1rem; border: 0; border-radius: calc(var(--radius-composer) * 0.7); background: var(--action); color: var(--action-foreground); font-size: 0.9375rem; font-weight: 600; }
	.question-form:not(.touch) .skip { min-height: 32px; font-size: 0.8125rem; }

	/* The phone's prompt dock: the dock already insets its content, so the form
	   adds none, and every control is big enough for a thumb. */
	.touch { padding: 0; }
	.touch h3 { margin-bottom: 0.625rem; font-size: 0.90625rem; line-height: 1.4; }
	.touch .question-tabs { gap: 0.375rem; margin-bottom: 0.5rem; }
	.touch .question-tabs button { min-height: 44px; padding: 0 0.75rem; border-radius: calc(var(--radius, 10px) - 4px); font-size: 0.8125rem; }
	.touch .selection-hint, .touch .picker-hint { margin: -0.25rem 0 0.625rem; font-size: 0.75rem; }
	.touch .choices label { flex-basis: 100%; gap: 0.625rem; min-height: 52px; padding: 0.625rem 0.875rem; font-size: 0.875rem; line-height: 1.35; background: var(--card); }
	.touch .choices label:hover, .touch .choices label.selected { background: var(--muted); }
	/* The app's theme, not the system's: the browser's light controls read as chosen on a dark card. */
	.touch .choices input { width: 18px; height: 18px; margin-top: 1px; color-scheme: light; }
	:global(.dark) .touch .choices input { color-scheme: dark; }
	/* A radio is drawn here: hollow until picked, in every theme. */
	.touch .choices input[type='radio'] { appearance: none; border: 1.5px solid var(--muted-foreground); border-radius: 50%; background: transparent; }
	.touch .choices input[type='radio']:checked { border-color: var(--foreground); background: radial-gradient(circle, var(--foreground) 0 4.5px, transparent 5.25px); }
	.touch .choices small { font-size: 0.75rem; }
	.touch .answer-row { margin-top: 0.75rem; }
	.touch .written-answer label { margin-bottom: 6px; font-size: 0.75rem; }
	/* 16px: a smaller field makes iOS zoom the page on focus. */
	.touch textarea { resize: none; min-height: 44px; padding: 10px 12px; background: var(--card); font-size: 1rem; line-height: 1.35; }
	.touch-hint { margin: 0.5rem 2px 0; font-size: 0.75rem; line-height: 1.4; color: var(--muted-foreground); }
	/* Pinned to the bottom of the dock's scroll box: Skip and Send stay in view
	   with a long list of options or the keyboard up. */
	.touch-actions { position: sticky; bottom: 0; z-index: 1; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.25rem 0.75rem; margin-top: 0.5rem; padding-top: 0; background: var(--q-surface, var(--card)); box-shadow: 0 1.5rem 0 var(--q-surface, var(--card)); }
	/* What scrolls under the pinned row fades out, so a cut-off form reads as one that scrolls. */
	.touch-actions::before { content: ''; position: absolute; inset: auto 0 100%; height: 10px; background: linear-gradient(transparent, var(--q-surface, var(--card))); pointer-events: none; }
	/* Focus brings a field fully clear of the pinned row. */
	.touch textarea, .touch .choices label, .touch .choices input { scroll-margin-block: 8px 72px; }
	.touch .skip { gap: 6px; min-height: 44px; padding: 0 2px; font-size: 0.8125rem; }
	.touch-actions .submit-btn { min-height: 44px; padding: 0 1rem; font-size: 0.875rem; }
	.touch-actions .submit-btn:disabled { border-color: var(--border); background: var(--muted); color: var(--muted-foreground); opacity: 1; }
	.touch .picker-actions { bottom: 0; margin-bottom: 0; padding-bottom: 0; }
	/* A short phone: closer rows, so the written answer shows above the pinned buttons. */
	@media (max-height: 720px) {
		.touch h3 { margin-bottom: 0.375rem; }
		.touch .question-tabs { margin-bottom: 0.25rem; }
		.touch .choices { gap: 0.375rem; }
		.touch .choices label { min-height: 44px; padding: 0.3125rem 0.75rem; }
		.touch .choices small { margin-top: 0; }
		.touch .answer-row { margin-top: 0.5rem; }
		.touch .written-answer label { margin-bottom: 3px; }
	}
	/* A small phone: keep Skip and Send on one row rather than stacking them. */
	@media (max-width: 360px) {
		.touch-actions { gap: 0.25rem 0.5rem; }
		.touch-actions .skip :global(svg) { display: none; }
		.touch-actions .submit-btn { padding: 0 0.75rem; }
	}
</style>
