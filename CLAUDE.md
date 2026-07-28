# Context & Codebase Constraints

## Strict Context Strategy
- **DO NOT** read or inject entire source code files blindly to understand the codebase. This wastes the context window.
- You **MUST** read `graphify-out/GRAPH_REPORT.md` first to understand the context, structure, and architecture of the project.
- Use the graph report as your primary source of truth. Only read specific files if explicitly needed to complete a targeted task after consulting the graph report.

## Keeping Context Fresh (Graphify Updates)
- Whenever you make ANY updates to the codebase (create, edit, or delete files), you **MUST** run the graphify tool to keep the context fresh.
- After code modifications, run:
  ```bash
  graphify . --code-only
  ```
- This ensures that `graphify-out/GRAPH_REPORT.md` is always up to date and your context doesn't go stale.
