# Rules (Mandatory Strict Enforcement)

- All quality and safety rules are enforced automatically by `gladron-edge` hooks across all 6 IDEs.
- Blocked automatically: `git push`, destructive shell (`rm -rf /`, `git reset --hard`, `git clean -f`), `.env` exfiltration, secrets in network commands or writes, `TODO`/`FIXME`/`NotImplementedError` stubs, bare `# type: ignore`, `@ts-ignore`, and test skips.
- Run lint, strict typecheck, and tests before finalizing changes and record handoff via `gladron_brain_checkpoint`.
- Prefer lossless output externalization over lossy shell rewriting.
