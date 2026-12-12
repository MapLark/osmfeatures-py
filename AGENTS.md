# AGENTS.md

## MCP server prompt text

The MapLark MCP server (`src/osmfeatures/mcp/`) gives the model text in two places:

- `src/osmfeatures/mcp/AGENT_INSTRUCTIONS.md`: server instructions, sent once at
  initialize. Some MCP clients do not show them to the model.
- Tool descriptions in `src/osmfeatures/mcp/mcp_server.py`: each tool function's
  docstring, plus `Field(description=...)` on its parameters. FastMCP sends these
  with every tool list.

Keep each piece of guidance in one place:

- Guidance about one tool (its limits, errors, parameters, when to pass a flag)
  goes in that tool's docstring or parameter descriptions.
- `AGENT_INSTRUCTIONS.md` keeps only what spans several tools: geocode first,
  choosing between tools, joins, and how to present results.
- Do not repeat a tool's own rules in the instructions, or the reverse.

To read everything the server sends to the model in one place:

```
osmfeatures mcp --dump-prompt > prompt.md
```

Tests in `tests/mcp/test_mcp_server.py` check wording in both places. Update them
when guidance moves.
