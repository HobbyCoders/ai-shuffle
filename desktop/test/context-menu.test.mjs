import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import vm from 'node:vm';

const source = await readFile(new URL('../dist/main/context-menu.js', import.meta.url), 'utf8');

function menu(overrides = {}) {
  const exports = {};
  let handler, template, popup;
  const replacements = [];
  const dictionary = [];
  const copied = [];
  const win = {
    webContents: {
      on(event, callback) {
        assert.equal(event, 'context-menu');
        handler = callback;
      },
      replaceMisspelling(word) { replacements.push(word); },
      session: { addWordToSpellCheckerDictionary(word) { dictionary.push(word); } },
    },
  };
  vm.runInNewContext(source, {
    exports,
    URL,
    require(name) {
      assert.equal(name, 'electron');
      return {
        clipboard: { writeText(text) { copied.push(text); } },
        Menu: { buildFromTemplate(items) {
          template = items;
          return { popup(options) { popup = options; } };
        } },
      };
    },
  });
  exports.attachTextContextMenu(win);
  const params = {
    isEditable: true,
    selectionText: '',
    misspelledWord: '',
    dictionarySuggestions: [],
    editFlags: {
      canUndo: true, canRedo: false, canCut: true, canCopy: true,
      canPaste: true, canDelete: false, canSelectAll: true,
    },
    frame: {}, x: 120, y: 80, menuSourceType: 'mouse',
    ...overrides,
  };
  handler({}, params);
  return { template, popup, params, win, replacements, dictionary, copied };
}

const editingRoles = ['undo', 'redo', 'cut', 'copy', 'paste', 'pasteAndMatchStyle', 'delete', 'selectAll'];
const roles = m => Array.from(m.template, item => item.role).filter(Boolean);

test('misspelled editable text offers every Chromium suggestion and applies the chosen replacement', () => {
  const m = menu({ misspelledWord: 'teh', dictionarySuggestions: ['the', 'tech'] });
  assert.deepEqual(Array.from(m.template.slice(0, 2), item => item.label), ['the', 'tech']);
  m.template[1].click();
  m.template[0].click();
  assert.deepEqual(m.replacements, ['tech', 'the']);
  assert.equal(m.template[2].type, 'separator');
  assert.deepEqual(roles(m), editingRoles);
});

test('Add to dictionary uses the clicked word and the owning window session', () => {
  const m = menu({ misspelledWord: 'Shuffleword', selectionText: 'different selection', dictionarySuggestions: ['Shuffle word'] });
  m.template.find(item => item.label === 'Add to dictionary').click();
  assert.deepEqual(m.dictionary, ['Shuffleword']);
  assert.deepEqual(m.replacements, []);
});

test('read-only selections never offer spelling mutations', () => {
  const m = menu({ isEditable: false, selectionText: 'teh', misspelledWord: 'teh', dictionarySuggestions: ['the'] });
  assert.deepEqual(roles(m), ['copy', 'selectAll']);
  assert.equal(m.template.some(item => item.label), false);
});

test('non-text targets do not open a menu', () => {
  assert.equal(menu({ isEditable: false, editFlags: { canSelectAll: false } }).template, undefined);
});

const readOnly = { isEditable: false, editFlags: { canCopy: false, canSelectAll: false } };

test('a web link opens a menu that copies its address, even with no text to select', () => {
  const m = menu({ ...readOnly, linkURL: 'https://example.com/docs?page=2#top' });
  assert.equal(m.template[0].label, 'Copy Link Address');
  assert.equal(m.template[1].type, 'separator');
  assert.deepEqual(roles(m), ['copy', 'selectAll']);
  m.template[0].click();
  assert.deepEqual(m.copied, ['https://example.com/docs?page=2#top']);
});

test('script, data and malformed links are not offered for copying', () => {
  for (const linkURL of ['javascript:alert(1)', 'data:text/html,hi', 'file:///etc/passwd', 'not a url', '']) {
    assert.equal(menu({ ...readOnly, linkURL }).template, undefined, linkURL);
    const m = menu({ isEditable: false, selectionText: 'text', linkURL });
    assert.equal(m.template.some(item => item.label === 'Copy Link Address'), false, linkURL);
  }
});
