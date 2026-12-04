# Using Antigravity CLI instead (`agy`)

Claude Code is the default and needs no change. If you already use the [Google Antigravity CLI (`agy`)](https://antigravity.google/), Sellbird can think through `agy` headlessly instead — still using your existing account, with no separate model API key.

## Setup

1. Install the Antigravity CLI (`agy`) and sign in once interactively:

```bash
agy
```

Verify that `agy` is available on `PATH` (or at `~/.gemini/bin/agy` / `%USERPROFILE%\.gemini\bin\agy.exe` on Windows):

```bash
agy --version
```

2. Configure Sellbird to use `agy` in one of three ways:

- Run `sellbird setup` and choose **`agy`** when asked for your brain provider.
- Run `sellbird train https://your-company.com --provider agy`.
- Or add `brain` directly to `sellbird.yaml` (or `sellbird.local.yaml` if you trained Sellbird):

```yaml
brain:
  provider: agy
  model: ""              # optional: model name from `agy models` (blank = default)
  reasoning_effort: ""   # optional: low | medium | high | xhigh
```

3. Verify the runtime check before starting the loop:

```bash
sellbird status --check
```

You should see `Brain: Antigravity CLI isolation flags present`. Then start Sellbird as usual (`sellbird run` or **Start** in the dashboard).

## What to know

- **It's one provider at a time.** Sellbird uses the `brain.provider` you configure and never falls back to Claude or Codex automatically.
- **Isolated execution with no tools.** Prompts contain untrusted text (prospect replies and scraped company pages). Every `agy` call runs in a fresh empty temporary directory (`sellbird-agy-*`) with `--disable-slash-commands`, `--input-format stream-json --output-format stream-json` over stdin/stdout, and a session-only `--settings` file that sets `toolPermission: "strict"` and denies file, command, web, subagent, and MCP tools. Your own Antigravity settings and workspace are never modified.
- **Usage & budget tracking.** Antigravity CLI does not currently expose live rate-limit windows to Sellbird, so `sellbird usage` and the dashboard Usage tab record exact call counts and token usage (`input_tokens`, `output_tokens`, `cache_read_tokens`) per agent and task under the `agy` provider, and Sellbird gates calls against its daily call counter (`max_calls`).
- **Platforms.** Works on **Windows, macOS, and Linux** wherever the `agy` CLI is installed and signed in.

## Connecting Sellbird inside Antigravity (MCP)

You can also connect Sellbird as an MCP server inside Antigravity CLI or Antigravity IDE so you can ask *"What needs me?"* or *"Open Sellbird"*:

- **From the dashboard:** open **Set up → Your agent → Connect an agent** and click **Connect** on the **Antigravity** row.
- **Or from a terminal:**

```bash
sellbird connect agy
```

That safely adds the `sellbird` server entry to `~/.gemini/config/mcp_config.json` (keeping a backup and leaving any existing servers untouched). Run `sellbird connect agy --remove` to take it out again.

