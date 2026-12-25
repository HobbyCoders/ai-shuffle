/**
 * Image Generation Tools
 *
 * AI-powered image generation and editing using Nano Banana (Google Gemini).
 * Configure your API key in Settings > Integrations before use.
 *
 * Available functions:
 * - generateImage: Generate an image from a text prompt
 * - editImage: Edit an existing image with AI
 * - generateWithReference: Generate images with character/style consistency
 *
 * @example
 * ```typescript
 * import { generateImage } from './tools/image-generation';
 *
 * // Generate a new image
 * const result = await generateImage({
 *   prompt: 'A serene Japanese garden with cherry blossoms',
 *   image_size: '2K',
 *   number_of_images: 2
 * });
 * ```
 */

// Text-to-image generation
export {
  generateImage,
  type GenerateImageInput,
  type GenerateImageResponse,
  type GeneratedImage
} from './generateImage.js';

// Image editing
export {
  editImage,
  type EditImageInput
} from './editImage.js';

// Reference-based generation (character/style consistency)
export {
  generateWithReference,
  type GenerateWithReferenceInput,
  type ReferenceImage
} from './generateWithReference.js';
