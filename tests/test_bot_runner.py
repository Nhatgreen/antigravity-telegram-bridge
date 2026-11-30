import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import bot_runner
import tele_notify


class TestConfigAndAuth(unittest.TestCase):
    def test_load_config_parses_multiple_ids_and_bools(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, ".env")
            with open(env_file, "w", encoding="utf-8") as fh:
                fh.write(
                    "\n".join(
                        [
                            "TELEGRAM_BOT_TOKEN=tok_123",
                            "ALLOWED_CHAT_IDS=111, 222 ,invalid",
                            "AGY_APP_DATA_DIR=antigravity-cli",
                            "AGY_SANDBOX=true",
                            "AGY_SKIP_PERMISSIONS=false",
                            "AGY_TIMEOUT_SECONDS=120",
                            f"DEFAULT_WORKSPACE={tmp}",
                            f"PROJECT_SCAN_DIRS={tmp}",
                        ]
                    )
                )
            with patch.dict(os.environ, {}, clear=True):
                cfg = bot_runner.load_config(env_file)

            self.assertEqual(cfg.bot_token, "tok_123")
            self.assertEqual(cfg.allowed_chat_ids, {111, 222})
            self.assertEqual(cfg.app_data_dir, "antigravity-cli")
            self.assertTrue(cfg.sandbox)
            self.assertFalse(cfg.skip_permissions)
            self.assertEqual(cfg.timeout_seconds, 120)
            self.assertTrue(bot_runner.is_authorized(111, cfg))
            self.assertTrue(bot_runner.is_authorized(222, cfg))
            self.assertFalse(bot_runner.is_authorized(999, cfg))

    def test_empty_allowed_chat_ids_denies_everyone(self):
        cfg = bot_runner.BridgeConfig(bot_token="tok", allowed_chat_ids=set())
        self.assertFalse(bot_runner.is_authorized(12345, cfg))


class TestCommandAndOutputParsing(unittest.TestCase):
    def test_build_agy_command_flags(self):
        cfg = bot_runner.BridgeConfig(
            agy_bin="/usr/local/bin/agy",
            app_data_dir="antigravity-cli",
            sandbox=True,
            skip_permissions=True,
            excluded_session_ids={"skip-me"},
        )
        cmd = bot_runner.build_agy_command(
            cfg,
            prompt="hello",
            folder="/srv/app",
            conversation_id="conv-1",
            project_id="proj-9",
            mode="accept-edits",
            model="gemini-4-hydrogen-medium",
        )
        self.assertEqual(
            cmd,
            [
                "/usr/local/bin/agy",
                "--app_data_dir=antigravity-cli",
                "--add-dir",
                "/srv/app",
                "--project",
                "proj-9",
                "--conversation",
                "conv-1",
                "--mode",
                "accept-edits",
                "--model",
                "gemini-4-hydrogen-medium",
                "--sandbox",
                "--dangerously-skip-permissions",
                "-p",
                "hello",
                "--output-format",
                "json",
            ],
        )

    def test_parse_agy_output_json_and_fallback(self):
        payload = json.dumps(
            {
                "conversation_id": "abc-123",
                "status": "SUCCESS",
                "response": "Done!",
                "duration_seconds": 1.5,
            }
        )
        parsed = bot_runner.parse_agy_output(payload, "", 0)
        self.assertEqual(parsed["conversation_id"], "abc-123")
        self.assertEqual(parsed["status"], "SUCCESS")
        self.assertEqual(parsed["response"], "Done!")

        fallback = bot_runner.parse_agy_output("plain text out", "some err", 1)
        self.assertEqual(fallback["conversation_id"], "")
        self.assertEqual(fallback["status"], "ERROR")
        self.assertEqual(fallback["response"], "plain text out")
        self.assertEqual(fallback["error"], "some err")


class TestDatabaseAndProjects(unittest.TestCase):
    def test_projects_and_sessions_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = os.path.join(tmp, "projects")
            proj_a = os.path.join(scan_dir, "alpha")
            proj_b = os.path.join(scan_dir, "beta")
            os.makedirs(proj_a)
            os.makedirs(proj_b)
            os.makedirs(os.path.join(scan_dir, ".hidden"))

            db_path = os.path.join(tmp, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT,
                    workspace_uris TEXT,
                    last_modified_time TEXT,
                    project_id TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                ("c1", "First task", json.dumps([f"file://{proj_a}"]), "2026-11-29T10:00:00Z", "pid-a"),
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                ("c-excluded", "Hidden task", json.dumps([f"file://{proj_a}"]), "2026-11-29T11:00:00Z", "pid-a"),
            )
            conn.commit()
            conn.close()

            cfg = bot_runner.BridgeConfig(
                db_path=db_path,
                state_path=os.path.join(tmp, "state.json"),
                default_workspace=tmp,
                project_scan_dirs=[scan_dir],
                excluded_session_ids={"c-excluded"},
            )
            projects = bot_runner.get_distinct_projects(cfg)
            self.assertEqual([p["name"] for p in projects], ["alpha", "beta"])

            sessions = bot_runner.get_recent_sessions(cfg)
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["id"], "c1")
            self.assertEqual(bot_runner.get_project_id_for_folder(proj_a, cfg), "pid-a")


