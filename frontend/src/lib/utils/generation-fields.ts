/**
 * A model's declared options as form fields, shared by the chat card and the
 * automation picker, and what it still needs before it can be priced.
 */
import {
	choiceLabel,
	choiceValue,
	formatValue,
	type GenerationOption,
	type NativeValue,
	type SchemaField
} from './generation-choice';

export interface GenerationField {
	name: string;
	title: string;
	help: string;
	control: 'toggle' | 'select' | 'range' | 'number' | 'text' | 'json';
	choices: { value: string; label: string; disabled?: boolean; note?: string }[];
	min?: number;
	max?: number;
	step?: number;
	fallback: unknown;
	locked: boolean;
	/** Required, and only the owner can fill it in. */
	needed?: boolean;
}

function titleCase(name: string): string {
	return name.replace(/_/g, ' ').replace(/^\w/, (c) => c.toUpperCase());
}

/** Integers step by 1; decimals finely enough that a 3.5 default does not snap to 4. */
function stepFor(f: SchemaField, hasRange: boolean): number {
	if (f.type === 'integer') return 1;
	const span = hasRange ? f.maximum! - f.minimum! : Infinity;
	return span <= 2 ? 0.05 : span <= 50 ? 0.1 : 1;
}

export function fieldsFor(option: GenerationOption | undefined): GenerationField[] {
	const fields = option?.schema?.fields;
	if (!fields) return [];
	if (Array.isArray(fields)) {
		return (fields as SchemaField[])
			.filter((f) => !f.is_primary_text)
			.map((f) => {
				const needed = option?.needs?.includes(f.name) ?? false;
				const hasRange = typeof f.minimum === 'number' && typeof f.maximum === 'number';
				const numeric = f.type === 'number' || f.type === 'integer';
				let control: GenerationField['control'] = 'text';
				if (f.type === 'boolean') control = 'toggle';
				else if (f.enum && f.enum.length) control = 'select';
				else if (numeric) control = hasRange && !needed ? 'range' : 'number'; // a slider would show a value nobody chose
				else if (f.type === 'array' || f.type === 'object') control = 'json';
				return {
					name: f.name,
					title: f.title || titleCase(f.name),
					help: f.description || '',
					control,
					choices: (f.enum ?? []).map((v) => ({ value: choiceValue(v), label: choiceLabel(v) })),
					min: f.minimum ?? undefined,
					max: f.maximum ?? undefined,
					step: stepFor(f, hasRange),
					fallback: f.default,
					locked: false,
					needed
				};
			})
			.sort((a, b) => Number(b.needed) - Number(a.needed));
	}
	// Native plan routes: only the verified combination is selectable.
	return Object.entries(fields as Record<string, NativeValue[]>)
		.filter(([name, list]) => name !== 'model' && Array.isArray(list) && list.length)
		.map(([name, list]) => ({
			name,
			title: titleCase(name),
			help: 'Plan routes allow only the verified combination.',
			control: 'select' as const,
			choices: list.map((v) => ({
				value: String(v.value),
				label: formatValue(v.value),
				disabled: !v.selectable,
				note: v.selectable ? undefined : v.reason || 'not yet verified'
			})),
			fallback: list.find((v) => v.selectable)?.value,
			locked: list.filter((v) => v.selectable).length <= 1
		}));
}

/** What a control's text means for this field; undefined clears it. */
export function coerceField(option: GenerationOption | undefined, field: GenerationField, raw: string): unknown {
	const original = option?.schema?.fields;
	if (field.control === 'select' && !Array.isArray(original)) {
		// Native values keep their type (booleans, integers).
		const list = (original as Record<string, NativeValue[]>)[field.name] ?? [];
		return list.find((v) => String(v.value) === raw)?.value ?? raw;
	}
	if (field.control === 'select' && Array.isArray(original)) {
		const def = (original as SchemaField[]).find((f) => f.name === field.name);
		const match = def?.enum?.find((v) => choiceValue(v) === raw);
		return match === undefined ? raw : match;
	}
	if (field.control === 'range' || field.control === 'number') {
		if (raw.trim() === '') return undefined;
		const n = Number(raw);
		return Number.isFinite(n) ? n : raw;
	}
	if (field.control === 'json') {
		try {
			return JSON.parse(raw);
		} catch {
			return raw;
		}
	}
	return raw;
}

/** Inputs this model needs that are still empty; it is quoted once they are filled in. */
export function unmetInputs(option: GenerationOption | undefined, chosen: Record<string, unknown> | undefined): string[] {
	return (option?.needs ?? []).filter((name) => chosen?.[name] === undefined);
}

export function unmetText(fields: GenerationField[], unmet: string[]): string {
	const names = unmet.map((name) => fields.find((f) => f.name === name)?.title ?? titleCase(name));
	return `Fill in ${names.join(', ')} under Advanced to see the price and use this model.`;
}
