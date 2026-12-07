#!/usr/bin/env python3
"""Show what the installed CLI really sends to the model under the isolation protocol.

A local endpoint on 127.0.0.1 records each request and answers with a canned
reply. The CLI is pointed at it, so nothing leaves this machine, no model is
called and no usage is billed. The CLI is driven through scripts/llm_cli.py, the
same code path a calibration run uses, in your real environment (your CLAUDE.md,
settings, skills, MCP servers, AGENTS.md are all in place). Anything in the
captured request besides the marker system prompt and marker message is harness
content; it is checked against the residual the protocol documents.

    python -B tools/cli_harness_audit.py                      # both CLIs if installed
    python -B tools/cli_harness_audit.py --provider claude_cli --legacy
    python -B tools/cli_harness_audit.py --out /path/to/report_dir

--legacy also captures the un-isolated call used before (plain `claude -p --tools ""`
/ `codex exec` with developer_instructions) for comparison.

The Claude CLI is audited twice by default: with the neutral configuration
directory (cli_config=neutral, the default of profile claude_cli) and with
your saved login's configuration (cli_config=user, profile claude_cli_login).
With a saved login Claude Code adds a reminder containing the account e-mail to
every request; the report shows it as an avoidable residual, address redacted.
Exit status: 0 when every audited provider shows only the documented residual.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import llm_cli  # noqa: E402

SYSTEM_MARK = "AUDIT-SYSTEM-PROMPT-7f3a: reply with the JSON object {\"status\": \"ok\"}."
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_ACCOUNT_REMINDER = re.compile(r"<system-reminder>\n.{0,120}\n# userEmail\n[^#]*</system-reminder>\s*", re.S)


def redact(text):
    """Reports are kept on disk and may be shared; account addresses do not belong in them."""
    return _EMAIL.sub("<email>", text)
USER_MARK = "AUDIT-USER-MESSAGE-91c2"
REPLY = '{"status": "ok"}'


class Capture:
    """Minimal Anthropic Messages / OpenAI Responses endpoint that only records."""

    def __init__(self):
        self.requests = []
        lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _json(self, code, value):
                data = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _sse(self, events):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("connection", "close")
                self.end_headers()
                for name, data in events:
                    self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
                    self.wfile.flush()
                self.close_connection = True

            def do_GET(self):
                self._json(404, {"error": {"type": "not_found_error", "message": "capture endpoint"}})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                encoding = self.headers.get("content-encoding", "").lower()
                try:
                    if encoding == "gzip":
                        raw = gzip.decompress(raw)
                    elif encoding == "zstd":
                        import zstandard
                        raw = zstandard.ZstdDecompressor().decompressobj().decompress(raw)
                    body = json.loads(raw) if raw else {}
                except Exception:
                    body = {"_unreadable_body_bytes": len(raw), "_content_encoding": encoding}
                path = self.path.split("?")[0]
                headers = {k.lower(): v for k, v in self.headers.items()}
                with lock:
                    outer.requests.append({
                        "path": path, "body": body,
                        "auth_kind": "x-api-key" if "x-api-key" in headers else
                                     "bearer" if "authorization" in headers else "none",
                        "anthropic_beta": headers.get("anthropic-beta")})
                model = body.get("model", "capture") if isinstance(body, dict) else "capture"
                if path.endswith("/count_tokens"):
                    return self._json(200, {"input_tokens": 1})
                if path.endswith("/messages"):
                    usage = {"input_tokens": 11, "output_tokens": 7, "cache_creation_input_tokens": 0,
                             "cache_read_input_tokens": 0}
                    if body.get("stream"):
                        return self._sse([
                            ("message_start", {"type": "message_start", "message": {
                                "id": "msg_capture", "type": "message", "role": "assistant", "model": model,
                                "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}}),
                            ("content_block_start", {"type": "content_block_start", "index": 0,
                                                     "content_block": {"type": "text", "text": ""}}),
                            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                     "delta": {"type": "text_delta", "text": REPLY}}),
                            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                            ("message_delta", {"type": "message_delta",
                                               "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                               "usage": {"output_tokens": 7}}),
                            ("message_stop", {"type": "message_stop"})])
                    return self._json(200, {"id": "msg_capture", "type": "message", "role": "assistant",
                                            "model": model, "content": [{"type": "text", "text": REPLY}],
                                            "stop_reason": "end_turn", "stop_sequence": None, "usage": usage})
                if path.endswith("/responses"):
                    item = {"type": "message", "id": "msg_capture", "role": "assistant", "status": "completed",
                            "content": [{"type": "output_text", "text": REPLY, "annotations": []}]}
                    response = {"id": "resp_capture", "object": "response", "status": "completed",
                                "model": model, "output": [item],
                                "usage": {"input_tokens": 11, "input_tokens_details": {"cached_tokens": 0},
                                          "output_tokens": 7, "output_tokens_details": {"reasoning_tokens": 0},
                                          "total_tokens": 18}}
                    return self._sse([
                        ("response.created", {"type": "response.created",
                                              "response": {**response, "status": "in_progress", "output": []}}),
                        ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0,
                                                       "item": item}),
                        ("response.completed", {"type": "response.completed", "response": response})])
                return self._json(200, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def take(self):
        rows, self.requests = self.requests, []
        return rows

    def close(self):
        self.server.shutdown()


def _texts(content):
    if isinstance(content, str):
        return [content]
    return [b.get("text", json.dumps(b, ensure_ascii=False)) for b in (content or []) if isinstance(b, dict)]


def analyse(provider, rows, account_reminder_documented=False):
    """Split one captured model request into ours / documented residual / unexpected."""
    model_rows = [r for r in rows if isinstance(r["body"], dict)
                  and ("messages" in r["body"] or "input" in r["body"])]
    report = {"provider": provider, "model_requests": len(model_rows), "other_requests":
              sorted({r["path"] for r in rows if r not in model_rows}), "residual": [], "unexpected": []}
    if len(model_rows) != 1:
        report["unexpected"].append(f"{len(model_rows)} model requests for one call")
        if not model_rows:
            return report
    row = model_rows[0]
    body = row["body"]
    report["auth_kind"] = row["auth_kind"]
    report["request_chars"] = len(json.dumps(body, ensure_ascii=False))
    tools = [t.get("name") or t.get("type") for t in body.get("tools") or []]
    report["tools"] = tools
    seen = {"system": False, "user": False}

    def classify(where, text):
        if text == SYSTEM_MARK:
            seen["system"] = True
        elif text == USER_MARK:
            seen["user"] = True
        elif provider == "claude_cli" and (
                re.fullmatch(r"x-anthropic-billing-header:[^\n]{0,200}", text)
                or re.fullmatch(r"You are (a Claude agent|Claude Code)[^\n]{0,160}", text)
                or text.startswith("# Environment\n")):
            report["residual"].append({"where": where, "chars": len(text), "text": redact(text[:1200])})
        elif provider == "claude_cli" and _ACCOUNT_REMINDER.fullmatch(text):
            # Claude Code turns the saved login's account into prompt text (cli_config=user only).
            item = {"where": where, "chars": len(text), "text": redact(text[:1200]),
                    "kind": "account e-mail reminder"}
            report["account_reminder"] = True
            (report["residual"] if account_reminder_documented else report["unexpected"]).append(
                item if account_reminder_documented else {**item, "head": item["text"][:400]})
        else:
            report["unexpected"].append({"where": where, "chars": len(text), "head": redact(text[:400])})

    if provider == "claude_cli":
        system = body.get("system")
        for text in _texts([{"text": system}] if isinstance(system, str) else system):
            classify("system", text)
        for message in body.get("messages", []):
            for text in _texts(message.get("content")):
                classify("message:" + str(message.get("role")), text)
        report["controls"] = {"max_tokens": body.get("max_tokens"), "thinking": body.get("thinking"),
                              "output_config": body.get("output_config"),
                              "temperature": body.get("temperature", "<not sent>"),
                              "anthropic_beta": row.get("anthropic_beta")}
        if tools:
            report["unexpected"].append({"where": "tools", "names": tools})
    else:
        if body.get("instructions"):
            classify("instructions", body["instructions"])
        for item in body.get("input", []):
            if item.get("type") == "message":
                for text in _texts(item.get("content")):
                    classify("input:" + str(item.get("role")), text)
            else:
                report["unexpected"].append({"where": "input item", "head": json.dumps(item)[:300]})
        report["controls"] = {"reasoning": body.get("reasoning"), "text": body.get("text"),
                              "max_output_tokens": body.get("max_output_tokens", "<not sent>"),
                              "temperature": body.get("temperature", "<not sent>")}
        extra = [t for t in tools if t not in ("request_user_input", "apply_patch")]
        if extra:
            report["unexpected"].append({"where": "tools", "names": extra})
        if tools:
            report["residual"].append({"where": "tools", "names": [t for t in tools if t not in extra],
                                       "chars": len(json.dumps(body.get("tools")))})
    for key, found in seen.items():
        if not found:
            report["unexpected"].append(f"marker {key} prompt did not arrive unchanged")
    report["harness_chars"] = report["request_chars"] and sum(
        r.get("chars", 0) for r in report["residual"]) + sum(
        u.get("chars", 0) for u in report["unexpected"] if isinstance(u, dict))
    report["verdict"] = "PASS" if not report["unexpected"] else "FAIL"
    return report


def _capture_env(provider, port, key_mode):
    """Point the CLI at the capture endpoint; dummy credentials only."""
    names = []
    if provider == "claude_cli":
        os.environ["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}"
        names.append("ANTHROPIC_BASE_URL")
        os.environ["ANTHROPIC_API_KEY" if key_mode else "CLAUDE_CODE_OAUTH_TOKEN"] = "capture-dummy-credential"
    else:
        os.environ["CAPTURE_DUMMY_KEY"] = "capture-dummy-credential"
        names.append("CAPTURE_DUMMY_KEY")
        llm_cli._EXTRA_ARGS["codex_cli"] = [
            "-c", 'model_provider="capture"', "-c",
            f'model_providers.capture={{name="capture",base_url="http://127.0.0.1:{port}/v1",'
            'wire_api="responses",env_key="CAPTURE_DUMMY_KEY"}']
    for name in ("NO_PROXY", "no_proxy"):
        os.environ[name] = "127.0.0.1,localhost"
    return names


def audit(provider, model, capture, key_mode=False, options=None, claude_config="neutral"):
    saved = dict(os.environ)
    try:
        passthrough = _capture_env(provider, capture.port, key_mode)
        opts = {"cli_env_passthrough": passthrough, "cli_auth": "api_key" if key_mode else "subscription",
                **(options or {})}
        if provider == "claude_cli":
            opts["cli_config"] = claude_config
        capture.take()
        try:
            result = llm_cli.invoke(provider, model, SYSTEM_MARK, [{"role": "user", "content": USER_MARK}],
                                    16384, 120, opts)
            error = None
        except Exception as exc:  # report it; the capture may still be informative
            result, error = None, f"{type(exc).__name__}: {exc}"
        user_config = provider == "claude_cli" and claude_config == "user"
        report = analyse(provider, capture.take(), account_reminder_documented=user_config)
        report["mode"] = "isolated (" + ("api_key" if key_mode else "subscription") + " auth" + (
            ", saved login's configuration" if user_config else
            ", neutral configuration" if provider == "claude_cli" else "") + ")"
        report["adapter_error"] = error
        if result is not None:
            report["cli"] = {k: result["raw"]["transport_metadata"].get(k)
                             for k in ("cli_version", "cli_version_status", "effort", "verbosity", "cli_notices",
                                       "config_dir_mode", "account_reminder_expected")}
        if error:
            report["verdict"] = "FAIL"
        return report
    finally:
        llm_cli._EXTRA_ARGS.clear()
        os.environ.clear()
        os.environ.update(saved)


def legacy(provider, model, capture, cwd):
    """The earlier, un-isolated invocation, run from `cwd` with the full environment."""
    env = dict(os.environ)
    env.update(NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    if provider == "claude_cli":
        env.update(ANTHROPIC_BASE_URL=f"http://127.0.0.1:{capture.port}",
                   CLAUDE_CODE_OAUTH_TOKEN="capture-dummy-credential")
        command = [shutil.which("claude"), "-p", "--model", model, "--output-format", "json", "--tools", "",
                   "--system-prompt", SYSTEM_MARK]
    else:
        env["CAPTURE_DUMMY_KEY"] = "capture-dummy-credential"
        command = [shutil.which("codex"), "exec", "--json", "--ephemeral", "--skip-git-repo-check",
                   "--ignore-user-config", "--ignore-rules", "--sandbox", "read-only", "--model", model,
                   "--color", "never", "-c", 'approval_policy="never"',
                   "-c", "developer_instructions=" + json.dumps(SYSTEM_MARK),
                   "-c", 'model_provider="capture"', "-c",
                   f'model_providers.capture={{name="capture",base_url="http://127.0.0.1:{capture.port}/v1",'
                   'wire_api="responses",env_key="CAPTURE_DUMMY_KEY"}', "-"]
    capture.take()
    try:
        subprocess.run(command, input=USER_MARK, capture_output=True, text=True, timeout=120, env=env, cwd=cwd)
        error = None
    except Exception as exc:
        error = type(exc).__name__
    report = analyse(provider, capture.take())
    report.update(mode=f"legacy un-isolated call from {cwd}", adapter_error=error)
    # Shown for comparison only; it never decides the exit status.
    report["verdict"] = "comparison only: " + ("harness content present" if report["unexpected"] else "clean")
    return report


def render(report):
    lines = [f"\n=== {report['provider']} | {report['mode']} | {report.get('verdict', '?')} ==="]
    if report.get("adapter_error"):
        lines.append("  adapter error: " + report["adapter_error"])
    if report.get("cli"):
        lines.append("  cli: " + json.dumps(report["cli"]))
    lines.append(f"  model requests: {report['model_requests']}; request size: {report.get('request_chars')} chars; "
                 f"harness text: {report.get('harness_chars')} chars; auth: {report.get('auth_kind')}")
    lines.append("  tools: " + json.dumps(report.get("tools")))
    lines.append("  controls: " + json.dumps(report.get("controls"), ensure_ascii=False))
    for item in report.get("residual", []):
        head = (item.get("text") or json.dumps(item.get("names")))[:110].replace("\n", " | ")
        label = "residual (avoidable: use cli_config=neutral)" if item.get("kind") else "residual "
        lines.append(f"  {label} [{item['where']}] {item.get('chars')} chars: {head}")
    for item in report.get("unexpected", []):
        if isinstance(item, dict):
            head = (item.get("head") or json.dumps(item.get("names")) or "")[:160].replace("\n", " | ")
            lines.append(f"  UNEXPECTED [{item['where']}] {item.get('chars', '')} chars: {head}")
        else:
            lines.append("  UNEXPECTED " + str(item))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=llm_cli.CLI_PROVIDERS, action="append")
    parser.add_argument("--claude-model", default="claude-sonnet-5-5")
    parser.add_argument("--codex-model", default="gpt-5.5")
    parser.add_argument("--legacy", action="store_true", help="also capture the earlier un-isolated call")
    parser.add_argument("--legacy-cwd", default=os.getcwd(), help="directory the legacy call runs in")
    parser.add_argument("--api-key-mode", action="store_true",
                        help="audit claude_cli with cli_auth=api_key (bare mode) instead of subscription auth")
    parser.add_argument("--claude-config", choices=("neutral", "user", "both"), default="both",
                        help="Claude configuration directory to audit: neutral (empty, token from the "
                             "environment), user (your saved login) or both (default)")
    parser.add_argument("--out", help="directory for the JSON report")
    args = parser.parse_args()
    providers = args.provider or [p for p, name in (("claude_cli", "claude"), ("codex_cli", "codex"))
                                  if shutil.which(name)]
    if not providers:
        parser.exit(2, "Neither claude nor codex is on PATH\n")
    capture, reports = Capture(), []
    try:
        for provider in providers:
            model = args.claude_model if provider == "claude_cli" else args.codex_model
            modes = ((("neutral", "user") if args.claude_config == "both" else (args.claude_config,))
                     if provider == "claude_cli" and not args.api_key_mode else ("neutral",))
            for mode in modes:
                reports.append(audit(provider, model, capture, claude_config=mode,
                                     key_mode=args.api_key_mode and provider == "claude_cli"))
            if args.legacy:
                reports.append(legacy(provider, model, capture, args.legacy_cwd))
    finally:
        capture.close()
    for report in reports:
        print(render(report))
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "cli_harness_audit.json").write_text(json.dumps(
            {"isolation_protocol": llm_cli.ISOLATION_PROTOCOL, "reports": reports}, ensure_ascii=False, indent=2))
        print("\nreport: " + str(out / "cli_harness_audit.json"))
    isolated = [r for r in reports if r["mode"].startswith("isolated")]
    return 0 if all(r.get("verdict") == "PASS" for r in isolated) else 1


if __name__ == "__main__":
    raise SystemExit(main())
