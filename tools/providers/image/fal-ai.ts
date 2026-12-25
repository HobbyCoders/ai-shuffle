/**
 * fal.ai Image Provider
 *
 * Adapter for fal.ai's image generation API.
 * Supports Flux, Recraft, Nano Banana, Qwen, and more through a single API key.
 */

import { fal } from '@fal-ai/client';
import {
  ImageProvider,
  ImageResult,
  UnifiedImageInput,
  ProviderCredentials,
  GeneratedImage,
} from '../types.js';
import {
  getGeneratedImagesDir,
  handleFalError,
  applyExtraParams,
} from '../shared/fal-helpers.js';
import { runFal, type FalTarget } from '../shared/fal-queue.js';
import { saveFalResult } from '../fal-generic.js';

// ============================================================================
// Helpers
// ============================================================================

/**
 * Map our aspect ratio format to fal.ai's image_size enum.
 */
function mapImageSize(aspectRatio?: string, imageSize?: string): string | { width: number; height: number } {
  if (imageSize) {
    const baseSize = aspectRatio === '1:1' ? { w: 1024, h: 1024 }
      : aspectRatio === '16:9' ? { w: 1024, h: 576 }
      : aspectRatio === '9:16' ? { w: 576, h: 1024 }
      : aspectRatio === '4:3' ? { w: 1024, h: 768 }
      : aspectRatio === '3:4' ? { w: 768, h: 1024 }
      : { w: 1024, h: 1024 };

    const multiplier = imageSize === '4K' ? 4 : imageSize === '2K' ? 2 : 1;
    return { width: baseSize.w * multiplier, height: baseSize.h * multiplier };
  }

  switch (aspectRatio) {
    case '16:9': return 'landscape_16_9';
    case '9:16': return 'portrait_16_9';
    case '4:3': return 'landscape_4_3';
    case '3:4': return 'portrait_4_3';
    case '1:1':
    default: return 'square_hd';
  }
}

/** Save an image job, listing every image when there is more than one. */
export async function finishImages(result: any, target: FalTarget, model: string): Promise<ImageResult> {
  const saved = await saveFalResult(result, target, model);
  const images: GeneratedImage[] | undefined = saved.outputs?.map(({ url, ...file }) => ({ image_url: url, ...file }));
  return { ...saved, ...(images && { images }) };
}

const FAL_MODELS_API = 'https://api.fal.ai/v1/models';
const SCHEMA_TIMEOUT_MS = 30_000;

function configuredImageModelNote(): string {
  const configured = process.env.IMAGE_MODEL;
  return configured
    ? ` The configured image model is '${configured}'; omit model to use it.`
    : ' Omit model to use the configured one.';
}

/**
 * The published OpenAPI document of a fal.ai catalog endpoint, or a plain
 * refusal: a model fal.ai does not know (for example another provider's id)
 * is never sent to fal.ai to fail there with an unrelated error.
 */
async function catalogOpenapi(model: string, note: string, action: string): Promise<{ openapi: any } | { error: string }> {
  try {
    const url = `${FAL_MODELS_API}?endpoint_id=${encodeURIComponent(model)}&expand=openapi-3.0`;
    const response = await fetch(url, { signal: AbortSignal.timeout(SCHEMA_TIMEOUT_MS) });
    if (!response.ok) {
      return { error: `Could not read the fal.ai input schema for '${model}' (HTTP ${response.status}). No ${action} was attempted.` };
    }
    const body: any = await response.json();
    const entry = (body?.models || []).find((m: any) => m?.endpoint_id === model);
    if (!entry) {
      return { error: `'${model}' is not a fal.ai model, and image ${action} here runs on fal.ai.${note}` };
    }
    return { openapi: entry.openapi };
  } catch (error) {
    return { error: `Could not read the fal.ai input schema for '${model}': ${error instanceof Error ? error.message : 'request failed'}. No ${action} was attempted.` };
  }
}

/** The source-image fields a fal.ai endpoint's input schema requires. */
export function requiredImageFieldsFromOpenapi(openapi: any): string[] {
  const schemas = openapi?.components?.schemas;
  if (!schemas || typeof schemas !== 'object') return [];
  for (const [name, schema] of Object.entries<any>(schemas)) {
    if (!name.endsWith('Input')) continue;
    const required: unknown = schema?.required;
    return Array.isArray(required) ? required.filter((f) => f === 'image_url' || f === 'image_urls') : [];
  }
  return [];
}

/**
 * Check a model outside the built-in list before text-to-image generation:
 * it must be a fal.ai catalog endpoint, and not one that needs a source
 * image (an edit endpoint called without one fails with a 422).
 */
