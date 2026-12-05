"""Regression for overlapping trailing whitespace in voice table detection."""


from app.core.voice_progress import speech_text


def test_table_rows_are_omitted_from_speech():
    assert speech_text("| name | value |\n:--- | ---:\n\nDone.") == "Done. Details are in the chat."
