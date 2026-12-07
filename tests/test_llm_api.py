"""The two API request formats that other providers also offer, against a local stand-in endpoint.

A provider is one entry in the launcher's profile table: the request format ("provider":
"anthropic" for the Anthropic Messages format, "openai" for the OpenAI Chat Completions format),
the endpoint, the name of the environment variable that holds the key, and the model. The tests
add such an entry for the stand-in endpoint (stub_llm_server.py) and run a short simulated
calibration through it. Nothing leaves the machine.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lean_pipeline import MADR, read_jsonl  # noqa: E402

try:
    import anthropic  # noqa: F401
    import openai  # noqa: F401
    SDKS = True
except ImportError:
    SDKS = False

TESTS = Path(__file__).resolve().parent
ADD_PROFILES = ("import json, sys; sys.path[:0] = [sys.argv[1] + '/tools', sys.argv[1]]; import linux_common; "
                "linux_common.API_PROFILES.update(json.loads(sys.argv[2])); sys.argv = ['local_test.py'] + sys.argv[3:]; "
                "import local_test; raise SystemExit(local_test.main())")


def environment(**extra):
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    return {**env, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost", **extra}


@unittest.skipUnless(SDKS, "needs the anthropic and openai packages")
class ApiFormats(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.servers = []

    @classmethod
    def tearDownClass(cls):
        for server in cls.servers:
            server.kill()
            server.wait()
        cls.tmp.cleanup()

    def endpoint(self, name, **env):
        log = Path(self.tmp.name) / f"{name}_requests.jsonl"
        server = subprocess.Popen([sys.executable, "-B", str(TESTS / "stub_llm_server.py"), str(log)],
                                  stdout=subprocess.PIPE, text=True, env=environment(**env))
        self.servers.append(server)
        return int(server.stdout.readline()), log

    def profile(self, provider, port):
        return {"provider": provider, "model": "model-of-another-provider", "api_key_env": "STUB_LLM_KEY",
                "base_url": f"http://127.0.0.1:{port}" + ("/v1" if provider == "openai" else ""),
                "extra_params": {"retry_max_tokens": 32768, "temperature_policy": "omit"}}

    def calibrate(self, name, provider, port):
        out = Path(self.tmp.name) / name
        done = subprocess.run(
            [sys.executable, "-B", "-c", ADD_PROFILES, str(MADR), json.dumps({"other_provider": self.profile(provider, port)}),
             "--out", str(out), "--profile", "other_provider", "--pipeline", "2:1:2,1:0:0,1:0:0", "--retry-delay", "0"],
            capture_output=True, text=True, cwd=MADR, env=environment(STUB_LLM_KEY="key-of-the-stand-in"))
        return out, done

    def check_run(self, out, done, log, path):
        self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])
        self.assertIn("RESULT: PASS", done.stdout)
        requests = read_jsonl(log)
        responses = [r for r in read_jsonl(out / "llm_calls.jsonl") if r["event"] == "attempt_response"]
        self.assertEqual(len(requests), len(responses))
        self.assertGreater(len(requests), 5)
        self.assertEqual({r["path"] for r in requests}, {path})
        self.assertEqual({r["model"] for r in requests}, {"model-of-another-provider"})
        self.assertTrue(all(len(r["key_header"]) == 1 for r in requests))
        self.assertTrue(all("temperature" not in r["fields"] for r in requests))       # the profile says omit
        self.assertTrue(all(r["usage_provider_reported"] for r in responses))
        # The token summary reads the usage of the run.
        sys.path.insert(0, str(MADR / "tools"))
        import contextlib, io, summarize_token_usage
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            summarize_token_usage.main([str(out)])
        self.assertIn("input", printed.getvalue().lower())
        return requests

    def test_anthropic_format_at_another_endpoint(self):
        port, log = self.endpoint("anthropic")
        out, done = self.calibrate("anthropic_run", "anthropic", port)
        requests = self.check_run(out, done, log, "/v1/messages")
        self.assertEqual(requests[0]["key_header"], ["x-api-key"])

    def test_openai_format_at_another_endpoint(self):
        port, log = self.endpoint("openai")
        out, done = self.calibrate("openai_run", "openai", port)
        requests = self.check_run(out, done, log, "/v1/chat/completions")
        self.assertEqual(requests[0]["key_header"], ["authorization"])
        self.assertTrue(all(r["other"].get("response_format") == {"type": "json_object"} for r in requests))
        # The request record of the run states what was sent.
        sent = [r for r in read_jsonl(out / "llm_calls.jsonl") if r["event"] == "attempt_request"]
        self.assertEqual({r["controls"].get("temperature_policy") for r in sent}, {"omit"})
        # The VIC + Lohmann launcher accepts the format as well.
        from linux_common import provider_network_policy
        self.assertEqual(provider_network_policy("openai")["mode"], "inherit")

    def test_a_reply_that_did_not_finish_normally_is_not_accepted(self):
        from scripts.llm_client import LLMCallExhausted, LLMClient, LLMClientConfig
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(environment(STUB_LLM_KEY="key-of-the-stand-in"))
        try:
            for provider, finish in (("openai", "content_filter"), ("anthropic", "refusal")):
                def client(port):
                    profile = self.profile(provider, port)
                    return LLMClient(LLMClientConfig(
                        model=profile["model"], provider=provider, api_key_env=profile["api_key_env"],
                        base_url=profile["base_url"], max_retries=2, retry_delay_sec=0.0, failure_mode="hold_center",
                        extra_params=dict(profile["extra_params"])))
                call = dict(messages=[{"role": "user", "content": "{}"}], system="reply with JSON")
                # The same call is accepted when the reply finishes normally ...
                port, log = self.endpoint(f"{provider}_finished")
                self.assertEqual(client(port).chat(**call).parsed, {"status": "ok"})
                self.assertEqual(len(read_jsonl(log)), 1)
                # ... and refused on every attempt when it does not.
                port, log = self.endpoint(f"{provider}_unfinished", STUB_LLM_FINISH=finish)
                with self.assertRaises(LLMCallExhausted), self.assertLogs("scripts.llm_client", level="WARNING"):
                    client(port).chat(**call)
                self.assertEqual(len(read_jsonl(log)), 2, provider)
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_an_unknown_option_of_the_openai_format_is_refused(self):
        from scripts.llm_client import LLMClient, LLMClientConfig
        os.environ["STUB_LLM_KEY"] = "key-of-the-stand-in"
        try:
            with self.assertRaises(ValueError):
                LLMClient(LLMClientConfig(model="m", provider="openai", api_key_env="STUB_LLM_KEY",
                                          base_url="http://127.0.0.1:9/v1", extra_params={"reasoning_effort": "high"}))
        finally:
            del os.environ["STUB_LLM_KEY"]


class LauncherProfiles(unittest.TestCase):
    def test_the_vic_launcher_validates_a_launch_file_with_an_added_profile(self):
        """Either format with another endpoint, key variable and model passes run_madr.py --action validate."""
        launch = json.loads((MADR / "configs" / "MADR_run.json").read_text())
        add = ADD_PROFILES.replace("local_test", "run_madr")
        for provider in ("anthropic", "openai"):
            profile = {"provider": provider, "model": "model-of-another-provider", "api_key_env": "OTHER_PROVIDER_KEY",
                       "base_url": "https://other-provider.example/v1",
                       "extra_params": {"retry_max_tokens": 32768, "temperature_policy": "omit"}}
            with tempfile.TemporaryDirectory(dir=MADR / "configs") as tmp:
                path = Path(tmp) / "launch.json"
                path.write_text(json.dumps({**launch, "api_profile": "other_provider", "settings_file": "../settings.json",
                                            "team_config": "../MADR_recommended.json"}))
                done = subprocess.run([sys.executable, "-B", "-c", add, str(MADR), json.dumps({"other_provider": profile}),
                                       "--config", str(path), "--action", "validate"],
                                      capture_output=True, text=True, cwd=MADR)
            self.assertEqual(done.returncode, 0, provider + done.stderr[-800:])
            shown = json.loads(done.stdout)
            leader = shown["resolved_config"]["leader"]
            self.assertEqual((leader["provider"], leader["model"], leader["base_url"], leader["api_key_env"]),
                             (provider, "model-of-another-provider", "https://other-provider.example/v1", "OTHER_PROVIDER_KEY"))
            self.assertEqual(shown["network_policy"]["mode"], "inherit")


if __name__ == "__main__":
    unittest.main()
