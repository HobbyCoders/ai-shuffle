/** Authoritative snapshots, serialized per-key edits, and atomic legacy migration.
 * No store setter is called during remote application; adapters apply without echo.
 */
import { randomUUID } from '$lib/utils/id';

export interface PreferenceAdapter {
 read(): unknown;
 apply(value: unknown): void; // undefined means reset to defaults
 /** Retired keys: snapshot-only reads, no recreation or alias-addressed GETs. */
 readOnly?: boolean;
 /** A local save lost a version conflict: another device's write is newer,
  * even when it equals the local value. Called before the refresh applies it. */
 conflict?(): void;
}
export interface PreferenceTransport {
 all(): Promise<Record<string, unknown>>;
 allWithVersions?(): Promise<{ preferences: Record<string, unknown>; versions: Record<string, string | null> }>;
 get(key: string): Promise<{ value: unknown; version?: string | null } | null>;
 /** `writeId` names one edit across its retries; the server stores it as the
  * new version, so a retry of a write that already committed is not a conflict. */
 put(key: string, value: unknown, onlyIfMissing?: boolean, expectedVersion?: string | null, writeId?: string): Promise<{ value: unknown; version?: string | null }>;
}
// `sent`: a request carried this edit and its outcome is unknown (it may have committed).
// `version` is frozen at the first send, so every retry checks what the edit saw.
type Edit = { value: unknown; revision: number; version?: string | null; writeId: string; sent?: boolean };
// `inDoubt`: an earlier edit that may have committed. It is replayed (same write
// ID) before `pending`, so a newer edit is based on this device's own write.
// `saved`: JSON of the value last known to be on the server (undefined: unknown
// or absent). A save of that same value is skipped, so re-saving an unchanged
// store neither costs a request nor writes a stale copy over another device.
// `refused`: the server refused this key's upload (4xx); not retried until restart.
type Entry = { adapter: PreferenceAdapter; revision: number; request: number;
 version?: string | null; pending?: Edit; inDoubt?: Edit; running: boolean; initialized: boolean;
 saved?: string; refused?: boolean };
const clone = (value: unknown) => JSON.parse(JSON.stringify(value));
// Object keys sorted: the server's JSONB returns them in its own order.
const sorted = (value: unknown): unknown => Array.isArray(value) ? value.map(sorted)
 : value && typeof value === 'object'
  ? Object.fromEntries(Object.keys(value).sort().map(k => [k, sorted((value as Record<string, unknown>)[k])]))
  : value;
