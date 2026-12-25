/**
 * The object a tool result's JSON text holds, also when the stored text was cut
 * off: then everything before the last complete member. A generation's own
 * result is stored whole, but code that printed one leaves a copy cut like any
 * other output (app/core/query_streaming.py). An entry of a list counts only
 * whole: a file that lost the note after its link would pass for a saved one.
 * Null for anything else.
 */
export function parseCutObject(text: string): Record<string, unknown> | null {
	const whole = parseObject(text);
	if (whole || !text.trimStart().startsWith('{')) return whole;
	const open: string[] = [];
	let inString = false;
	let end = 0;
	let closers = '';
	const keep = (upTo: number) => {
		end = upTo;
		closers = open.toReversed().join('');
	};
	for (let i = 0; i < text.length; i++) {
		const c = text[i];
		if (inString) {
			if (c === '\\') i++;
			else if (c === '"') inString = false;
		} else if (c === '"') inString = true;
		else if (c === '{') open.push('}');
		else if (c === '[') open.push(']');
		else if (c === ',' && !open.slice(0, -1).includes(']')) keep(i);
		else if (c === '}' || c === ']') {
			open.pop();
			if (open.length && open.indexOf(']') === open.length - 1) keep(i + 1);
		}
	}
	return end ? parseObject(text.slice(0, end) + closers) : null;
}

function parseObject(text: string): Record<string, unknown> | null {
	try {
		const value: unknown = JSON.parse(text);
		return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
	} catch {
		return null;
	}
}
