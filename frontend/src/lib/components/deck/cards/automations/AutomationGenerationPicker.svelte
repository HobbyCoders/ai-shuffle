<script lang="ts">
 /** Automation-only rendering of the generation choice contract; chat cards stay unchanged. */
 import { onDestroy, untrack } from 'svelte';
 import { generationChoices } from '$lib/stores/generation-choices.svelte';
 import { workerInstalls } from '$lib/stores/worker-presence';
 import { getErrorMessage } from '$lib/api/client';
 import { getProviders, getModelLabel, decodeProviderModel } from '$lib/constants/models';
 import { choiceOf, choiceValue, modelLabel, priceView, saveOutcome, sourceLabel,
  type GenerationChoice, type GenerationKind, type GenerationOption,
  type ModelRow, type SaveOutcome, type SaveQuote } from '$lib/utils/generation-choice';
 import { coerceField, fieldsFor, unmetInputs, unmetText, type GenerationField } from '$lib/utils/generation-fields';
 import { PickerQuotes } from '$lib/utils/generation-quotes.svelte';
 import ModelPicker from '$lib/components/settings/ModelPicker.svelte';
 import { groupModelChoices } from '$lib/constants/model-picker';
 import { SettingRow, SelectField, Switch, InlineBanner } from '$lib/components/layout/view';
 import TextField from '$lib/components/settings/rows/TextField.svelte';
 import TextAreaField from '$lib/components/layout/view/TextAreaField.svelte';
 import GenerationModelBrowser from '$lib/components/chat/GenerationModelBrowser.svelte';
 let { kind, options, onpick, pickLabel = 'Pin to this job' }: {
  kind: GenerationKind; options: GenerationOption[];
  onpick: (choice: GenerationChoice) => Promise<Partial<SaveQuote> | void>; pickLabel?: string;
 } = $props();
 let selected = $state(untrack(() => Math.max(0,options.findIndex(o => o.available))));
 let values = $state<Record<string,unknown>[]>(untrack(() => options.map(o => ({...o.options}))));
 const quotes = new PickerQuotes((option, chosen) => generationChoices.quote(kind, choiceOf(option, chosen), ''));
 let saving = $state(false);
 let saveError = $state<string | null>(null);
 let advancedOpen = $state(false);
 let outcome = $state<SaveOutcome | null>(null);
 let destroyed = false;
 // A model picked from the shared browser joins the options as one extra slot.
 let browsed = $state<GenerationOption | null>(null);
 let browseOpen = $state(false);
 let browseLoading = $state(false);
 let browseError = $state<string | null>(null);
 const list = $derived(browsed ? [...options, browsed] : options);
 const current = $derived(list[selected]);
 const currentQuote = $derived(quoteAt(selected));
 const currentPrice = $derived(priceView(currentQuote.price,kind));
 const unmet = $derived(unmetInputs(current, values[selected]));
 const quoting = $derived(currentQuote.pending && !unmet.length);
 const quoteError = $derived(currentQuote.error);
 const here = $derived(generationChoices.worker);
 function displayModel(model: string): string {
  if (decodeProviderModel(model)) {
   const resolved = getModelLabel(model);
   return resolved.startsWith('prov:') || resolved === decodeProviderModel(model)?.modelId ? 'Saved model' : resolved;
  }
  return modelLabel(model);
 }
 function optionLabel(option: GenerationOption): string {
  const account = getProviders().find(p => p.id === option.account)?.name || 'Saved account';
  const worker = ($workerInstalls ?? []).find(i => i.id === option.worker || i.device_id === option.worker)?.device_name || (option.worker === here ? 'This worker' : 'Saved worker');
  return `${sourceLabel(option.source)} · ${option.label || displayModel(option.model)} · ${account} · ${worker}`;
 }
	const fields = $derived(fieldsFor(current));
	const editedCount = $derived(
		Object.keys(values[selected] ?? {}).filter((k) => JSON.stringify(values[selected][k]) !== JSON.stringify(current?.options?.[k])).length
	);

	function valueOf(field: GenerationField): unknown {
		const v = values[selected]?.[field.name];
		return v === undefined ? field.fallback : v;
	}

	function setValue(field: GenerationField, value: unknown) {
		const next = { ...values[selected] };
		if (value === undefined || value === '') delete next[field.name];
		else next[field.name] = value;
		values = values.map((v, i) => (i === selected ? next : v));
		if (unmet.length) quotes.cancel();
		else if (current) quotes.schedule(current, next);
	}

	function resetAdvanced() {
		quotes.cancel();
		values = values.map((v, i) => (i === selected ? { ...list[i].options } : v));
	}

	function quoteAt(index: number) {
		return quotes.at(list[index], values[index], index < options.length);
	}

	function retryQuote() {
		if (current) quotes.retry(current, values[selected]);
	}

	// The selection is quoted once as it stands (a browsed model, unquoted
	// edits), after the edit debounce, so stepping through models sends no burst.
	$effect(() => {
		const option = current;
		// Not while a browsed model loads: the user has moved on from this one.
		if (!option?.available || saving || browseLoading || unmet.length) return;
		const chosen = values[selected];
		if (quoteAt(selected).pending && !quotes.asking(option, chosen)) untrack(() => quotes.schedule(option, chosen));
	});

 onDestroy(() => { destroyed = true; quotes.void(); });
 // A browsed model still loading means the user moved on from the current one.
 const canUse = $derived(!!current?.available && currentPrice.priced && !quoting && !quoteError && !saving && !browseLoading && !unmet.length);
 let browseSeq = 0;
 /** Select an option; a model still loading and the left row's unsent quote are dropped. */
 function select(index: number) {
  browseSeq++; browseLoading = false; browseError = null;
  if (index !== selected) quotes.cancel();
  selected = index; saveError = null;
 }
 async function pickBrowsed(row: ModelRow, listed?: string) {
  browseError = null;
  const existing = list.findIndex(o => o.model === row.model && o.account === row.account && o.worker === row.worker);
  if (existing >= 0 && list[existing].available) { select(existing); return; }
  const mine = ++browseSeq;
  // Moving to another row: the previous model's unsent quote is dropped.
  quotes.cancel();
  browseLoading = true;
  try {
   // The detail lookup checks the model's inputs against the operation it was listed for.
   const option = await generationChoices.optionFor(kind, row, listed);
   if (mine !== browseSeq || destroyed) return; // a later pick (or a reselect) won
   const slot = options.length;
   browsed = option;
   values = [...values.slice(0, slot), { ...option.options }];
   selected = slot; saveError = null;
   if (option.needs?.length) advancedOpen = true;
  } catch (error) {
   // Nothing stays selected: saving must never pin the model picked before this one.
   if (mine === browseSeq) { browseError = `${row.name || modelLabel(row.model)}: ${getErrorMessage(error, 'Could not load this model.')}`; selected = -1; }
  }
  finally { if (mine === browseSeq) browseLoading = false; }
 }
 async function use() {
  if (!canUse || !current) return;
  // A save voids every quote still out: none may settle state after it starts.
  quotes.void();
  saving = true; saveError = null; outcome = null;
  try { const result = await onpick(choiceOf(current,values[selected])); if (!destroyed) outcome = saveOutcome(result || null,kind); }
  catch (error) { if (!destroyed) saveError = getErrorMessage(error,'Could not use this choice.'); }
  finally { saving = false; }
 }
