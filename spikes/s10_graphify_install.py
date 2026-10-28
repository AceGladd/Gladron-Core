"""Spike s10: graphify provenance, lookalike check, isolated install, and CLI facts probe."""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

import httpx
from packaging.version import Version
from packaging.version import parse as parse_version

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, run_cmd, utc_iso, write_result

GITHUB_REPO_URL: str = "https://api.github.com/repos/Graphify-Labs/graphify"
PYPI_GRAPHIFYY_URL: str = "https://pypi.org/pypi/graphifyy/json"
LOOKALIKE_NAMES: tuple[str, ...] = ("graphify", "graphify-cli", "graphify-ai", "graphifyy-cli")
SUBCOMMAND_PROBES: tuple[str, ...] = (
    "extract",
    "update",
    "query",
    "path",
    "explain",
    "install",
    "hook",
    "mcp",
    "export",
    "uninstall",
    "merge-graphs",
)


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    evidence: list[str] = []
    notes: list[str] = []

    # Step 1: Provenance
    headers = {"User-Agent": "gladron-probe"}
    with httpx.Client(timeout=20.0, headers=headers) as client:
        gh_resp = client.get(GITHUB_REPO_URL)
        if gh_resp.status_code != 200:
            notes.append(f"GitHub API returned HTTP {gh_resp.status_code}")
            gh_data: dict[str, object] = {}
        else:
            gh_data = gh_resp.json()

        license_obj = gh_data.get("license")
        license_spdx = license_obj.get("spdx_id") if isinstance(license_obj, dict) else None

        github_provenance = {
            "full_name": gh_data.get("full_name"),
            "license_spdx_id": license_spdx,
            "default_branch": gh_data.get("default_branch"),
            "pushed_at": gh_data.get("pushed_at"),
            "stargazers_count": gh_data.get("stargazers_count"),
            "archived": gh_data.get("archived"),
        }

        pypi_resp = client.get(PYPI_GRAPHIFYY_URL)
        if pypi_resp.status_code != 200:
            notes.append(f"PyPI graphifyy returned HTTP {pypi_resp.status_code}")
            pypi_data: dict[str, object] = {}
        else:
            pypi_data = pypi_resp.json()

        pypi_info: dict[str, object] = pypi_data.get("info", {}) if isinstance(pypi_data.get("info"), dict) else {}
        latest_stable_version = str(pypi_info.get("version", ""))
        project_urls = pypi_info.get("project_urls") if isinstance(pypi_info.get("project_urls"), dict) else {}
        home_page = pypi_info.get("home_page")

        all_urls: list[str] = [str(u) for u in project_urls.values() if isinstance(u, str)]
        if isinstance(home_page, str):
            all_urls.append(home_page)

        pypi_points_to_official_repo = any("github.com/Graphify-Labs/graphify" in u for u in all_urls)

        # Upload times of releases in the last 90 days
        now_dt = datetime.datetime.now(datetime.UTC)
        cutoff_90d = now_dt - datetime.timedelta(days=90)
        releases_dict: dict[str, list[dict[str, object]]] = (
            pypi_data.get("releases", {}) if isinstance(pypi_data.get("releases"), dict) else {}
        )

        releases_last_90_days: dict[str, list[str]] = {}
        for v_str, file_list in releases_dict.items():
            if not isinstance(file_list, list):
                continue
            recent_times: list[str] = []
            for file_entry in file_list:
                if isinstance(file_entry, dict) and "upload_time_iso_8601" in file_entry:
                    t_str = str(file_entry["upload_time_iso_8601"])
                    parsed_dt = datetime.datetime.fromisoformat(t_str)
                    if parsed_dt >= cutoff_90d:
                        recent_times.append(t_str)
            if recent_times:
                releases_last_90_days[v_str] = recent_times

        # Step 2: Lookalike check
        lookalikes: dict[str, dict[str, object]] = {}
        for lookalike in LOOKALIKE_NAMES:
            la_resp = client.get(f"https://pypi.org/pypi/{lookalike}/json")
            if la_resp.status_code == 200:
                la_info = la_resp.json().get("info", {})
                lookalikes[lookalike] = {
                    "exists": True,
                    "summary": la_info.get("summary"),
                    "author": la_info.get("author"),
                    "latest_version": la_info.get("version"),
                    "classification": "NOT_OFFICIAL",
                }
            else:
                lookalikes[lookalike] = {
                    "exists": False,
                    "summary": None,
                    "author": None,
                    "latest_version": None,
                    "classification": "NOT_OFFICIAL",
                }

    if not pypi_points_to_official_repo:
        notes.append("PyPI metadata does not link to official GitHub repository Graphify-Labs/graphify")
        result = SpikeResult(
            id="s10_graphify_install",
            title="graphify provenance and isolated installation probe",
            status="FAIL",
            evidence=["PyPI does not point to official repository"],
            notes=notes,
            data={
                "pypi_points_to_official_repo": False,
                "github_provenance": github_provenance,
                "lookalikes": lookalikes,
            },
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        write_result(result)
        return 1

    # Step 3: Choose version (newest stable release, not yanked, >= 14 days old)
    min_age = datetime.timedelta(days=14)
    candidates: list[tuple[Version, str, str]] = []
    skipped_newer_versions: dict[str, str] = {}

    for v_str, file_list in releases_dict.items():
        if not isinstance(file_list, list) or not file_list:
            continue
        v_obj = parse_version(v_str)
        if v_obj.is_prerelease:
            skipped_newer_versions[v_str] = "prerelease"
            continue
        if any(bool(f.get("yanked", False)) for f in file_list if isinstance(f, dict)):
            skipped_newer_versions[v_str] = "yanked"
            continue

        file_times: list[datetime.datetime] = []
        for f in file_list:
            if isinstance(f, dict) and "upload_time_iso_8601" in f:
                file_times.append(
                    datetime.datetime.fromisoformat(str(f["upload_time_iso_8601"]))
                )
        if not file_times:
            continue
        newest_upload = max(file_times)
        age = now_dt - newest_upload
        if age < min_age:
            skipped_newer_versions[v_str] = f"age {age.days}d < 14d (uploaded {newest_upload.isoformat()})"
            continue
        candidates.append((v_obj, v_str, newest_upload.isoformat()))

    candidates.sort(key=lambda x: x[0], reverse=True)
    if not candidates:
        notes.append("No qualifying stable release at least 14 days old found.")
        chosen_version = ""
    else:
        chosen_version = candidates[0][1]

    # Keep only skipped versions newer than chosen
    if chosen_version:
        chosen_v_parsed = parse_version(chosen_version)
        skipped_newer_versions = {
            v: reason
            for v, reason in skipped_newer_versions.items()
            if parse_version(v) > chosen_v_parsed
        }

    # Step 4: Download wheel only
    dl_dir = _ROOT / "spikes" / "tools" / "dl"
    dl_dir.mkdir(parents=True, exist_ok=True)

    dl_cmd = [
        sys.executable,
        "-m",
        "pip",
        "download",
        f"graphifyy=={chosen_version}",
        "--no-deps",
        "--only-binary=:all:",
        "-d",
        str(dl_dir),
    ]
    dl_res = run_cmd(dl_cmd, timeout_s=120.0)
    if dl_res.returncode != 0:
        notes.append(f"pip download failed: {dl_res.stderr}")

    wheel_files = list(dl_dir.glob(f"graphifyy-{chosen_version}-*.whl"))
    if not wheel_files:
        notes.append(f"Downloaded wheel not found for graphifyy=={chosen_version}")
        wheel_file = None
        local_sha256 = ""
        expected_sha256 = ""
        hash_matches = False
    else:
        wheel_file = wheel_files[0]
        local_sha256 = hashlib.sha256(wheel_file.read_bytes()).hexdigest().lower()
        expected_sha256 = ""
        for f in releases_dict.get(chosen_version, []):
            if isinstance(f, dict) and f.get("filename") == wheel_file.name:
                digests = f.get("digests")
                if isinstance(digests, dict):
                    expected_sha256 = str(digests.get("sha256", "")).lower()
                break
        hash_matches = bool(expected_sha256 and (local_sha256 == expected_sha256))
        if not hash_matches:
            notes.append(f"SHA-256 mismatch for {wheel_file.name}: local={local_sha256} vs pypi={expected_sha256}")

    # Step 5: Isolated venv installation
    venv_dir = _ROOT / "spikes" / "tools" / "graphify-venv"
    venv_python = venv_dir / "Scripts" / "python.exe"
    venv_works = False
    freeze_list: list[str] = []

    if hash_matches and wheel_file is not None:
        if not venv_python.exists():
            v_res = run_cmd([sys.executable, "-m", "venv", str(venv_dir)], timeout_s=120.0)
            if v_res.returncode != 0:
                notes.append(f"venv creation failed: {v_res.stderr}")

        if venv_python.exists():
            inst_cmd = [str(venv_python), "-m", "pip", "install", str(wheel_file)]
            inst_res = run_cmd(inst_cmd, timeout_s=180.0)
            if inst_res.returncode != 0:
                notes.append(f"pip install failed in isolated venv: {inst_res.stderr}")

            freeze_res = run_cmd([str(venv_python), "-m", "pip", "freeze"], timeout_s=30.0)
            if freeze_res.returncode == 0:
                freeze_list = [line.strip() for line in freeze_res.stdout.splitlines() if line.strip()]
                venv_works = bool(freeze_list)

    # Step 6: Run help only
    graphify_exe = venv_dir / "Scripts" / "graphify.exe"
    help_out_dir = _ROOT / "spikes" / "out" / "graphify_help"
    help_out_dir.mkdir(parents=True, exist_ok=True)

    temp_profile = tempfile.mkdtemp(prefix="graphify_profile_")
    main_help_text = ""
    help_exited_0 = False

    try:
        env = dict(os.environ)
        env["GRAPHIFY_BACKEND"] = "none"
        env["GRAPHIFY_QUERY_LOG_DISABLE"] = "1"
        env["HOME"] = temp_profile
        env["USERPROFILE"] = temp_profile
        env["APPDATA"] = str(Path(temp_profile) / "AppData" / "Roaming")
        env["LOCALAPPDATA"] = str(Path(temp_profile) / "AppData" / "Local")
        Path(env["APPDATA"]).mkdir(parents=True, exist_ok=True)
        Path(env["LOCALAPPDATA"]).mkdir(parents=True, exist_ok=True)

        if graphify_exe.exists():
            h_res = run_cmd([str(graphify_exe), "--help"], timeout_s=30.0, env=env)
            help_exited_0 = (h_res.returncode == 0)
            main_help_text = h_res.stdout or h_res.stderr
            (help_out_dir / "graphify.txt").write_text(main_help_text, encoding="utf-8")

            # Subcommand helps
            for sub in SUBCOMMAND_PROBES:
                if sub in main_help_text:
                    sub_res = run_cmd([str(graphify_exe), sub, "--help"], timeout_s=30.0, env=env)
                    text = sub_res.stdout if sub_res.stdout else sub_res.stderr
                    (help_out_dir / f"{sub}.txt").write_text(text, encoding="utf-8")
    finally:
        try:
            shutil.rmtree(temp_profile, ignore_errors=True)
        except OSError as exc:
            print(f"Notice: cleanup {temp_profile}: {exc}", file=sys.stderr)

    # Step 7: CLI facts from help text
    version_output = None
    if graphify_exe.exists():
        v_res = run_cmd([str(graphify_exe), "--version"], timeout_s=15.0)
        if v_res.returncode == 0:
            version_output = v_res.stdout.strip()

    cli_facts: dict[str, str | None] = {
        "code_only_flag": None,
        "output_dir_flag_or_env": None,
        "json_output_flag": None,
        "update_command": None,
        "query_command": None,
        "path_command": None,
        "explain_command": None,
        "ignore_file_names": None,
        "exit_codes": None,
        "version_command_output": version_output,
    }

    if "--code-only" in main_help_text:
        cli_facts["code_only_flag"] = "--code-only"

    m_out = re.search(r"(--out DIR, --output DIR)", main_help_text)
    if m_out:
        cli_facts["output_dir_flag_or_env"] = m_out.group(1)

    m_json = re.search(r"(--json)\b", main_help_text)
    if m_json:
        cli_facts["json_output_flag"] = m_json.group(1)

    m_update = re.search(r"\b(update <path>)", main_help_text)
    if m_update:
        cli_facts["update_command"] = m_update.group(1)

    m_query = re.search(r'\b(query "<question>")', main_help_text)
    if m_query:
        cli_facts["query_command"] = m_query.group(1)

    m_path = re.search(r'\b(path "A" "B")', main_help_text)
    if m_path:
        cli_facts["path_command"] = m_path.group(1)

    m_explain = re.search(r'\b(explain "X")', main_help_text)
    if m_explain:
        cli_facts["explain_command"] = m_explain.group(1)

    m_ignore = re.search(
        r"ignore (\.gitignore and \.git/info/exclude \(prioritizes \.graphifyignore\))",
        main_help_text,
    )
    if m_ignore:
        cli_facts["ignore_file_names"] = m_ignore.group(1)

    m_exit = re.search(
        r"query, path and explain exit (0 with an answer, 3 when a name is ambiguous\s*\(the candidates are listed\), 4 when no node matches)",
        main_help_text,
    )
    if m_exit:
        cli_facts["exit_codes"] = re.sub(r"\s+", " ", m_exit.group(1))

    provenance_ok = pypi_points_to_official_repo and (github_provenance.get("full_name") == "Graphify-Labs/graphify")
    pass_all = provenance_ok and hash_matches and venv_works and help_exited_0
    status = "PASS" if pass_all else "FAIL"

    evidence.append(f"Provenance official: {provenance_ok}")
    evidence.append(f"Chosen version: {chosen_version}")
    evidence.append(f"SHA-256 match: {hash_matches}")
    evidence.append(f"Venv installed packages count: {len(freeze_list)}")
    evidence.append(f"graphify --help exit 0: {help_exited_0}")

    data: dict[str, object] = {
        "pypi_points_to_official_repo": pypi_points_to_official_repo,
        "github_provenance": github_provenance,
        "latest_stable_version": latest_stable_version,
        "releases_last_90_days": releases_last_90_days,
        "lookalikes": lookalikes,
        "chosen_version": chosen_version,
        "skipped_newer_versions": skipped_newer_versions,
        "wheel_file": wheel_file.name if wheel_file else None,
        "sha256": local_sha256,
        "hash_matches": hash_matches,
        "freeze": freeze_list,
        "cli_facts": cli_facts,
    }

    result = SpikeResult(
        id="s10_graphify_install",
        title="graphify provenance, lookalike check, isolated install, and CLI facts probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s10_graphify_install: {status} -> {out_file.as_posix()} (version={chosen_version})")

    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
