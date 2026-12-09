/**
 * The form state the Hooks and MCP settings models share: each row keeps its
 * own form while the page is open, "Add" makes one local draft (never two),
 * and on a reload a clean form follows the new values while a dirty form keeps
 * the user's edits and is flagged "changed elsewhere" or "deleted elsewhere".
 */

export type RemoteChange = 'changed' | 'deleted';

/** The API's `detail` (or an Error's message), else the fallback. */
export function message(e: unknown, fallback: string): string {
	if (e && typeof e === 'object') {
		const detail = (e as { detail?: unknown; message?: unknown }).detail ?? (e as { message?: unknown }).message;
		if (typeof detail === 'string' && detail) return detail;
	}
	return fallback;
}

export abstract class EditableCollection<Row, Form> {
	loading = $state(false);
	loaded = $state(false);
	forbidden = $state(false);
	loadError = $state('');
	/** Forms by row id (the draft lives in `draft`). */
	forms = $state<Record<string, Form>>({});
	/** Each form's starting values, as `snapshot` writes them. */
	protected baselines: Record<string, string> = {};
	errors = $state<Record<string, string[]>>({});
	remote = $state<Record<string, RemoteChange>>({});
	saving = $state<string | null>(null);
	draft = $state<Form | null>(null);

	protected abstract readonly draftId: string;
	protected abstract row(id: string): Row | undefined;
	/** `previous` is the form being replaced, if any. */
	protected abstract toForm(row: Row, previous?: Form): Form;
	/** The edits that count: equal snapshots mean nothing to save. */
	protected abstract snapshot(form: Form): string;
	protected abstract emptyForm(): Form;

	/** Whether a row gets a form at all. */
	protected canEdit(_row: Row): boolean {
		return true;
	}

	/** On a reload, for a dirty form whose row is still listed. */
	protected keepDirty(_form: Form, _row: Row): void {}

	/** Whether a dirty form's missing row was deleted, not just outside what was loaded. */
	protected inLoadedScope(_id: string): boolean {
		return true;
	}

	/** The form for a row or the draft. Call outside rendering (component init). */
	ensure(id: string): Form | undefined {
		if (id === this.draftId) return this.draft ?? undefined;
		if (this.forms[id]) return this.forms[id];
		const row = this.row(id);
		if (!row || !this.canEdit(row)) return undefined;
		this.adopt(id, row);
		return this.forms[id];
	}

	form(id: string): Form | undefined {
		return id === this.draftId ? (this.draft ?? undefined) : this.forms[id];
	}

	dirty(id: string): boolean {
		if (id === this.draftId) return this.draft !== null;
		const f = this.forms[id];
		return !!f && this.snapshot(f) !== this.baselines[id];
	}

	addDraft(): string {
		if (!this.draft) this.draft = this.emptyForm();
		return this.draftId;
	}

	discardDraft(): void {
		this.draft = null;
		delete this.errors[this.draftId];
	}

	/** Back to the row's current values. */
	discard(id: string): void {
		const row = this.row(id);
		delete this.errors[id];
		delete this.remote[id];
		if (row) this.adopt(id, row);
		else this.drop(id);
	}

	/** Load the latest values over the user's edits. */
	loadLatest(id: string): void {
		this.discard(id);
	}

	/** A fresh form from the row, and its baseline. */
	protected adopt(id: string, row: Row): void {
		this.forms[id] = this.toForm(row, this.forms[id]);
		this.baselines[id] = this.snapshot(this.forms[id]);
	}

	protected drop(id: string): void {
		delete this.forms[id];
		delete this.baselines[id];
	}

	/** After a reload: clean forms follow the rows; dirty forms get flagged. */
	protected reconcile(): void {
		for (const id of Object.keys(this.forms)) {
			const row = this.row(id);
			if (!this.dirty(id)) {
				if (row) this.adopt(id, row);
				else this.drop(id);
				delete this.remote[id];
			} else if (row) {
				this.keepDirty(this.forms[id], row);
				if (this.snapshot(this.toForm(row)) !== this.baselines[id]) this.remote[id] = 'changed';
			} else if (this.inLoadedScope(id)) {
				this.remote[id] = 'deleted';
			}
		}
	}
}
