/**
 * The object a tool result's JSON text holds, also when the stored text was cut
 * off (app/core/turn_recorder.py keeps the first 2000 characters): then
 * everything before the last complete member. Null for anything else.
 */
export function parseCutObject(text: string): Record<string, unknown> | null {
	const whole = parseObject(text);
	if (whole || !text.trimStart().startsWith('{')) return whole;
	const open: string[] = [];
	let inString = false;
	let end = 0;
	let closers = '';
	for (let i = 0; i < text.length; i++) {
		const c = text[i];
		if (inString) {
			if (c === '\\') i++;
			else if (c === '"') inString = false;
		} else if (c === '"') inString = true;
		else if (c === '{') open.push('}');
		else if (c === '[') open.push(']');
		else if (c === '}' || c === ']') open.pop();
		else if (c === ',') {
			end = i;
			closers = open.toReversed().join('');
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
