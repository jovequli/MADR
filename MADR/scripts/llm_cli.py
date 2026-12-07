#!/usr/bin/env python3
"""Local CLI transports used as plain model endpoints.

`claude -p` (Claude Code) and `codex exec` (Codex CLI) are agent harnesses. Left
at their defaults they add their own system prompt, tools, user and project
instruction files, memory, skills, MCP servers, hooks and settings to every
request. This module calls them with all of that switched off, so that a
request carries the caller's system prompt and message and as little else as
the CLI permits. What still remains is listed in RESIDUAL below, recorded with
every response, and measurable with tools/cli_harness_audit.py.

Claude Code also reads the account of a saved login from its configuration
directory and then prepends a reminder with the account e-mail to every user
message. No option turns that off, so by default (cli_config="neutral") the
Claude CLI runs with an empty configuration directory owned by this module and
authenticates with a token from the environment (CLAUDE_CODE_OAUTH_TOKEN, made
once with `claude setup-token`). cli_config="user" keeps the saved login and
records that the reminder is expected.

API keys in the parent environment are not forwarded unless
extra_params.cli_auth == "api_key".
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

ISOLATION_PROTOCOL = "cli_strict_isolation_v2"
CLI_PROVIDERS = ("claude_cli", "codex_cli")

# CLI versions whose outgoing requests were inspected with the capture tool.
VERIFIED_VERSIONS = {"claude_cli": "2.1.322", "codex_cli": "0.167.1"}

# Content the harness still adds under this protocol (verified versions above).
RESIDUAL = {
    "claude_cli": [
        "system block: one-line agent identity sentence",
        "system block: one-line billing header (removed when cli_attribution_header is false)",
        "one trailing system message: working directory (neutral, empty), platform, OS version, "
        "model name and current date; removable only in API-key mode (cli_auth=api_key)",
        "request fields fixed by the CLI: adaptive thinking with omitted display, streaming, "
        "system prompt caching; temperature is never sent",
    ],
    # Added to the list above when cli_config == "user" and the saved login names an account.
    "claude_cli_user_config": [
        "first user message: one <system-reminder> block with the e-mail address of the logged-in "
        "account (about 730 characters); absent with cli_config=neutral",
    ],
    "codex_cli": [
        "two tool definitions that cannot be switched off (request_user_input, apply_patch); "
        "any tool call fails the attempt",
        "the system prompt is sent as the first developer message, not as `instructions`",
        "request fields fixed by the CLI: store=false, streaming, encrypted reasoning include",
    ],
}

# Environment variables forwarded to the CLI process. Everything else is dropped,
# so shell-level overrides (model, thinking, base URL, API keys) cannot reach it.
_ENV_ALLOW = {
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy",
    "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "SYSTEMROOT", "APPDATA",
    "LOCALAPPDATA", "USERPROFILE",
}
_ENV_AUTH = {
    "claude_cli": {"subscription": ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"),
                   "api_key": ("CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY")},
    "codex_cli": {"subscription": ("CODEX_HOME",),
                  "api_key": ("CODEX_HOME", "OPENAI_API_KEY", "CODEX_API_KEY")},
}
_CLAUDE_ENV = {
    "DISABLE_TELEMETRY": "1", "DISABLE_AUTOUPDATER": "1", "DISABLE_ERROR_REPORTING": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "DISABLE_AUTO_COMPACT": "1",
}
_CLAUDE_FLAGS = ("--safe-mode", "--setting-sources", "--strict-mcp-config", "--mcp-config",
                 "--disable-slash-commands", "--no-session-persistence", "--effort", "--tools")
# Codex feature switches that add tools or instructions to a request.
_CODEX_DISABLE = ("shell_tool", "unified_exec", "view_image", "goals", "multi_agent", "tool_search",
                  "apps", "plugins", "hooks", "skill_search", "memories")
_CODEX_CONFIG = ("project_doc_max_bytes=0", "include_environment_context=false",
                 "include_permissions_instructions=false", "include_apps_instructions=false",
                 "skills.include_instructions=false", 'web_search="disabled"',
                 'approval_policy="never"')
CLI_OPTION_KEYS = {"cli_binary", "cli_effort", "cli_verbosity", "cli_auth", "cli_env_passthrough",
                   "cli_attribution_header", "cli_home", "cli_allow_unverified_version", "cli_config"}
# Credential the Claude CLI needs in the environment when it runs without a saved login.
_CLAUDE_ENV_CREDENTIAL = {"subscription": "CLAUDE_CODE_OAUTH_TOKEN", "api_key": "ANTHROPIC_API_KEY"}

_probe_lock = threading.Lock()
_probes: Dict[str, Dict[str, Any]] = {}
logger = logging.getLogger(__name__)
# Extra arguments per provider. Only tools/cli_harness_audit.py fills this, to point
# the CLI at its local capture endpoint; calibration runs leave it empty.
_EXTRA_ARGS: Dict[str, List[str]] = {}


class CLITransportError(RuntimeError):
    """The CLI could not be started, timed out, exited nonzero or returned unreadable output."""


class CLIIsolationError(RuntimeError):
    """The CLI ran, but not as a single tool-free model call."""


def validate_options(provider: str, options: Dict[str, Any]) -> None:
    if provider not in CLI_PROVIDERS:
        raise ValueError("Unknown CLI provider")
    if options.get("cli_auth", "subscription") not in ("subscription", "api_key"):
        raise ValueError("cli_auth must be subscription or api_key")
    levels = (("low", "medium", "high", "xhigh", "max") if provider == "claude_cli"
              else ("minimal", "low", "medium", "high", "xhigh"))
    if options.get("cli_effort", "medium") not in levels:
        raise ValueError("Unsupported cli_effort for " + provider)
    if options.get("cli_verbosity", "medium") not in ("low", "medium", "high"):
        raise ValueError("cli_verbosity must be low, medium or high")
    if provider == "claude_cli" and "cli_verbosity" in options:
        raise ValueError("cli_verbosity applies to codex_cli only")
    if "cli_config" in options:
        if provider != "claude_cli":
            raise ValueError("cli_config applies to claude_cli only")
        if options["cli_config"] not in ("neutral", "user"):
            raise ValueError("cli_config must be neutral or user")
        if options["cli_config"] == "neutral" and options.get("cli_home"):
            raise ValueError("cli_home names a saved login; use it with cli_config=user")
    names = options.get("cli_env_passthrough", [])
    if not isinstance(names, list) or any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n)
                                          for n in names):
        raise ValueError("cli_env_passthrough must be a list of environment variable names")
    # cli_allow_unverified_version: accepted so that older configurations load; no version is refused.
    for key in ("cli_attribution_header", "cli_allow_unverified_version"):
        if key in options and type(options[key]) is not bool:
            raise ValueError(key + " must be a boolean")
    for key in ("cli_binary", "cli_home"):
        if key in options and (not isinstance(options[key], str) or not options[key]):
            raise ValueError(key + " must be a nonempty string")


def neutral_workdir() -> Path:
    """One fixed, empty directory with a name that says nothing about the task.

    The Claude CLI reports its working directory to the model, so the path must be
    constant across runs and unrelated to the project. Both CLIs also look for
    instruction files upward from the working directory; an empty directory under
    the system temp root has none of ours.
    """
    path = Path(tempfile.gettempdir()).resolve() / f"llm-neutral-cwd-{os.getuid() if hasattr(os, 'getuid') else 0}"
    path.mkdir(mode=0o700, exist_ok=True)
    leftover = sorted(p.name for p in path.iterdir())
    if leftover:
        raise CLIIsolationError("Neutral CLI working directory is not empty: " + ", ".join(leftover[:5]))
    return path


def config_mode(provider: str, options: Dict[str, Any]) -> Optional[str]:
    """neutral: empty configuration directory owned by this module; user: the saved login's own."""
    if provider != "claude_cli":
        return None
    return options.get("cli_config", "user" if options.get("cli_home") else "neutral")