const known = (value: unknown) => value === undefined ? undefined : JSON.stringify(sorted(clone(value)));
export class PreferenceSync {
 private entries = new Map<string, Entry>();
 private prefixes = new Map<string, (key: string) => PreferenceAdapter | null>();
 registerPrefix(prefix: string, adapter: (key: string) => PreferenceAdapter | null) {
  this.prefixes.set(prefix, adapter);
 }
 private entry(key: string): Entry | undefined {
  if (!this.entries.has(key)) {
   for (const [prefix, create] of this.prefixes) {
    if (!key.startsWith(prefix)) continue;
    const adapter = create(key);
    if (adapter) this.register(key, adapter);
    break;
   }
  }
  return this.entries.get(key);
 }
 private epoch = 0;
 private active = false;
 private ready = false;
 private bootstrap: Promise<void> | undefined;
 private bootstrapAgain = false;
 private earlyInvalidations = new Set<string>();
 private owner: string | null = null;
 private initializedKeys = new Set<string>();
 // False for a session the server refuses preference writes (an agent preview):
 // edits stay local and nothing is uploaded, instead of a refused PUT per key
 // on every snapshot.
 private writable = true;
 // A key edited while not writable is marked per owner and key, in browser
 // storage so the mark outlives a reload and is shared by every tab: the
 // store's local cache may still hold the preview's value after its pending
 // edit is gone, and that value must never be uploaded to the account.
 private previewEdits = new Set<string>(); // this tab's copy, if storage fails
 private markPreviewEdit(key: string, edited: boolean) {
  if (edited) this.previewEdits.add(key); else this.previewEdits.delete(key);
  if (!this.owner) return;
  const name = `ai-shuffle-preference-preview-edit:${this.owner}:${key}`;
  try { if (edited) localStorage.setItem(name, '1'); else localStorage.removeItem(name); }
  catch { /* best effort when browser storage is unavailable */ }
 }
 private previewEdited(key: string): boolean {
  if (this.previewEdits.has(key)) return true;
  if (!this.owner) return false;
  try { return localStorage.getItem(`ai-shuffle-preference-preview-edit:${this.owner}:${key}`) !== null; }
  catch { return false; }
 }
 constructor(private transport: PreferenceTransport) {}
 register(key: string, adapter: PreferenceAdapter) {
  this.entries.set(key, { adapter, revision: 0, request: 0, running: false,
   initialized: this.initializedKeys.has(key) });
  // Legacy adapters can discover keys while a snapshot is being applied.
  if (this.active && this.bootstrap) this.bootstrapAgain = true;
 }
 start(reset = false, owner: string | null = null, writable = true) {
  this.stop(reset);
  this.owner = owner;
  this.writable = writable;
  this.initializedKeys.clear();
  this.previewEdits.clear();
  if (owner) {
   try {
    const keys = JSON.parse(localStorage.getItem(`ai-shuffle-preference-history:${owner}`) ?? '[]');
    if (Array.isArray(keys)) this.initializedKeys = new Set(keys.filter(key => typeof key === 'string'));
   } catch { /* unavailable or malformed cache */ }
  }
  for (const [key, entry] of this.entries) entry.initialized = this.initializedKeys.has(key);
  this.active = true;
 }
 private initialized(key: string, entry: Entry) {
  entry.initialized = true;
  this.initializedKeys.add(key);
  if (this.owner) {
   try { localStorage.setItem(`ai-shuffle-preference-history:${this.owner}`, JSON.stringify([...this.initializedKeys])); }
   catch { /* persistence is best effort when browser storage is unavailable */ }
  }
 }
 stop(reset = true) {
  this.epoch++; this.active = false; this.ready = false; this.bootstrap = undefined; this.bootstrapAgain = false;
  this.earlyInvalidations.clear();
  for (const e of this.entries.values()) {
   e.pending = undefined; e.inDoubt = undefined; e.version = undefined; e.running = false; e.initialized = false; e.request++;
   e.saved = undefined; e.refused = false;
   if (reset) e.adapter.apply(undefined);
  }
 }
 /** Writes became allowed or refused without an owner change. Edits made while
  * refused were local-only: drop them, put those stores back to the last value
  * known on the server (else their defaults), so no part of a preview's choice
  * is uploaded or carried into a later edit, and take the server's values again.
  * A store edited before a reload has no pending edit left, only its mark. */
 setWritable(writable: boolean) {
  if (writable === this.writable) return;
  this.writable = writable;
  if (!writable || !this.active) return;
  for (const [key, e] of this.entries) {
   if (e.pending || this.previewEdited(key)) e.adapter.apply(e.saved === undefined ? undefined : JSON.parse(e.saved));
   e.pending = undefined; e.inDoubt = undefined; e.refused = false;
  }
  void this.reconnect();
 }
 save(key: string, value: unknown) {
  const e = this.entries.get(key);
  if (!e || !this.active || e.adapter.readOnly) return;
  // Unchanged from what the server holds and nothing queued: no request.
  if (!e.pending && !e.inDoubt && !e.running && e.saved !== undefined && known(value) === e.saved) return;
  if (!this.writable) this.markPreviewEdit(key, true);
  const inDoubt = e.pending?.sent ? e.pending : e.inDoubt;
  e.pending = { value: clone(value), revision: ++e.revision, version: e.version, writeId: randomUUID() };
  e.inDoubt = inDoubt;
  void this.flush(key, e);
 }
 /** Settle once a snapshot has applied: join the one in flight, or take one if
  * none has succeeded yet. Unlike reconnect(), never asks for a second read. */
 hydrate(): Promise<void> {
  if (this.bootstrap) return this.bootstrap;
  if (this.ready) return Promise.resolve();
  return this.reconnect();
 }
 reconnect(): Promise<void> {
  if (this.bootstrap) { this.bootstrapAgain = true; return this.bootstrap; }
  const epoch = this.epoch;
  this.bootstrap = (async () => {
   do { this.bootstrapAgain = false; await this.snapshot(); }
   while (epoch === this.epoch && this.bootstrapAgain);
  })().finally(() => { if (epoch === this.epoch) this.bootstrap = undefined; });
  return this.bootstrap;
 }
 private async snapshot() {
  if (!this.active) return;
  const epoch = this.epoch;
  // Snapshot request revisions before awaiting: a late GET never wins over an edit.
  const versions = new Map([...this.entries].map(([k, e]) => [k, [e.revision, ++e.request]]));
  let values: Record<string, unknown>;
  let serverVersions: Record<string, string | null> | undefined;
  try {
   if (this.transport.allWithVersions) {
    const snapshot = await this.transport.allWithVersions();
    values = snapshot.preferences; serverVersions = snapshot.versions;
   } else values = await this.transport.all();
  } catch { return; }
  if (epoch !== this.epoch || !this.active) return;
  this.ready = true;
  for (const key of Object.keys(values)) this.entry(key);
  await Promise.all([...this.entries].map(async ([key, e]) => {
   const [revision, request] = versions.get(key) ?? [e.revision, e.request];
   const present = Object.prototype.hasOwnProperty.call(values, key);
   // The version and the value it names always come from the same read (also
   // under a local-only preview edit), so an edit based on `saved` carries its
   // own version and a newer write elsewhere is a conflict, not overwritten.
   // A write that lands later bumps `request` (its refresh), so this stale read
   // is skipped then. Absent means nothing is known to be saved.
   if (e.request === request) {
    if (serverVersions) e.version = serverVersions[key] ?? null;
    e.saved = present ? known(values[key]) : undefined;
   }
   if (e.pending) { await this.flush(key, e); return; }
   if (e.revision !== revision || e.request !== request) return;
   if (present) {
    this.initialized(key, e); e.adapter.apply(values[key]); this.markPreviewEdit(key, false);
    return;
   }
   if (e.adapter.readOnly) {
    this.initialized(key, e); e.adapter.apply(undefined);
   } else if (!e.initialized) {
    // Uploading this browser's value needs a session allowed to write; keep
    // the local value meanwhile rather than resetting it.
    if (!this.writable || e.refused) return;
    // The local value is a preview's choice, not this browser's own: put the
    // store back to its default and upload nothing. The mark stays (another
    // tab may still hold the cached value) until the server holds a value for
    // this key or a real save lands.
    if (this.previewEdited(key)) { e.adapter.apply(undefined); return; }
    e.initialized = true;
    e.running = true;
    try {
     const response = await this.transport.put(key, clone(e.adapter.read()), true);
     if (epoch === this.epoch) e.saved = known(response.value);
     if (epoch === this.epoch && e.request === request) e.version = response.version;
     // A local edit can arrive while the migration PUT is awaiting its response.
     const pending = e.pending as Entry['pending'];
     if (epoch === this.epoch && pending) pending.version = response.version;
     if (epoch === this.epoch) this.initialized(key, e);
     if (epoch === this.epoch && e.revision === revision && !e.pending && e.request === request)
      e.adapter.apply(response.value);
    } catch (error) {
     if (epoch === this.epoch) e.initialized = false;
     // Refused outright (not a conflict): retrying at every reconnect would
     // repeat the same refused request. A network failure is retried.
     const status = (error as { status?: number }).status;
     if (epoch === this.epoch && status !== undefined && status >= 400 && status < 500 && status !== 409) e.refused = true;
    }
    finally { if (epoch === this.epoch) e.running = false; }
    if (epoch === this.epoch && e.pending) await this.flush(key, e);
   } else e.adapter.apply(undefined);
  }));
  if (epoch !== this.epoch || !this.active) return;
  const invalidated = [...this.earlyInvalidations];
  this.earlyInvalidations.clear();
  await Promise.all(invalidated.map(key => this.refresh(key)));
 }
 async refresh(key: string) {
  const e = this.entry(key);
  if (!e || !this.active) return;
  if (!this.ready) { this.earlyInvalidations.add(key); return; }
  if (e.adapter.readOnly) {
   // An invalidation drained by snapshot must not await its own bootstrap.
   if (this.bootstrap) this.bootstrapAgain = true; else await this.reconnect();
   return;
  }
  if (e.pending || e.running) return;
  const epoch = this.epoch, revision = e.revision, request = ++e.request;
  try {
   const response = await this.transport.get(key);
   if (epoch === this.epoch && revision === e.revision && request === e.request && !e.pending) {
    e.version = response ? response.version : null;
    e.saved = response ? known(response.value) : undefined;
    this.initialized(key, e); e.adapter.apply(response?.value);
    if (response) this.markPreviewEdit(key, false);
   }
  } catch { /* reconnect retries authoritative reads, never migrates a failed GET */ }
 }
 private async flush(key: string, e: Entry): Promise<void> {
  // Not writable: the edit stays queued locally, so a snapshot keeps it on screen.
  if (!this.ready || !this.active || !this.writable || e.running || !e.pending) return;
  const epoch = this.epoch;
  e.running = true;
  let edit: Edit | undefined;
  let proceed = false;
  try {
   while (e.pending && epoch === this.epoch) {
    edit = e.inDoubt ?? e.pending;
    const expected = edit.version === undefined ? e.version : edit.version;
    edit.version = expected;
    const response = expected === undefined
     ? await this.transport.put(key, edit.value)
     : await this.transport.put(key, edit.value, false, expected, edit.writeId);
    if (epoch !== this.epoch) return;
    e.version = response.version;
    e.saved = known(response && 'value' in response ? response.value : edit.value);
    this.initialized(key, e); this.markPreviewEdit(key, false);
    if (e.inDoubt === edit) e.inDoubt = undefined;
    if (e.pending.revision === edit.revision) e.pending = undefined;
    else e.pending.version = e.version;
   }
  } catch (error) {
   // A stale snapshot cannot overwrite another device. Reconcile conflicts;
   // retain ordinary transport failures for reconnect or the next local edit.
   const status = (error as { status?: number }).status;
   if (epoch !== this.epoch || !edit) { /* superseded */ }
   else if (status === 409) { e.pending = undefined; e.inDoubt = undefined; e.adapter.conflict?.(); }
   // A 4xx answer: this edit did not commit and never will. Keep it only as
   // the latest edit; a newer edit goes ahead under its own version check.
   else if (status !== undefined && status >= 400 && status < 500) {
    edit.sent = false;
    if (e.inDoubt === edit) e.inDoubt = undefined;
    proceed = edit !== e.pending;
   }
   // No answer (or a server error): the write may have committed, so its retry
   // must reuse its write ID and expected version.
   else if (edit !== e.inDoubt) { if (edit === e.pending) edit.sent = true; else e.inDoubt = edit; }
  }
  finally { if (epoch === this.epoch) e.running = false; }
  if (proceed && epoch === this.epoch) return this.flush(key, e);
  // Reconcile response/event ordering from the source of truth after the queue drains.
  if (epoch === this.epoch && !e.pending) await this.refresh(key);
 }
}
