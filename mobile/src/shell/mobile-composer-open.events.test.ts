import { afterEach, describe, expect, it, vi } from 'vitest';
import { attachComposerOpen } from '$lib/components/chat/phone/mobile-panel-gesture';
const cleanups: (() => void)[] = [];
afterEach(() => { cleanups.splice(0).forEach(fn => fn()); document.body.replaceChildren(); window.getSelection()?.removeAllRanges(); vi.restoreAllMocks(); });
function setup() {
 const form = document.createElement('form'), button = document.createElement('button'), editor = document.createElement('div');
 button.type = 'button'; editor.contentEditable = 'true'; editor.setAttribute('contenteditable', 'true'); editor.tabIndex = 0;
 form.append(button, editor); document.body.append(form);
 const state = { enabled: true, allowEditor: true, open: false, compact: true }; const open = vi.fn(), click = vi.fn(); button.onclick = click;
 const options: Parameters<typeof attachComposerOpen>[1] = { enabled: () => state.enabled, allowEditor: () => state.allowEditor, open: () => state.open, openDirection: () => state.compact ? 'up' : 'down', onOpenChange: value => { state.open = value; open(value); } };
 const action = attachComposerOpen(form, options);
 cleanups.push(action.destroy); return { form, button, editor, state, open, click, action, options };
}
function touch(target: Element, type: string, y: number, x = 100, count = 1, cancelable = true) {
 const item = { identifier: 1, clientX: x, clientY: y }; const event = new Event(type, { bubbles: true, cancelable });
 Object.assign(event, { touches: type === 'touchend' ? [] : Array.from({length: count}, (_, i) => ({...item, identifier: i + 1})), changedTouches: [item] });
 target.dispatchEvent(event); return event;
}
function swipe(target: Element, y = 50, x = 100) { touch(target, 'touchstart', 100); const move = touch(target, 'touchmove', y, x); touch(target, 'touchend', y, x); return move; }

const states = [
 { layout: 'existing chat', compact: true, initialOpen: false, dy: -60 },
 { layout: 'existing chat', compact: true, initialOpen: true, dy: 60 },
 { layout: 'centered new session', compact: false, initialOpen: false, dy: 60 },
 { layout: 'centered new session', compact: false, initialOpen: true, dy: -60 }
];
describe.each(states)('$layout, initially open=$initialOpen', ({ compact, initialOpen, dy }) => {
 function arrange() { const h=setup(); Object.assign(h.state, { compact, open: initialOpen }); return h; }
 it('opens and closes from the same empty, unfocused editor without focus theft', () => {
  const h=arrange(); expect(swipe(h.editor,100+dy).defaultPrevented).toBe(true);
  expect(h.open).toHaveBeenLastCalledWith(!initialOpen); expect(h.state.open).toBe(!initialOpen);
  expect(document.activeElement).not.toBe(h.editor);
  swipe(h.editor,100-dy); expect(h.open).toHaveBeenLastCalledWith(initialOpen); expect(h.open).toHaveBeenCalledTimes(2);
 });
});

describe('composer opening touch arbitration', () => {
 it('preserves ordinary taps and restores consumed tiny button taps once', () => { const h=setup(); swipe(h.button,99); expect(h.click).toHaveBeenCalledOnce(); expect(h.open).not.toHaveBeenCalled(); });
 it('does not take focused editor, selection, or panel descendants', () => { const h=setup(); h.editor.focus(); swipe(h.editor); h.editor.blur(); h.editor.textContent='draft'; const range=document.createRange(); range.selectNodeContents(h.editor); window.getSelection()?.addRange(range); swipe(h.editor); window.getSelection()?.removeAllRanges(); h.button.className='mobile-composer-controls'; swipe(h.button); expect(h.open).not.toHaveBeenCalled(); });
});
