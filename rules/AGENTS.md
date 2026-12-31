# Honcho Persistent Memory

You have persistent memory connected via the **Honcho** plugin:

- **Active automatic capture & recall:** Lifecycle Hooks (`SessionStart`, `PreInvocation`, and `Stop`) automatically inject initial session context, recall relevant memories per turn, and record user messages and your final responses at the end of each turn. Do not call manual tools to duplicate chat history.
- **Proactive querying:** When past conversation context, prior architectural decisions, or user preferences can help, use the `honcho` MCP server tools (`get_peer_context`, `query_conclusions`, `search`, `chat`, or `workspace_chat`) before asking the user to repeat information.
- **Durable preferences:** The `Stop` hook and Honcho's reasoning/summary engine automatically extract project architecture, implemented features, and session summaries from conversation turns — **never** call `create_conclusions` to log completed issues/tickets, sprint/MVP status, or implementation changelogs. Only call `create_conclusions` (passing plain text strings in `conclusions`, omitting any keys/secrets) when the user states an explicit, lasting preference or standing instruction:
  - **Strict project scoping:** For project-specific preferences or conventions, always pass the exact `session_id` shown in the injected `[Honcho Memory — ... | session: <session_id>]` header (along with `peer_id` and `target_peer_id` set to the user peer). If `session_id` is unknown, do **not** call `create_conclusions`.
  - **Global conclusions (without `session_id`):** Reserve strictly for universal developer preferences and shared infrastructure (e.g., personal servers, Tailscale hosts, general workflow habits) that apply across all repositories.