def neutral_config_dir() -> Path:
    """Configuration directory for the Claude CLI that holds no login, settings or instructions.

    The CLI keeps its own bookkeeping here (machine id, caches). An account entry
    is removed before every call, because the CLI turns it into prompt text.
    """
    uid = os.getuid() if hasattr(os, "getuid") else 0
    path = Path(tempfile.gettempdir()).resolve() / f"llm-neutral-claude-config-{uid}"
    path.mkdir(mode=0o700, exist_ok=True)
    state = path / ".claude.json"
    try:
        data = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return path
    if isinstance(data, dict) and "oauthAccount" in data:
        data.pop("oauthAccount")
        temporary = state.with_name(f".claude.json.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(state)
    return path


def account_reminder_expected(env: Dict[str, str]) -> Optional[bool]:
    """Whether the CLI's own configuration names an account; the address itself is never read out."""
    if env.get("CLAUDE_CONFIG_DIR"):
        state = Path(env["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    else:
        state = Path(env.get("HOME") or Path.home()) / ".claude.json"
    try:
        data = json.loads(state.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    return bool(isinstance(data, dict) and (data.get("oauthAccount") or {}).get("emailAddress"))


def child_environment(provider: str, options: Dict[str, Any], max_tokens: int,
                      environment: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Allow-listed environment for the CLI process; values are never logged."""
    source = dict(os.environ if environment is None else environment)
    auth = options.get("cli_auth", "subscription")
    allowed = _ENV_ALLOW | set(_ENV_AUTH[provider][auth]) | set(options.get("cli_env_passthrough", []))
    env = {k: v for k, v in source.items() if k in allowed}
    if config_mode(provider, options) == "neutral":
        # Never the caller's CLAUDE_CONFIG_DIR: that directory belongs to a saved login.
        env["CLAUDE_CONFIG_DIR"] = str(neutral_config_dir())
    if provider == "claude_cli":
        env.update(_CLAUDE_ENV)
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(int(max_tokens))
        if options.get("cli_attribution_header", True) is False:
            env["CLAUDE_CODE_ATTRIBUTION_HEADER"] = "0"
        if auth == "api_key":
            # Bare mode drops the environment message too; it accepts API keys only.
            env["CLAUDE_CODE_SIMPLE"] = "1"
    if options.get("cli_home"):
        env["CODEX_HOME" if provider == "codex_cli" else "CLAUDE_CONFIG_DIR"] = str(
            Path(options["cli_home"]).expanduser())
    return env


def _binary(provider: str, options: Dict[str, Any]) -> str:
    name = options.get("cli_binary") or ("claude" if provider == "claude_cli" else "codex")
    found = shutil.which(name) if not os.path.isabs(name) else (name if os.access(name, os.X_OK) else None)
    if not found:
        raise CLITransportError(f"Cannot find the '{name}' command; install it or set extra_params.cli_binary")
    return found


def _version_tuple(text: str):
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in match.groups()) if match else None


def _binary_identity(binary: str):
    """Resolved file, size and modification time: they change when another CLI build is installed."""
    try:
        real = os.path.realpath(binary)
        stat = os.stat(real)
        return [real, stat.st_size, stat.st_mtime_ns]
    except OSError:
        return [binary, None, None]


def probe(provider: str, options: Dict[str, Any]) -> Dict[str, Any]:
    """Version and capability check; runs `--version` / `--help` only, never a model call.

    The result is kept per installed build. Every call compares the binary with the probed
    one (two file-system lookups), so a CLI that was updated while a run is in progress is
    checked again and the calls made with it carry its own version."""
    binary = _binary(provider, options)
    identity = _binary_identity(binary)
    with _probe_lock:
        previous = _probes.get(binary)
        if previous is not None and previous["binary_identity"] == identity:
            return previous
    env = child_environment(provider, options, 1)

    def text(*args):
        try:
            done = subprocess.run([binary, *args], capture_output=True, text=True, timeout=60, env=env,
                                  cwd=str(neutral_workdir()), stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CLITransportError(f"{Path(binary).name} {' '.join(args)} failed: {type(error).__name__}") from None
        return (done.stdout or "") + (done.stderr or "")

    version_text = text("--version").strip().splitlines()[0:1]
    version = version_text[0] if version_text else ""
    info: Dict[str, Any] = {"binary": binary, "binary_identity": identity, "version_reported": version,
                            "provider": provider, "verified_version": VERIFIED_VERSIONS[provider]}
    current, verified = _version_tuple(version), _version_tuple(VERIFIED_VERSIONS[provider])
    info["version_status"] = ("unknown" if current is None else "verified" if current == verified
                              else "newer_than_verified" if current > verified else "older_than_verified")
    if provider == "claude_cli":
        help_text = text("--help")
        info["missing_flags"] = [flag for flag in _CLAUDE_FLAGS if flag not in help_text]
    else:
        listed = {line.split()[0] for line in text("features", "list").splitlines() if line.split()}
        info["disable_features"] = [name for name in _CODEX_DISABLE if name in listed]
        info["unknown_features"] = [name for name in _CODEX_DISABLE if name not in listed]
        help_text = text("exec", "--help")
        info["missing_flags"] = [flag for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules",
                                                   "--skip-git-repo-check", "--json", "--cd")
                                 if flag not in help_text]
    if info["missing_flags"]:
        # Not a version rule: the isolated command line uses these options, and a CLI that
        # does not know them rejects the call.
        raise CLIIsolationError(
            f"{Path(binary).name} {version} lacks isolation options {info['missing_flags']}; "
            f"update it (verified with {VERIFIED_VERSIONS[provider]})")
    # No version is refused. The version and its status are recorded with every call.
    name = Path(binary).name
    if previous is not None:
        # The installed CLI changed during this process, for example through its own auto-update.
        info["replaced_during_run"] = {"previous_version": previous["version_reported"]}
        logger.warning("%s changed during the run: %s -> %s. Calls from here on are recorded with the new "
                       "version; keep one CLI version for the runs of one comparison.",
                       name, previous["version_reported"], version)
    if info["version_status"] != "verified":
        logger.warning("%s %s is %s (requests were inspected for %s). %s Check what it sends once with "
                       "tools/cli_harness_audit.py.", name, version,
                       {"newer_than_verified": "newer than the verified version",
                        "older_than_verified": "older than the verified version",
                        "unknown": "of unknown version"}[info["version_status"]],
                       VERIFIED_VERSIONS[provider],
                       "An older CLI can ignore configuration keys it does not know, without an error."
                       if info["version_status"] == "older_than_verified" else
                       "Another CLI version can add content to every request.")
    with _probe_lock:
        _probes[binary] = info
    return info


def _flatten(messages: List[Dict[str, Any]]) -> str:
    if len(messages) == 1 and messages[0].get("role", "user") == "user":
        return messages[0].get("content", "")
    # A format-correction retry appends one more user turn; keep the turns distinguishable.
    return "\n\n".join(f"[{m.get('role', 'user').upper()}]\n{m.get('content', '')}" for m in messages)


def _run(command: List[str], prompt: str, env: Dict[str, str], cwd: Path, timeout: float):
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=env, cwd=str(cwd),
                                   start_new_session=True)
    except OSError as error:
        raise CLITransportError("CLI could not be started: " + type(error).__name__) from None
    try:
        out, err = process.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
        process.communicate()
        raise CLITransportError(f"CLI timed out after {timeout:g}s") from None
    return process.returncode, out, err


def _codex_home_guard(env: Dict[str, str]) -> None:
    home = Path(env.get("CODEX_HOME") or Path(env.get("HOME", "~")).expanduser() / ".codex")
    for name in ("AGENTS.override.md", "AGENTS.md"):
        target = home / name
        try:
            present = target.is_file() and target.read_text(encoding="utf-8", errors="replace").strip() != ""
        except OSError:
            present = True
        if present:
            raise CLIIsolationError(
                f"{target} would be added to every request and no Codex option turns it off. "
                "Move it away, or log in under a dedicated CODEX_HOME and name it in extra_params.cli_home")


def _claude_config_facts(env: Dict[str, str], options: Dict[str, Any]) -> Dict[str, Any]:
    """Check the credential a neutral configuration needs; describe what the request will carry."""
    mode, auth = config_mode("claude_cli", options), options.get("cli_auth", "subscription")
    if mode == "neutral":
        name = _CLAUDE_ENV_CREDENTIAL[auth]
        if not env.get(name):
            hint = ("Create one once with `claude setup-token` and export it"
                    if auth == "subscription" else "Export it")
            raise CLIIsolationError(
                f"cli_config=neutral runs the Claude CLI without a saved login and needs {name} in the "
                f"environment. {hint}, or choose a profile with cli_config=user (the saved login; the CLI "
                "then adds the account e-mail to every request).")
        return {"config_dir_mode": "neutral", "account_reminder_expected": False}
    return {"config_dir_mode": "user", "account_reminder_expected": account_reminder_expected(env)}


def call_claude(model: str, system: str, messages: List[Dict[str, Any]], max_tokens: int,
                timeout: float, options: Dict[str, Any]) -> Dict[str, Any]:
    info = probe("claude_cli", options)
    cwd = neutral_workdir()
    env = child_environment("claude_cli", options, max_tokens)
    config_facts = _claude_config_facts(env, options)
    command = [info["binary"], "-p", "--model", model, "--output-format", "json", "--tools", "",
               "--safe-mode", "--setting-sources", "", "--strict-mcp-config",
               "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
               "--no-session-persistence", "--effort", options.get("cli_effort", "high")]
    handle = None
    try:
        # Always replace the harness prompt: without --system-prompt the CLI sends its own.
        handle = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
        handle.write(system or " ")
        handle.close()
        command += ["--system-prompt-file", handle.name]
        code, out, err = _run(command, _flatten(messages), env, cwd, timeout)
    finally:
        if handle is not None:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
    try:
        wrapper = json.loads(out)
    except (json.JSONDecodeError, TypeError):
        raise CLITransportError(f"claude exited {code} without a JSON result; stderr: {(err or '')[-300:]}") from None
    if not isinstance(wrapper, dict) or wrapper.get("type") != "result":
        raise CLITransportError("claude returned an unexpected result object")
    if code != 0 or wrapper.get("is_error"):
        detail = wrapper.get("api_error_status") or wrapper.get("subtype") or wrapper.get("terminal_reason")
        raise CLITransportError(f"claude reported an error (exit {code}): {detail}")
    problems = []
    if wrapper.get("num_turns") != 1:
        problems.append(f"num_turns={wrapper.get('num_turns')}")
    if wrapper.get("permission_denials"):
        problems.append("tool permission requests")
    if (wrapper.get("subagent_stats") or {}).get("spawned"):
        problems.append("subagents spawned")
    if problems:
        raise CLIIsolationError("claude did not behave as one tool-free call: " + "; ".join(problems))
    usage = wrapper.get("usage") or {}
    models = sorted((wrapper.get("modelUsage") or {}).keys())
    return {
        "content": wrapper.get("result") or "",
        "finish_reason": wrapper.get("stop_reason") or "",
        "model": models[0] if len(models) == 1 else model,
        "usage": usage,
        "prompt_tokens": sum(int(usage.get(k) or 0) for k in
                             ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
        "completion_tokens": int(usage.get("output_tokens") or 0),
        "raw": {"cli_wrapper": wrapper,
                "transport_metadata": _metadata("claude_cli", info, options, cwd, max_tokens,
                                                call_id=wrapper.get("session_id"),
                                                extra={**config_facts, "models_billed": models,
                                                       "auxiliary_models": [m for m in models if m != model
                                                                            and not m.startswith(model)]})},
    }


def call_codex(model: str, system: str, messages: List[Dict[str, Any]], max_tokens: int,
               timeout: float, options: Dict[str, Any]) -> Dict[str, Any]:
    info = probe("codex_cli", options)
    cwd = neutral_workdir()
    env = child_environment("codex_cli", options, max_tokens)
    _codex_home_guard(env)
    handle = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
    try:
        handle.write(system or " ")
        handle.close()
        command = [info["binary"], "exec", "--json", "--ephemeral", "--skip-git-repo-check",
                   "--ignore-user-config", "--ignore-rules", "--sandbox", "read-only",
                   "--color", "never", "--cd", str(cwd), "--model", model,
                   # Replaces the built-in agent prompt; the task prompt is the only instruction text.
                   "-c", "model_instructions_file=" + json.dumps(handle.name),
                   "-c", "model_reasoning_effort=" + json.dumps(options.get("cli_effort", "medium")),
                   "-c", "model_verbosity=" + json.dumps(options.get("cli_verbosity", "medium"))]
        for item in _CODEX_CONFIG:
            command += ["-c", item]
        for name in info["disable_features"]:
            command += ["--disable", name]
        command += _EXTRA_ARGS.get("codex_cli", [])
        command.append("-")  # the prompt always arrives on stdin, never in argv
        code, out, err = _run(command, _flatten(messages), env, cwd, timeout)
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
    events = []
    for line in (out or "").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            raise CLITransportError("codex returned a malformed event line") from None
        if isinstance(event, dict):
            events.append(event)
    failure = next((e for e in events if e.get("type") in ("error", "turn.failed")), None)
    if code != 0 or failure is not None:
        detail = (failure or {}).get("message") or (failure or {}).get("error") or (err or "")[-300:]
        raise CLITransportError(f"codex reported a failure (exit {code}): {str(detail)[:300]}")
    texts, usage, completed, foreign, notices = [], {}, 0, [], []
    for event in events:
        kind, item = event.get("type"), event.get("item") or {}
        if kind == "turn.completed":
            completed += 1
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        elif kind in ("item.started", "item.completed", "item.updated"):
            item_type = item.get("type")
            if item_type == "agent_message":
                if kind == "item.completed" and isinstance(item.get("text"), str):
                    texts.append(item["text"])
            elif item_type == "error":
                # Configuration notices from the CLI itself; kept with the response record.
                notices.append(str(item.get("message"))[:400])
            elif item_type != "reasoning":
                foreign.append(str(item_type))
    if foreign:
        raise CLIIsolationError("codex used harness tools instead of answering: " + ", ".join(sorted(set(foreign))))
    if completed != 1 or len(texts) != 1:
        raise CLIIsolationError(f"codex did not return exactly one message in one turn "
                                f"(turns={completed}, messages={len(texts)})")
    return {
        "content": texts[0], "finish_reason": "stop", "model": model, "usage": usage,
        # input_tokens already contains cached_input_tokens; output_tokens contains reasoning.
        "prompt_tokens": int(usage.get("input_tokens") or 0),
        "completion_tokens": int(usage.get("output_tokens") or 0),
        "raw": {"cli_wrapper": {"usage": usage, "events": events},
                "transport_metadata": _metadata("codex_cli", info, options, cwd, max_tokens,
                                                call_id=next((e.get("thread_id") for e in events
                                                              if e.get("type") == "thread.started"), None),
                                                extra={"max_tokens_enforced": False,
                                                       "cli_notices": notices})},
    }


def _metadata(provider, info, options, cwd, max_tokens, call_id=None, extra=None):
    residual = list(RESIDUAL[provider])
    if (extra or {}).get("account_reminder_expected") is not False and (extra or {}).get("config_dir_mode") == "user":
        residual += RESIDUAL["claude_cli_user_config"]
    return {"isolation_protocol": ISOLATION_PROTOCOL, "provider": provider, "call_id": call_id,
            "cli_version": info["version_reported"], "cli_version_status": info["version_status"],
            **({"cli_replaced_during_run": info["replaced_during_run"]} if info.get("replaced_during_run") else {}),
            "auth": options.get("cli_auth", "subscription"), "working_directory": str(cwd),
            "effort": options.get("cli_effort", "high" if provider == "claude_cli" else "medium"),
            "verbosity": options.get("cli_verbosity", "medium") if provider == "codex_cli" else None,
            "max_tokens": max_tokens, "residual_harness_content": residual, **(extra or {})}


def invoke(provider: str, model: str, system: str, messages: List[Dict[str, Any]], max_tokens: int,
           timeout: float, options: Dict[str, Any]) -> Dict[str, Any]:
    if provider == "claude_cli":
        return call_claude(model, system, messages, max_tokens, timeout, options)
    if provider == "codex_cli":
        return call_codex(model, system, messages, max_tokens, timeout, options)
    raise ValueError("Unknown CLI provider")


def measure_overhead(provider: str, model: str, max_tokens: int, timeout: float,
                     options: Dict[str, Any]) -> Dict[str, Any]:
    """One minimal call: its input tokens are what the harness adds to every request.

    The probe sends a one-character system prompt and message, so the reported
    input tokens are the residual harness content plus a few tokens. The number is
    recorded next to the usage ledger; raw provider usage is never altered.
    """
    result = invoke(provider, model, ".", [{"role": "user", "content": "."}], max_tokens, timeout, options)
    return {"isolation_protocol": ISOLATION_PROTOCOL, "provider": provider, "model": model,
            "probe": "system='.' and one user message '.'",
            "harness_overhead_input_tokens_upper_bound": result["prompt_tokens"],
            "probe_output_tokens": result["completion_tokens"],
            "usage_provider_reported": result["usage"],
            "transport_metadata": result["raw"]["transport_metadata"],
            "interpretation": "Input tokens of every call include about this many tokens of harness "
                              "content. Subtract it when comparing with native API token counts."}
