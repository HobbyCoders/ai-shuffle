#!/usr/bin/env python3
"""SDK-free contracts for the minified release smoke (no secrets or emulator)."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / "android/ci"
spec = importlib.util.spec_from_file_location("minified", CI / "check-minified-build.py")
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class MinifiedBuildTests(unittest.TestCase):
    def mapping(self, text):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mapping.txt"
            path.write_text(text, encoding="utf-8")
            return checker.check_mapping(path)

    def test_real_obfuscation_is_required(self):
        self.assertEqual([("com.hobbycoders.aishuffle.model.Server", "a.b")], self.mapping(
            "com.hobbycoders.aishuffle.ui.ChatActivity -> com.hobbycoders.aishuffle.ui.ChatActivity:\n"
            "com.hobbycoders.aishuffle.model.Server -> a.b:\n    int value -> a\n"))

    def test_missing_empty_identity_and_fixture_only_mappings_fail(self):
        for text in ("", "com.hobbycoders.aishuffle.model.Server -> com.hobbycoders.aishuffle.model.Server:\n",
                     "com.hobbycoders.aishuffle.ci.Fixture -> a.b:\n", "okhttp3.Client -> a.b:\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.mapping(text)
        with self.assertRaises(FileNotFoundError):
            checker.check_mapping(CI / "no-such-mapping.txt")


if __name__ == "__main__":
    unittest.main()
