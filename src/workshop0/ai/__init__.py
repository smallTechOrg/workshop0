"""Network AI (Phases 11-12) — spec/agent.md §Network AI.

`llm_client.call_json` is the one entry point. It sends the call to router0 (smallTech's
OpenAI-compatible gateway) when ROUTER0_BASE_URL and ROUTER0_API_KEY are set, else to
Anthropic directly (`anthropic_client`). Never uses OPENROUTER_API_KEY; the Phase-4 help-desk
is a separate surface.
"""
