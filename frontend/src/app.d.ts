// See https://kit.svelte.dev/docs/types#app
// for information about these interfaces
declare global {
	/** Release version, injected by Vite from APP_VERSION or package.json. */
	const __APP_VERSION__: string;

	namespace App {
		// interface Error {}
		// interface Locals {}
		// interface PageData {}
		interface PageState {
			/** Set while a phone composer sheet's Back entry is on the stack. */
			mobileControls?: boolean;
			/** The Setup page (Agent, Runs on…) whose own Back entry is on the stack. */
			mobileControlsPage?: string;
			/** Set on an entry of the Workspace folders list (phone app). */
			workspaceFolders?: boolean;
			mobileDrawer?: boolean;
		}
		// interface Platform {}
	}
}

export {};
