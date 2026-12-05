"""
Comprehensive tests for the settings API endpoints.

Tests cover:
- Helper functions (mask_api_key, format_bytes, encryption helpers)
- Integration settings (OpenAI, Image, Video, Audio, 3D)
- Audio model configuration (TTS/STT)
- Image generation configuration
- Video generation configuration
- AI tools configuration
- Cleanup management
- Credential policies
- Module imports and constants
"""

from unittest.mock import patch
import pytest


# =============================================================================
# Helper function tests (no client needed)
# =============================================================================

class TestMaskApiKey:
    """Test API key masking helper function."""


    def test_mask_api_key_with_none(self):
        """Should return empty string for None."""
        from app.api.settings import mask_api_key
        result = mask_api_key(None)
        assert result == ""

    @pytest.mark.parametrize("key", ["1234567890", "12345678901", "a" * 21])
    def test_mask_api_key_never_reveals_most_of_a_short_key(self, key):
        """Regression: 7 + 4 shown characters used to return a 10- or 11-char
        key whole. A key too short to hide as much as is shown masks to ""."""
        from app.api.settings import mask_api_key
        assert mask_api_key(key) == ""

    def test_mask_api_key_hides_at_least_what_it_shows(self):
        from app.api.settings import mask_api_key
        key = "k" * 7 + "SECRETSECRE" + "tail"
        assert len(key) == 22
        assert mask_api_key(key) == "kkkkkkk...tail"


class TestGetDecryptedApiKey:
    """Test API key decryption helper function."""


    def test_get_decrypted_api_key_plaintext(self):
        """Should return plaintext key as-is."""
        with patch("app.api.settings_crypto.database") as mock_db:
            with patch("app.api.settings_crypto.encryption") as mock_enc:
                mock_db.get_system_setting.return_value = "sk-plaintext-key"
                mock_enc.is_encrypted.return_value = False
                from app.api.settings import get_decrypted_api_key
                result = get_decrypted_api_key("openai_api_key")
                assert result == "sk-plaintext-key"

    def test_get_decrypted_api_key_encrypted(self):
        """Should decrypt encrypted key."""
        with patch("app.api.settings_crypto.database") as mock_db:
            with patch("app.api.settings_crypto.encryption") as mock_enc:
                mock_db.get_system_setting.return_value = "encrypted:sk-secret-key"
                mock_enc.is_encrypted.return_value = True
                mock_enc.is_encryption_ready.return_value = True
                mock_enc.decrypt_value.return_value = "sk-secret-key"
                from app.api.settings import get_decrypted_api_key
                result = get_decrypted_api_key("openai_api_key")
                assert result == "sk-secret-key"

    def test_get_decrypted_api_key_encryption_not_ready(self):
        """Should return None if encryption not ready."""
        with patch("app.api.settings_crypto.database") as mock_db:
            with patch("app.api.settings_crypto.encryption") as mock_enc:
                mock_db.get_system_setting.return_value = "encrypted:sk-secret-key"
                mock_enc.is_encrypted.return_value = True
                mock_enc.is_encryption_ready.return_value = False
                from app.api.settings import get_decrypted_api_key
                result = get_decrypted_api_key("openai_api_key")
                assert result is None

    def test_get_decrypted_api_key_decryption_error(self):
        """Should return None if decryption fails."""
        with patch("app.api.settings_crypto.database") as mock_db:
            with patch("app.api.settings_crypto.encryption") as mock_enc:
                mock_db.get_system_setting.return_value = "encrypted:bad-data"
                mock_enc.is_encrypted.return_value = True
                mock_enc.is_encryption_ready.return_value = True
                mock_enc.decrypt_value.side_effect = Exception("Decryption failed")
                from app.api.settings import get_decrypted_api_key
                result = get_decrypted_api_key("openai_api_key")
                assert result is None


class TestSetEncryptedApiKey:
    """Test API key encryption helper function."""

    def test_set_encrypted_api_key_with_encryption(self):
        """Should encrypt and store key when encryption ready."""
        with patch("app.api.settings_crypto.database") as mock_db:
            with patch("app.api.settings_crypto.encryption") as mock_enc:
                mock_enc.is_encryption_ready.return_value = True
                mock_enc.encrypt_value.return_value = "encrypted:sk-key"
                from app.api.settings import set_encrypted_api_key
                set_encrypted_api_key("openai_api_key", "sk-key")
                mock_enc.encrypt_value.assert_called_once_with("sk-key")
                mock_db.set_system_setting.assert_called_once_with("openai_api_key", "encrypted:sk-key")

    def test_set_encrypted_api_key_without_encryption(self):
        """An unavailable server key must never downgrade storage to plaintext."""
        with patch("app.api.settings_crypto.database") as mock_db:
            with patch("app.api.settings_crypto.encryption") as mock_enc:
                mock_enc.is_encryption_ready.return_value = False
                mock_enc.encrypt_value.side_effect = RuntimeError('Credential storage locked')
                from app.api.settings import set_encrypted_api_key
                with pytest.raises(RuntimeError):
                    set_encrypted_api_key("openai_api_key", "sk-key")
                mock_db.set_system_setting.assert_not_called()


# =============================================================================
# Module Import Tests
# =============================================================================


# NOTE: TestImageModels / TestVideoModels removed — the IMAGE_MODELS / VIDEO_MODELS
# static catalogs no longer exist. The app consolidated image/video generation onto
# FAL providers with per-model settings (#175); model metadata is no longer a
# backend constant, so there is nothing here to assert against.


# NOTE: TestPydanticModels removed — OpenAIKeyRequest no longer exists. OpenAI-specific
# key handling was replaced by the unified fal.ai credential flow (#175).


# =============================================================================
# Model Validation Tests
# =============================================================================


    # Image/video model validation removed with the IMAGE_MODELS / VIDEO_MODELS
    # catalogs (FAL consolidation, #175).


# NOTE: TestVideoProviders removed — provider metadata derived from VIDEO_MODELS,
# which no longer exists (FAL consolidation, #175).


# =============================================================================
# Internal Config Endpoint Logic Tests
# =============================================================================

# NOTE: TestInternalConfigLogic removed — image/video API-key selection was driven
# by the IMAGE_MODELS / VIDEO_MODELS provider metadata, which no longer exists. Under
# the FAL consolidation (#175) all AI tools share the single fal_api_key credential.


# =============================================================================
# Default Configuration Tests
# =============================================================================


# =============================================================================
# Router Tag Tests
# =============================================================================


# =============================================================================
# OpenAI API Key Validation Tests
# =============================================================================


# NOTE: TestImageProviderValidation removed — image provider validation was based on
# the IMAGE_MODELS catalog, which no longer exists (FAL consolidation, #175).
