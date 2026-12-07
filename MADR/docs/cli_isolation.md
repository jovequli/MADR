# CLI transports and their isolation

MADR can call the Leader and Worker models through a local, logged-in CLI instead of an API key: `claude -p` (Claude Code) or `codex exec` (Codex CLI). Both are agent harnesses. At their defaults they add their own system prompt, tools, instruction files, memory, skills, MCP servers, hooks and settings to every request. [`scripts/llm_cli.py`](../scripts/llm_cli.py) switches all of that off, so a request carries the MADR system prompt and message and as little else as the CLI allows.

## Use

Select a CLI profile in the launch file, or pass `--profile` to [`tools/local_test.py`](../tools/local_test.py). Profiles are defined in [`tools/linux_common.py`](../tools/linux_common.py). To use another model with a profile, set `"model": "<model id>"` in the launch file or pass `--model`; no code changes. No API key is read.

| Profile | CLI | Login it uses |
| --- | --- | --- |
| `claude_cli` | Claude Code | A subscription token in `CLAUDE_CODE_OAUTH_TOKEN`; the CLI runs with an empty configuration directory (`cli_config: neutral`) |
| `claude_cli_login` | Claude Code | Your saved login (`cli_config: user`); Claude Code then adds your account e-mail to every request |
| `codex_cli` | Codex CLI | Your saved login |

### One-time setup for `claude_cli`

Claude Code reads the account of a saved login from its configuration directory and prepends a `<system-reminder>` with the account e-mail (about 730 characters) to the first user message of every request. No option turns this off. The neutral configuration avoids it: the CLI gets an empty configuration directory owned by the adapter and authenticates with a token instead of the saved login.

```bash
claude setup-token                       # once, interactive; prints a long-lived subscription token
export CLAUDE_CODE_OAUTH_TOKEN=...       # in the shell that starts the run
```

On a server, the token can instead go into the external key file named by `settings.key_file` (`CLAUDE_CODE_OAUTH_TOKEN=...`). Never put it in a tracked file. Without the token, `claude_cli` refuses to start and says so; `claude_cli_login` works with the saved login and records the extra reminder as residual content.

| `extra_params` key | Meaning | Default |
| --- | --- | --- |
| `cli_effort` | Reasoning effort passed to the CLI | `high` (Claude), `medium` (Codex) |
| `cli_verbosity` | Codex output verbosity | `medium` |
| `cli_auth` | `subscription` (CLI login) or `api_key` | `subscription` |
| `cli_config` | Claude only. `neutral`: empty configuration directory, credential from the environment. `user`: the saved login's configuration directory | `neutral` |
| `cli_binary` | Command name or path | `claude` / `codex` |
| `cli_home` | Dedicated `CLAUDE_CONFIG_DIR` (with `cli_config: user`) / `CODEX_HOME` holding a saved login | the CLI's own |
| `cli_env_passthrough` | Extra environment variables to forward | none |
| `cli_attribution_header` | `false` drops Claude's billing-header line | `true` |

Effort is set explicitly because a CLI's default can differ from the default of the provider's API.

## What the protocol does (`cli_strict_isolation_v2`)

Both CLIs:

- run in one fixed, empty directory under the system temp root, so no project files are found and the reported working directory is the same for every call;
- receive an allow-listed environment: `PATH`, `HOME`, locale, proxy and certificate variables, and the CLI's own login variables. API keys, base-URL overrides, model overrides and thinking overrides in the shell do not reach the CLI;
- get the prompt on stdin and the system prompt through a temporary file;
- must return exactly one message in one turn. A second turn, a tool call or a subagent fails the attempt.

Claude Code: `-p --tools "" --system-prompt-file F --safe-mode --setting-sources "" --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-session-persistence --effort E`, with `CLAUDE_CODE_MAX_OUTPUT_TOKENS` set to the configured `max_tokens`. With `cli_config: neutral`, `CLAUDE_CONFIG_DIR` points to an adapter-owned directory under the system temp root that holds no login, settings, instruction files, memory or skills; an account entry found there is deleted before every call.

Codex: `exec --json --ephemeral --skip-git-repo-check --ignore-user-config --ignore-rules --sandbox read-only --cd DIR`, with `model_instructions_file` (replaces the built-in agent prompt), `project_doc_max_bytes=0`, `include_environment_context=false`, `include_permissions_instructions=false`, `include_apps_instructions=false`, `skills.include_instructions=false`, `web_search="disabled"`, explicit `model_reasoning_effort` and `model_verbosity`, and the tool-providing features disabled.

