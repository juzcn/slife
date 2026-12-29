"""The Textual front end — an MCP client, and nothing else.

The TUI holds no conversation state, no provider knowledge, and no API key.  It
sends a prompt and renders what comes back, which is the only role the MCP split
leaves it.

The window is only ever a client: the MCP server it talks to is
`slife.plugins.tui.server`, a plugin like every other one and filed with every
other process under `plugins/`.  `slife/tui/client.py` names its tools and
speaks its wire format without importing anything that renders.
"""
