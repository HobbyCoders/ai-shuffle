// ProseMirror scrolls its selection after real DOM input; jsdom has no range layout.
Object.defineProperties(Range.prototype, {
	getClientRects: { configurable: true, value: () => [] },
	getBoundingClientRect: { configurable: true, value: () => new DOMRect() }
});
