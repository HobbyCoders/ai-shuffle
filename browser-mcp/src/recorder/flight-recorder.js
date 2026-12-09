/*
 * UI flight recorder. Dependency-free once recorderSource() in driver.js has
 * spliced analyze.js in; inject that string into any page (addInitScript,
 * page.evaluate, browser_eval). Installs window.__flightRecorder:
 *
 *   start(opts)  begin recording            -> { ok, id, startedAt }
 *   mark(label)  name the next user action  -> { ok, index }
 *   stop()       end and analyze            -> recording { timeline, anomalies, stats, text, ... }
 *   peek()       cheap progress probe       -> { recording, entries, t }
 *   snapshot()   analyzed copy, keeps going
 *   signature()  the fields this page exposes right now
 *   resume(cfg)  continue after a full page load (used by the init script)
 *
 * Every animation frame it reads a signature (location.pathname+search and the
 * data-ui-* attributes on [data-ui-state] carriers, or opts.fields anywhere,
 * plus counts for opts.selectors) and records it only when it changed. It also
 * counts [data-ui-mount] elements mounting/unmounting, layout shifts, errors,
 * failed fetch/XHR requests and [data-ui-row] ids present twice.
 * Field names and how to add one: docs/internal/flight-recorder.md.
 *
 * It must never throw into the page and must cost close to nothing: every
 * hook is wrapped, wrappers pass through untouched once stopped, and the
 * per-frame work is a few querySelectorAll calls.
 */
