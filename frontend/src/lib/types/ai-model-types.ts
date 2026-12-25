/**
 * AI Models Type Definitions
 *
 * All AI models powered by fal.ai through a single API key.
 * Includes native fal.ai models and proxied providers (Veo 3.1, Sora 2, Meshy v6).
 */

import type { GenerationPrice } from '$lib/utils/generation-choice';

// ============================================================================
// Provider Types
// ============================================================================
//
// Image/video/3D models are all fal.ai. Speech models (TTS/STT) can also be
// served directly by OpenAI (GPT), so the provider union includes 'openai'.

// 'chatgpt': the built-in OpenAI image generation on the ChatGPT subscription
// signed in on the worker (no fal.ai or OpenAI API key; #1796).
export type AIProvider = 'fal-ai' | 'openai' | 'chatgpt';

// ============================================================================
// Image Model Types
// ============================================================================

export interface ImageModelCapabilities {
	generation: boolean;
	editing: boolean;
	inpainting: boolean;
	referenceImages: boolean;
	textRendering: 'none' | 'basic' | 'good' | 'excellent';
	maxReferenceImages: number;
}

export interface ImageModel {
	id: string;
	name: string;
	displayName: string;
	provider: AIProvider;
	description: string;
	capabilities: ImageModelCapabilities;
	aspectRatios: string[];
	resolutions: string[];
	pricePerImage: number;
	deprecated?: boolean;
}

// ============================================================================
// Video Model Types
// ============================================================================

export interface VideoModelCapabilities {
	generation: boolean;
	imageToVideo: boolean;
	nativeAudio: boolean;
}

export interface VideoModel {
	id: string;
	name: string;
	displayName: string;
	provider: AIProvider;
	description: string;
	capabilities: VideoModelCapabilities;
	durations: number[];
	aspectRatios: string[];
	resolutions: string[];
	pricePerSecond: number;
	deprecated?: boolean;
}

// ============================================================================
// 3D Model Types
// ============================================================================

export interface Model3DModelCapabilities {
	textTo3D: boolean;
	imageTo3D: boolean;
	pbr: boolean;
}

export interface Model3DModel {
	id: string;
	name: string;
	displayName: string;
	provider: AIProvider;
	description: string;
	capabilities: Model3DModelCapabilities;
	outputFormats: string[];
	pricePerModel: number;
	deprecated?: boolean;
}

// ============================================================================
// TTS Model Types
// ============================================================================

export interface TTSVoice {
	id: string;
	name: string;
	language: string;
	gender?: 'male' | 'female' | 'neutral';
	description?: string;
}

export interface TTSModelCapabilities {
	streaming: boolean;
	multiSpeaker: boolean;
	emotionControl: boolean;
}

export interface TTSModel {
	id: string;
	name: string;
	displayName: string;
	provider: AIProvider;
	description: string;
	capabilities: TTSModelCapabilities;
	voices: TTSVoice[];
	outputFormats: string[];
	pricePerMillion: number;
}

// ============================================================================
// STT Model Types
// ============================================================================

export interface STTModelCapabilities {
	realtime: boolean;
	diarization: boolean;
	translation: boolean;
	timestamps: boolean;
	punctuation: boolean;
}

export interface STTModel {
	id: string;
	name: string;
	displayName: string;
	provider: AIProvider;
	description: string;
	capabilities: STTModelCapabilities;
	languages: string[];
	pricePerMinute: number;
}

// ============================================================================
// Dynamic Catalog Types (fetched from fal.ai API)
// ============================================================================

/** A model from the dynamic fal.ai catalog (fetched via /api/v1/catalog/models) */
export interface CatalogModel {
	endpoint_id: string;
	display_name: string;
	category: string;
	description: string;
	status: string;
	thumbnail_url?: string | null;
	tags: string[];
	group_key?: string | null;
	group_label?: string | null;
	tool_type?: string | null;
	output_type?: string | null;
	updated_at?: string | null;
	/** What a run with default options costs; null until it was read. */
	price?: GenerationPrice | null;
	/** Why it cannot be run. */
	unavailable?: string | null;
}

/** Category with model count */
export interface CatalogCategory {
	category: string;
	count: number;
	tool_type: string | null;
}
