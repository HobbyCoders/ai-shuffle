/**
 * An image made from reference images with a fal.ai model. The app decides the
 * whole request (providers/source-tool.ts); the images are saved to disk.
 */

import { finishImages } from '../providers/image/fal-ai.js';
import { getGeneratedImagesDir } from '../providers/shared/fal-helpers.js';
import { runOnFiles, type SourceRequest } from '../providers/source-tool.js';

export interface ReferenceImage {
  path: string;
  /** What the image shows, for the caller's own use. */
  label?: string;
}

export interface GenerateWithReferenceInput extends SourceRequest {
  reference_images: (string | ReferenceImage)[];
}

export async function generateWithReference(input: GenerateWithReferenceInput) {
  const paths = (input.reference_images ?? []).map((ref) => (typeof ref === 'string' ? ref : ref.path));
  return runOnFiles(input, paths,
    { type: 'image', dir: getGeneratedImagesDir(), prefix: 'fal-ref', only: true }, finishImages);
}

export default generateWithReference;