(function () {
  'use strict';
  var VERSION = 1;
  var root = typeof window !== 'undefined' ? window : undefined;
  if (!root || !root.document) return;
  var existing = root.__flightRecorder;
  if (existing && typeof existing.version === 'number' && existing.version >= VERSION) return;

  /* @generated-begin analyze.js: recorderSource() in driver.js splices analyze.js in here */
  /* @generated-end analyze.js */

  var KEY_PREFIX = '__flightRecorder:';
  var RESERVED = { mount: 1, row: 1, state: 1 };
  var SENSITIVE_PARAM = /token|secret|key|pass|auth|sig|code|session|credential|otp|jwt|ticket/i;
  var MAX_VALUE = 64;
  var DEFAULTS = { maxEntries: 5000, maxDurationMs: 300000, persist: true, console: true, network: true };

  var S = null; // the active recording, or null
  var lastResult = null;
  var transitioning = false; // lifecycle teardown must finish before another start

  function isActive(recording) { return Boolean(recording && S === recording && recording.active); }
  function owned(recording, callback) {
    return function () {
      if (!isActive(recording)) return;
      return callback.apply(null, [recording].concat(Array.prototype.slice.call(arguments)));
    };
  }

  function now() {
    var perf = root.performance;
    if (perf && typeof perf.now === 'function' && typeof perf.timeOrigin === 'number') return perf.timeOrigin + perf.now();
    return Date.now();
  }
  function elapsed(recording) { recording = recording || S; return recording ? Math.max(0, Math.round(now() - recording.startEpoch)) : 0; }
  function clip(text, max) {
    var value = String(text);
    return value.length > max ? value.slice(0, max - 1) + '…' : value;
  }
  function note(error, target) {
    var recording = arguments.length > 1 ? target : S;
    // Error accessors/coercion can throw, stop, or restart the recorder. Neither
    // reporting nor its fallback may escape or write through a changed S.
    try {
      if (!recording) return;
      recording.stats.internalErrors += 1;
      if (recording.firstInternalError) return;
      try { recording.firstInternalError = clip(error && error.message ? error.message : error, 160); }
      catch (_) { recording.firstInternalError = 'unreadable diagnostic error'; }
    } catch (_) { /* diagnostics must never affect the native operation */ }
  }

  function push(recording, entry, force) {
    if (!isActive(recording)) return -1;
    if (recording.timeline.length >= recording.opts.maxEntries && !(force && recording.timeline.length < recording.opts.maxEntries + 200)) {
      recording.stats.truncated = true;
      recording.stats.dropped += 1;
      return -1;
    }
    recording.timeline.push(entry);
    return recording.timeline.length - 1;
  }

  // ---- signature -----------------------------------------------------------

  function cleanPath() {
    var loc = root.location;
    var search = (loc.search || '').replace(/([?&])([^=&]*)=([^&]*)/g, function (match, sep, name) {
      return SENSITIVE_PARAM.test(name) ? sep + name + '=…' : match;
    });
    return clip(loc.pathname + search, 200);
  }
  // Error and request text is page data that can quote URLs or headers; drop
  // anything shaped like a credential before it enters the recording.
  function scrub(text) {
    return String(text)
      .replace(/([?&#;][^=&\s#?]*=)([^&\s#"'<>]*)/g, function (match, name) {
        return SENSITIVE_PARAM.test(name) ? name + '…' : match;
      })
      .replace(/\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+\/=-]{6,}/gi, '$1 …')
      .replace(/[A-Za-z0-9_+\/=-]{40,}/g, '…');
  }
  function cleanValue(value) {
    return clip(String(value).replace(/\s+/g, ' ').trim(), MAX_VALUE);
  }
  function cleanUrl(raw) {
    try {
      var url = new URL(String(raw), root.location.href);
      var base = url.origin === root.location.origin ? url.pathname : url.origin + url.pathname;
      return clip(base + (url.search ? '?…' : ''), 200);
    } catch (error) {
      return clip(String(raw).split(/[?#]/)[0], 200);
    }
  }
  function addValue(values, field, value) {
    var clean = cleanValue(value);
    values[field] = field in values ? values[field] + '|' + clean : clean;
  }

  function readSignature(opts) {
    var values = { path: cleanPath() };
    var doc = root.document;
    var i;
    var j;
    if (opts.fields && opts.fields.length) {
      for (i = 0; i < opts.fields.length; i += 1) {
        var field = opts.fields[i];
        var holders = doc.querySelectorAll('[data-ui-' + field + ']');
        for (j = 0; j < holders.length; j += 1) addValue(values, field, holders[j].getAttribute('data-ui-' + field));
      }
    } else {
      var carriers = doc.querySelectorAll('[data-ui-state]');
      for (i = 0; i < carriers.length; i += 1) {
        var names = carriers[i].getAttributeNames();
        for (j = 0; j < names.length; j += 1) {
          var name = names[j];
          if (name.lastIndexOf('data-ui-', 0) !== 0) continue;
          var key = name.slice(8);
          if (!key || RESERVED[key]) continue;
          addValue(values, key, carriers[i].getAttribute(name));
        }
      }
    }
    for (i = 0; i < opts.selectorList.length; i += 1) {
      var pair = opts.selectorList[i];
      values[pair[0]] = String(doc.querySelectorAll(pair[1]).length);
    }
    return values;
  }

  function diff(previous, next) {
    var changes = null;
    var field;
    for (field in next) {
      if (previous[field] !== next[field]) { changes = changes || {}; changes[field] = next[field]; }
    }
    for (field in previous) {
      if (!(field in next) && previous[field] !== null) { changes = changes || {}; changes[field] = null; }
    }
    return changes;
  }

  function sample(recording, phase) {
    if (!isActive(recording)) return;
    if (phase && recording.messageAreaGap && !recording.gapSampled) {
      var diagnostic = tryDiagnostic(recording, function () { return { frame: recording.frame,
        state: diagnosticState(root.document.querySelector('[data-ui-state="chat"]')),
        visibility: diagnosticVisibility() }; });
      // Readers and DOM getters can stop/restart us. Never commit the old
      // callback's note, signature, or sampling bookkeeping into another run.
      if (!isActive(recording)) return;
      recording.gapSampled = true;
      push(recording, { t: elapsed(recording), kind: 'note', message: 'MessageArea gap at ' + phase, diagnostic: diagnostic });
    }
    var started = root.performance && root.performance.now ? root.performance.now() : 0;
    var values = readSignature(recording.opts);
    if (!isActive(recording)) return;
    var changes = diff(recording.last, values);
    if (changes) {
      var merged = {};
      var field;
      for (field in recording.last) merged[field] = recording.last[field];
      for (field in changes) merged[field] = changes[field];
      recording.last = merged;
      recording.stats.stateChanges += 1;
      push(recording, { t: elapsed(recording), kind: 'state', frame: recording.frame, changes: changes });
    }
    if (recording.rowsDirty) {
      recording.rowsDirty = false;
      checkRows(recording);
    }
    if (started) {
      var cost = root.performance.now() - started;
      if (!isActive(recording)) return;
      recording.stats.sampleMsTotal += cost;
      if (cost > recording.stats.sampleMsMax) recording.stats.sampleMsMax = cost;
    }
  }

  // ---- painted-state probe -------------------------------------------------
  //
  // What a frame paints is the DOM after EVERY requestAnimationFrame callback
  // has run, and ours usually runs first. Sampling inside it would record a
  // state a later page callback replaces before paint (never on screen) and
  // stamp rAF-driven changes a frame late. So each frame our rAF callback
  // nudges the size of a hidden probe, and its ResizeObserver callback, which
  // the browser runs after all rAF callbacks and layout and before paint,
  // takes the sample. The probe lives in a closed shadow root so the per-frame
  // nudge is invisible to the page's MutationObservers; its host is one
  // hidden, inert element after <body>. If the probe ever stops reporting,
  // sampling falls back to the rAF callback.

  var PROBE_STYLE = 'position:fixed!important;top:0!important;left:0!important;width:0!important;height:0!important;'
    + 'overflow:hidden!important;visibility:hidden!important;pointer-events:none!important;contain:strict!important;'
    + 'display:block!important;margin:0!important;padding:0!important;border:0!important;z-index:-2147483647!important;';

  var strayProbes = [];

  function installProbe(recording) {
    if (!isActive(recording) || recording.probe === false || recording.probe || typeof ResizeObserver !== 'function') return;
    var doc = root.document;
    if (!doc.body || !doc.documentElement) return; // still parsing; sample in rAF meanwhile
    var previousTransition = transitioning;
    transitioning = true;
    try {
      var host = doc.createElement('flight-recorder-probe');
      host.setAttribute('aria-hidden', 'true');
      host.setAttribute('style', PROBE_STYLE);
      var shadow = host.attachShadow ? host.attachShadow({ mode: 'closed' }) : host;
      var box = doc.createElement('div');
      box.setAttribute('style', 'position:absolute;top:0;left:0;height:1px;width:1px;');
      shadow.appendChild(box);
      var probe = { host: host, box: box, flip: false, pending: false, misses: 0, observer: null };
      probe.observer = new ResizeObserver(function () {
        if (!isActive(recording) || recording.probe !== probe || !probe.pending) return;
        probe.pending = false;
        probe.misses = 0;
        recording.stats.paintedSamples += 1;
        try { sample(recording, 'pre-paint'); } catch (error) { note(error, recording); }
      });
      probe.observer.observe(box);
      doc.documentElement.appendChild(host);
      recording.probe = probe;
    } catch (error) {
      note(error, recording);
      recording.probe = false;
    } finally { transitioning = previousTransition; }
  }

  // Each step runs on its own: a page that breaks one must not strand the other.
  function releaseProbe(probe, recording) {
    var released = true;
    if (probe.observer) {
      try {
        probe.observer.disconnect();
        probe.observer = null;
      } catch (error) { note(error, recording); released = false; }
    }
    try {
      if (probe.host.parentNode) probe.host.parentNode.removeChild(probe.host);
    } catch (error) { note(error, recording); released = false; }
    return released;
  }

  function removeProbe(recording) {
    var probe = recording && recording.probe;
    if (!probe) return true;
    var previousTransition = transitioning;
    transitioning = true;
    try {
      if (releaseProbe(probe, recording)) {
        if (recording.probe === probe) recording.probe = null;
        return true;
      }
      // Retain ownership until removal succeeds; never overwrite it with false.
      // stop() discards the recording, so the next start() retries this one.
      if (strayProbes.indexOf(probe) < 0) strayProbes.push(probe);
      return false;
    } finally { transitioning = previousTransition; }
  }

  function sweepStrayProbes(recording) {
    var previousTransition = transitioning;
    transitioning = true;
    try {
      strayProbes = strayProbes.filter(function (probe) { return !releaseProbe(probe, recording); });
    } finally { transitioning = previousTransition; }
  }

  function tick(recording) {
    if (!isActive(recording)) return;
    recording.raf = root.requestAnimationFrame(owned(recording, tick));
    try {
      var at = now();
      if (recording.lastFrameEpoch) {
        var gap = at - recording.lastFrameEpoch;
        if (!root.document.hidden) {
          if (gap > recording.stats.maxFrameGapMs) recording.stats.maxFrameGapMs = Math.round(gap);
          if (gap > 50) recording.stats.longFrames += 1;
        }
      }
      recording.lastFrameEpoch = at;
      recording.frame += 1;
      recording.stats.frames += 1;
      if (at - recording.startEpoch > recording.opts.maxDurationMs) {
        halt(recording, 'reached maxDurationMs (' + recording.opts.maxDurationMs + 'ms)');
        return;
      }
      if (!recording.probe) installProbe(recording);
      if (!isActive(recording)) return;
      var probe = recording.probe;
      if (probe && probe.pending) {
        // Last frame's probe never reported (removed by the page, or the
        // frame was skipped). Catch up here; give up on it after a few.
        probe.misses += 1;
        recording.stats.probeMisses += 1;
        sample(recording);
        if (!isActive(recording)) return;
        if (probe.misses >= 3 || !probe.host.isConnected) {
          var removed = removeProbe(recording);
          if (!isActive(recording)) return;
          if (removed) recording.probe = probe.misses >= 3 ? false : null;
        }
      }
      if (recording.probe) {
        recording.probe.flip = !recording.probe.flip;
        recording.probe.box.style.width = recording.probe.flip ? '2px' : '1px';
        recording.probe.pending = true;
      } else {
        sample(recording);
      }
    } catch (error) {
      note(error, recording);
    }
  }

  // ---- rows ----------------------------------------------------------------

  function checkRows(recording) {
    var rows = root.document.querySelectorAll('[data-ui-row]');
    var active = {};
    var fresh = [];
    if (rows.length > 1) {
      var seen = {};
      for (var i = 0; i < rows.length; i += 1) {
        var id = clip(rows[i].getAttribute('data-ui-row') || '', 80);
        if (!id) continue;
        if (seen[id]) {
          if (!active[id]) {
            active[id] = true;
            if (!recording.duplicates[id]) fresh.push(id);
          }
        } else {
          seen[id] = true;
        }
      }
    }
    if (!isActive(recording)) return;
    recording.duplicates = active;
    if (fresh.length) {
      recording.stats.duplicateRows += fresh.length;
      push(recording, { t: elapsed(recording), kind: 'duplicate_rows', ids: fresh.slice(0, 20) });
    }
  }

  // ---- mounts --------------------------------------------------------------

  function marked(node) {
    var list = [];
    if (!node || node.nodeType !== 1) return list;
    if (node.hasAttribute('data-ui-mount')) list.push(node);
    if (node.firstElementChild) {
      var inner = node.querySelectorAll('[data-ui-mount]');
      for (var i = 0; i < inner.length; i += 1) list.push(inner[i]);
    }
    return list;
  }
  // Only MessageArea needs causal evidence. These optional, bounded details
  // ride the existing mount/note timeline; they never feed anomaly detectors.
  function diagnosticNode(node) {
    if (!node || node.nodeType !== 1) return null;
    var label = node.tagName.toLowerCase();
    ['chat-view', 'chat-column', 'message-area-wrapper', 'empty-hero'].forEach(function (name) {
      if (node.classList.contains(name)) label += '.' + name;
    });
    var mount = node.getAttribute('data-ui-mount');
    return label + (mount ? '[' + cleanValue(mount) + ']' : '');
  }
  function diagnosticState(carrier) {
    var state = {};
    if (!carrier) return state;
    // Explicit allowlist: never copy text, titles, raw session ids or paths.
    ['surface', 'session', 'messages', 'loading', 'streaming', 'composer'].forEach(function (key) {
      if (carrier.hasAttribute('data-ui-' + key)) state[key] = cleanValue(carrier.getAttribute('data-ui-' + key));
    });
    if (typeof carrier.__flightRecorderState === 'function') {
      var live = carrier.__flightRecorderState();
      if (live) {
        ['showEmptyHero', 'isEmptyState', 'mirrorWaiting', 'voiceCallActive'].forEach(function (key) {
          if (typeof live[key] === 'boolean') state[key] = live[key];
        });
        ['chatSurface', 'presentedSurface', 'transcriptSurface'].forEach(function (key) {
          if (live[key] === null || /^(new|cleared|loading|active)$/.test(live[key])) state[key] = live[key];
        });
        ['session', 'transcriptSession'].forEach(function (key) {
          if (/^(none|s:[a-z0-9]{6})$/.test(live[key])) state[key] = live[key];
        });
        ['messages', 'transcriptMessages'].forEach(function (key) {
          if (live[key] === null || (Number.isInteger(live[key]) && live[key] >= 0)) state[key] = live[key] === null ? null : String(live[key]);
        });
      }
    }
    return state;
  }
  function diagnosticVisibility() {
    var areas = root.document.querySelectorAll('[data-ui-mount="MessageArea"]');
    var visible = 0;
    for (var i = 0; i < areas.length; i += 1) {
      if (areas[i].checkVisibility ? areas[i].checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }) : areas[i].getClientRects().length > 0) visible += 1;
    }
    return { document: root.document.hidden ? 'hidden' : 'visible', messageAreas: areas.length,
      visibleMessageAreas: visible, hero: Boolean(root.document.querySelector('.empty-hero')) };
  }
  function diagnosticId(recording, node) {
    if (!recording.nodeIds.has(node)) recording.nodeIds.set(node, ++recording.nextNodeId);
    return recording.nodeIds.get(node);
  }
  function diagnosticStack() {
    // Emit only filename:line:column, including for bare/Windows sourceURLs.
    // Unknown frame formats are redacted, never copied as potentially private paths.
    return (new Error().stack || '').split('\n').slice(1, 10).map(function (line) {
      var location = line.match(/([^\s()]+):(\d+):(\d+)\)?$/);
      if (!location) return '[unrecognized stack frame]';
      var file = location[1].split(/[?#]/)[0].split(/[\\/]/).pop();
      if (file !== '<anonymous>' && !/^[\w.$-]+$/.test(file)) return '[unrecognized stack frame]';
      return clip(scrub(file + ':' + location[2] + ':' + location[3]), 240);
    }).join('\n');
  }
  var removalHooks = null;
  function installRemovalHooks(recording) {
    if (removalHooks) {
      removalHooks.active = true;
      removalHooks.methods.forEach(function (hook) {
        try { if (hook.proto[hook.name] === hook.original) hook.proto[hook.name] = hook.wrapper; }
        catch (error) { note(error, recording); }
      });
      return;
    }
    var hooks = removalHooks = { active: true, methods: [] };
    [[root.Element.prototype, 'remove', -1], [root.Node.prototype, 'removeChild', 0],
      [root.Node.prototype, 'replaceChild', 1]].forEach(function (spec) {
      var proto = spec[0], name = spec[1], index = spec[2];
      var original = proto[name];
      if (typeof original !== 'function') return;
      var wrapper = function () {
        var recording = S, captured = [];
        if (hooks.active && recording && recording.active) {
          try {
            var removed = index < 0 ? this : arguments[index];
            var parent = removed && removed.parentNode;
            var nodes = marked(removed);
            for (var i = 0; i < nodes.length; i += 1) {
              var node = nodes[i];
              if (node.getAttribute('data-ui-mount') !== 'MessageArea' || !node.isConnected) continue;
              var carrier = node.closest('[data-ui-state="chat"]');
              captured.push({ node: node, root: removed, parent: parent, detail: {
                source: name, at: elapsed(recording), removed: diagnosticNode(removed),
                parent: diagnosticNode(parent), state: diagnosticState(carrier), stack: diagnosticStack() } });
            }
          } catch (error) { note(error, recording); }
        }
        // A failed/no-op native call must leave no evidence for a later mutation.
        var result = original.apply(this, arguments);
        try {
          if (S === recording && S && S.active) captured.forEach(function (evidence) {
            if (evidence.root.parentNode !== evidence.parent && isActive(recording)) recording.removalEvidence.set(evidence.node, evidence);
          });
        } catch (error) { note(error, recording); }
        return result;
      };
      try { proto[name] = wrapper; hooks.methods.push({ proto: proto, name: name, original: original, wrapper: wrapper }); }
      catch (error) { note(error, recording); }
    });
  }
  function releaseRemovalHooks(recording) {
    if (!removalHooks) return;
    removalHooks.active = false;
    // All-or-nothing, like the network hooks: a later page wrapper must not
    // be dropped, and a subsequent start must re-arm every method together.
    try {
      if (!removalHooks.methods.every(function (hook) { return hook.proto[hook.name] === hook.wrapper; })) return;
    } catch (error) { note(error, recording); return; }
    var restored = true;
    removalHooks.methods.forEach(function (hook) {
      try { hook.proto[hook.name] = hook.original; }
      catch (error) { restored = false; note(error, recording); }
    });
    // A frozen prototype may retain our now-inert wrapper. Still return the
    // recording, and remember all methods so a later start can re-arm them.
    if (restored) removalHooks = null;
  }
  function tryDiagnostic(recording, read) {
    try { return read(); }
    catch (error) { note(error, recording); return { unavailable: true }; }
  }
  // Rewind only parent links, never the DOM. Current .contains() relationships
  // cannot attribute a batch: an early removal may have been undone, or a
  // descendant may have moved again after its ancestor disconnected it.
  function disconnectingRemoval(node, records) {
    var parents = new WeakMap();
    function lineage() {
      var path = [], current = node;
      while (current && path.length < 512) {
        path.push(current);
        if (current === root.document) return path;
        current = parents.has(current) ? parents.get(current) : current.parentNode;
      }
      return current ? null : path; // excessive/unknown ancestry is ambiguous
    }
    var path = lineage();
    if (!path || path.indexOf(root.document) >= 0) return null;
    for (var i = records.length - 1; i >= 0; i -= 1) {
      var record = records[i];
      if (record.type !== 'childList') continue;
      var j;
      for (j = 0; j < record.addedNodes.length; j += 1) parents.set(record.addedNodes[j], null);
      for (j = 0; j < record.removedNodes.length; j += 1) parents.set(record.removedNodes[j], record.target);
      path = lineage();
      if (!path) return null;
      if (path.indexOf(root.document) < 0) continue;
      // The first connected pre-mutation state, walking backwards, identifies
      // the final disconnect. Reinserted transient removals cannot win here.
      var candidates = [];
      for (j = 0; j < record.removedNodes.length; j += 1) {
        if (path.indexOf(record.removedNodes[j]) >= 0) candidates.push(record.removedNodes[j]);
      }
      return candidates.length === 1 ? { root: candidates[0], parent: record.target } : null;
    }
    return null;
  }
  function mountDiagnostic(recording, node, removed, parent, uniqueRemoval, ambiguous) {
    var carrier = (node.closest && node.closest('[data-ui-state="chat"]'))
      || (parent && parent.closest && parent.closest('[data-ui-state="chat"]'));
    var observed = diagnosticState(carrier);
    if (!isActive(recording)) return;
    var evidence = removed && recording.removalEvidence.get(node);
    recording.removalEvidence.delete(node);
    // Multiple removals of the same root in one delivery are ambiguous: never
    // attach a transient call's state/stack to the eventual real unmount.
    var matched = evidence && uniqueRemoval && evidence.root === removed && evidence.parent === parent;
    var result = (matched && evidence.detail) || { source: 'MutationObserver (no synchronous stack)',
      removed: removed ? diagnosticNode(removed) : null, parent: diagnosticNode(parent) };
    if (ambiguous) result.ambiguous = true;
    result.node = diagnosticId(recording, node);
    result.observed = observed;
    result.visibility = diagnosticVisibility();
    return result;
  }

  function countMount(recording, name, delta) {
    var counts = recording.stats.mounts[name] || (recording.stats.mounts[name] = { mounted: 0, unmounted: 0 });
    if (delta > 0) counts.mounted += 1; else counts.unmounted += 1;
  }
  function onMutations(recording, records) {
    if (!isActive(recording)) return;
    try {
      var removed = [];
      var removalCounts = new WeakMap();
      var added = [];
      var i;
      var j;
      for (i = 0; i < records.length; i += 1) {
        var record = records[i];
        if (record.type !== 'childList') continue;
        for (j = 0; j < record.removedNodes.length; j += 1) {
          if (record.removedNodes[j].nodeType === 1) {
            var removedNode = record.removedNodes[j];
            removed.push(removedNode); recording.rowsDirty = true;
            removalCounts.set(removedNode, (removalCounts.get(removedNode) || 0) + 1);
          }
        }
        for (j = 0; j < record.addedNodes.length; j += 1) {
          if (record.addedNodes[j].nodeType === 1) { added.push(record.addedNodes[j]); recording.rowsDirty = true; }
        }
      }
      var t = elapsed(recording);
      for (i = 0; i < removed.length; i += 1) {
        var gone = marked(removed[i]);
        for (j = 0; j < gone.length; j += 1) {
          var el = gone[j];
          if (el.isConnected || !recording.mounted.has(el)) continue;
          recording.mounted.delete(el);
          var name = cleanValue(el.getAttribute('data-ui-mount'));
          countMount(recording, name, -1);
          var unmount = { t: t, kind: 'mount', name: name, op: 'unmount' };
          if (name === 'MessageArea') {
            unmount.diagnostic = tryDiagnostic(recording, function () {
              var cause = disconnectingRemoval(el, records);
              return mountDiagnostic(recording, el, cause && cause.root, cause && cause.parent,
                cause && removalCounts.get(cause.root) === 1, !cause);
            });
            if (!isActive(recording)) return;
            recording.messageAreaGap = true;
            recording.gapSampled = false;
          }
          push(recording, unmount);
        }
      }
      for (i = 0; i < added.length; i += 1) {
        var fresh = marked(added[i]);
        for (j = 0; j < fresh.length; j += 1) {
          var node = fresh[j];
          if (!node.isConnected) { recording.stats.transientMounts += 1; continue; }
          if (recording.mounted.has(node)) continue;
          recording.mounted.add(node);
          var label = cleanValue(node.getAttribute('data-ui-mount'));
          countMount(recording, label, 1);
          var mount = { t: t, kind: 'mount', name: label, op: 'mount' };
          if (label === 'MessageArea') {
            mount.diagnostic = tryDiagnostic(recording, function () { return mountDiagnostic(recording, node, null, node.parentNode); });
            if (!isActive(recording)) return;
            recording.messageAreaGap = false;
          }
          push(recording, mount);
        }
      }
    } catch (error) {
      note(error, recording);
    } finally {
      // Expire evidence even for ignored mutations, failed reads or a reader
      // that stopped/restarted the recorder during this delivery.
      recording.removalEvidence = new WeakMap();
    }
  }
  function baselineMounts(recording) {
    var counts = {};
    var present = root.document.querySelectorAll('[data-ui-mount]');
    for (var i = 0; i < present.length; i += 1) {
      recording.mounted.add(present[i]);
      var name = cleanValue(present[i].getAttribute('data-ui-mount'));
      counts[name] = (counts[name] || 0) + 1;
    }
    return counts;
  }

  // ---- layout shift --------------------------------------------------------

  function describeNode(node) {
    if (!node || node.nodeType !== 1) return null;
    var tag = node.tagName.toLowerCase();
    var cls = typeof node.className === 'string' && node.className.trim() ? '.' + node.className.trim().split(/\s+/)[0] : '';
    var owner = node.closest ? node.closest('[data-ui-mount]') : null;
    var where = owner ? ' in ' + cleanValue(owner.getAttribute('data-ui-mount')) : '';
    return clip(tag + cls + where, 80);
  }
  function onShifts(recording, list) {
    if (!isActive(recording)) return;
    try {
      var entries = list.getEntries();
      for (var i = 0; i < entries.length; i += 1) {
        var shift = entries[i];
        var value = Number(shift.value) || 0;
        var input = Boolean(shift.hadRecentInput);
        var ls = recording.stats.layoutShift;
        ls.count += 1;
        if (input) ls.inputTotal += value; else ls.total += value;
        var sources = [];
        var raw = shift.sources || [];
        for (var j = 0; j < raw.length && sources.length < 5; j += 1) {
          var label = describeNode(raw[j].node);
          if (label) sources.push(label);
          if (label && !input) recording.shiftSources[label] = (recording.shiftSources[label] || 0) + value;
        }
        if (value >= 0.001) {
          var at = typeof shift.startTime === 'number' && root.performance && typeof root.performance.timeOrigin === 'number'
            ? Math.max(0, Math.round(root.performance.timeOrigin + shift.startTime - recording.startEpoch))
            : elapsed(recording);
          push(recording, { t: at, kind: 'layout_shift', value: Number(value.toFixed(4)), input: input, sources: sources });
        }
      }
    } catch (error) {
      note(error, recording);
    }
  }

  // ---- errors --------------------------------------------------------------

  // Own data property, read without running a getter.
  function ownData(value, key) {
    var desc = Object.getOwnPropertyDescriptor(value, key);
    return desc && 'value' in desc ? { value: desc.value } : null;
  }
  // A page object as short JSON-like text: own data properties only (never a
  // getter or toJSON, so no page code runs), at most 8 entries and 3 levels,
  // so console.error(bigStore) stays as cheap as it is without the recorder.
  function briefValue(value, depth) {
    if (typeof value === 'string') return JSON.stringify(clip(value, 80));
    if (typeof value === 'function') return '[function]';
    if (value === null || typeof value !== 'object') return String(value);
    var list = Array.isArray(value);
    if (depth > 2) return list ? '[…]' : '{…}';
    var keys = list ? null : Object.keys(value);
    var length = list ? ownData(value, 'length') : null;
    var count = list ? (length && typeof length.value === 'number' ? length.value : 0) : keys.length;
    var parts = [];
    for (var i = 0; i < count && i < 8; i += 1) {
      var key = list ? String(i) : keys[i];
      var item = ownData(value, key);
      var shown = item ? briefValue(item.value, depth + 1) : list ? 'undefined' : '[getter]';
      parts.push(list ? shown : JSON.stringify(key) + ':' + shown);
    }
    if (count > 8) parts.push('…');
    return list ? '[' + parts.join(',') + ']' : '{' + parts.join(',') + '}';
  }
  function describeValue(value) {
    try {
      if (value instanceof Error) return value.name + ': ' + value.message;
      if (typeof value === 'string') return value;
      if (value && typeof value === 'object') {
        var message = ownData(value, 'message');
        if (message && typeof message.value === 'string') {
          var name = ownData(value, 'name');
          return (name && typeof name.value === 'string' && name.value ? name.value + ': ' : '') + message.value;
        }
      }
      return briefValue(value, 0);
    } catch (error) {
      return '[unreadable ' + typeof value + ']';
    }
  }
  function recordError(recording, source, message) {
    var entry = { t: elapsed(recording), kind: 'error', source: source, message: clip(scrub(message || '(no message)'), 300) };
    if (!isActive(recording)) return;
    recording.stats.errors += 1;
    push(recording, entry);
  }
  function onError(recording, event) {
    try {
      var target = event && event.target;
      if (target && target !== root && target.nodeType === 1) {
        // A resource (img/script/link) failed to load.
        var url = target.currentSrc || target.src || target.href;
        if (url) recordRequest(recording, 'GET', cleanUrl(url), { error: 'resource ' + target.tagName.toLowerCase() + ' failed' });
        return;
      }
      recordError(recording, 'error', event && (event.message || describeValue(event.error)));
    } catch (error) {
      note(error, recording);
    }
  }
  function onRejection(recording, event) {
    try { recordError(recording, 'rejection', describeValue(event && event.reason)); } catch (error) { note(error, recording); }
  }

  // ---- requests ------------------------------------------------------------

  function recordRequest(recording, method, url, outcome) {
    if (!isActive(recording)) return;
    var entry = { t: elapsed(recording), kind: 'request', method: String(method || 'GET').toUpperCase(), url: url };
    if (typeof outcome.status === 'number') entry.status = outcome.status;
    if (outcome.error) entry.error = clip(scrub(outcome.error), 120);
    if (outcome.aborted) entry.aborted = true;
    if (!isActive(recording)) return;
    if (!outcome.aborted) recording.stats.failedRequests += 1;
    push(recording, entry);
  }

  var hooks = null; // installed page hooks, kept across recordings in this document

  function installHooks(recording) {
    if (hooks) { hooks.active = true; return; }
    hooks = { active: true, xhr: typeof WeakMap === 'function' ? new WeakMap() : null };
    var h = hooks;
    // console.error
    try {
      if (root.console && typeof root.console.error === 'function') {
        var originalError = root.console.error;
        var describing = false;
        var wrappedError = function error() {
          var recording = S;
          // describing: a Proxy trap that logs while we read its object must
          // not recurse through us.
          if (h.active && isActive(recording) && recording.opts.console && !describing) {
            describing = true;
            try {
              var parts = [];
              for (var i = 0; i < arguments.length && i < 6; i += 1) parts.push(describeValue(arguments[i]));
              recordError(recording, 'console', parts.join(' '));
            } catch (failure) { note(failure, recording); }
            describing = false;
          }
          return originalError.apply(this, arguments);
        };
        root.console.error = wrappedError;
        h.ownsConsole = function () { return root.console.error === wrappedError; };
        h.restoreConsole = function () { root.console.error = originalError; };
      }
    } catch (error) { note(error, recording); }
    // fetch: hand back a promise that settles exactly like the original
    // (same value or same rejection) so unhandled rejections stay unhandled.
    // The one difference while recording: the page's handlers run one
    // microtask later, because observing a rejection without handling it
    // takes a chained promise. Not recording, the original promise is returned.
    try {
      if (typeof root.fetch === 'function') {
        var originalFetch = root.fetch;
        // One declared parameter, like the native fetch (fetch.length === 1).
        var wrappedFetch = function fetch(input) {
          var recording = S;
          var pending = originalFetch.apply(this, arguments);
          if (!h.active || !isActive(recording) || !recording.opts.network || !pending || typeof pending.then !== 'function') return pending;
          var init = arguments[1];
          var method = 'GET';
          var url = '';
          try {
            method = (init && init.method) || (input && typeof input === 'object' && input.method) || 'GET';
            url = cleanUrl(typeof input === 'string' ? input : input && (input.url || input.href) || String(input));
          } catch (error) { note(error, recording); }
          return pending.then(function (response) {
            try { if (response && response.status >= 400) recordRequest(recording, method, url, { status: response.status }); } catch (error) { note(error, recording); }
            return response;
          }, function (reason) {
            try {
              var aborted = Boolean(reason && reason.name === 'AbortError');
              recordRequest(recording, method, url, { error: describeValue(reason), aborted: aborted });
            } catch (error) { note(error, recording); }
            throw reason;
          });
        };
        root.fetch = wrappedFetch;
        h.ownsFetch = function () { return root.fetch === wrappedFetch; };
        h.restoreFetch = function () { root.fetch = originalFetch; };
      }
    } catch (error) { note(error, recording); }
    // XMLHttpRequest. One state object per XHR for its whole life, and one set
    // of listeners, added on its first send while recording. open() replaces
    // the request the state describes. When a request finishes, readystatechange
    // to DONE comes first; that listener snapshots the current request and its
    // status, so abort/timeout/loadend describe the request that just ended
    // even if a page handler already reopened the XHR (a retry). A reused XHR
    // therefore reports each failure once, under its own URL.
    //
    // A page handler that ran before that listener (an onreadystatechange set
    // before the first send) can reopen the XHR inside the DONE dispatch, so
    // our listener then sees readyState 1. open() takes the snapshot instead:
    // the XHR is still DONE there. Chromium fires no load/loadend for an HTTP
    // response reopened that way, so that ending is reported at once; an
    // error, abort or timeout still gets its events, which report it.
    try {
      var proto = root.XMLHttpRequest && root.XMLHttpRequest.prototype;
      if (proto && h.xhr) {
        var originalOpen = proto.open;
        var originalSend = proto.send;
        var settle = function (info) {
          if (!info || info.settled) return;
          var recording = info.recording;
          info.settled = true;
          if (!h.active || !isActive(recording) || !recording.opts.network) return;
          if (info.status >= 400) recordRequest(recording, info.method, info.url, { status: info.status });
          else if (info.status === 0) {
            recordRequest(recording, info.method, info.url, {
              error: info.aborted ? 'aborted' : info.timeout ? 'timeout' : 'network error',
              aborted: info.aborted,
            });
          }
        };
        // Once per request, while the XHR is DONE with it.
        var snapshot = function (xhr, state) {
          var request = state.request;
          if (!request || request.ended || xhr.readyState !== 4) return;
          request.ended = true;
          // An earlier ending whose loadend never came is not overwritten unseen.
          settle(state.ending);
          state.ending = { recording: request.recording, method: request.method, url: request.url, status: xhr.status, aborted: false, timeout: false };
        };
        var wrappedOpen = function open(method, url) {
          var recording = S;
          var state = null;
          var previous = null;
          try {
            state = h.xhr.get(this);
            if (!state) { state = { request: null, ending: null, hooked: false }; h.xhr.set(this, state); }
            previous = state.request;
            if (state.hooked) {
              snapshot(this, state);
              if (state.ending && state.ending.status > 0) { settle(state.ending); state.ending = null; }
            }
            state.request = { recording: recording, method: String(method || 'GET'), url: cleanUrl(url) };
          } catch (error) { note(error, recording); state = null; }
          try {
            return originalOpen.apply(this, arguments);
          } catch (error) {
            // A refused open() leaves the earlier request in place.
            if (state) state.request = previous;
            throw error;
          }
        };
        var hookXhr = function (xhr, state) {
          state.hooked = true;
          xhr.addEventListener('readystatechange', function () {
            // DONE (4): the current request is the one ending. A reopened XHR is at 1.
            try { snapshot(xhr, state); } catch (error) { note(error, state.request && state.request.recording); }
          });
          xhr.addEventListener('abort', function () { if (state.ending) state.ending.aborted = true; });
          xhr.addEventListener('timeout', function () { if (state.ending) state.ending.timeout = true; });
          xhr.addEventListener('loadend', function () {
            try {
              // A page that stopped readystatechange's propagation hid DONE from us.
              snapshot(xhr, state);
              var info = state.ending;
              state.ending = null;
              settle(info);
            } catch (error) { note(error, state.request && state.request.recording); }
          });
        };
        var wrappedSend = function send() {
          var recording = S;
          var claimed = null;
          var previousOwner = null;
          try {
            var state = h.xhr.get(this);
            if (state && h.active && isActive(recording) && recording.opts.network) {
              if (state.request) {
                claimed = state.request;
                previousOwner = claimed.recording;
                claimed.recording = recording;
              }
              if (!state.hooked) hookXhr(this, state);
            }
          } catch (error) { note(error, recording); }
          try {
            return originalSend.apply(this, arguments);
          } catch (error) {
            // A refused send() leaves the request with whoever owned it. A
            // synchronous request that failed has already ended under its new
            // owner, so there is nothing to hand back.
            if (claimed && !claimed.ended) claimed.recording = previousOwner;
            throw error;
          }
        };
        proto.open = wrappedOpen;
        proto.send = wrappedSend;
        h.ownsXhr = function () { return proto.open === wrappedOpen && proto.send === wrappedSend; };
        h.restoreXhr = function () {
          proto.open = originalOpen;
          proto.send = originalSend;
        };
      }
    } catch (error) { note(error, recording); }
  }

  // All or nothing: when every wrapper is still the outermost one, put the
  // originals back and forget the hooks. If the page wrapped any of them after
  // us, unwrapping would drop its wrapper, so ours all stay as inert
  // pass-throughs (active=false) and the next start() simply re-arms them.
  function releaseHooks(recording) {
    if (!hooks) return;
    hooks.active = false;
    var h = hooks;
    try {
      var ours = (!h.ownsConsole || h.ownsConsole()) && (!h.ownsFetch || h.ownsFetch()) && (!h.ownsXhr || h.ownsXhr());
      if (!ours) return;
      if (h.restoreConsole) h.restoreConsole();
      if (h.restoreFetch) h.restoreFetch();
      if (h.restoreXhr) h.restoreXhr();
      hooks = null;
    } catch (error) {
      note(error, recording);
    }
  }

  // ---- lifecycle -----------------------------------------------------------

  function onVisibility(recording) {
    if (!isActive(recording)) return;
    try {
      push(recording, { t: elapsed(recording), kind: 'visibility', state: root.document.hidden ? 'hidden' : 'visible' });
      recording.lastFrameEpoch = 0;
    } catch (error) { note(error, recording); }
  }
  function storageKey(recording) { return KEY_PREFIX + recording.id; }
  // The handoff shares the host app's sessionStorage quota, and is written in
  // pagehide, possibly before the app's own pagehide writes. Keep it small.
  var HANDOFF_MAX_CHARS = 1000000;
  function handoffText(recording) {
    var text = JSON.stringify(serialize(recording));
    if (text.length <= HANDOFF_MAX_CHARS) return text;
    // Too long: keep the newest entries that fit and say how many went. These
    // are the EARLIEST entries, so not the size cap's truncated/dropped (which
    // count later entries never kept).
    var saved = serialize(recording);
    var kept = saved.timeline;
    while (kept.length > 1 && text.length > HANDOFF_MAX_CHARS) {
      // Proportional cut with 10% headroom: one pass, rarely two.
      kept = kept.slice(kept.length - Math.max(1, Math.floor(kept.length * 0.9 * HANDOFF_MAX_CHARS / text.length)));
      saved.timeline = [{ t: kept[0].t, kind: 'note', message: (recording.timeline.length - kept.length) + ' earlier entries dropped to fit the page-load handoff' }].concat(kept);
      saved.stats = JSON.parse(JSON.stringify(recording.stats));
      saved.stats.handoffDropped += recording.timeline.length - kept.length;
      saved.stats.handoffDroppedBeforeMs = Math.max(saved.stats.handoffDroppedBeforeMs, kept[0].t);
      text = JSON.stringify(saved);
    }
    return text.length <= HANDOFF_MAX_CHARS ? text : null;
  }
  function removeHandoff(id) {
    try { root.sessionStorage.removeItem(KEY_PREFIX + id); } catch (error) { /* storage blocked */ }
  }
  // A handoff nothing resumed (the next load went to another origin and came
  // back, or the tool side gave up first) is dead weight in the app's storage.
  function removeStaleHandoffs() {
    try {
      var storage = root.sessionStorage;
      var stale = [];
      for (var i = 0; i < storage.length; i += 1) {
        var key = storage.key(i);
        if (key && key.lastIndexOf(KEY_PREFIX, 0) === 0) stale.push(key);
      }
      for (var j = 0; j < stale.length; j += 1) storage.removeItem(stale[j]);
    } catch (error) { /* storage blocked */ }
  }
  function onPageHide(recording, event) {
    if (!isActive(recording) || !recording.opts.persist) return;
    if (event && event.persisted) recording.bfcached = true;
    try {
      var text = handoffText(recording);
      if (text) root.sessionStorage.setItem(storageKey(recording), text);
    } catch (error) {
      note(error, recording);
    }
  }
  function onPageShow(recording, event) {
    if (!recording || !event || !event.persisted) return;
    try { root.sessionStorage.removeItem(storageKey(recording)); } catch (error) { /* storage blocked */ }
    push(recording, { t: elapsed(recording), kind: 'note', message: 'page restored from the back/forward cache' });
  }

  function serialize(recording) {
    return {
      v: VERSION, id: recording.id, startEpoch: recording.startEpoch, opts: recording.opts, timeline: recording.timeline, stats: recording.stats,
      last: recording.last, frame: recording.frame, initialMounts: recording.initialMounts, shiftSources: recording.shiftSources,
    };
  }

  function normalizeOptions(raw) {
    var input = raw && typeof raw === 'object' ? raw : {};
    var opts = {};
    for (var key in DEFAULTS) opts[key] = DEFAULTS[key];
    if (typeof input.maxEntries === 'number' && input.maxEntries > 0) opts.maxEntries = Math.min(50000, Math.floor(input.maxEntries));
    if (typeof input.maxDurationMs === 'number' && input.maxDurationMs > 0) opts.maxDurationMs = Math.min(3600000, input.maxDurationMs);
    if (input.persist === false) opts.persist = false;
    if (input.console === false) opts.console = false;
    if (input.network === false) opts.network = false;
    opts.fields = [];
    if (Array.isArray(input.fields)) {
      for (var i = 0; i < input.fields.length; i += 1) {
        var field = String(input.fields[i]).replace(/^data-ui-/, '');
        if (/^[a-z0-9][a-z0-9-]*$/.test(field) && !RESERVED[field]) opts.fields.push(field);
        else throw new Error('invalid field name: ' + input.fields[i]);
      }
    }
    opts.selectorList = [];
    var selectors = input.selectors;
    if (Array.isArray(selectors)) {
      for (var s = 0; s < selectors.length; s += 1) {
        var text = String(selectors[s]);
        var eq = text.indexOf('=');
        if (eq < 1) throw new Error('selector must be "name=css": ' + text);
        opts.selectorList.push([text.slice(0, eq).trim(), text.slice(eq + 1).trim()]);
      }
    } else if (selectors && typeof selectors === 'object') {
      for (var name in selectors) opts.selectorList.push([name, String(selectors[name])]);
    }
    for (var p = 0; p < opts.selectorList.length; p += 1) {
      var pair = opts.selectorList[p];
      if (!/^[A-Za-z0-9_-]+$/.test(pair[0]) || pair[0] === 'path') throw new Error('invalid selector name: ' + pair[0]);
      root.document.querySelectorAll(pair[1]); // throws on an invalid selector
    }
    var cyclic = Array.isArray(input.cyclic) ? input.cyclic.map(String) : ANALYZER.DEFAULT_CYCLIC_FIELDS.slice();
    if (!Array.isArray(input.cyclic)) for (var c = 0; c < opts.selectorList.length; c += 1) cyclic.push(opts.selectorList[c][0]);
    opts.cyclic = cyclic;
    opts.scope = Array.isArray(input.scope) ? input.scope.map(String) : ANALYZER.DEFAULT_SCOPE_FIELDS.slice();
    return opts;
  }

  function freshStats() {
    return {
      frames: 0, stateChanges: 0, maxFrameGapMs: 0, longFrames: 0,
      layoutShift: { total: 0, inputTotal: 0, count: 0, top: [] },
      mounts: {}, transientMounts: 0, errors: 0, failedRequests: 0, duplicateRows: 0,
      segments: 1, lostSegments: 0, truncated: false, dropped: 0, internalErrors: 0,
      handoffDropped: 0, handoffDroppedBeforeMs: 0,
      sampleMsTotal: 0, sampleMsMax: 0, paintedSamples: 0, probeMisses: 0,
    };
  }

  function withDefaults(stats) {
    var merged = freshStats();
    if (stats && typeof stats === 'object') for (var key in stats) merged[key] = stats[key];
    return merged;
  }

  function activate(recording) {
    recording.active = true;
    recording.mounted = typeof WeakSet === 'function' ? new WeakSet() : { has: function () { return false; }, add: function () {}, delete: function () {} };
    recording.rowsDirty = true;
    recording.nodeIds = new WeakMap();
    recording.nextNodeId = 0;
    recording.removalEvidence = new WeakMap();
    recording.messageAreaGap = false;
    recording.gapSampled = false;
    installRemovalHooks(recording);
    recording.duplicates = recording.duplicates || {};
    recording.lastFrameEpoch = 0;
    recording.probe = null;
    sweepStrayProbes(recording);
    installHooks(recording);
    try {
      recording.observer = new MutationObserver(owned(recording, onMutations));
      recording.observer.observe(root.document, { childList: true, subtree: true });
    } catch (error) { note(error, recording); }
    try {
      if (typeof PerformanceObserver === 'function') {
        recording.shifts = new PerformanceObserver(owned(recording, onShifts));
        recording.shifts.observe({ type: 'layout-shift', buffered: false });
      }
    } catch (error) { recording.shifts = null; /* layout-shift is Chromium-only */ }
    recording.listeners = {
      error: owned(recording, onError), rejection: owned(recording, onRejection),
      visibility: owned(recording, onVisibility), hide: owned(recording, onPageHide), show: owned(recording, onPageShow),
    };
    root.addEventListener('error', recording.listeners.error, true);
    root.addEventListener('unhandledrejection', recording.listeners.rejection, true);
    root.document.addEventListener('visibilitychange', recording.listeners.visibility, true);
    root.addEventListener('pagehide', recording.listeners.hide, true);
    root.addEventListener('pageshow', recording.listeners.show, true);
    recording.raf = root.requestAnimationFrame(owned(recording, tick));
  }

  function cleanup(recording) {
    var previousTransition = transitioning;
    transitioning = true;
    try {
      // Ownership reads, restoration and even probe removal can run page code.
      // Use the captured recording and isolate failures throughout cleanup.
      try { releaseHooks(recording); } catch (error) { note(error, recording); }
      try { releaseRemovalHooks(recording); } catch (error) { note(error, recording); }
      try { root.cancelAnimationFrame(recording.raf); } catch (error) { /* gone */ }
      try { removeProbe(recording); } catch (error) { note(error, recording); }
      try { if (recording.observer) { recording.observer.disconnect(); } } catch (error) { note(error, recording); }
      try { if (recording.shifts) { recording.shifts.disconnect(); } } catch (error) { note(error, recording); }
      try {
        root.removeEventListener('error', recording.listeners.error, true);
        root.removeEventListener('unhandledrejection', recording.listeners.rejection, true);
        root.document.removeEventListener('visibilitychange', recording.listeners.visibility, true);
        root.removeEventListener('pagehide', recording.listeners.hide, true);
        root.removeEventListener('pageshow', recording.listeners.show, true);
      } catch (error) { note(error, recording); }
      // Nothing resumes a halted recording, so its handoff must not remain.
      removeHandoff(recording.id);
    } finally { transitioning = previousTransition; }
  }
  function halt(recording, reason, deferCleanup) {
    if (!isActive(recording)) return;
    recording.active = false;
    recording.endEpoch = now();
    if (reason !== 'stopped') recording.timeline.push({ t: Math.round(recording.endEpoch - recording.startEpoch), kind: 'note', message: 'recording stopped: ' + reason });
    if (!deferCleanup) cleanup(recording);
  }

  function build(recording) {
    var timeline = recording.timeline.slice();
    // Layout shifts carry their own frame time; keep everything in time order.
    var indexed = timeline.map(function (entry, i) { return { entry: entry, i: i }; });
    indexed.sort(function (a, b) { return (a.entry.t - b.entry.t) || (a.i - b.i); });
    timeline = indexed.map(function (item) { return item.entry; });
    var ls = recording.stats.layoutShift;
    ls.total = Number(ls.total.toFixed(4));
    ls.inputTotal = Number(ls.inputTotal.toFixed(4));
    ls.top = Object.keys(recording.shiftSources).map(function (source) {
      return { source: source, value: Number(recording.shiftSources[source].toFixed(4)) };
    }).sort(function (a, b) { return b.value - a.value; }).slice(0, 5);
    var stats = JSON.parse(JSON.stringify(recording.stats));
    stats.sampleMsAvg = stats.frames ? Number((stats.sampleMsTotal / stats.frames).toFixed(3)) : 0;
    stats.sampleMsTotal = Number(stats.sampleMsTotal.toFixed(2));
    stats.sampleMsMax = Number(stats.sampleMsMax.toFixed(3));
    if (recording.firstInternalError) stats.firstInternalError = recording.firstInternalError;
    var end = recording.endEpoch || now();
    var result = {
      version: VERSION,
      id: recording.id,
      startedAt: Math.round(recording.startEpoch),
      durationMs: Math.max(0, Math.round(end - recording.startEpoch)),
      initial: { mounts: recording.initialMounts },
      timeline: timeline,
      stats: stats,
      options: {
        fields: recording.opts.fields.slice(),
        selectors: recording.opts.selectorList.map(function (pair) { return pair[0] + '=' + pair[1]; }),
        cyclic: recording.opts.cyclic.slice(),
        scope: (recording.opts.scope || ANALYZER.DEFAULT_SCOPE_FIELDS).slice(),
      },
      recording: Boolean(recording.active),
    };
    try {
      result.anomalies = ANALYZER.analyzeRecording(result);
      result.text = ANALYZER.formatReport(result, { anomalies: result.anomalies });
    } catch (error) {
      result.anomalies = [];
      result.analysisError = clip(error && error.message ? error.message : error, 200);
      result.text = 'analysis failed: ' + result.analysisError;
    }
    return result;
  }

  function newId() {
    return 'fr-' + Math.round(now()).toString(36) + '-' + Math.floor(Math.random() * 1e9).toString(36);
  }

  function start(raw) {
    if (transitioning) return { ok: false, error: 'recorder lifecycle transition in progress' };
    transitioning = true;
    try {
      var input = raw && typeof raw === 'object' ? raw : {};
      if (S && S.active) {
        if (!input.restart) return { ok: false, error: 'already recording', id: S.id };
        halt(S, 'restarted');
      }
      var opts = normalizeOptions(input);
      removeStaleHandoffs();
      S = {
        id: typeof input.id === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(input.id) ? input.id : newId(),
        startEpoch: now(), opts: opts, timeline: [], stats: freshStats(), last: {}, frame: 0,
        shiftSources: {}, duplicates: {},
      };
      var recording = S;
      activate(recording);
      recording.initialMounts = baselineMounts(recording);
      sample(recording);
      return { ok: true, id: S.id, startedAt: Math.round(S.startEpoch), fields: Object.keys(S.last) };
    } catch (error) {
      if (S && S.active) halt(S, 'failed to start');
      S = null;
      return { ok: false, error: clip(error && error.message ? error.message : error, 200) };
    } finally { transitioning = false; }
  }

  function resume(config) {
    if (transitioning) return { ok: false, error: 'recorder lifecycle transition in progress' };
    transitioning = true;
    try {
      if (root.top !== root) return { ok: false, error: 'not the top frame' };
      if (!config || typeof config.id !== 'string') return { ok: false, error: 'missing id' };
      if (S && S.active) return { ok: S.id === config.id, id: S.id };
      var saved = null;
      try {
        var text = root.sessionStorage.getItem(KEY_PREFIX + config.id);
        if (text) {
          root.sessionStorage.removeItem(KEY_PREFIX + config.id);
          saved = JSON.parse(text);
        }
      } catch (error) { saved = null; }
      if (saved && saved.id === config.id && Array.isArray(saved.timeline)) {
        S = {
          id: saved.id, startEpoch: saved.startEpoch, opts: saved.opts, timeline: saved.timeline,
          stats: withDefaults(saved.stats), last: saved.last || {}, frame: saved.frame || 0,
          initialMounts: saved.initialMounts || {}, shiftSources: saved.shiftSources || {}, duplicates: {},
        };
        S.stats.segments += 1;
        activate(S);
        push(S, { t: elapsed(), kind: 'navigation', type: 'load', path: cleanPath() }, true);
      } else {
        var opts = normalizeOptions(config.opts || {});
        S = {
          id: config.id, startEpoch: typeof config.startEpoch === 'number' ? config.startEpoch : now(), opts: opts,
          timeline: [], stats: freshStats(), last: {}, frame: 0, initialMounts: {}, shiftSources: {}, duplicates: {},
        };
        S.stats.segments += 1;
        S.stats.lostSegments += 1;
        activate(S);
        push(S, { t: elapsed(), kind: 'navigation', type: 'load', path: cleanPath(), lost: true }, true);
      }
      // From an init script the document is still empty; a manual resume on a
      // loaded page records what is already there as mounted at the load.
      var present = root.document.querySelectorAll('[data-ui-mount]');
      for (var i = 0; i < present.length; i += 1) {
        if (S.mounted.has(present[i])) continue;
        S.mounted.add(present[i]);
        var name = cleanValue(present[i].getAttribute('data-ui-mount'));
        countMount(S, name, 1);
        push(S, { t: elapsed(), kind: 'mount', name: name, op: 'mount' });
      }
      return { ok: true, id: S.id, resumed: Boolean(saved) };
    } catch (error) {
      return { ok: false, error: clip(error && error.message ? error.message : error, 200) };
    } finally { transitioning = false; }
  }

  function mark(label) {
    var recording = S;
    try {
      if (!S || !S.active) return { ok: false, error: 'not recording' };
      var index = push(recording, { t: elapsed(), kind: 'mark', label: clip(label === undefined ? '' : label, 200) }, true);
      return { ok: index >= 0, index: index };
    } catch (error) {
      note(error, recording);
      return { ok: false, error: 'mark failed' };
    }
  }

  function stop() {
    if (transitioning) return { ok: false, error: 'recorder lifecycle transition in progress' };
    transitioning = true;
    try {
      if (!S) return lastResult ? lastResult : { ok: false, error: 'not recording' };
      var recording = S;
      if (recording.active) halt(recording, 'stopped', true);
      var result = build(recording);
      result.ok = true;
      lastResult = result;
      S = null;
      // Commit the result before any page-owned getter or restoration runs.
      try {
        cleanup(recording);
        // Preserve the existing internal-error guard, including cleanup faults.
        result.stats.internalErrors = recording.stats.internalErrors;
        if (recording.firstInternalError) result.stats.firstInternalError = recording.firstInternalError;
      } catch (error) { note(error, recording); }
      return result;
    } catch (error) {
      S = null;
      return { ok: false, error: clip(error && error.message ? error.message : error, 200) };
    } finally { transitioning = false; }
  }

  function snapshot() {
    try {
      if (!S) return lastResult ? lastResult : { ok: false, error: 'not recording' };
      var result = build(S);
      result.ok = true;
      return result;
    } catch (error) {
      return { ok: false, error: clip(error && error.message ? error.message : error, 200) };
    }
  }

  function peek() {
    return { recording: Boolean(S && S.active), id: S ? S.id : null, entries: S ? S.timeline.length : 0, t: elapsed(), frames: S ? S.stats.frames : 0 };
  }

  function signature(raw) {
    try { return readSignature(normalizeOptions(raw || (S ? { fields: S.opts.fields } : {}))); } catch (error) { return { error: String(error && error.message) }; }
  }

  try {
    if (existing && existing.peek && existing.peek().recording) existing.stop();
  } catch (error) { /* an older recorder that cannot stop */ }

  var api = {
    version: VERSION,
    start: start,
    mark: mark,
    stop: stop,
    peek: peek,
    snapshot: snapshot,
    signature: signature,
    resume: resume,
    lastResult: function () { return lastResult; },
    analyze: function (recording, options) { return ANALYZER.analyzeRecording(recording, options); },
    format: function (recording, options) { return ANALYZER.formatReport(recording, options); },
  };
  try {
    Object.defineProperty(root, '__flightRecorder', { value: api, configurable: true, writable: true, enumerable: false });
  } catch (error) {
    root.__flightRecorder = api;
  }
})();
