# -*- coding: utf-8 -*-
"""图片附件的持久化、请求转换和压缩。"""
import base64
import importlib.util
import json
import pathlib
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

PROJECT = pathlib.Path(__file__).resolve().parents[1]
PNG = b"\x89PNG\r\n\x1a\nimage bytes"


def load(name, filename, modules):
    spec = importlib.util.spec_from_file_location(name, PROJECT / filename)
    module = importlib.util.module_from_spec(spec)
    with patch.dict("sys.modules", modules):
        spec.loader.exec_module(module)
    return module


class ImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.config = types.SimpleNamespace(ROOT=str(self.root), API="unused", KEY="unused", MODEL="test", THRESH=5, COOL=60, MAX_CHARS=8000)
        self.files = types.SimpleNamespace(TOOLS=[])
        self.modules = {"config": self.config, "file_tools": self.files, "terminal": types.SimpleNamespace(poll_control=lambda: None)}
        self.api = load("image_test_api", "api_client.py", self.modules)

    def test_attachment_survives_original_removal_and_is_sent_without_mutating_history(self):
        source = self.root / "中文 screenshot.png"
        source.write_bytes(PNG)
        image = self.api.store_image('"' + str(source) + '"')
        source.unlink()
        history = [{"role": "user", "content": "看图", "images": [image]}]
        saved = json.dumps(history, ensure_ascii=False)
        request = self.api.prepare_messages(json.loads(saved))
        self.assertEqual(json.dumps(history, ensure_ascii=False), saved)
        self.assertNotIn("images", request[0])
        self.assertEqual(request[0]["content"][0]["text"], "看图")
        url = request[0]["content"][1]["image_url"]["url"]
        self.assertEqual(base64.b64decode(url.split(",", 1)[1]), PNG)
        self.assertNotIn(base64.b64encode(PNG).decode(), saved)
        (self.root / image["path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.api.prepare_messages(history)

    def test_invalid_and_oversized_files(self):
        source = self.root / "image.png"
        source.write_bytes(b"not a picture")
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            self.api.store_image(str(source))
        source.write_bytes(PNG)
        self.config.MAX_IMAGE_BYTES = 8
        with self.assertRaisesRegex(ValueError, "MAX_IMAGE_BYTES"):
            self.api.store_image(str(source))

    def test_summary_receives_marker_not_attachment_data(self):
        captured = []
        def lines(messages, **kwargs):
            captured.extend(messages)
            yield b'data: {"choices":[{"delta":{"content":"## Objective\\n- Continue."},"finish_reason":"stop"}]}'
            yield b'data: [DONE]'
        self.api.network_lines = lines
        compaction = load("image_test_compaction", "context_compaction.py", dict(self.modules, api_client=self.api))
        history = [{"role": "user", "content": "look", "images": [{"name": "error.png", "path": "hidden", "sha256": "digest"}]}]
        compaction.summarize(history, False, 100)
        sent = json.loads(captured[1]["content"])
        self.assertIn("error.png", sent[0]["content"])
        self.assertNotIn("images", sent[0])
        self.assertIn("images", history[0])

    def test_chat_attaches_images_to_next_message(self):
        source = self.root / "test.png"
        source.write_bytes(PNG)
        self.config.CONTEXT_FILE = str(self.root / "context.json")
        self.files.run = Mock()
        terminal = types.SimpleNamespace(read_prompt=Mock(side_effect=['"' + str(source) + '"', '看图', '/exit']), show_action=Mock(), show_result=Mock())
        self.api.stream = Mock(return_value=("", []))
        compaction = load("image_chat_compaction", "context_compaction.py", dict(self.modules, api_client=self.api))
        chat = load("image_test_chat", "chat.py", dict(self.modules, terminal=terminal, api_client=self.api, context_compaction=compaction))
        chat.main()
        messages = json.loads(pathlib.Path(self.config.CONTEXT_FILE).read_text(encoding="utf-8"))["messages"]
        self.assertEqual(messages[0]["content"], "看图")
        self.assertEqual(messages[0]["images"][0]["name"], "test.png")
        self.assertEqual(len(self.api.prepare_messages(messages)[0]["content"]), 2)


if __name__ == "__main__":
    unittest.main()
