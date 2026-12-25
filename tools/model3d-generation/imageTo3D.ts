/**
 * A 3D model made from an image with a fal.ai model. The app decides the whole
 * request (providers/source-tool.ts); the model is saved to disk.
 */

import { getGeneratedModelsDir } from '../providers/shared/fal-helpers.js';
import { runOnFiles, type SourceRequest } from '../providers/source-tool.js';
import { Model3DResponse } from './shared.js';

export interface ImageTo3DInput extends SourceRequest {
  /** Path to the image to build from. */
  image_path: string;
}

export type ImageTo3DResponse = Model3DResponse;

export async function imageTo3D(input: ImageTo3DInput): Promise<ImageTo3DResponse> {
  return runOnFiles(input, [input.image_path], { type: '3d', dir: getGeneratedModelsDir(), prefix: 'fal-i2-3d', only: true });
}

export default imageTo3D;