Because user settings are not loaded, a proxy configured only in `~/.claude/settings.json` is not applied. Export `HTTPS_PROXY` in the shell instead.

## What remains

Verified by capturing the outgoing request of Claude Code 2.1.322 and Codex CLI 0.167.1 in an environment that contained user and project instruction files, hooks, an output style, auto-memory, a skill and an MCP server.

| CLI | Remaining harness content |
| --- | --- |
| Claude Code, `cli_config: neutral` | A one-line identity sentence and a one-line billing header in the system prompt; one trailing system message (about 900 characters) with the working directory, platform, OS version, model name and date. Thinking is adaptive. |
| Claude Code, `cli_config: user` | The above, plus the account e-mail reminder at the start of the first user message when the saved login names an account. Each response record then carries `account_reminder_expected: true`. |
| Claude Code, `cli_auth: api_key` | The identity sentence and the billing header only. This mode sets bare mode, which removes the environment message but does not read the subscription login. |
| Codex CLI | Two tool definitions that cannot be disabled (`request_user_input`, `apply_patch`). The system prompt travels as the first developer message. `max_tokens` is not enforced by the CLI. |

Codex adds `$CODEX_HOME/AGENTS.md` to every request and has no switch for it. A run refuses to start while that file exists; move it away or log in under a dedicated `CODEX_HOME` and name it in `cli_home`.

No CLI version is refused: any installed CLI that accepts the isolated command line is used. The verified versions are the ones whose requests were inspected. Any other version, older or newer, is used with a warning, and every call records the version and its status (`verified`, `older_than_verified`, `newer_than_verified`, `unknown`). The only hard condition is that the CLI knows the isolation options of the command line above; a CLI that lacks one of them would reject the call, and the adapter says which option is missing.

What a version other than the verified one sends is not known until it is inspected. An older CLI can ignore configuration keys it does not know without an error, and new releases are where new request content comes from (the account e-mail reminder was one). Inspect a version once before relying on it:

```bash
cd MADR && python -B tools/cli_harness_audit.py --legacy --out /tmp/madr_audit
```

Keep one CLI version for all runs of a comparison:

- Claude Code updates itself in the background. The adapter sets `DISABLE_AUTOUPDATER=1` for the processes it starts, but another Claude Code session on the same machine can still install an update. To stop that, put `"env": {"DISABLE_AUTOUPDATER": "1"}` into `~/.claude/settings.json` for the duration of the runs; `DISABLE_UPDATES` also blocks manual updates. The native installer installs a given version with `curl -fsSL https://claude.ai/install.sh | bash -s 2.1.322`.
- Every response record carries the version that answered (`transport_metadata.cli_version` and `cli_version_status`). Before each call the adapter compares the CLI binary with the one it checked; after a change it checks the new build again, logs a warning and marks the following records with `cli_replaced_during_run`. `final_summary.json` lists the answered attempts per version under `llm_usage_accounting.cli_versions`; more than one entry means the CLI changed during the run.

## Token accounting

Usage comes from the CLI's own result (`usage` for Claude Code, `turn.completed` for Codex) and is stored unmodified with each attempt in `llm_calls.jsonl`, together with the isolation record (`transport_metadata`). Input tokens include the remaining harness content. A run measures it once at start with a one-character request and writes `provenance/cli_harness_overhead.json`; subtract that amount per call when comparing with native API token counts. The token summary (`tools/run_madr.py --action summarize`, or `tools/summarize_token_usage.py <run directory>`) counts the usage records of both CLIs like those of the APIs and adds a block `cli_harness_overhead`: the measured amount per call, the number of attempts that reported input tokens, and their product as an estimate for the run. The totals of the summary stay the reported usage; nothing is subtracted.

## Check your own installation

```bash
python -B tools/cli_harness_audit.py --legacy          # from MADR/
```

The CLI is pointed at a recording endpoint on 127.0.0.1 with dummy credentials. No model is called and nothing leaves the machine. The report lists everything in the request besides the marker prompts and fails when it finds content outside the table above. Claude Code is audited with both configuration modes, so the report shows whether your saved login adds the account reminder; e-mail addresses are redacted in the report. `--legacy` also shows what a plain `claude -p --tools ""` or `codex exec` call sends from the current directory.