class TestExecuteAgyAndNotify(unittest.TestCase):
    def test_execute_agy_saves_returned_conversation_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_agy = os.path.join(tmp, "agy")
            with open(fake_agy, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(fake_agy, 0o755)

            cfg = bot_runner.BridgeConfig(
                agy_bin=fake_agy,
                db_path=os.path.join(tmp, "missing.db"),
                state_path=os.path.join(tmp, "state.json"),
                default_workspace=tmp,
                timeout_seconds=10,
            )

            json_out = json.dumps({"conversation_id": "new-conv-99", "status": "SUCCESS", "response": "OK boss"})
            with patch.object(bot_runner, "_run_agy_subprocess", return_value=(0, json_out, "")):
                reply = asyncio.run(bot_runner.execute_agy("check status", 123, config=cfg))

            self.assertEqual(reply, "OK boss")
            state = bot_runner.load_state(cfg.state_path)
            self.assertEqual(state["123"]["id"], "new-conv-99")

    def test_tele_notify_retries_plain_text_on_markdown_400(self):
        class FakeResp:
            def __init__(self, code, data):
                self.status_code = code
                self._data = data

            def json(self):
                return self._data

        calls = []

        def fake_post(url, json=None, timeout=10):
            calls.append(json.copy())
            if len(calls) == 1:
                return FakeResp(400, {"ok": False, "description": "Bad Request: can't parse entities"})
            return FakeResp(200, {"ok": True})

        with patch.object(tele_notify.requests, "post", side_effect=fake_post):
            ok = tele_notify.notify_telegram("<b>Bad</b> & raw", bot_token="123:ABC", chat_id="999")

        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["parse_mode"], "HTML")
        self.assertNotIn("parse_mode", calls[1])
        self.assertEqual(calls[1]["text"], "Bad & raw")

    def test_markdown_to_telegram_html_preserves_snake_case_and_escapes_safely(self):
        src = (
            "### **Tiêu đề chính**\n"
            "- Kiểm tra `bot_runner.py` và biến AGY_APP_DATA_DIR <test>\n"
            "> Ghi chú *quan trọng*\n"
            "Xem [link](https://example.com?a=1&b=2)\n"
            "```python\nprint('<ok>')\n```"
        )
        rendered = bot_runner.markdown_to_telegram_html(src)
        self.assertIn("<b>Tiêu đề chính</b>", rendered)
        self.assertNotIn("<b><b>", rendered)
        self.assertIn("• Kiểm tra <code>bot_runner.py</code> và biến AGY_APP_DATA_DIR &lt;test&gt;", rendered)
        self.assertIn("▎ <i>Ghi chú quan trọng</i>", rendered)
        self.assertNotIn("<i>Ghi chú <i>", rendered)
        self.assertIn('<a href="https://example.com?a=1&amp;b=2">link</a>', rendered)
        self.assertIn('<pre><code class="language-python">print(\'&lt;ok&gt;\')</code></pre>', rendered)

    def test_split_markdown_chunks_keeps_fenced_code_balanced(self):
        long_code = "```bash\n" + "\n".join(f"echo line_{i}" for i in range(400)) + "\n```"
        chunks = bot_runner.split_markdown_chunks(long_code, max_len=500)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertTrue(chunk.startswith("```bash"))
            self.assertTrue(chunk.endswith("```"))

    def test_resolve_agy_bin_prefers_local_cli_over_path(self):
        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as fake_sysbin:
            local_bin = os.path.join(fake_home, ".local", "bin")
            os.makedirs(local_bin)
            cli_agy = os.path.join(local_bin, "agy")
            sys_agy = os.path.join(fake_sysbin, "agy")
            for p in (cli_agy, sys_agy):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/sh\nexit 0\n")
                os.chmod(p, 0o755)

            with patch.dict(os.environ, {"HOME": fake_home, "PATH": fake_sysbin}):
                resolved = bot_runner.resolve_agy_bin("")

            self.assertEqual(resolved, cli_agy)

    def test_format_agy_result_detects_electron_binary_warning(self):
        parsed = {
            "conversation_id": "",
            "status": "SUCCESS",
            "response": "",
            "error": "Warning: 'p' is not in the list of known options, but still passed to Electron/Chromium.",
        }
        msg = bot_runner._format_agy_result(parsed, agy_bin="/usr/bin/agy")
        self.assertIn("Antigravity IDE (Electron)", msg)
        self.assertIn("~/.local/bin/agy", msg)


if __name__ == "__main__":
    unittest.main()
