/** Height of everything under the transcript: what waits on the person, and the composer. */
export function dockHeight(view: Element | null | undefined): number {
	const composer = view?.querySelector<HTMLElement>('.input-slot');
	if (!composer) return 0;
	const prompts = view?.querySelector<HTMLElement>('.prompt-stack');
	return composer.clientHeight + (prompts ? composer.offsetTop - prompts.offsetTop : 0);
}
