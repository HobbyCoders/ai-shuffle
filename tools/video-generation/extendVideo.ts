/**
 * A longer version of a video with a fal.ai model. The app decides the whole
 * request (providers/source-tool.ts); the video is saved to disk.
 */

import { getGeneratedVideosDir } from '../providers/shared/fal-helpers.js';
import { runOnFiles, type SourceRequest } from '../providers/source-tool.js';
import type { VideoResult } from '../providers/types.js';

export interface ExtendVideoInput extends SourceRequest {
  /** Path to the video to extend. */
  video_path: string;
}

export type ExtendVideoResponse = VideoResult;

export async function extendVideo(input: ExtendVideoInput): Promise<ExtendVideoResponse> {
  return runOnFiles(input, [input.video_path], { type: 'video', dir: getGeneratedVideosDir(), prefix: 'fal-extend', only: true });
}

export default extendVideo;