export async function catalogGenerateCheck(model: string): Promise<{ error: string } | null> {
  const found = await catalogOpenapi(model, configuredImageModelNote(), 'generation');
  if ('error' in found) return found;
  if (requiredImageFieldsFromOpenapi(found.openapi).length) {
    return { error: `fal.ai model '${model}' edits an existing image and needs a source image; use editImage or generateWithReference for it.${configuredImageModelNote()}` };
  }
  return null;
}

// ============================================================================
// Provider Implementation
// ============================================================================

export const falImageProvider: ImageProvider = {
  id: 'fal-ai',
  name: 'fal.ai',
  models: [
    // Flux models (Black Forest Labs)
    {
      id: 'fal-ai/flux-pro/v1.1-ultra',
      name: 'Flux Pro 1.1 Ultra',
      description: 'Highest quality, best prompt adherence, up to 2K resolution',
      capabilities: ['text-to-image'],
      pricing: { unit: 'image', price: 0.06 }
    },
    {
      id: 'fal-ai/flux-2-flex',
      name: 'FLUX.2 Flex',
      description: 'Latest gen with adjustable guidance and enhanced typography',
      capabilities: ['text-to-image'],
      pricing: { unit: 'image', price: 0.05 }
    },
    {
      id: 'fal-ai/flux/dev',
      name: 'Flux Dev',
      description: 'Fast, high quality generation',
      capabilities: ['text-to-image'],
      pricing: { unit: 'image', price: 0.025 }
    },
    {
      id: 'fal-ai/flux/schnell',
      name: 'Flux Schnell',
      description: 'Fastest generation, 1-4 steps',
      capabilities: ['text-to-image'],
      pricing: { unit: 'image', price: 0.003 }
    },
    // Flux Kontext (editing + reference)
    {
      id: 'fal-ai/flux-pro/kontext',
      name: 'Flux Kontext Pro',
      description: 'Text + reference images — targeted edits, scene transformations, style consistency',
      capabilities: ['text-to-image', 'image-edit', 'image-reference'],
      pricing: { unit: 'image', price: 0.04 }
    },
    // Recraft
    {
      id: 'fal-ai/recraft/v4/text-to-image',
      name: 'Recraft V4',
      description: 'Professional design and marketing, vector-quality output',
      capabilities: ['text-to-image'],
      pricing: { unit: 'image', price: 0.04 }
    },
    // Google Nano Banana (proxied through fal.ai)
    {
      id: 'fal-ai/nano-banana-pro',
      name: 'Nano Banana Pro (Google)',
      description: 'Google\'s image generation with enhanced typography',
      capabilities: ['text-to-image', 'image-edit'],
      pricing: { unit: 'image', price: 0.04 }
    },
    {
      id: 'fal-ai/nano-banana-2',
      name: 'Nano Banana 2 (Google)',
      description: 'Gemini 3.1 Flash — reasoning-guided, 4x faster, excellent text rendering',
      capabilities: ['text-to-image', 'image-edit'],
      pricing: { unit: 'image', price: 0.08 }
    },
    // Qwen
    {
      id: 'fal-ai/qwen-image',
      name: 'Qwen Image',
      description: 'Complex text rendering and precise editing capabilities',
      capabilities: ['text-to-image'],
      pricing: { unit: 'image', price: 0.03 }
    },
  ],

  async generate(
    input: UnifiedImageInput,
    credentials: ProviderCredentials,
    model: string
  ): Promise<ImageResult> {
    if (!input.prompt || input.prompt.trim().length === 0) {
      return { success: false, error: 'Prompt cannot be empty' };
    }

    try {
      fal.config({ credentials: credentials.apiKey });

      const falInput: Record<string, any> = {
        prompt: input.prompt.trim(),
        image_size: mapImageSize(input.aspect_ratio, input.image_size),
        num_images: input.number_of_images || 1,
        output_format: 'png',
        enable_safety_checker: true,
      };

      if (input.seed !== undefined) {
        falInput.seed = input.seed;
      }

      const target: FalTarget = { type: 'image', dir: getGeneratedImagesDir(), prefix: 'fal-image', only: true };
      return await finishImages(await runFal(model, applyExtraParams(falInput, input.extra_params), target), target, model);
    } catch (error) {
      return { success: false, error: handleFalError(error) };
    }
  },

  async validateCredentials(credentials: ProviderCredentials): Promise<{ valid: boolean; error?: string }> {
    try {
      fal.config({ credentials: credentials.apiKey });

      await fal.queue.status('fal-ai/flux/schnell', {
        requestId: 'test-validation',
      }).catch((e: any) => {
        if (e?.status === 401 || e?.status === 403) {
          throw new Error('Invalid API key');
        }
        return null;
      });

      return { valid: true };
    } catch (error) {
      if (error instanceof Error && error.message.includes('Invalid API key')) {
        return { valid: false, error: 'Invalid fal.ai API key' };
      }
      return { valid: false, error: error instanceof Error ? error.message : 'Failed to validate credentials' };
    }
  }
};

export default falImageProvider;
