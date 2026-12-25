/**
 * New audio from an audio file (style transfer, remix, stems, restoration)
 * with a fal.ai model. The app decides the whole request
 * (providers/source-tool.ts); the source is a path, a web address or inline
 * audio, which the generic executor sends as it is or as a data URI.
 */

import { executeFalModel } from '../providers/fal-generic.js';
import { requestProblem, withSources, type SourceRequest } from '../providers/source-tool.js';

export interface AudioToAudioInput extends SourceRequest {
  /** The audio to transform. */
  audio_path: string;
}

export async function audioToAudio(input: AudioToAudioInput) {
  const problem = requestProblem(input, [input.audio_path]);
  if (problem) return { success: false, error: problem };
  return executeFalModel({ endpoint_id: input.model, input: withSources(input, [input.audio_path]), output_type: 'audio' });
}

export default audioToAudio;
