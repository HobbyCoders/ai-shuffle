/**
 * Image editing with a fal.ai model. The app decides the whole request
 * (providers/source-tool.ts); the edited images are saved to disk.
 */

import { finishImages } from '../providers/image/fal-ai.js';
import { getGeneratedImagesDir } from '../providers/shared/fal-helpers.js';
import { runOnFiles, type SourceRequest } from '../providers/source-tool.js';

export interface EditImageInput extends SourceRequest {
  /** Path to the image to edit. */
  image_path: string;
}

export async function editImage(input: EditImageInput) {
  return runOnFiles(input, [input.image_path],
    { type: 'image', dir: getGeneratedImagesDir(), prefix: 'fal-edit', only: true }, finishImages);
}

export default editImage;
