"""Script for running knowledge compilation in deterministic mode.

The script runs in deterministic mode; optional LLM summaries are produced
when the orchestrator runs the jobs in-process with the model router.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from datetime import date
import json
from pathlib import Path
import sys

# Bootstrap import path to locate backend package
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.core.config import default_data_dir, ensure_data_dirs  # noqa: E402
from app.core.errors import GladronError  # noqa: E402
from app.db.session import make_engine, make_session_factory  # noqa: E402
from app.memory.brain_store import make_brain_for, validate_project_id  # noqa: E402
from app.memory.jobs import KnowledgeCompiler  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for running KnowledgeCompiler against a project."""
    parser = argparse.ArgumentParser(description="Run knowledge index compiler for a project")
    parser.add_argument("--project-id", required=True, help="32-character hexadecimal project ID")
    parser.add_argument("--data-dir", type=Path, default=None, help="Gladron root data directory")
    parser.add_argument("--day", default=None, help="Target date YYYY-MM-DD (defaults to UTC today)")
    parser.add_argument("--force", action="store_true", default=False, help="Force recompile even if already ran")

    try:
        args = parser.parse_args(argv)
    except SystemExit as err:
        return err.code if isinstance(err.code, int) else 2

    try:
        project_id = validate_project_id(args.project_id)
    except GladronError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    if args.day is not None:
        try:
            date.fromisoformat(args.day)
        except ValueError:
            sys.stderr.write(f"Invalid date format: {args.day}\n")
            return 2

    raw_data_dir = args.data_dir if args.data_dir is not None else default_data_dir()
    try:
        dirs = ensure_data_dirs(Path(raw_data_dir))
    except (GladronError, OSError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    engine = None
    try:
        engine = make_engine(dirs.db_path)
        session_factory = make_session_factory(engine)
        brain_factory = make_brain_for(dirs.projects)
        compiler_job = KnowledgeCompiler(
            session_factory=session_factory,
            brain_for=brain_factory,
            llm=None,
        )
        res = asyncio.run(compiler_job.run(project_id, force=args.force))
        output = {
            "job": "compile",
            "status": res.status,
            "index_path": res.index_path,
            "concept_path": res.concept_path,
            "llm": res.llm,
        }
        sys.stdout.write(json.dumps(output) + "\n")
        return 0
    except GladronError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
