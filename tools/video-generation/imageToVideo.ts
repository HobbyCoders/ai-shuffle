/**
 * A video made from an image with a fal.ai model. The app decides the whole
 * request (providers/source-tool.ts); the video is saved to disk.
 */

import { getGeneratedVideosDir } from '../providers/shared/fal-helpers.js';
import { runOnFiles, type SourceRequest } from '../providers/source-tool.js';
import type { VideoResult } from '../providers/types.js';

export interface ImageToVideoInput extends SourceRequest {
  /** Path to the image to animate. */
  image_path: string;
}

export type ImageToVideoResponse = VideoResult;

export async function imageToVideo(input: ImageToVideoInput): Promise<ImageToVideoResponse> {
  const seconds = parseFloat(String(input.input?.duration ?? ''));
  return runOnFiles(input, [input.image_path], {
    type: 'video', dir: getGeneratedVideosDir(), prefix: 'fal-i2v', only: true,
    ...(seconds > 0 && { extra: { duration_seconds: seconds } }),
  });
}

export default imageToVideo;
