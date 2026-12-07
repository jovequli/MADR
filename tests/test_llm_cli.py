"""Offline tests of the isolated CLI transports, run against the fake CLIs.

Run from the repository root:  python -m unittest discover -s tests -v
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "MADR"))
FAKE = Path(__file__).resolve().parent / "fake_cli"

from scripts import llm_cli  # noqa: E402
from scripts.llm_client import LLMClient, LLMClientConfig, LLMCallExhausted  # noqa: E402

PASS = ["FAKE_CLI_LOG", "FAKE_CLI_MODE", "FAKE_CLI_REPLY", "FAKE_CLAUDE_VERSION", "FAKE_CODEX_VERSION"]
MESSAGES = [{"role": "user", "content": "## state\n{\"station\":\"x\"}"}]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "log"
        self.saved = dict(os.environ)
        os.environ["FAKE_CLI_LOG"] = str(self.log)
        # Things a real shell may carry and that must not reach the CLI.
        os.environ.update(ANTHROPIC_API_KEY="sk-should-not-leak", OPENAI_API_KEY="sk-should-not-leak",
                          ANTHROPIC_BASE_URL="http://example.invalid", MAX_THINKING_TOKENS="1",
                          CLAUDE_CODE_EFFORT_LEVEL="low", ANTHROPIC_MODEL="other", HTTPS_PROXY="http://proxy:1")
        os.environ["CODEX_HOME"] = str(Path(self.tmp.name) / "codex_home")
        Path(os.environ["CODEX_HOME"]).mkdir()
        # The neutral Claude configuration has no saved login; it needs a token in the environment.
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "fake-token-for-tests"
        os.environ["CLAUDE_CONFIG_DIR"] = str(Path(self.tmp.name) / "callers_own_claude_config")
        llm_cli._probes.clear()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def options(self, name, **extra):
        return {"cli_binary": str(FAKE / name), "cli_env_passthrough": PASS, **extra}

    def calls(self, kind):
        return [json.loads(p.read_text()) for p in sorted(self.log.glob(kind + "_*.json"))]


class ClaudeTransport(Base):
    def test_request_is_isolated(self):
        system = "SYSTEM TEXT " * 50
        result = llm_cli.invoke("claude_cli", "claude-sonnet-5-5", system, MESSAGES, 16384, 30,
                                self.options("claude", cli_effort="high"))
        call = self.calls("claude")[-1]
        argv = call["argv"]
        for flag in ("-p", "--safe-mode", "--strict-mcp-config", "--disable-slash-commands",
                     "--no-session-persistence"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertEqual(json.loads(argv[argv.index("--mcp-config") + 1]), {"mcpServers": {}})
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(call["system_sha256"], hashlib.sha256(system.encode()).hexdigest())
        self.assertEqual(call["stdin_sha256"], hashlib.sha256(MESSAGES[0]["content"].encode()).hexdigest())
        # The prompt never travels in argv, and the system file is gone afterwards.
        self.assertFalse(any("station" in a for a in argv))
        self.assertFalse(Path(argv[argv.index("--system-prompt-file") + 1]).exists())
        self.assertEqual(Path(call["cwd"]), llm_cli.neutral_workdir())
        self.assertEqual(call["cwd_entries"], [])
        keys = set(call["env_keys"])
        for leaked in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_BASE_URL", "MAX_THINKING_TOKENS",
                       "CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_MODEL", "CLAUDE_CODE_SIMPLE"):
            self.assertNotIn(leaked, keys)
        for kept in ("PATH", "HTTPS_PROXY", "CLAUDE_CODE_MAX_OUTPUT_TOKENS", "DISABLE_TELEMETRY"):
            self.assertIn(kept, keys)
        meta = result["raw"]["transport_metadata"]
        self.assertEqual(meta["isolation_protocol"], llm_cli.ISOLATION_PROTOCOL)
        self.assertEqual(meta["cli_version_status"], "verified")
        # Never the caller's configuration directory: it may hold a login, settings and memory.
        self.assertEqual(Path(call["config_dir"]), llm_cli.neutral_config_dir())
        self.assertEqual(meta["config_dir_mode"], "neutral")
        self.assertIs(meta["account_reminder_expected"], False)
        self.assertFalse(any("e-mail" in line for line in meta["residual_harness_content"]))

    def test_neutral_configuration_needs_a_token(self):
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")
        with self.assertRaises(llm_cli.CLIIsolationError) as raised:
            llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, self.options("claude"))
        self.assertIn("claude setup-token", str(raised.exception))
        self.assertEqual(self.calls("claude"), [])

    def test_neutral_configuration_never_keeps_an_account(self):
        state = llm_cli.neutral_config_dir() / ".claude.json"
        before = state.read_text() if state.exists() else None
        state.write_text(json.dumps({"userID": "kept", "oauthAccount": {"emailAddress": "someone@example.org"}}))
        try:
            llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, self.options("claude"))
            self.assertEqual(json.loads(state.read_text()), {"userID": "kept"})
        finally:
            state.unlink() if before is None else state.write_text(before)

    def test_saved_login_is_explicit_and_flagged(self):
        home = Path(self.tmp.name) / "callers_own_claude_config"
        home.mkdir()
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "someone@example.org"}}))
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")
        result = llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30,
                                self.options("claude", cli_config="user"))
        self.assertEqual(Path(self.calls("claude")[-1]["config_dir"]), home)
        meta = result["raw"]["transport_metadata"]
        self.assertEqual(meta["config_dir_mode"], "user")
        self.assertIs(meta["account_reminder_expected"], True)
        self.assertTrue(any("e-mail" in line for line in meta["residual_harness_content"]))
        self.assertNotIn("someone@example.org", json.dumps(meta))

    def test_configuration_mode_is_validated(self):
        with self.assertRaises(ValueError):
            llm_cli.validate_options("claude_cli", {"cli_config": "auto"})
        with self.assertRaises(ValueError):
            llm_cli.validate_options("codex_cli", {"cli_config": "neutral"})
        with self.assertRaises(ValueError):
            llm_cli.validate_options("claude_cli", {"cli_config": "neutral", "cli_home": "/x"})

    def test_usage_and_finish(self):
        result = llm_cli.invoke("claude_cli", "m", "s" * 400, MESSAGES, 100, 30, self.options("claude"))
        usage = result["usage"]
        self.assertEqual(result["prompt_tokens"], usage["input_tokens"] + usage["cache_read_input_tokens"])
        self.assertEqual(result["completion_tokens"], usage["output_tokens"])
        self.assertEqual(result["finish_reason"], "end_turn")

    def test_more_than_one_turn_is_rejected(self):
        os.environ["FAKE_CLI_MODE"] = "two_turns"
        with self.assertRaises(llm_cli.CLIIsolationError):
            llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, self.options("claude"))

    def test_cli_error_is_a_transport_error(self):
        os.environ["FAKE_CLI_MODE"] = "error"
        with self.assertRaises(llm_cli.CLITransportError):
            llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, self.options("claude"))

    def test_no_version_is_refused(self):
        """Any CLI that accepts the isolated command line is used; its version is recorded and warned about."""
        for version, status in (("2.0.10", "older_than_verified"), ("9.9.9", "newer_than_verified"),
                                ("nightly", "unknown")):
            llm_cli._probes.clear()
            os.environ["FAKE_CLAUDE_VERSION"] = f"{version} (Claude Code)"
            with self.assertLogs("scripts.llm_cli", level="WARNING") as logs:
                result = llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, self.options("claude"))
            self.assertEqual(result["raw"]["transport_metadata"]["cli_version_status"], status)
            self.assertIn("cli_harness_audit.py", "\n".join(logs.output))
        llm_cli._probes.clear()
        os.environ["FAKE_CLAUDE_VERSION"] = "2.1.322 (Claude Code)"
        with self.assertNoLogs("scripts.llm_cli", level="WARNING"):
            llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, self.options("claude"))
        # an option that older configurations carry still loads
        llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30,
                       self.options("claude", cli_allow_unverified_version=True))

    def test_a_cli_replaced_during_the_run_is_checked_again(self):
        """Claude Code updates itself; calls made after an update must carry the new version."""
        binary = Path(self.tmp.name) / "claude"

        def install(version):
            binary.write_text("#!/bin/sh\n" + f"FAKE_CLAUDE_VERSION='{version} (Claude Code)' exec "
                              + f"'{sys.executable}' '{FAKE / 'claude'}' \"$@\"\n")
            binary.chmod(0o755)

        def call():
            options = {**self.options("claude"), "cli_binary": str(binary)}
            return llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, options)["raw"]["transport_metadata"]

        install("2.1.322")
        first = call()
        self.assertEqual((first["cli_version"], first["cli_version_status"]), ("2.1.322 (Claude Code)", "verified"))
        self.assertNotIn("cli_replaced_during_run", first)
        self.assertEqual(call()["cli_version"], "2.1.322 (Claude Code)")
        install("2.10.0")
        with self.assertLogs("scripts.llm_cli", level="WARNING") as logs:
            second = call()
        self.assertEqual((second["cli_version"], second["cli_version_status"]),
                         ("2.10.0 (Claude Code)", "newer_than_verified"))
        self.assertEqual(second["cli_replaced_during_run"], {"previous_version": "2.1.322 (Claude Code)"})
        text = "\n".join(logs.output)
        self.assertIn("changed during the run", text)
        self.assertIn("newer than the verified version", text)
        install("2.0.1")  # a downgrade is recorded the same way
        with self.assertLogs("scripts.llm_cli", level="WARNING"):
            third = call()
        self.assertEqual((third["cli_version_status"], third["cli_replaced_during_run"]),
                         ("older_than_verified", {"previous_version": "2.10.0 (Claude Code)"}))

    def test_api_key_mode_is_explicit(self):
        llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, self.options("claude", cli_auth="api_key"))
        keys = set(self.calls("claude")[-1]["env_keys"])
        self.assertIn("ANTHROPIC_API_KEY", keys)
        self.assertIn("CLAUDE_CODE_SIMPLE", keys)
        self.assertNotIn("ANTHROPIC_BASE_URL", keys)

    def test_neutral_directory_must_stay_empty(self):
        stray = llm_cli.neutral_workdir() / "CLAUDE.md"
        stray.write_text("x")
        try:
            with self.assertRaises(llm_cli.CLIIsolationError):
                llm_cli.invoke("claude_cli", "m", "s", MESSAGES, 100, 30, self.options("claude"))
        finally:
            stray.unlink()


class CodexTransport(Base):
    def test_request_is_isolated(self):
        system = "CODEX SYSTEM"
        result = llm_cli.invoke("codex_cli", "gpt-5.5", system, MESSAGES, 16384, 30,
                                self.options("codex", cli_effort="medium", cli_verbosity="medium"))
        call = self.calls("codex")[-1]
        argv, config = call["argv"], call["config"]
        for flag in ("exec", "--json", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config",
                     "--ignore-rules"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[-1], "-")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(Path(argv[argv.index("--cd") + 1]), llm_cli.neutral_workdir())
        self.assertEqual(call["system_sha256"], hashlib.sha256(system.encode()).hexdigest())
        self.assertEqual(config["project_doc_max_bytes"], "0")
        for key in ("include_environment_context", "include_permissions_instructions",
                    "include_apps_instructions", "skills.include_instructions"):
            self.assertEqual(config[key], "false")
        self.assertEqual(json.loads(config["model_reasoning_effort"]), "medium")
        self.assertEqual(json.loads(config["model_verbosity"]), "medium")
        self.assertNotIn("developer_instructions", config)
        disabled = [argv[i + 1] for i, a in enumerate(argv) if a == "--disable"]
        for name in ("shell_tool", "unified_exec", "apps", "plugins", "hooks", "memories"):
            self.assertIn(name, disabled)
        keys = set(call["env_keys"])
        self.assertNotIn("OPENAI_API_KEY", keys)
        self.assertNotIn("ANTHROPIC_API_KEY", keys)
        self.assertIn("CODEX_HOME", keys)
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(result["prompt_tokens"], result["usage"]["input_tokens"])

    def test_global_agents_file_is_refused(self):
        (Path(os.environ["CODEX_HOME"]) / "AGENTS.md").write_text("always do X")
        with self.assertRaises(llm_cli.CLIIsolationError):
            llm_cli.invoke("codex_cli", "m", "s", MESSAGES, 100, 30, self.options("codex"))

    def test_tool_use_is_rejected(self):
        os.environ["FAKE_CLI_MODE"] = "tool_use"
        with self.assertRaises(llm_cli.CLIIsolationError):
            llm_cli.invoke("codex_cli", "m", "s", MESSAGES, 100, 30, self.options("codex"))

    def test_failure_event_is_a_transport_error(self):
        os.environ["FAKE_CLI_MODE"] = "error"
        with self.assertRaises(llm_cli.CLITransportError):
            llm_cli.invoke("codex_cli", "m", "s", MESSAGES, 100, 30, self.options("codex"))


class ClientIntegration(Base):
    def client(self, provider, name, mode="hold_center", **extra):
        trace = Path(self.tmp.name) / "llm_calls.jsonl"
        config = LLMClientConfig(model="claude-sonnet-5-5" if provider == "claude_cli" else "gpt-5.5",
                                 provider=provider, max_tokens=16384, timeout_sec=30, max_retries=2,
                                 retry_delay_sec=0, failure_mode=mode,
                                 extra_params={**self.options(name, **extra), "retry_max_tokens": 32768,
                                               "temperature_policy": "omit", "process_trace_path": str(trace)})
        return LLMClient(config), trace

    def test_chat_needs_no_api_key_and_logs_isolation(self):
        os.environ.pop("ANTHROPIC_API_KEY")
        for provider, name in (("claude_cli", "claude"), ("codex_cli", "codex")):
            client, trace = self.client(provider, name)
            response = client.chat(MESSAGES, system="SYS")
            self.assertEqual(response.parsed, {"reasoning": "Stub proposal: hold the accepted center."})
            self.assertTrue(client.last_usage_summary["usage_complete"])
            self.assertGreater(client.last_usage_summary["known_usage"]["prompt"], 0)
            rows = [json.loads(line) for line in trace.read_text().splitlines()]
            request = next(r for r in rows if r["event"] == "attempt_request" and r["provider"] == provider)
            self.assertEqual(request["controls"]["isolation_protocol"], llm_cli.ISOLATION_PROTOCOL)
            self.assertIsNone(request["controls"]["temperature"])
            answer = next(r for r in rows if r["event"] == "attempt_response" and r["provider"] == provider)
            self.assertEqual(answer["transport_metadata"]["isolation_protocol"], llm_cli.ISOLATION_PROTOCOL)
            self.assertTrue(answer["recorded_before_parse"])

    def test_truncated_reply_is_not_accepted(self):
        os.environ["FAKE_CLI_MODE"] = "truncated"
        client, _ = self.client("claude_cli", "claude")
        with self.assertRaises(LLMCallExhausted):
            client.chat(MESSAGES, system="SYS")
        # The retry asked the CLI for the larger output limit.
        self.assertEqual(len(self.calls("claude")), 2)

    def test_rejects_api_fields_and_unknown_options(self):
        with self.assertRaises(ValueError):
            LLMClient(LLMClientConfig(model="m", provider="claude_cli", api_key_env="ANTHROPIC_API_KEY"))
        with self.assertRaises(ValueError):
            LLMClient(LLMClientConfig(model="m", provider="claude_cli", extra_params={"thinking": {"type": "adaptive"}}))
        with self.assertRaises(ValueError):
            LLMClient(LLMClientConfig(model="m", provider="codex_cli", extra_params={"cli_effort": "max"}))

    def test_overhead_probe(self):
        report = llm_cli.measure_overhead("claude_cli", "m", 100, 30, self.options("claude"))
        self.assertGreater(report["harness_overhead_input_tokens_upper_bound"], 0)
        self.assertEqual(report["isolation_protocol"], llm_cli.ISOLATION_PROTOCOL)


if __name__ == "__main__":
    unittest.main()
