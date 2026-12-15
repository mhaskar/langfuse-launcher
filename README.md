# Langfuse launcher

Run Claude Code or GitHub Copilot CLI in a fresh `/tmp` workspace and inspect the session in a local Langfuse dashboard. Both providers default to [shared-projects](http://127.0.0.1:8378/project/shared-projects/sessions).

## Why use it for debugging?

Suppose an LLM app reports that a document is missing. The final answer alone cannot tell you whether the model searched for the wrong filename, the search tool returned nothing, or the model ignored a valid result. Open the trace and compare the tool arguments, tool output and next model response to find where the behavior changed.

Each run gets a new session ID and workspace, so you can repeat a prompt with a different skill and compare the traces. The launcher traces the selected CLI. It does not automatically instrument a separate app that the CLI starts.

## Screenshots

![Debugging LLM attack paths in Langfuse](screenshots/attack-paths-llm-debugging.png)

## Quick start

You need Python 3.10+, Docker with Compose v2 and a signed-in CLI. For Copilot, install `copilot`. For Claude, have `claude`, `claude-code` and `uv` on your `PATH`. The launcher uses `claude` to install the tracing plugin and `claude-code` to start the session.

```bash
python3 langfuse-launcher.py claude
python3 langfuse-launcher.py copilot
```

The launcher starts Langfuse or reuses the running stack. The status table shows the host, provider, workspace, session link, credential paths, skills and proxy. Press Enter to start, then open the **Session** link.

Use `--project ID` to group runs for one app. The first command creates the project if needed. The second reuses it with a new session. Use `--project shared-project` for the previous default.

```bash
python3 langfuse-launcher.py claude --project search-app
python3 langfuse-launcher.py copilot --project search-app
```

Sign in as `admin@langfuse.local` with the `CCLF_ADMIN` password from the **Credentials** file. Claude exports traces when it finishes a response or exits, so the first turn may not appear while tools are running.

## Skills, proxy and CLI options

```bash
python3 langfuse-launcher.py claude --skills ./skills
python3 langfuse-launcher.py copilot --proxy http://127.0.0.1:8080 --skills ./skills
python3 langfuse-launcher.py copilot -- -p "Explain the available skills"
```

- `--skills` accepts a single folder containing `SKILL.md` or a parent folder containing `<name>/SKILL.md` directories. Skills are copied into `.claude/skills` or `.github/skills` in the new workspace only. Global skills are unchanged.
- `--proxy` uses an existing HTTP proxy for the selected CLI. Local Langfuse traffic bypasses it.
- Put provider arguments after `--`. The launcher keeps the workspace after exit so you can inspect generated files.

## Manage Langfuse

```bash
python3 langfuse-launcher.py claude --up
python3 langfuse-launcher.py claude --down
```

Either provider manages the same stack. `--down` stops it without deleting traces. Traces can contain prompts, source code and tool output, so keep the dashboard and credential files private.