</script>
<div class="picker" aria-label="Pick a generation source">
 <SettingRow label="Source and model">
  {#snippet expanded()}
   <ModelPicker label="Source and model" formSelect allowCustom={false} value={String(selected)}
    catalogOverride={groupModelChoices(list.map((option,index) => ({
     value:String(index), label:optionLabel(option), disabled:!option.available,
     providerType:option.source, providerName:sourceLabel(option.source)
    })))}
    onSelect={(value) => select(Number(value))} />
  {/snippet}
 </SettingRow>
 <button class="st-btn" aria-expanded={browseOpen} onclick={() => (browseOpen = !browseOpen)}>All models</button>
 {#if browseOpen}
  <div class="picker-browse">
   <GenerationModelBrowser {kind} selected={current} onpick={pickBrowsed} />
  </div>
 {/if}
 {#if browseLoading}<p class="st-note" role="status">Loading the model's options…</p>{/if}
 {#if browseError}<div role="alert"><InlineBanner>{browseError}</InlineBanner></div>{/if}
 {#if current}
  <p class="st-note">{current.reason || `${sourceLabel(current.source)} · ${displayModel(current.model)}`}</p>
  <p class="st-note" role="status">{unmet.length ? unmetText(fields, unmet) : quoting && !currentPrice.priced ? 'Checking the price…' : `${currentPrice.figure} ${currentPrice.note}`}</p>
  <button class="st-btn" aria-expanded={advancedOpen} onclick={() => advancedOpen = !advancedOpen}>Advanced{editedCount ? ` · ${editedCount} changed` : ''}</button>
  {#if advancedOpen}
   {#if !fields.length}<p class="st-note">This model has no declared options.</p>{/if}
   {#each fields as field (field.name)}
    {@const label = `${field.title}${field.needed ? ' (needed)' : ''}`}
    <SettingRow {label} hint={field.help}>
     {#if field.control === 'toggle'}
      <Switch controlled {label} checked={!!valueOf(field)} disabled={field.locked} onchange={() => setValue(field,!valueOf(field))} />
     {:else if field.control === 'select'}
      <SelectField {label} options={valueOf(field) === undefined || valueOf(field) === null ? [{ value: '', label: field.needed ? 'Choose one' : 'Default' }, ...field.choices] : field.choices} value={choiceValue(valueOf(field))} disabled={field.locked} onchange={(value) => setValue(field,coerceField(current,field,value))} />
     {:else if field.control === 'json'}
      {#snippet expanded()}<TextAreaField {label} value={typeof valueOf(field) === 'string' ? String(valueOf(field)) : JSON.stringify(valueOf(field) ?? {},null,2)} oninput={(value) => setValue(field,coerceField(current,field,value))} />{/snippet}
     {:else}
      <TextField {label} value={String(valueOf(field) ?? '')} inputmode={field.control === 'number' || field.control === 'range' ? 'decimal' : 'text'} disabled={field.locked} oninput={(value) => setValue(field,coerceField(current,field,value))} />
     {/if}
    </SettingRow>
   {/each}
   <button class="st-btn" onclick={resetAdvanced}>Reset options</button>
  {/if}
 {/if}
 {#if quoteError}<div role="alert"><InlineBanner>{quoteError} <button type="button" class="st-btn" onclick={retryQuote}>Try again</button></InlineBanner></div>{/if}
 {#if saveError}<div role="alert"><InlineBanner>{saveError}</InlineBanner></div>{/if}
 {#if outcome}<div role={outcome.warning ? 'alert' : 'status'}><InlineBanner tone={outcome.warning ? 'warn' : 'info'}>Pinned to this job: {outcome.figure} {outcome.warning || outcome.note}</InlineBanner></div>{/if}
 <div class="picker-actions"><button class="st-btn primary" disabled={!canUse} onclick={use}>{saving ? 'Saving…' : quoting ? 'Checking price…' : pickLabel}</button></div>
</div>
<style>
 .picker { font-size:13px; }
 .picker-browse { margin:8px 0 12px; }
 .picker-actions { display:flex; justify-content:flex-end; margin:16px 0; }
</style>
