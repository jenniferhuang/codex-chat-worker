"""Synthetic checks for the explicitly invoked local inbox plugin."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


class InboxPluginTests(unittest.TestCase):
    def test_manifest_is_skills_only_and_implicit_invocation_is_disabled(self):
        import tomllib
        marketplace = json.loads((ROOT / ".agents/plugins/marketplace.json").read_text())
        entry = marketplace["plugins"][0]
        self.assertEqual(entry["name"], "chat-inbox")
        plugin = (ROOT / entry["source"]).resolve()
        self.assertTrue(plugin.is_relative_to(ROOT))
        manifest = json.loads((plugin / ".codex-plugin/plugin.json").read_text())
        self.assertEqual(manifest["version"], tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"])
        self.assertFalse(set(manifest) & {"hooks", "mcpServers", "mcp_servers"})
        self.assertIn("allow_implicit_invocation: false",
                      (plugin / "skills/chat-inbox/agents/openai.yaml").read_text())

    def test_plugin_archive_includes_hidden_manifests_and_launcher(self):
        spec = importlib.util.spec_from_file_location("build_plugin", ROOT / "tools/build_plugin.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory, ZipFile(module.build(directory)) as archive:
            names = set(archive.namelist())
            self.assertIn(".agents/plugins/marketplace.json", names)
            self.assertIn("plugins/chat-inbox/.codex-plugin/plugin.json", names)
            self.assertIn("plugins/chat-inbox/skills/chat-inbox/scripts/local_inbox.py", names)
            self.assertFalse(any("__pycache__" in name or name.endswith(".sqlite3") for name in names))
