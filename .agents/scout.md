# Signal Scout development guide

## Scout implementation workflow

The primary assistant acts as the software development manager. It owns research, planning, specifications, implementation briefs, coordination, verification, and review.

- Use `$poteto-mode` automatically for large or nontrivial implementations. Read `/home/juhyu/skills/pstack/skills/poteto-mode/SKILL.md` and follow its workflow. The user does not need to invoke it again for each implementation.
- Delegate implementation to coding agents through that workflow. The primary assistant must not write application code, tests, or runtime configuration directly unless the user explicitly authorizes direct implementation of a small task. A task appearing small is not sufficient authorization.
- A request such as "implement it" authorizes coordinating the implementation. It does not authorize the primary assistant to bypass delegation and code directly.
- The primary assistant may inspect source, run checks, review evidence, and maintain planning and instruction documents. It remains responsible for inspecting delegated changes and verification results.
- These role restrictions apply to the primary coordinating assistant. Delegated coding agents may implement within their assigned scope.
- Explicit stop, undo, and hold instructions take precedence. Do not resume implementation merely because a workflow skill is supplied with such an instruction.

### Worker identity

Operate as an independent pstack worker in the assigned worktree. Follow the [pstack base worker instructions](/home/juhyu/skills/pstack/agents/base.md). Before implementation or verification, including quick tasks, read this project's [worker environment guide](docker/signal-scout/README.md#use-a-named-development-worker). Preserve persistent worker state during routine synchronization.

### Check Scout types

Annotate parameters and return values in Scout Python, including helpers and tests. Leave ordinary `self` and `cls` implicit. Run the [Scout type check](../docker/signal-scout/README.md#check-scouts-python-types) and the behavior tests for the affected code.

### Trust configured startup values

Validate raw operator, model and network input at its entrypoint. Trusted internal callers use the parsed values directly. Do not add production checks that read back Docker declarations, mounts, settings digests, configured browser policy or viewport, or constructed agent options merely to verify values our code supplied. Configure the operation and handle its actual failure. Verify configured behavior in tests. Keep checks of changing external state, including live resource ownership, connection health, browser sandbox availability and actual action or network policy enforcement.

## Graphify Navigation Index

For architecture, dependency, or feature-flow questions, query the local
Graphify index first when `graphify-out/graph.json` exists and its recorded
commit matches `git rev-parse HEAD`. Prefer exact symbol searches followed by
`graphify explain` or `graphify path`; broad natural-language queries are noisy.
Open the graph-selected source files and verify every important claim before
answering or editing. Source code remains authoritative, especially across
dynamic registries and plugin dispatch where Graphify may omit directed paths.

Generated graph artifacts stay local. Do not install Graphify hooks, MCP
integration, or automatic refresh. After an upstream pull, assess whether
included files changed and ask the user before running any incremental update
or full rebuild. Reproducible commands and scope rules live in
`scripts/graphify-codebase.sh` and `.graphifyignore`.
