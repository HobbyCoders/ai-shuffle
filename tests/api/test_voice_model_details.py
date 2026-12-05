"""Settings metadata and the call configuration producer must agree."""
from tests.api.test_voice_api import VOICE_SETTINGS


class TestVoiceModelDetails:

    def test_settings_use_live_protocol_prompt(self, authenticated_client, mock_db):
        from app.core.voice_stream import live_session_config
        response = authenticated_client.put(VOICE_SETTINGS, json={"voice_model": "gpt-live-1"})
        assert response.status_code == 200
        details = response.json()["model_details"]
        sent = live_session_config({"voice": response.json()["voice_voice"]}, [])
        assert details["prompts"][0]["text"] == sent["instructions"]
        assert sent["delegation"] == {"type": "client"}
