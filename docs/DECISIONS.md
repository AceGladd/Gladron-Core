# DECISIONS
Format per entry: `## D-<number> <title>` then Context / Decision / Alternatives / Consequences.
## D-001 Spike tooling is exempt from the tech lock
Context: tech-lock.json does not exist until Module 0 finishes. Decision: spike scripts may use unpinned packages inside `.venv-spikes` only; product code never may. Alternatives: pin from memory (rejected: stale). Consequences: spike versions are recorded in spikes/out/*.json.
