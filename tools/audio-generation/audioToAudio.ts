/**
 * New audio from an audio file (style transfer, remix, stems, restoration)
 * with a fal.ai model. The app decides the whole request
 * (providers/source-tool.ts); the source is a path, a web address or inline audio.
 */

import { getAudioDir } from '../providers/fal-generic.js';
import { runOnFiles, type SourceRequest } from '../providers/source-tool.js';

export interface AudioToAudioInput extends SourceRequest {
  /** The audio to transform. */
  audio_path: string;
}

export async function audioToAudio(input: AudioToAudioInput) {
  return runOnFiles(input, [input.audio_path], { type: 'audio', dir: getAudioDir(), prefix: 'fal-gen' });
}

export default audioToAudio;
