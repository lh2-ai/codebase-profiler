#!/usr/bin/env python3
"""Local, dependency-free browser UI for extract_org_raw_data.py."""

from __future__ import annotations

import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import threading
import traceback
import webbrowser
import zipfile
from csv import DictReader, reader
from datetime import datetime, timezone
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parent
EXTRACTOR = ROOT / "extract_org_raw_data.py"
DEFAULT_OUTPUT = ROOT / "outputs" / "raw-extracts"
SUPPORT_LOG_DIR = DEFAULT_OUTPUT / "support-logs"
UI_LOG_PATH = SUPPORT_LOG_DIR / "ui.log"
STATE_FILE = DEFAULT_OUTPUT / ".ui_state.json"
LOGO_PATH = ROOT / "LH2-DataLabs.svg"
CSRF_TOKEN = secrets.token_urlsafe(32)
UI_LOG_LOCK = threading.Lock()
# Serializes building/reading the download archive so concurrent /download/zip
# requests can't rebuild the same path on top of each other, or read it
# half-written (U2).
ZIP_LOCK = threading.Lock()

import summary_xlsx  # noqa: E402
import p4_metrics  # noqa: E402
import plastic_metrics  # noqa: E402
import svn_metrics  # noqa: E402
import highlight  # noqa: E402
from extract_org_raw_data import (  # noqa: E402
    discover_local_repositories,
    list_bitbucket_repos_for_workspace,
    list_github_accessible_repos,
    list_github_orgs_for_token,
    list_github_repos_for_org,
    list_gitlab_accessible_projects,
    list_gitlab_groups_for_token,
    list_gitlab_projects_for_group,
    parse_tokens_file,
    redact_secrets,
    zip_run_dir,
)

STATE: dict[str, Any] = {
    "phase": "idle",
    "running": False,
    "command": [],
    "log": [],
    "returncode": None,
    "summary_path": None,
    "run_dir": None,
    "zip_path": None,
    "xlsx_path": None,
    "output_dir": None,
    "started_at": None,
    "finished_at": None,
    "repos_ok": None,
    "repos_failed": None,
    "form_settings": None,
    "last_error": None,
}
LOCK = threading.Lock()


def ui_log(message: str, *, exc: BaseException | None = None) -> None:
    """Append a support-safe line to the persistent UI log file."""
    SUPPORT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [f"{stamp} {message.rstrip()}"]
    if exc is not None:
        lines.append("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip())
    payload = redact_secrets("\n".join(lines)) + "\n"
    with UI_LOG_LOCK:
        with UI_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(payload)


def log_ui_startup() -> None:
    ui_log("=== UI server start ===")
    ui_log(f"python={sys.version.replace(chr(10), ' ')}")
    ui_log(f"platform={platform.platform()}")
    ui_log(f"cwd={Path.cwd()}")
    ui_log(f"root={ROOT}")
    ui_log(f"output_dir={DEFAULT_OUTPUT.resolve()}")
    ui_log(f"ui_log={UI_LOG_PATH.resolve()}")
    ui_log(f"docker_mode={is_docker_mode()}")
    ui_log(f"EXTRACT_UI_DOCKER={os.environ.get('EXTRACT_UI_DOCKER', '')!r}")
    ui_log(f"LOCAL_REPOS_DIR env={os.environ.get('LOCAL_REPOS_DIR', '')!r}")
    ui_log("=== End UI startup ===")


def redact_command_for_logs(command: list[str]) -> list[str]:
    """Keep command shape for support logs without leaking secret values."""
    redacted: list[str] = []
    hide_next = False
    secret_flags = {"--openai-api-key", "--token", "--password"}
    for part in command:
        if hide_next:
            redacted.append("***")
            hide_next = False
            continue
        if part in secret_flags:
            redacted.append(part)
            hide_next = True
            continue
        redacted.append(part)
    return redacted


def safe_form_settings_for_logs(settings: dict[str, Any] | None) -> dict[str, Any]:
    if not settings:
        return {}
    blocked = {"openai_key", "password", "api_key",
        "token",
        "secret",
        "github_token",
        "gitlab_token",
        "bitbucket_token",
        "bitbucket_email",
    }
    return {
        key: value
        for key, value in settings.items()
        if key.lower() not in blocked
    }


def build_support_bundle() -> Path:
    """Create a zip of UI + latest run logs for support (no tokens/API keys)."""
    SUPPORT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bundle_path = SUPPORT_LOG_DIR / f"support-logs-{stamp}.zip"

    with LOCK:
        state_snapshot = {
            key: value
            for key, value in STATE.items()
            if key not in {"command"}
        }
        state_snapshot["form_settings"] = safe_form_settings_for_logs(
            STATE.get("form_settings") if isinstance(STATE.get("form_settings"), dict) else None
        )
        run_dir_value = STATE.get("run_dir")
        log_tail = list(STATE.get("log") or [])[-300:]

    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        readme = (
            "Codebase Profiler support bundle\n"
            "================================\n"
            "Send this zip when asking for help.\n"
            "It does not include your tokens file or API keys.\n\n"
            f"Created: {stamp}\n"
            f"UI log: {UI_LOG_PATH}\n"
        )
        archive.writestr("README.txt", readme)
        # Every text in the bundle is redacted on the way in, whatever wrote it: a log from an older build, a
        # traceback or a child process line can still carry a token-bearing clone URL.
        archive.writestr(
            "ui-state.json",
            redact_secrets(json.dumps(state_snapshot, indent=2, ensure_ascii=False)),
        )
        archive.writestr(
            "ui-console-tail.log", redact_secrets("\n".join(log_tail) + ("\n" if log_tail else ""))
        )
        if UI_LOG_PATH.is_file():
            archive.writestr("ui.log", redact_secrets(UI_LOG_PATH.read_text(encoding="utf-8", errors="replace")))

        run_dir = Path(run_dir_value) if run_dir_value else None
        if run_dir and run_dir.is_dir() and is_under_archive(run_dir):
            for relative in (
                "logs/extract.log",
                "logs/failures.json",
                "logs/SUPPORT.txt",
                "manifest.json",
                "job.json",
                "repos.json",
                "summary.csv",
            ):
                candidate = run_dir / relative
                if candidate.is_file():
                    archive.writestr(
                        f"run/{relative}",
                        redact_secrets(candidate.read_text(encoding="utf-8", errors="replace")),
                    )
    ui_log(f"Created support bundle: {bundle_path}")
    return bundle_path


def _empty_state() -> dict[str, Any]:
    return {
        "phase": "idle",
        "running": False,
        "command": [],
        "log": [],
        "returncode": None,
        "summary_path": None,
        "run_dir": None,
        "zip_path": None,
        "xlsx_path": None,
        "output_dir": str(DEFAULT_OUTPUT.resolve()),
        "started_at": None,
        "finished_at": None,
        "repos_ok": None,
        "repos_failed": None,
        "form_settings": None,
        "last_error": None,
    }


def extract_selected_repos(fields: dict[str, list[str]]) -> list[str]:
    return [value.strip() for value in fields.get("selected_repos", []) if value.strip()]


def merge_repo_selectors(*groups: list[str]) -> list[str]:
    """Merge repo selectors preserving order and dropping duplicates."""
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            key = item.strip()
            if not key:
                continue
            lowered = key.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            merged.append(key)
    return merged


def normalize_gitlab_host(raw: str) -> str:
    """Return a GitLab base URL, or empty string to use the public gitlab.com default."""
    value = (raw or "").strip().rstrip("/")
    if not value:
        return ""
    if not (value.startswith("http://") or value.startswith("https://")):
        raise ValueError(
            "GitLab host must be a full URL, for example https://gitlab.example.com"
        )
    return value


def read_bitbucket_credentials(fields: dict[str, list[str]]) -> tuple[str, str]:
    """Return (token, email). The email is optional (Bearer access tokens).

    A token pasted into the UI wins and takes its email from the pasted email
    box (blank means Bearer); otherwise both come from the tokens file keys.
    """
    pasted = fields.get("bitbucket_token", [""])[0].strip()
    if pasted:
        return pasted, fields.get("bitbucket_email", [""])[0].strip()
    tokens_file = Path(default_tokens_file())
    if not tokens_file.is_file():
        raise ValueError(
            "Paste a token above, or add the mounted tokens file "
            f"({tokens_file})."
        )
    tokens = parse_tokens_file(tokens_file)
    token_name = fields.get("bitbucket_token_name", ["bitbucket_token"])[0].strip()
    if token_name not in tokens:
        raise ValueError(f"Missing {token_name!r} in tokens file")
    email_name = fields.get("bitbucket_email_name", ["bitbucket_email"])[0].strip()
    return tokens[token_name], (tokens.get(email_name, "") if email_name else "")


def extract_form_settings(fields: dict[str, list[str]]) -> dict[str, Any]:
    llm_enabled = fields.get("llm_enabled", [""])[0] == "on"
    selected = extract_selected_repos(fields)
    manual = parse_repo_selectors(fields.get("manual_repos", [""])[0])
    return {
        "mode": fields.get("mode", ["hosted"])[0],
        "p4_port": fields.get("p4_port", [""])[0].strip(),
        "p4_user": fields.get("p4_user", [""])[0].strip(),
        "svn_url": fields.get("svn_url", [""])[0].strip(),
        "svn_user": fields.get("svn_user", [""])[0].strip(),
        "svn_tree_source": "local" if fields.get("svn_tree_source", [""])[0] == "local" else "export",
        "plastic_server": fields.get("plastic_server", [""])[0].strip(),
        "plastic_user": fields.get("plastic_user", [""])[0].strip(),
        "plastic_tree_source": "local" if fields.get("plastic_tree_source", [""])[0] == "local" else "download",
        "p4_tree_source": "local" if fields.get("p4_tree_source", [""])[0] == "local" else "download",
        "hosted_platform": fields.get("hosted_platform", ["github"])[0],
        "github_org": fields.get("github_org", [""])[0].strip(),
        "github_token_name": fields.get("github_token_name", ["data-lh2-github-token"])[0].strip()
        or "data-lh2-github-token",
        "gitlab_host": fields.get("gitlab_host", [""])[0].strip(),
        "gitlab_group": fields.get("gitlab_group", [""])[0].strip(),
        "gitlab_token_name": fields.get("gitlab_token_name", ["gitlab_token"])[0].strip()
        or "gitlab_token",
        "bitbucket_workspace": fields.get("bitbucket_workspace", [""])[0].strip(),
        "bitbucket_token_name": fields.get("bitbucket_token_name", ["bitbucket_token"])[0].strip()
        or "bitbucket_token",
        "bitbucket_email_name": fields.get("bitbucket_email_name", ["bitbucket_email"])[0].strip(),
        "workers": fields.get("workers", ["4"])[0].strip() or "4",
        "resume_run_dir": fields.get("resume_run_dir", [""])[0].strip(),
        "llm_enabled": llm_enabled,
        "selected_repos": "\n".join(selected),
        "manual_repos": "\n".join(manual),
        "github_accessible": fields.get("github_accessible", [""])[0] == "on",
        "gitlab_accessible": fields.get("gitlab_accessible", [""])[0] == "on",
    }


def read_token_from_fields(fields: dict[str, list[str]], platform: str) -> str:
    if platform == "bitbucket":
        return read_bitbucket_credentials(fields)[0]
    # A token pasted into the UI takes priority and is used as-is (in memory
    # only). An empty field falls back to the mounted tokens file + key name.
    pasted_field = "github_token" if platform == "github" else "gitlab_token"
    pasted = fields.get(pasted_field, [""])[0].strip()
    if pasted:
        return pasted
    tokens_file = Path(default_tokens_file())
    if not tokens_file.is_file():
        raise ValueError(
            "Paste a token above, or add the mounted tokens file "
            f"({tokens_file})."
        )
    tokens = parse_tokens_file(tokens_file)
    if platform == "github":
        token_name = fields.get("github_token_name", ["data-lh2-github-token"])[0].strip()
        if token_name not in tokens:
            raise ValueError(f"Missing {token_name!r} in tokens file")
        return tokens[token_name]
    token_name = fields.get("gitlab_token_name", ["gitlab_token"])[0].strip()
    if token_name not in tokens:
        raise ValueError(f"Missing {token_name!r} in tokens file")
    return tokens[token_name]


def parse_repo_selectors(text: str | list[str]) -> list[str]:
    if isinstance(text, list):
        return [line.strip() for line in text if str(line).strip()]
    return [line.strip() for line in str(text).splitlines() if line.strip()]


def is_under_archive(path: Path) -> bool:
    archive_root = DEFAULT_OUTPUT.resolve()
    resolved = path.resolve()
    return resolved == archive_root or archive_root in resolved.parents


def compute_progress(log_lines: list[str], run_dir: str | None = None) -> dict[str, Any]:
    total = 0
    completed = 0
    failed = 0
    current = ""
    error_classes: dict[str, int] = {}
    for line in log_lines:
        match = re.search(r"Extracting (\d+) repos", line)
        if match:
            total = int(match.group(1))
        if " OK " in line:
            completed += 1
            current = line.split(" OK ", 1)[1].split(":", 1)[0].strip()
        elif "FAIL " in line:
            failed += 1
            current = line.split("FAIL ", 1)[1].split(":", 1)[0].strip()
            class_match = re.search(r"FAIL \S+ \[([^\]]+)\]", line)
            if class_match:
                error_class = class_match.group(1)
                error_classes[error_class] = error_classes.get(error_class, 0) + 1
    # Prefer durable job.json progress when available (survives UI refresh).
    if run_dir:
        job_path = Path(run_dir) / "job.json"
        if job_path.is_file():
            try:
                payload = json.loads(job_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {}
            if isinstance(payload, dict):
                total = int(payload.get("total") or total or 0)
                progress = payload.get("progress") or {}
                if isinstance(progress, dict):
                    completed = int(progress.get("ok") or completed)
                    failed = int(progress.get("failed") or failed)
                repos = payload.get("repos") or {}
                if isinstance(repos, dict):
                    error_classes = {}
                    for meta in repos.values():
                        if not isinstance(meta, dict) or meta.get("status") != "failed":
                            continue
                        error_class = str(meta.get("error_class") or "unknown")
                        error_classes[error_class] = error_classes.get(error_class, 0) + 1
    done = completed + failed
    percent = int((done / total) * 100) if total else 0
    return {
        "total": total,
        "completed": completed,
        "failed": failed,
        "done": done,
        "percent": percent,
        "current": current,
        "error_classes": error_classes,
    }


def find_resumable_runs(limit: int = 8) -> list[dict[str, Any]]:
    """List recent run folders that still have pending or failed repos."""
    if not DEFAULT_OUTPUT.is_dir():
        return []
    runs: list[dict[str, Any]] = []
    candidates = sorted(
        DEFAULT_OUTPUT.glob("raw-extract-*"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for run_dir in candidates:
        if not run_dir.is_dir():
            continue
        job_path = run_dir / "job.json"
        summary_path = run_dir / "summary.csv"
        repos_path = run_dir / "repos.json"
        if not repos_path.is_file():
            continue
        total = 0
        ok = 0
        failed = 0
        if job_path.is_file():
            try:
                payload = json.loads(job_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {}
            if isinstance(payload, dict):
                total = int(payload.get("total") or 0)
                progress = payload.get("progress") or {}
                if isinstance(progress, dict):
                    ok = int(progress.get("ok") or 0)
                    failed = int(progress.get("failed") or 0)
        if total <= 0 and repos_path.is_file():
            try:
                repos = json.loads(repos_path.read_text(encoding="utf-8"))
                total = len(repos) if isinstance(repos, list) else 0
            except (OSError, json.JSONDecodeError):
                total = 0
        pending = max(total - ok - failed, 0)
        if pending == 0 and failed == 0:
            continue
        runs.append(
            {
                "run_dir": str(run_dir),
                "name": run_dir.name,
                "total": total,
                "ok": ok,
                "failed": failed,
                "pending": pending,
                "has_summary": summary_path.is_file(),
                "mtime": run_dir.stat().st_mtime,
            }
        )
        if len(runs) >= limit:
            break
    return runs


def maybe_capture_job_dir(line: str) -> None:
    text = line.strip()
    if not text.startswith("JOB_DIR="):
        return
    run_dir = Path(text.split("=", 1)[1].strip())
    if not run_dir.is_dir() or not is_under_archive(run_dir):
        return
    summary = run_dir / "summary.csv"
    set_state(
        run_dir=str(run_dir),
        summary_path=str(summary) if summary.is_file() else STATE.get("summary_path"),
        output_dir=str(DEFAULT_OUTPUT.resolve()),
    )


def open_output_folder(output_dir: Path) -> dict[str, Any]:
    if is_docker_mode():
        host_hint = os.environ.get("HOST_OUTPUT_HINT", "./outputs/raw-extracts")
        return {
            "opened": False,
            "path": str(output_dir),
            "message": (
                f"In Docker, open {host_hint} on your computer, "
                "or use the Download buttons below."
            ),
        }
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(output_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"opened": True, "path": str(output_dir), "message": "Opened output folder."}
    if sys.platform.startswith("win"):
        subprocess.Popen(
            ["explorer", os.path.normpath(str(output_dir))],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"opened": True, "path": str(output_dir), "message": "Opened output folder."}
    if shutil.which("xdg-open"):
        subprocess.Popen(
            ["xdg-open", str(output_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"opened": True, "path": str(output_dir), "message": "Opened output folder."}
    return {
        "opened": False,
        "path": str(output_dir),
        "message": f"No desktop file manager found. Open this folder manually: {output_dir}",
    }


def load_persisted_state() -> None:
    global STATE
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            STATE.update(data)
            STATE["running"] = False
            if STATE.get("phase") == "running":
                STATE["phase"] = "failed"
    except (OSError, json.JSONDecodeError):
        pass


def persist_state() -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    snapshot = {key: value for key, value in STATE.items() if key != "command"}
    STATE_FILE.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")


def set_state(**updates: Any) -> None:
    with LOCK:
        STATE.update(updates)
        persist_state()


def csv_to_xlsx(csv_path: Path) -> Path | None:
    """summary.xlsx with a "summary" sheet (duplicate highlighting) and the project-compiled workbook."""
    xlsx = summary_xlsx.write_workbook(csv_path)
    highlight.write_project_compiled(csv_path)
    return xlsx


def parse_manifest_from_log(log_lines: list[str]) -> dict[str, Any]:
    for line in reversed(log_lines):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "run_dir" in data:
            return data
    return {}


def count_summary_outcomes(summary_path: Path | None) -> tuple[int | None, int | None]:
    """Ground-truth (ok, failed) from the produced summary.csv itself.

    A row with a non-empty ``error`` column is a failure; everything else is a
    success. This reflects what is actually in the deliverable, independent of the
    extractor's own progress counters.
    """
    if not summary_path or not summary_path.is_file():
        return None, None
    try:
        ok = 0
        failed = 0
        with summary_path.open(newline="", encoding="utf-8") as handle:
            for row in DictReader(handle):
                if str(row.get("error") or "").strip():
                    failed += 1
                else:
                    ok += 1
        return ok, failed
    except OSError:
        return None, None


def finalize_run_state(log_lines: list[str], returncode: int) -> None:
    summary_path: Path | None = None
    zip_path: Path | None = None
    run_dir: Path | None = None
    manifest = parse_manifest_from_log(log_lines)

    for line in reversed(log_lines):
        if "Done. summary=" in line:
            candidate = Path(line.split("Done. summary=", 1)[1].strip()).resolve()
            if candidate.is_file() and DEFAULT_OUTPUT.resolve() in candidate.parents:
                summary_path = candidate
                run_dir = candidate.parent
            break
    for line in reversed(log_lines):
        if "Zip=" not in line:
            continue
        candidate = Path(line.split("Zip=", 1)[1].strip()).resolve()
        if candidate.is_file() and DEFAULT_OUTPUT.resolve() in candidate.parents:
            zip_path = candidate
            break

    if manifest.get("run_dir"):
        run_dir = Path(manifest["run_dir"])
    if manifest.get("zip"):
        zip_path = Path(manifest["zip"])

    if run_dir and not summary_path:
        candidate = Path(run_dir) / "summary.csv"
        if candidate.is_file():
            summary_path = candidate
    xlsx_path = csv_to_xlsx(summary_path) if summary_path else None
    csv_ok, csv_failed = count_summary_outcomes(summary_path)
    # Exit code 2 means some repos failed — still a usable partial/complete extract.
    if returncode == 0:
        phase = "completed"
    elif summary_path and returncode == 2:
        phase = "completed"
    else:
        phase = "failed"

    set_state(
        phase=phase,
        running=False,
        returncode=returncode,
        summary_path=str(summary_path) if summary_path else None,
        run_dir=str(run_dir) if run_dir else None,
        zip_path=str(zip_path) if zip_path else None,
        xlsx_path=str(xlsx_path) if xlsx_path else None,
        output_dir=str(DEFAULT_OUTPUT.resolve()),
        finished_at=datetime.now(timezone.utc).isoformat(),
        repos_ok=csv_ok if csv_ok is not None else manifest.get("ok"),
        repos_failed=csv_failed if csv_failed is not None else manifest.get("failed"),
        log=log_lines[-500:],
    )


def add_log(line: str) -> None:
    with LOCK:
        STATE["log"].append(redact_secrets(line.rstrip()))
        STATE["log"] = STATE["log"][-500:]
        persist_state()


def run_extraction(command: list[str], env_overrides: dict[str, str] | None = None) -> None:
    try:
        set_state(
            phase="running",
            running=True,
            command=command,
            log=[],
            returncode=None,
            summary_path=None,
            run_dir=None,
            zip_path=None,
            xlsx_path=None,
            output_dir=str(DEFAULT_OUTPUT.resolve()),
            started_at=datetime.now(timezone.utc).isoformat(),
            finished_at=None,
            repos_ok=None,
            repos_failed=None,
            last_error=None,
        )
        add_log("Starting analysis…")
        ui_log(f"Starting extraction command={redact_command_for_logs(command)}")
        add_log(
            f"Support logs: {UI_LOG_PATH} "
            "(use Download support logs if this run fails)"
        )
        proc = subprocess.Popen(
            command,
            cwd=str(ROOT),
            env={**os.environ, **(env_overrides or {})},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            add_log(line)
            maybe_capture_job_dir(line)
        returncode = proc.wait()
        with LOCK:
            log_lines = list(STATE["log"])
        finalize_run_state(log_lines, returncode)
        add_log(f"Finished with exit code {returncode}.")
        with LOCK:
            run_dir = STATE.get("run_dir")
            repos_failed = STATE.get("repos_failed")
        ui_log(
            f"Extraction finished exit_code={returncode} "
            f"run_dir={run_dir!r} repos_failed={repos_failed!r}"
        )
        if returncode != 0:
            add_log(
                "Run failed. Click “Download support logs” and send that zip "
                f"(or send {UI_LOG_PATH} and the run’s logs/extract.log)."
            )
            set_state(
                last_error=(
                    "Analysis failed. Download support logs and send them for help."
                )
            )
    except Exception as exc:
        ui_log("Unable to start extraction", exc=exc)
        set_state(
            phase="failed",
            running=False,
            returncode=1,
            finished_at=datetime.now(timezone.utc).isoformat(),
            last_error=f"Unable to start extraction: {exc}",
        )
        add_log(f"Unable to start extraction: {exc}")
        add_log(f"Support log written to {UI_LOG_PATH}")


def is_docker_mode() -> bool:
    return os.environ.get("EXTRACT_UI_DOCKER", "").strip().lower() in {"1", "true", "yes"}


def default_local_repos_dir() -> str:
    docker_mode = is_docker_mode()
    return os.environ.get(
        "DEFAULT_LOCAL_REPOS_DIR",
        "/data/repos" if docker_mode else str((ROOT / "repos").resolve()),
    )


def default_hg_repos_dir() -> str:
    docker_mode = is_docker_mode()
    return os.environ.get(
        "DEFAULT_HG_REPOS_DIR",
        "/data/hg-repos" if docker_mode else str((ROOT / "hg-repos").resolve()),
    )


def default_p4_workspaces_dir() -> str:
    """Folder of already-synced Perforce workspaces (mounted read-only in Docker), used instead of downloading."""
    return os.environ.get(
        "DEFAULT_P4_WORKSPACES_DIR",
        "/data/p4-workspaces" if is_docker_mode() else str((ROOT / "p4-workspaces").resolve()),
    )


def default_plastic_workspaces_dir() -> str:
    """Folder of already-updated Plastic workspaces named after their repositories, used instead of downloading."""
    return os.environ.get(
        "DEFAULT_PLASTIC_WORKSPACES_DIR",
        "/data/plastic-workspaces" if is_docker_mode() else str((ROOT / "plastic-workspaces").resolve()),
    )


def default_svn_workingcopies_dir() -> str:
    """Folder of already-updated Subversion working copies (mounted read-only in Docker), used instead of exporting."""
    return os.environ.get(
        "DEFAULT_SVN_WORKINGCOPIES_DIR",
        "/data/svn-workingcopies" if is_docker_mode() else str((ROOT / "svn-workingcopies").resolve()),
    )


def live_log_path() -> Path | None:
    """The running (or last) run's full ``logs/extract.log``, readable while the run is still going."""
    with LOCK:
        run_dir_value = STATE.get("run_dir")
    if not run_dir_value:
        return None
    candidate = Path(str(run_dir_value)) / "logs" / "extract.log"
    return candidate if candidate.is_file() and is_under_archive(candidate) else None


def default_tokens_file() -> str:
    docker_mode = is_docker_mode()
    return os.environ.get(
        "DEFAULT_TOKENS_FILE",
        "/app/tokens" if docker_mode else str((ROOT / "tokens").resolve()),
    )


def page() -> str:
    docker_mode = is_docker_mode()
    default_hg = default_hg_repos_dir()
    default_tokens = default_tokens_file()
    docker_notice = ""
    if docker_mode:
        docker_notice = (
            '<p class="notice"><strong>Docker mode:</strong> put credentials in the mounted '
            '<code>tokens</code> file on your computer. '
            "Results are written to <code>./outputs/raw-extracts</code>."
            "</p>"
        )
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repository Evidence Extractor</title>
<link rel="icon" href="/logo.svg" type="image/svg+xml">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=Inter:wght@400;500;600&family=Instrument+Serif:ital@0;1&display=swap" rel="stylesheet">
<style>
  /* LH2 AI Labs look: near-monochrome, hairlines, mono eyebrows, pill buttons.
     Tokens mirror lh2.ai (see ../design/lh2-dashboard-design-system.md). */
  :root{
    color-scheme:dark light;
    --bg:#000; --panel:#212121; --panel-2:#282828; --line:rgba(255,255,255,.16);
    --fg:#fff; --muted:#a1a1a1; --dim:#737373;
    --accent:#f2c14b; --accent-fg:#000; --btn:#fff; --btn-fg:#000;
    --ok:#57c98a; --warn:#f2c14b; --bad:#ff6b6b; --glow:rgba(255,255,255,.22);
    --field:rgba(255,255,255,.035); --well:#161616;
    --disp:"Inter","Helvetica Neue",Arial,sans-serif;
    --serif:"Instrument Serif",Georgia,serif;
    --mono:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
    --r-card:14px; --r-panel:12px; --r-input:8px;
    --ease:cubic-bezier(.2,.7,.2,1);
    --pad:28px;
    --logo-filter:brightness(0) invert(1);
  }
  @media (prefers-color-scheme:light){
    :root{ --bg:#fff; --panel:#fff; --panel-2:#f5f5f5; --line:#e5e5e5;
           --fg:#0a0a0a; --muted:#5c5c5c; --dim:#737373;
           --accent:#8a5d00; --accent-fg:#fff; --btn:#0a0a0a; --btn-fg:#fff;
           --ok:#1a7f4b; --warn:#8a5d00; --bad:#c62828; --glow:rgba(0,0,0,.18);
           --field:#fafafa; --well:#f5f5f5;
           --logo-filter:brightness(0); }
  }
  *{box-sizing:border-box}
  html,body{max-width:100%;overflow-x:hidden}
  body{margin:0;background:var(--bg);color:var(--fg);
    font:15px/1.55 var(--disp);-webkit-text-size-adjust:100%;-webkit-font-smoothing:antialiased}
  header.brand{padding:18px var(--pad);border-bottom:1px solid var(--line);
    display:flex;align-items:center;gap:16px;flex-wrap:wrap;
    position:sticky;top:0;background:var(--bg);z-index:5}
  .brand-logo{height:28px;width:auto;flex-shrink:0;filter:var(--logo-filter)}
  .brand-name{font-family:var(--mono);font-size:12px;font-weight:500;letter-spacing:.16em;
    text-transform:uppercase;color:var(--fg);padding-right:16px;
    border-right:1px solid var(--line);white-space:nowrap}
  h1{font-size:20px;margin:0;font-weight:500;letter-spacing:-.01em;color:var(--fg)}
  h1 em{font-family:var(--serif);font-style:italic;font-weight:400;font-size:1.15em}
  header .sub{color:var(--muted);font-family:var(--mono);font-size:11px;
    letter-spacing:.06em;text-transform:uppercase}
  main{max-width:960px;margin:0 auto;padding:28px var(--pad) 64px;min-width:0}
  @media (max-width:900px){
    :root{--pad:16px}
    header.brand{position:static}
    .brand-name{border-right:0;padding-right:0}
    .scroll table,.csv-scroll table{min-width:560px}
    pre{font-size:12px;max-height:44vh}
  }
  @media (max-width:420px){ .scroll table,.csv-scroll table{min-width:480px} }
  @media (prefers-reduced-motion:reduce){ *{transition:none !important} }
  .lead{color:var(--muted);margin:0 0 24px;max-width:72ch}
  .req{color:var(--bad);margin-left:3px}
  input.invalid,select.invalid,textarea.invalid{border-color:var(--bad);box-shadow:0 0 0 3px color-mix(in srgb,var(--bad) 25%,transparent)}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-card);padding:22px;margin:16px 0;min-width:0}
  .card > strong:first-child,.card > span.status{font-family:var(--mono);font-size:11px;font-weight:500;letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
  .card > strong:first-child{display:block;margin:-22px -22px 16px;padding:14px 22px;border-bottom:1px solid var(--line)}
  .choices{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:10px;margin-top:12px}
  label.choice{border:1px solid var(--line);border-radius:var(--r-panel);padding:14px 16px;display:grid;grid-template-columns:auto minmax(0,1fr);align-items:start;align-content:start;cursor:pointer;background:transparent;transition:border-color .2s,background .2s}
  label.choice > .small,label.choice > span{grid-column:2}
  label.choice:hover{border-color:var(--fg)}
  label.choice:has(input:checked){border-color:var(--accent);background:color-mix(in srgb,var(--accent) 12%,transparent)}
  .small{font-size:13px;color:var(--muted);display:block;margin-top:5px;font-weight:400}
  label.field{display:block;font-family:var(--mono);font-size:10.5px;font-weight:500;letter-spacing:.14em;text-transform:uppercase;margin:16px 0 6px;color:var(--muted)}
  label.field .small{display:inline;text-transform:none;letter-spacing:0;font-family:var(--disp)}
  input,select{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:var(--r-input);font:inherit;background:var(--field);color:var(--fg);min-height:44px;transition:border-color .2s,box-shadow .2s}
  select{appearance:none;-webkit-appearance:none;padding-right:38px;background-repeat:no-repeat;background-position:right 14px center;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath d='M1 1.5l5 5 5-5' fill='none' stroke='%238a8a8a' stroke-width='1.6'/%3E%3C/svg%3E")}
  input[type="password"]{font-family:var(--mono);letter-spacing:.06em}
  input[type="password"]::placeholder{font-family:var(--disp);letter-spacing:0}
  input[type="number"]{max-width:140px}
  input:focus,select:focus,textarea:focus{outline:0;border-color:var(--fg);box-shadow:0 0 0 3px var(--glow)}
  button:focus-visible,a:focus-visible,summary:focus-visible{outline:2px solid var(--fg);outline-offset:2px}
  input::placeholder,textarea::placeholder{color:var(--dim)}
  option{background:var(--panel);color:var(--fg)}
  input[type="checkbox"],input[type="radio"]{appearance:none;-webkit-appearance:none;display:inline-grid;place-content:center;flex:none;width:18px;height:18px;min-height:0;padding:0;margin:2px 10px 0 0;border:1.5px solid var(--muted);background:transparent;cursor:pointer;transition:border-color .15s,background .15s}
  input[type="radio"]{border-radius:50%}
  input[type="checkbox"]{border-radius:5px}
  input[type="radio"]::before{content:"";width:8px;height:8px;border-radius:50%;background:var(--accent-fg);transform:scale(0);transition:transform .15s var(--ease)}
  input[type="checkbox"]::before{content:"";width:11px;height:11px;background:var(--accent-fg);clip-path:polygon(14% 44%,0 65%,45% 100%,100% 18%,82% 4%,42% 66%);transform:scale(0);transition:transform .15s var(--ease)}
  input[type="checkbox"]:checked,input[type="radio"]:checked{background:var(--accent);border-color:var(--accent)}
  input[type="checkbox"]:checked::before,input[type="radio"]:checked::before{transform:scale(1)}
  input[type="checkbox"]:hover,input[type="radio"]:hover{border-color:var(--fg)}
  .hidden{display:none !important}
  button{border:1px solid var(--btn);border-radius:100px;background:var(--btn);color:var(--btn-fg);font:inherit;font-weight:500;padding:11px 22px;min-height:46px;cursor:pointer;margin-top:18px;transition:all .2s}
  button:hover:not(:disabled){box-shadow:0 0 0 4px var(--glow)}
  button:disabled{background:transparent;border-color:var(--line);color:var(--dim);cursor:not-allowed;opacity:.6}
  .notice{color:var(--muted);font-size:14px}
  .notice code,.paths code{background:var(--panel-2);padding:1px 5px;border-radius:3px;font-family:var(--mono);font-size:11.5px}
  pre{white-space:pre-wrap;word-break:break-word;background:var(--well);color:var(--fg);font-family:var(--mono);font-size:12.5px;border:1px solid var(--line);border-radius:var(--r-panel);padding:18px;min-height:160px;max-height:min(50vh,520px);overflow:auto}
  .status{font-weight:500}
  .good{color:var(--ok)}
  .bad{color:var(--bad)}
  .pill{display:inline-block;padding:2px 10px;border-radius:100px;font-family:var(--mono);font-size:10.5px;letter-spacing:.08em;text-transform:uppercase;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
  .pill.ok{color:var(--ok);border-color:var(--ok)}
  .pill.bad{color:var(--bad);border-color:var(--bad)}
  .pill.warn{color:var(--warn);border-color:var(--warn)}
  .banner{background:var(--panel-2);border:1px solid var(--warn);border-radius:var(--r-panel);padding:12px 16px;font-size:13.5px}
  .warning{color:var(--bad);font-weight:600;font-size:14px;margin-top:10px}
  .scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
  .csv-scroll{max-height:560px;overflow:auto;-webkit-overflow-scrolling:touch;margin-top:12px;border:1px solid var(--line);border-radius:var(--r-panel);background:var(--panel)}
  table{width:100%;border-collapse:collapse;font-size:13.5px}
  th,td{text-align:left;padding:12px 18px;border-bottom:1px solid var(--line);vertical-align:middle}
  th{color:var(--muted);font-family:var(--mono);font-weight:500;font-size:10.5px;text-transform:uppercase;letter-spacing:.14em;white-space:nowrap}
  tbody tr:hover{background:var(--panel-2)}
  tr:last-child td{border-bottom:0}
  .csv-scroll table{margin:0 !important;min-width:max-content;color:var(--fg);font-size:13px}
  .csv-scroll th{position:sticky;top:0;background:var(--panel-2)}
  .csv-scroll td,.csv-scroll th{border-color:var(--line) !important}
  .actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:12px}
  .actions button{margin-top:0}
  button.secondary,a.button-link{background:transparent;color:var(--fg);border:1px solid var(--line);border-radius:100px;padding:8px 16px;font:inherit;font-size:13.5px;font-weight:400;min-height:38px;cursor:pointer;white-space:nowrap;text-decoration:none;display:inline-flex;align-items:center;gap:6px;transition:all .2s}
  button.secondary:hover:not(:disabled),a.button-link:hover{border-color:var(--fg);box-shadow:none}
  a.button-link.disabled{pointer-events:none;opacity:.4}
  a.button-link.primary{background:var(--btn);color:var(--btn-fg);border-color:var(--btn);font-weight:500}
  a.button-link.primary:hover{box-shadow:0 0 0 4px var(--glow)}
  .paths{font-size:13px;color:var(--muted);margin-top:10px;line-height:1.5}
  .paths code{font-size:12px;word-break:break-all}
  .form-error{color:var(--bad);font-weight:500;font-size:14px;margin-top:10px}
  .run-meta{font-family:var(--mono);font-size:12px;color:var(--muted);margin-top:6px}
  .progress-wrap{margin-top:12px;height:8px;background:var(--panel-2);border-radius:100px;overflow:hidden}
  #progress-bar{height:100%;width:0%;background:var(--accent);transition:width 1.1s var(--ease)}
  #progress-label{font-family:var(--mono);font-size:12px;color:var(--muted);margin-top:6px}
  textarea{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:var(--r-input);font:inherit;font-family:var(--mono);font-size:13px;background:var(--field);color:var(--fg);min-height:104px;resize:vertical;transition:border-color .2s}
  .inline-actions{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:8px 0 12px}
  .inline-actions button{margin-top:0}
  .repo-picker{max-height:360px;overflow:auto;padding:6px}
  .repo-option{display:flex;align-items:center;padding:8px 10px;font-size:13.5px;font-family:var(--mono)}
  .repo-option input{margin-top:0}
  .repo-option.hidden{display:none}
  .picker-empty{color:var(--muted);font-size:14px;padding:10px;margin:0}
  .picker-loading{color:var(--accent);font-size:14px;padding:10px;margin:0;font-weight:500}
  button.is-loading{opacity:.8;cursor:wait}
  a{color:var(--fg);text-underline-offset:3px}
  #toast-tray{position:fixed;top:16px;right:16px;display:flex;flex-direction:column;gap:10px;z-index:9999;max-width:360px}
  .toast{background:var(--panel-2);border:1px solid var(--line);border-left-width:4px;border-radius:var(--r-panel);padding:11px 14px;color:var(--fg);font-size:13.5px;line-height:1.45;opacity:0;transform:translateX(12px);transition:opacity .18s ease,transform .18s ease;cursor:pointer}
  .toast.show{opacity:1;transform:none}
  .toast.error{border-left-color:var(--bad)}
  .toast.info{border-left-color:var(--accent)}
  .toast.success{border-left-color:var(--ok)}
  .toast .tt{font-weight:600;margin-bottom:2px}
  .token-feedback{font-size:13px;margin-top:5px}
  .success-text{color:var(--ok);font-weight:500}
  .warning-text{color:var(--warn);font-weight:500}
  .info-text{color:var(--muted);font-style:italic}
  /* Guided flow: numbered steps, one accent "next action" at a time. */
  main{counter-reset:step}
  .step{counter-increment:step;scroll-margin-top:96px;position:relative;padding:24px;transition:border-color .25s,box-shadow .25s}
  .step-head{display:flex;align-items:center;gap:12px;margin:0 0 18px;font-size:17px;font-weight:600;letter-spacing:-.01em;color:var(--muted);transition:color .25s}
  .step.done .step-head,.step.current .step-head{color:var(--fg)}
  .step-title{flex:1;min-width:0}
  .num{flex:none;width:30px;height:30px;border-radius:50%;border:1px solid var(--line);background:var(--bg);display:inline-flex;align-items:center;justify-content:center;font-family:var(--mono);font-size:12.5px;font-weight:500;color:var(--muted);transition:background .25s,border-color .25s,color .25s}
  .num::before{content:counter(step)}
  .step.done .num{border-color:var(--ok);color:var(--ok)}
  .step.done .num::before{content:"✓";font-size:14px}
  .step.current{border-color:var(--accent);box-shadow:0 0 0 4px color-mix(in srgb,var(--accent) 14%,transparent)}
  /* Wide screens: the numbers move into a rail beside the cards, joined by a line that turns green as steps finish. */
  @media (min-width:860px){
    main{padding-left:calc(var(--pad) + 56px)}
    .step .num{position:absolute;left:-56px;top:20px;z-index:1}
    .step::before,.run-bar::before{content:"";position:absolute;left:-41.5px;top:-1px;bottom:-17px;width:1px;background:var(--line);transition:background .25s}
    #step-source::before{top:20px}
    #step-analysis::before{bottom:auto;height:22px}
    .step.done::before{background:color-mix(in srgb,var(--ok) 70%,transparent)}
    .run-bar{position:relative}
    .run-bar::before{left:-40.5px;top:-20px;bottom:-8px}
  }
  .step.current .num{background:var(--accent);border-color:var(--accent);color:var(--accent-fg)}
  .step.current .num::before{content:counter(step)}
  .step-head .status{flex:none;font-family:var(--mono);font-size:11px;letter-spacing:.1em;text-transform:uppercase;color:var(--muted);border:1px solid var(--line);border-radius:100px;padding:3px 10px}
  .step-head .status.good{color:var(--ok);border-color:var(--ok)}
  .step-head .status.bad{color:var(--bad);border-color:var(--bad)}
  .hint{color:var(--muted);font-size:14px;margin:0 0 12px}
  .hint:empty,.check-status:empty,.token-feedback:empty{display:none}
  .eyebrow{font-family:var(--mono);font-size:10.5px;letter-spacing:.14em;text-transform:uppercase;color:var(--dim);margin:18px 0 0}
  .step-head + .choices{margin-top:0}
  .choice-main{padding:16px 18px}
  .choices-other{grid-template-columns:repeat(auto-fit,minmax(190px,1fr))}
  .choices-other label.choice{padding:12px 14px}
  .choices-other label.choice strong{font-weight:500}
  .choices-other .small{font-size:12.5px;line-height:1.45}
  .seg{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
  .seg-card,.org-row{margin:0;min-height:0;text-align:left;font-weight:400;border-radius:var(--r-panel);background:transparent;color:var(--fg);border:1px solid var(--line)}
  .seg-card{position:relative;padding:14px 44px 14px 16px;transition:border-color .2s,background .2s}
  .seg-card strong{display:block;font-weight:600;font-size:15.5px}
  .seg-card .small{margin-top:3px}
  .seg-card::after{content:"✓";position:absolute;top:14px;right:14px;width:20px;height:20px;border-radius:50%;display:grid;place-content:center;font-size:11px;font-weight:700;background:var(--accent);color:var(--accent-fg);transform:scale(0);transition:transform .2s var(--ease)}
  .seg-card[aria-checked="true"]::after{transform:scale(1)}
  .seg-card:hover:not(:disabled),.org-row:hover:not(:disabled){border-color:var(--fg);box-shadow:none}
  .seg-card[aria-checked="true"],.org-row[aria-checked="true"]{border-color:var(--accent);background:color-mix(in srgb,var(--accent) 12%,transparent)}
  .input-row{display:flex;gap:10px;align-items:stretch}
  .input-row > input,.input-row > select{flex:1;min-width:0}
  .input-row > button{margin-top:0;flex:none;min-height:44px;padding:7px 20px;font-size:14px}
  @media (max-width:560px){ .seg{grid-template-columns:1fr} .input-row{flex-wrap:wrap} .input-row > button{width:100%;justify-content:center} }
  .check-status{font-size:13.5px;margin-top:6px}
  .check-status.ok{color:var(--ok)}
  .check-status.bad{color:var(--bad)}
  button.is-next,button.secondary.is-next{background:var(--accent);border-color:var(--accent);color:var(--accent-fg);font-weight:500}
  .run-bar{margin:20px 0 4px;padding-bottom:4px}
  .run-bar .notice{text-align:center;font-size:13px;margin:10px 0 8px}
  button.cta{width:100%;margin-top:0;min-height:56px;font-size:16.5px;font-weight:600;letter-spacing:-.005em}
  button.cta:not(.is-next):not(:disabled){background:transparent;color:var(--fg);border-color:var(--line)}
  .org-list{display:flex;flex-direction:column;gap:8px;max-height:320px;overflow:auto}
  .org-list.invalid{outline:2px solid var(--bad);outline-offset:4px;border-radius:var(--r-panel)}
  .org-row{display:flex;align-items:center;gap:12px;width:100%;padding:12px 16px;transition:border-color .2s,background .2s}
  .org-row::before{content:"";flex:none;box-sizing:border-box;width:18px;height:18px;border-radius:50%;border:1.5px solid var(--muted);transition:border-color .15s,border-width .15s}
  .org-row[aria-checked="true"]::before{border:5px solid var(--accent);background:var(--accent-fg)}
  .org-row .org-name{font-family:var(--mono);font-size:14px;word-break:break-word}
  .org-row .small{margin-top:2px}
  .org-row.org-all{border-style:dashed}
  .org-row.org-all .org-name{font-family:var(--disp);font-weight:500}
  .check-choice{margin-bottom:14px}
  #repo-picker-wrap{border:1px solid var(--line);border-radius:var(--r-panel);overflow:hidden}
  .picker-bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:10px;border-bottom:1px solid var(--line);background:var(--field)}
  .picker-bar input{flex:1;min-width:180px}
  .picker-bar button{margin-top:0}
  .repo-option{cursor:pointer;border-radius:6px}
  .repo-option:hover{background:var(--panel-2)}
  .repo-option .pill{margin-left:8px;font-size:9.5px;padding:1px 7px}
  .picker-foot{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:10px 14px;border-top:1px solid var(--line);background:var(--field);font-size:13px}
  #repo-picker-wrap + .hint{margin-top:0}
  .picker-foot .small{margin-top:0}
  .selection-status{font-weight:500}
  #repo-picker-wrap:not(.hidden) ~ #repo-empty-hint{display:none}
  details.help,details.more{margin-top:12px}
  details > summary{cursor:pointer;color:var(--muted);font-size:13px;width:fit-content;list-style:none;display:flex;align-items:center;gap:9px;padding:2px 0}
  details > summary::-webkit-details-marker{display:none}
  details > summary::before{content:"";flex:none;width:6px;height:6px;margin-left:2px;border-right:1.5px solid currentColor;border-bottom:1.5px solid currentColor;transform:rotate(-45deg);transition:transform .15s var(--ease)}
  details[open] > summary::before{transform:rotate(45deg) translate(-2px,-2px)}
  details[open] > summary{color:var(--fg)}
  details > summary:hover{color:var(--fg)}
  details.more > summary{color:var(--fg)}
  details .notice{margin:8px 0 0}
  [hidden]{display:none!important}
</style></head><body><div id="toast-tray"></div>
<header class="brand">
  <img src="/logo.svg" alt="LH2 AI Labs" class="brand-logo">
  <span class="brand-name">LH2 AI Labs</span>
  <h1>Repository <em>Evidence</em> Extractor</h1>
  <span class="sub">metadata archive &middot; local analysis</span>
</header>
<main>
<p class="lead">Creates a metadata archive for later analysis. Source code is analysed locally and is not included in the output zip; commit, pull-request, and issue metadata may be retained.</p>
__DOCKER_NOTICE__
<form id="extract-form" method="post" action="/start">
<input type="hidden" name="csrf_token" value="__CSRF_TOKEN__">
<section class="card step" id="step-source">
<h2 class="step-head"><span class="num"></span><span class="step-title">Where are the repositories?</span></h2>
<div class="choices">
  <label class="choice choice-main"><input type="radio" name="mode" value="hosted" checked> <strong>Hosted platform</strong><span class="small">GitHub, GitLab or Bitbucket, connected with a read-only token.</span></label>
</div>
<p class="eyebrow">Other version-control systems</p>
<div class="choices choices-other">
  <label class="choice"><input type="radio" name="mode" value="hg"> <strong>Mercurial (local)</strong><span class="small">Local Mercurial (<code>.hg</code>) repositories. Runs entirely offline; needs <code>hg</code>.</span></label>
  <label class="choice"><input type="radio" name="mode" value="p4"> <strong>Perforce (server)</strong><span class="small">Depot paths on a Perforce (Helix Core) server. Read-only; needs <code>p4</code>.</span></label>
  <label class="choice"><input type="radio" name="mode" value="plastic"> <strong>Plastic SCM (server)</strong><span class="small">Repositories on a Plastic SCM / Unity Version Control server. Read-only; needs <code>cm</code> on this computer (not in the Docker image).</span></label>
  <label class="choice"><input type="radio" name="mode" value="svn"> <strong>Subversion (URL)</strong><span class="small">Repository URLs (http, https, svn, svn+ssh, file). Read-only; needs <code>svn</code> on the machine running this UI.</span></label>
</div>
</section>
<section class="card step" id="step-connect">
<h2 class="step-head"><span class="num"></span><span class="step-title" id="connect-title">Connect</span></h2>
  <div id="hg-fields" class="hidden">
    <p class="hint">Put your Mercurial clones in the <code>hg-repos</code> folder, then load them.</p>
    <div class="inline-actions"><button type="button" id="load-hg-repos" class="secondary">Load repositories</button></div>
    <details class="help"><summary>How this works</summary><p class="notice"><strong>Mercurial repositories:</strong> place full Mercurial clones (folders containing <code>.hg</code>) in the mounted hg folder on your computer (default <code>./hg-repos</code>, or the path set by <code>LOCAL_HG_REPOS_DIR</code>). History totals cover every named branch; LOC and file metrics use the checked-out working tree (or the newest open head when the clone has none). Subrepos are not followed.</p></details>
  </div>
  <div id="svn-fields" class="hidden">
    <label class="field">Repository URL<span class="req">*</span></label><input name="svn_url" id="svn-url" placeholder="https://svn.example.com/repos/project" autocomplete="off" spellcheck="false">
    <label class="field">User <span class="small">(leave empty for anonymous, or when your own svn config holds the login)</span></label><input name="svn_user" id="svn-user" autocomplete="off" spellcheck="false">
    <label class="field">Password <span class="small">(held in memory for this run only; given to svn on stdin)</span></label><input name="svn_password" type="password" autocomplete="off" spellcheck="false">
    <label class="field">Where do the files come from?</label>
    <select name="svn_tree_source" id="svn-tree-source"><option value="export">Export the head revision from the repository</option><option value="local">Use working copies I already have on this computer</option></select>
    <p id="svn-local-note" class="notice hidden"><strong>Working copies:</strong> put updated working copies in the folder (default <code>./svn-workingcopies</code>, or <code>DEFAULT_SVN_WORKINGCOPIES_DIR</code>), one per URL named after its path with <code>/</code> as <code>-</code> (<code>https://host/svn/repo/trunk</code> is <code>svn-repo-trunk</code>). Nothing is exported or deleted; a URL with no folder fails. The run warns when the copy is behind the URL or has local modifications.</p>
    <div class="inline-actions"><button type="button" id="load-svn-paths" class="secondary">Load folders</button></div>
    <details class="help"><summary>How this works</summary><p class="notice"><strong>Subversion:</strong> each URL becomes one row. Load folders lists the sub-folders of the URL (trunk, branches, projects) to pick from; with none picked the URL itself is profiled. History is the revisions touching the URL; a directory copy (branch/tag) or an <code>svn:mergeinfo</code> change counts as a merge. For an untrusted HTTPS certificate verify the server, then start the UI with <code>SVN_TRUST_SERVER_CERT=1</code>.</p></details>
  </div>
  <div id="plastic-fields" class="hidden">
    <label class="field">Server<span class="req">*</span></label><input name="plastic_server" id="plastic-server" placeholder="plastic.example.com:8087  or  myorg@cloud" autocomplete="off" spellcheck="false">
    <label class="field">User <span class="small">(only when you enter a password; otherwise your own configured <code>cm</code> client is used)</span></label><input name="plastic_user" id="plastic-user" autocomplete="off" spellcheck="false">
    <label class="field">Password <span class="small">(held in memory for this run only)</span></label><input name="plastic_password" type="password" autocomplete="off" spellcheck="false">
    <label class="field">Where do the files come from?</label>
    <select name="plastic_tree_source" id="plastic-tree-source"><option value="download">Download the main branch head from the server</option><option value="local">Use workspaces I already have on this computer</option></select>
    <p id="plastic-local-note" class="notice hidden"><strong>Local workspaces:</strong> put the updated workspaces in the workspaces folder (default <code>./plastic-workspaces</code>, or <code>DEFAULT_PLASTIC_WORKSPACES_DIR</code>), one folder per repository named after it. Nothing is downloaded or deleted; a repository with no folder fails. The folder is not compared with the server, so update it to the latest changeset first.</p>
    <div class="inline-actions"><button type="button" id="load-plastic-repos" class="secondary">Load repositories</button></div>
    <details class="help"><summary>How this works</summary><p class="notice"><strong>Plastic SCM:</strong> each repository becomes one row. History is every changeset on every branch; changesets that are the destination of a merge count as merges. The password is never written to disk, logs or the archive, but <code>cm configure</code> briefly shows it on a local command line. Not yet verified against a live server.</p></details>
  </div>
  <div id="p4-fields" class="hidden">
    <label class="field">Server (P4PORT)<span class="req">*</span></label><input name="p4_port" id="p4-port" placeholder="ssl:perforce.example.com:1666" autocomplete="off" spellcheck="false">
    <label class="field">User<span class="req">*</span></label><input name="p4_user" id="p4-user" placeholder="your Perforce user" autocomplete="off" spellcheck="false">
    <label class="field">Password or ticket <span class="small">(held in memory for this run only)</span></label><input name="p4_password" type="password" autocomplete="off" spellcheck="false" placeholder="Password, or a ticket from p4 login -p">
    <label class="field">SSL fingerprint <span class="small">(only for a new ssl: server you have verified with your Perforce admin)</span></label><input name="p4_fingerprint" autocomplete="off" spellcheck="false" placeholder="AA:BB:CC:…">
    <label class="field">Where are the files measured from?</label>
    <select name="p4_tree_source" id="p4-tree-source"><option value="download">Download the head revision from the server</option><option value="local">Use workspaces I already have on this computer</option></select>
    <p id="p4-local-note" class="notice hidden"><strong>Local workspaces:</strong> put the synced folders in the mounted workspaces folder (default <code>./p4-workspaces</code>, or the path set by <code>LOCAL_P4_WORKSPACES_DIR</code>). For <code>//depot/project</code> the folder is looked up as <code>p4-workspaces/project</code>, then <code>p4-workspaces/depot/project</code>. Nothing is downloaded, and nothing is ever deleted from your folders. A path with no folder fails instead of falling back to a download. Run <code>p4 sync</code> first so the folder is at head: the run compares file count and size with the server and warns if they differ.</p>
    <div class="inline-actions"><button type="button" id="load-p4-paths" class="secondary">Load depots</button></div>
    <details class="help"><summary>How this works</summary><p class="notice"><strong>Perforce:</strong> each depot path becomes one repository row. Load the depots to pick top-level folders, or paste paths such as <code>//depot/project</code> below. History is the submitted changelists touching the path; integration changelists count as merges. The password or ticket is never written to disk, logs or the output archive.</p></details>
  </div>
  <div id="hosted-fields" class="hidden">
    <label class="field" id="platform-label">Platform</label>
    <div class="seg" id="platform-cards" role="radiogroup" aria-labelledby="platform-label">
      <button type="button" class="seg-card" role="radio" aria-checked="true" data-platform="github"><strong>GitHub</strong><span class="small">Organisations</span></button>
      <button type="button" class="seg-card" role="radio" aria-checked="false" data-platform="gitlab"><strong>GitLab</strong><span class="small">Groups, incl. self-hosted</span></button>
      <button type="button" class="seg-card" role="radio" aria-checked="false" data-platform="bitbucket"><strong>Bitbucket</strong><span class="small">Cloud workspaces</span></button>
    </div>
    <select id="hosted-platform" name="hosted_platform" hidden><option value="github">GitHub</option><option value="gitlab">GitLab</option><option value="bitbucket">Bitbucket</option></select>
    <div id="github-fields">
      <label class="field" for="github-token">GitHub token</label>
      <div class="input-row"><input name="github_token" id="github-token" type="password" autocomplete="off" spellcheck="false" placeholder="Paste token here (ghp_… / github_pat_…)"><button type="button" id="check-github-token" class="secondary">Check token</button></div>
      <div id="github-token-feedback" class="token-feedback"></div>
      <div id="github-check-status" class="check-status" role="status"></div>
      <details class="more"><summary>Use the tokens file instead</summary>
        <label class="field">GitHub token key <span class="small">(only used when the token box above is empty)</span></label><input name="github_token_name" value="data-lh2-github-token" placeholder="Key in the token file">
        <p class="notice">Leave the token box blank to read the credential stored under this key in the mounted <code>tokens</code> file, then press <strong>Check token</strong>.</p>
      </details>
      <select name="github_org" id="github-org-select" hidden><option value="">Choose an organisation</option></select>
    </div>
    <div id="gitlab-fields" class="hidden">
      <label class="field" for="gitlab-host">GitLab host <span class="small">(optional: leave blank for gitlab.com)</span></label><input name="gitlab_host" id="gitlab-host" value="" placeholder="https://gitlab.com">
      <label class="field" for="gitlab-token">GitLab token</label>
      <div class="input-row"><input name="gitlab_token" id="gitlab-token" type="password" autocomplete="off" spellcheck="false" placeholder="Paste token here (glpat-…)"><button type="button" id="check-gitlab-token" class="secondary">Check token</button></div>
      <div id="gitlab-token-feedback" class="token-feedback"></div>
      <div id="gitlab-check-status" class="check-status" role="status"></div>
      <details class="more"><summary>Use the tokens file instead</summary>
        <label class="field">GitLab token key <span class="small">(only used when the token box above is empty)</span></label><input name="gitlab_token_name" value="gitlab_token" placeholder="Key in the token file">
        <p class="notice">Leave the token box blank to read the credential stored under this key in the mounted <code>tokens</code> file, then press <strong>Check token</strong>.</p>
      </details>
      <details class="help"><summary>Self-hosted GitLab</summary><p class="notice">Use a full URL for self-hosted GitLab (for example <code>https://gitlab.example.com</code>). Leave the host blank for gitlab.com.</p></details>
      <select name="gitlab_group" id="gitlab-group-select" hidden><option value="">Choose a group</option></select>
    </div>
    <div id="bitbucket-fields" class="hidden">
      <label class="field" for="bitbucket-token">Bitbucket token</label><input name="bitbucket_token" id="bitbucket-token" type="password" autocomplete="off" spellcheck="false" placeholder="Paste token here (ATATT… API token, or a workspace / repository access token)">
      <label class="field">Atlassian email <span class="small">(needed for API tokens; leave blank for workspace / repository access tokens)</span></label><input name="bitbucket_email" type="text" autocomplete="off" spellcheck="false" placeholder="you@example.com">
      <details class="more"><summary>Use the tokens file instead</summary>
        <label class="field">Bitbucket token key <span class="small">(only used when the token box above is empty)</span></label><input name="bitbucket_token_name" value="bitbucket_token" placeholder="Key in the token file">
        <label class="field">Bitbucket email key <span class="small">(clear it to send the file token as a Bearer)</span></label><input name="bitbucket_email_name" value="bitbucket_email" placeholder="Key in the token file">
      </details>
      <details class="help"><summary>Which token do I need?</summary><p class="notice">Needs scopes <code>read:repository:bitbucket</code> and <code>read:pullrequest:bitbucket</code>. Git cloning uses <code>x-token-auth</code> automatically.</p></details>
    </div>
    <p class="notice">A pasted token is used for this run only: it is held in memory and never written to disk, logs, or the output archive.</p>
  </div>
</section>
<section class="card step hidden" id="step-target">
<h2 class="step-head"><span class="num"></span><span class="step-title" id="target-title">Choose an organisation</span></h2>
  <div id="org-target">
    <p class="hint" id="org-hint"></p>
    <div id="org-list" class="org-list" role="radiogroup" aria-labelledby="target-title"></div>
  </div>
  <div id="bitbucket-target" class="hidden">
    <label class="field" for="bitbucket-workspace">Workspace<span class="req">*</span></label>
    <div class="input-row"><input name="bitbucket_workspace" id="bitbucket-workspace" value="" placeholder="workspace-slug" autocomplete="off"><button type="button" id="load-bitbucket-repos" class="secondary">Load repositories</button></div>
    <div id="bitbucket-check-status" class="check-status" role="status"></div>
    <details class="help"><summary>Why do I have to type it?</summary><p class="notice">Bitbucket Cloud cannot list every workspace a token can reach, so enter the workspace slug (the part after <code>bitbucket.org/</code>), then load its repositories to pick a subset or type <code>workspace/repo</code> paths in the next step.</p></details>
  </div>
</section>
<section class="card step" id="step-repos">
<h2 class="step-head"><span class="num"></span><span class="step-title" id="repo-selection-label">Repositories to include</span></h2>
  <label class="choice check-choice hidden" id="github-accessible-wrap"><input id="github-accessible" type="checkbox" name="github_accessible"><span><strong>Analyse every accessible repository</strong><span class="small">Skips the selection and runs against all repos this token can access (owner, collaborator, and org member).</span></span></label>
  <label class="choice check-choice hidden" id="gitlab-accessible-wrap"><input id="gitlab-accessible" type="checkbox" name="gitlab_accessible"><span><strong>Analyse every accessible project</strong><span class="small">Skips the selection and runs against all GitLab projects this token can access (membership).</span></span></label>
  <div id="repo-picker-wrap" class="hidden">
    <div class="picker-bar"><input type="search" id="repo-search" placeholder="Search (space = all words)" autocomplete="off" spellcheck="false"><button type="button" id="select-all-repos" class="secondary">Select all</button><button type="button" id="clear-repos" class="secondary">Clear</button></div>
    <div id="repo-picker" class="repo-picker"><p class="picker-empty">Load repositories to choose which ones to include.</p></div>
    <div class="picker-foot"><span id="repo-selection-status" class="selection-status" role="status"></span><span class="small" id="repo-search-count"></span></div>
  </div>
  <p class="hint" id="repo-empty-hint"></p>
  <details class="help"><summary>How selection works</summary><p class="notice" id="repo-selection-help">Leave all unchecked to include every repository discovered above (organisation mode). For accessible-repo loads, select the repos you want or use Select all.</p></details>
  <details class="more hidden" id="manual-repos-wrap"><summary id="manual-repos-label">Manual repository list</summary>
    <textarea name="manual_repos" id="manual-repos" placeholder="owner/repo-one&#10;owner/repo-two"></textarea>
    <p class="notice" id="manual-repos-help">One <code>owner/repo</code> per line. Use this for repos granted by direct invite that do not appear in the organisation picker.</p>
  </details>
</section>
<section class="card step" id="step-options">
<h2 class="step-head"><span class="num"></span><span class="step-title">Run options</span></h2>
  <div id="resume-card">
    <label class="field" for="resume-run-dir">Resume previous run</label>
    <div class="input-row"><select name="resume_run_dir" id="resume-run-dir"><option value="">Start a new run</option></select><button type="button" id="refresh-resumable" class="secondary">Refresh</button></div>
    <p class="notice">Interrupted runs save progress after every repository. Pick a run above to continue from where it left off. Repos that fail on a timeout or network error are retried automatically at the end of every run.</p>
  </div>
  <label class="field">Parallel workers</label><input name="workers" type="number" value="4" min="1" max="20">
  <label class="choice check-choice" style="margin-top:18px"><input id="llm-enabled" type="checkbox" name="llm_enabled"><span><strong>Enable LLM analysis</strong><span class="small">Adds codebase description, industry/domain, vibe-code signals, and repository type.</span></span></label>
  <div id="llm-fields" class="hidden"><label class="field">OpenAI API key<span class="req">*</span></label><input name="openai_key" type="password" autocomplete="off" placeholder="sk-..."><p id="offline-llm-warning" class="warning hidden">LLM mode requires an internet connection in offline mode.</p></div>
</section>
<div class="run-bar" id="run-bar">
  <button id="start" class="cta">Analyse codebases</button>
  <p id="form-error" class="form-error hidden"></p>
  <p class="notice">The browser interface only listens on this computer. Keep this page open while the analysis runs.</p>
</div>
</form>
<section class="card step" id="step-analysis">
<h2 class="step-head"><span class="num"></span><span class="step-title">Analysis</span><span id="status" class="status">Ready</span></h2>
<p class="hint" id="analysis-empty">Nothing has run yet. Progress, the log and the downloads appear here once you start.</p>
<div id="analysis-body" class="hidden">
<p id="run-meta" class="run-meta hidden"></p><div id="progress-wrap" class="progress-wrap hidden"><div id="progress-bar"></div></div><p id="progress-label" class="progress-label hidden"></p><pre id="log">No analysis has started.</pre>
<div class="actions" style="margin-top:12px">
  <a id="download-partial-summary" class="button-link secondary primary disabled" href="#">Download summary</a>
  <a id="download-partial-zip" class="button-link secondary primary disabled" href="#">Download archive zip</a>
  <a id="download-live-log" class="button-link secondary disabled" href="#">Download live log</a>
  <a id="download-support-logs" class="button-link secondary disabled" href="#">Download support logs</a>
</div>
<details class="help"><summary>About the downloads</summary><p class="notice">The summary and archive zip can be downloaded while a run is still in progress; they update after each repository. <strong>Download live log</strong> saves the full log of the current run as it is right now. If something fails, use <strong>Download support logs</strong> and send that zip (it does not include tokens or API keys). Support logs are written under <code>outputs/raw-extracts/support-logs/</code> and each run’s <code>logs/</code> folder.</p></details>
</div>
</section>
<div id="results" class="card hidden"><strong>Results</strong>
<p id="artifact-paths" class="paths hidden"></p>
<div class="csv-scroll"><div id="csv-preview" class="notice">Loading summary…</div></div></div>
<script>
const FORM_STORAGE_KEY='extract-ui-form-v8';
const DEFAULT_TOKENS_FILE='__DEFAULT_TOKENS_FILE__';
const forms = {hg:document.querySelector('#hg-fields'), p4:document.querySelector('#p4-fields'), plastic:document.querySelector('#plastic-fields'), svn:document.querySelector('#svn-fields'), hosted:document.querySelector('#hosted-fields')};
let savedRepoChecks=new Set();
// Presentation state for the guided flow. Nothing here is submitted.
const connected={github:false, gitlab:false, bitbucket:false};
const accessibleMode={github:false, gitlab:false};
function orgSelect(platform){ return document.querySelector(platform==='gitlab' ? '#gitlab-group-select' : '#github-org-select'); }
function setCheckStatus(platform, kind, message){
  const el=document.querySelector('#'+platform+'-check-status'); if (!el) return;
  el.className='check-status'+(kind ? ' '+kind : ''); el.textContent=message||'';
}
function renderOrgList(){
  const platform=document.querySelector('#hosted-platform').value;
  const list=document.querySelector('#org-list');
  const hint=document.querySelector('#org-hint');
  list.innerHTML='';
  if (platform==='bitbucket') { hint.textContent=''; return; }
  const gitlab=platform==='gitlab';
  const select=orgSelect(platform);
  const items=[...select.options].filter(o=>o.value);
  const add=(title, sub, active, onClick, extraClass)=>{
    const row=document.createElement('button');
    row.type='button'; row.className='org-row'+(extraClass ? ' '+extraClass : '');
    row.setAttribute('role','radio'); row.setAttribute('aria-checked', active ? 'true' : 'false');
    const text=document.createElement('span');
    const name=document.createElement('span'); name.className='org-name'; name.textContent=title; text.appendChild(name);
    if (sub) { const s=document.createElement('span'); s.className='small'; s.textContent=sub; text.appendChild(s); }
    row.appendChild(text); row.addEventListener('click', onClick); list.appendChild(row);
  };
  items.forEach(o=>add(o.textContent, '', !accessibleMode[platform] && select.value===o.value, ()=>chooseOrg(platform, o.value)));
  add('Everything this token can access',
    gitlab ? 'Every project the token reaches through membership, in or out of a group.' : 'Every repository the token reaches as owner, collaborator or org member, including direct invites.',
    accessibleMode[platform], ()=>chooseAccessible(platform), 'org-all');
  if (!connected[platform]) hint.textContent='Check your token above to list its '+(gitlab ? 'groups' : 'organisations')+'.';
  else if (!items.length) hint.textContent='This token belongs to no '+(gitlab ? 'group' : 'organisation')+'. Use the option below.';
  else hint.textContent='';
}
function chooseOrg(platform, value){
  accessibleMode[platform]=false;
  const box=document.querySelector('#'+platform+'-accessible'); if (box) box.checked=false;
  const select=orgSelect(platform);
  select.value=value;
  select.dispatchEvent(new Event('change', {bubbles:true}));
  renderOrgList(); updateGuide();
}
function chooseAccessible(platform){
  accessibleMode[platform]=true;
  const select=orgSelect(platform);
  select.value='';
  select.dispatchEvent(new Event('change', {bubbles:true}));
  renderOrgList(); updateGuide();
  if (platform==='gitlab') loadAccessibleGitlabProjects(); else loadAccessibleGithubRepos();
}
function updateSelectionStatus(mode, platform){
  const el=document.querySelector('#repo-selection-status'); if (!el) return;
  const total=document.querySelectorAll('#repo-picker input[name="selected_repos"]').length;
  const picked=getSelectedRepos().length;
  const typed=getManualRepos().length;
  let text='';
  if (total) {
    if (picked) text=picked+' of '+total+' selected'+(typed ? ', plus '+typed+' typed below' : '');
    else if (typed) text='Nothing ticked: only the '+typed+' typed below will be analysed.';
    else if (mode==='hosted' && platform!=='bitbucket' && accessibleMode[platform]) {
      const all=document.querySelector('#'+platform+'-accessible')?.checked;
      text=all ? 'Nothing ticked: everything this token can access will be analysed.' : 'Nothing ticked yet: tick the ones you want, or tick the box above to analyse them all.';
    }
    else if (mode==='p4' || mode==='plastic') text='Nothing ticked yet: tick at least one, or type them below.';
    else if (mode==='svn') text='Nothing ticked: the repository URL itself will be profiled.';
    else text='Nothing ticked: all '+total+' will be analysed.';
  }
  el.textContent=text;
}
// Works out the single next action and marks it; never disables or hides a path that works today.
function updateGuide(){
  const mode=document.querySelector('input[name=mode]:checked').value;
  const platform=document.querySelector('#hosted-platform').value;
  const hosted=mode==='hosted';
  const orgPlatform=hosted && platform!=='bitbucket';
  const val=n=>(document.querySelector('[name='+n+']')?.value||'').trim();
  const running=!!window.runIsActive;
  const resume=!!val('resume_run_dir');
  const pickerShown=!document.querySelector('#repo-picker-wrap').classList.contains('hidden');
  const picked=getSelectedRepos().length>0;
  const typed=getManualRepos().length>0;
  document.querySelector('#step-target').classList.toggle('hidden', !hosted);
  document.querySelector('#org-target').classList.toggle('hidden', !orgPlatform);
  document.querySelector('#bitbucket-target').classList.toggle('hidden', !(hosted && platform==='bitbucket'));
  document.querySelector('#target-title').textContent=platform==='gitlab' ? 'Choose a group' : (platform==='bitbucket' ? 'Enter the workspace' : 'Choose an organisation');
  document.querySelector('#connect-title').textContent=hosted ? 'Connect your account' : (mode==='hg' ? 'Find the local clones' : 'Connect to the server');
  // The box is never hidden while ticked, so what is submitted is always visible.
  ['github','gitlab'].forEach(p=>document.querySelector('#'+p+'-accessible-wrap').classList.toggle('hidden', !(hosted && platform===p && (accessibleMode[p] || document.querySelector('#'+p+'-accessible').checked))));
  let connectDone=false, targetDone=false, reposDone=false;
  if (orgPlatform) {
    const org=orgSelect(platform).value;
    connectDone=connected[platform];
    targetDone=!!org || accessibleMode[platform];
    reposDone=picked || typed || (!!org && pickerShown) || (accessibleMode[platform] && !!document.querySelector('#'+platform+'-accessible')?.checked);
  } else if (hosted) {
    connectDone=connected.bitbucket || !!tokenInField('bitbucket');
    targetDone=!!val('bitbucket_workspace');
    reposDone=picked || typed || (targetDone && pickerShown);
  } else if (mode==='hg') { connectDone=pickerShown; reposDone=pickerShown; }
  else if (mode==='p4') { connectDone=!!val('p4_port') && !!val('p4_user'); reposDone=picked || typed; }
  else if (mode==='plastic') { connectDone=!!val('plastic_server'); reposDone=picked || typed; }
  else { connectDone=!!val('svn_url') || typed; reposDone=connectDone; }
  let next;
  if (running) next='analysis';
  else if (resume) next='start';
  else if (!connectDone) next='connect';
  else if (hosted && !targetDone) next='target';
  else if (!reposDone) next='repos';
  else next='start';
  const mark=(id, done, current)=>{ const el=document.querySelector('#'+id); el.classList.toggle('done', !!done && !current); el.classList.toggle('current', !!current); };
  mark('step-source', true, false);
  mark('step-connect', connectDone, next==='connect');
  mark('step-target', targetDone, next==='target');
  mark('step-repos', reposDone, next==='repos');
  mark('step-options', false, false);
  mark('step-analysis', !!window.runIsDone, next==='analysis');
  const nextButton={
    'check-github-token': next==='connect' && hosted && platform==='github',
    'check-gitlab-token': next==='connect' && hosted && platform==='gitlab',
    'load-bitbucket-repos': hosted && platform==='bitbucket' && (next==='target' || (next==='repos' && !pickerShown)),
    'load-hg-repos': next==='connect' && mode==='hg',
    'load-p4-paths': next==='repos' && mode==='p4' && !pickerShown,
    'load-plastic-repos': next==='repos' && mode==='plastic' && !pickerShown,
    'start': next==='start',
  };
  Object.entries(nextButton).forEach(([id, on])=>document.querySelector('#'+id).classList.toggle('is-next', on));
  document.querySelector('#start').textContent=running ? 'Analysis running…' : (resume ? 'Resume analysis' : 'Analyse codebases');
  let hint;
  if (orgPlatform) hint=targetDone ? '' : 'Choose '+(platform==='gitlab' ? 'a group' : 'an organisation')+' above to list what it contains.';
  else if (hosted) hint='Enter the workspace above and load its repositories.';
  else if (mode==='hg') hint='Load the repositories above to choose which ones to include.';
  else if (mode==='svn') hint='Load folders above to pick some, or leave this empty to profile the URL itself.';
  else hint='Load them above to choose, or type them below.';
  document.querySelector('#repo-empty-hint').textContent=hint;
  updateSelectionStatus(mode, platform);
}
function updateRepoPickerCopy(){
  const platform=document.querySelector('#hosted-platform').value;
  const mode=document.querySelector('input[name=mode]:checked').value;
  const label=document.querySelector('#repo-selection-label');
  const help=document.querySelector('#repo-selection-help');
  const manualLabel=document.querySelector('#manual-repos-label');
  const manualHelp=document.querySelector('#manual-repos-help');
  const manualBox=document.querySelector('#manual-repos');
  if (manualBox) { if (manualBox.dataset.ph===undefined) manualBox.dataset.ph=manualBox.placeholder; manualBox.placeholder = mode==='p4' ? '//depot/project-one\\n//depot/project-two' : mode==='plastic' ? 'repository-one\\nrepository-two' : mode==='svn' ? 'https://host/svn/project/trunk\\nhttps://host/svn/project/branches/x' : manualBox.dataset.ph; }
  if (mode==='hosted' && platform==='gitlab') {
    label.textContent='Projects to include';
    help.textContent='Group mode: leave all unchecked to include every project in the selected group. All-projects mode: select the projects you want, or use Select all.';
    if (manualLabel) manualLabel.textContent='Manual project list';
    if (manualHelp) manualHelp.textContent='One group/project path per line. Use this when a project is missing from group discovery.';
  } else if (mode==='hosted' && platform==='bitbucket') {
    label.textContent='Repositories to include';
    help.textContent='Leave all unchecked to include every repository in the workspace, or select the ones you want.';
    if (manualLabel) manualLabel.textContent='Manual repository list';
    if (manualHelp) manualHelp.textContent='One workspace/repo per line. Use this when a repository is missing from the workspace listing.';
  } else if (mode==='p4') {
    label.textContent='Depot paths to include';
    help.textContent='Select the folders to profile, or paste depot paths below. Nothing is profiled until at least one path is chosen.';
    if (manualLabel) manualLabel.textContent='Depot paths';
    if (manualHelp) manualHelp.textContent='One depot path per line, e.g. //depot/project (a trailing /... is optional).';
  } else if (mode==='svn') {
    label.textContent='Folders to include';
    help.textContent='Select folders to profile, or type full URLs below. With nothing selected the repository URL itself is profiled.';
    if (manualLabel) manualLabel.textContent='Repository URLs';
    if (manualHelp) manualHelp.textContent='One full URL per line, e.g. https://host/svn/project/trunk.';
  } else if (mode==='plastic') {
    label.textContent='Repositories to include';
    help.textContent='Select the repositories to profile, or type their names below. Nothing is profiled until at least one is chosen.';
    if (manualLabel) manualLabel.textContent='Repository names';
    if (manualHelp) manualHelp.textContent='One repository name per line, as listed on the server.';
  } else if (mode!=='hosted') {
    label.textContent='Repositories to include';
    help.textContent='Leave all unchecked to analyse every repository found in the folder, or select the ones you want.';
    if (manualLabel) manualLabel.textContent='Manual repository list';
    if (manualHelp) manualHelp.textContent='';
  } else {
    label.textContent='Repositories to include';
    help.textContent='Organisation mode: leave all unchecked to include every repository in the org. Accessible-repo mode: select the repos you want, or use Select all.';
    if (manualLabel) manualLabel.textContent='Manual repository list';
    if (manualHelp) manualHelp.textContent='One owner/repo per line. Use this for repos granted by direct invite that do not appear in the organisation picker.';
  }
}
function chooseP4Source(){ const el=document.querySelector('#p4-tree-source'); const note=document.querySelector('#p4-local-note'); if (el && note) note.classList.toggle('hidden', el.value!=='local'); }
function choosePlasticSource(){ const el=document.querySelector('#plastic-tree-source'); const note=document.querySelector('#plastic-local-note'); if (el && note) note.classList.toggle('hidden', el.value!=='local'); }
function chooseSvnSource(){ const el=document.querySelector('#svn-tree-source'); const note=document.querySelector('#svn-local-note'); if (el && note) note.classList.toggle('hidden', el.value!=='local'); }
function choose(){ chooseP4Source(); choosePlasticSource(); chooseSvnSource(); const mode=document.querySelector('input[name=mode]:checked').value; Object.entries(forms).forEach(([k,e])=>e.classList.toggle('hidden', k!==mode)); choosePlatform(); chooseLlm(); updateRepoPickerCopy(); const manual=document.querySelector('#manual-repos-wrap'); manual.open=(mode==='p4' || mode==='plastic' || mode==='svn') || !!document.querySelector('#manual-repos').value.trim(); updateGuide(); }
function choosePlatform(){
  const mode=document.querySelector('input[name=mode]:checked').value;
  const platform=document.querySelector('#hosted-platform').value;
  document.querySelector('#github-fields').classList.toggle('hidden', platform!=='github');
  document.querySelector('#gitlab-fields').classList.toggle('hidden', platform!=='gitlab');
  document.querySelector('#bitbucket-fields').classList.toggle('hidden', platform!=='bitbucket');
  document.querySelector('#manual-repos-wrap').classList.toggle('hidden', mode!=='hosted' && mode!=='p4' && mode!=='plastic' && mode!=='svn');
  if (mode!=='hosted' && mode!=='p4' && mode!=='plastic' && mode!=='svn') document.querySelector('#repo-picker-wrap').classList.add('hidden');
  updateRepoPickerCopy();
  document.querySelectorAll('#platform-cards .seg-card').forEach(card=>card.setAttribute('aria-checked', card.dataset.platform===platform ? 'true' : 'false'));
  renderOrgList();
  updateGuide();
}
function chooseLlm(){ const enabled=document.querySelector('#llm-enabled').checked; const offline=document.querySelector('input[name=mode]:checked').value!=='hosted'; document.querySelector('#llm-fields').classList.toggle('hidden', !enabled); document.querySelector('#offline-llm-warning').classList.toggle('hidden', !(enabled && offline)); }
function getSelectedRepos(){ return [...document.querySelectorAll('input[name="selected_repos"]:checked')].map(el=>el.value); }
function getManualRepos(){
  const el=document.querySelector('#manual-repos');
  if (!el) return [];
  return el.value.split(/\\n+/).map(s=>s.trim()).filter(Boolean);
}
function rememberRepoChecks(){ savedRepoChecks=new Set(getSelectedRepos()); }
function setButtonLoading(button, loading, idleText, loadingText){
  if (!button) return;
  if (!button.dataset.idleText) button.dataset.idleText=idleText||button.textContent;
  button.disabled=loading;
  button.textContent=loading ? (loadingText||'Loading…') : button.dataset.idleText;
  button.classList.toggle('is-loading', loading);
}
function setRepoPickerControlsEnabled(enabled){
  document.querySelector('#select-all-repos').disabled=!enabled;
  document.querySelector('#clear-repos').disabled=!enabled;
  document.querySelector('#repo-search').disabled=!enabled;
}
function applyRepoSearch(){
  const terms=document.querySelector('#repo-search').value.toLowerCase().split(' ').filter(Boolean);
  const opts=[...document.querySelectorAll('#repo-picker .repo-option')];
  let shown=0;
  opts.forEach(o=>{
    const t=o.textContent.toLowerCase();
    const hit=terms.every(w=>t.includes(w));
    o.classList.toggle('hidden', !hit);
    if (hit) shown++;
  });
  const count=document.querySelector('#repo-search-count');
  count.textContent=opts.length ? (terms.length ? shown+' of '+opts.length+' shown' : '') : '';
  const picker=document.querySelector('#repo-picker');
  let none=picker.querySelector('.picker-nomatch');
  if (opts.length && !shown) {
    if (!none) { none=document.createElement('p'); none.className='picker-empty picker-nomatch'; none.textContent='No repositories match this search.'; picker.appendChild(none); }
  } else if (none) none.remove();
}
function visibleRepoBoxes(){ return [...document.querySelectorAll('#repo-picker .repo-option:not(.hidden) input[name="selected_repos"]')]; }
function showRepoPickerLoading(message){
  const wrap=document.querySelector('#repo-picker-wrap');
  const picker=document.querySelector('#repo-picker');
  picker.innerHTML='<p class="picker-loading">'+(message||'Loading repositories…')+'</p>';
  wrap.classList.remove('hidden');
  setRepoPickerControlsEnabled(false);
}
function renderRepoPicker(items, emptyMessage){
  const wrap=document.querySelector('#repo-picker-wrap');
  const picker=document.querySelector('#repo-picker');
  setRepoPickerControlsEnabled(true);
  if (!items.length) {
    picker.innerHTML='<p class="picker-empty">'+(emptyMessage||'No repositories found.')+'</p>';
    wrap.classList.remove('hidden');
    return;
  }
  picker.innerHTML='';
  items.forEach(item=>{
    const label=document.createElement('label');
    label.className='repo-option';
    const box=document.createElement('input');
    box.type='checkbox';
    box.name='selected_repos';
    box.value=item.id;
    if (savedRepoChecks.has(item.id)) box.checked=true;
    const text=document.createElement('span');
    text.textContent=item.name;
    if (item.archived) { const tag=document.createElement('span'); tag.className='pill'; tag.textContent='archived'; text.appendChild(tag); }
    label.appendChild(box); label.appendChild(text); picker.appendChild(label);
  });
  document.querySelector('#repo-search').value='';
  applyRepoSearch();
  wrap.classList.remove('hidden');
  updateGuide();
}
async function postDiscover(path, extra){
  const body=new URLSearchParams({csrf_token:'__CSRF_TOKEN__', ...extra});
  const response=await fetch(path, {method:'POST', headers:{'Content-Type':'application/x-www-form-urlencoded'}, body});
  const payload=await response.json().catch(async()=>({error:await response.text()}));
  if (!response.ok) throw new Error(payload.error||'Discovery failed.');
  return payload;
}
function fillSelect(select, items, placeholder){
  select.innerHTML='';
  const blank=document.createElement('option');
  blank.value=''; blank.textContent=placeholder; select.appendChild(blank);
  items.forEach(item=>{ const opt=document.createElement('option'); opt.value=item.id; opt.textContent=item.name; select.appendChild(opt); });
}
async function loadHgRepos(){
  showFormError('');
  const button=document.querySelector('#load-hg-repos');
  setButtonLoading(button, true, 'Load repositories');
  showRepoPickerLoading('Searching Mercurial folders…');
  try {
    const payload=await postDiscover('/discover/local', {vcs:'hg'});
    rememberRepoChecks();
    renderRepoPicker(payload.items, 'No Mercurial repositories found in the mounted hg folder.');
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    showFormError(error.message);
  } finally {
    setButtonLoading(button, false);
    updateGuide();
  }
}
async function loadP4Paths(){
  showFormError('');
  const button=document.querySelector('#load-p4-paths');
  setButtonLoading(button, true, 'Load depots');
  showRepoPickerLoading('Reading depots from the Perforce server…');
  try {
    const val=n=>(document.querySelector('[name='+n+']')?.value||'').trim();
    const payload=await postDiscover('/discover/p4', {p4_port:val('p4_port'), p4_user:val('p4_user'), p4_password:val('p4_password'), p4_fingerprint:val('p4_fingerprint')});
    rememberRepoChecks();
    renderRepoPicker(payload.items, 'No depots visible to this user.');
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    showFormError(error.message);
  } finally {
    setButtonLoading(button, false);
    updateGuide();
  }
}
async function loadSvnPaths(){
  showFormError('');
  const button=document.querySelector('#load-svn-paths');
  setButtonLoading(button, true, 'Load folders');
  showRepoPickerLoading('Reading folders from the repository…');
  try {
    const val=n=>(document.querySelector('[name='+n+']')?.value||'').trim();
    const payload=await postDiscover('/discover/svn', {svn_url:val('svn_url'), svn_user:val('svn_user'), svn_password:val('svn_password')});
    rememberRepoChecks();
    renderRepoPicker(payload.items, 'No sub-folders under this URL; it will be profiled as it is.');
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    showFormError(error.message);
  } finally {
    setButtonLoading(button, false);
    updateGuide();
  }
}
async function loadPlasticRepos(){
  showFormError('');
  const button=document.querySelector('#load-plastic-repos');
  setButtonLoading(button, true, 'Load repositories');
  showRepoPickerLoading('Reading repositories from the Plastic server…');
  try {
    const val=n=>(document.querySelector('[name='+n+']')?.value||'').trim();
    const payload=await postDiscover('/discover/plastic', {plastic_server:val('plastic_server'), plastic_user:val('plastic_user'), plastic_password:val('plastic_password')});
    rememberRepoChecks();
    renderRepoPicker(payload.items, 'No repositories visible to this user.');
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    showFormError(error.message);
  } finally {
    setButtonLoading(button, false);
    updateGuide();
  }
}
async function loadHostedOrgs(){
  showFormError('');
  const platform=document.querySelector('#hosted-platform').value;
  const button=document.querySelector(platform==='github' ? '#check-github-token' : '#check-gitlab-token');
  const noun=platform==='github' ? 'organisation' : 'group';
  const extra={
    hosted_platform:platform,
    tokens_file:DEFAULT_TOKENS_FILE,
    github_token:document.querySelector('[name=github_token]')?.value||'',
    gitlab_token:document.querySelector('[name=gitlab_token]')?.value||'',
    github_token_name:document.querySelector('[name=github_token_name]').value,
    gitlab_token_name:document.querySelector('[name=gitlab_token_name]').value,
    gitlab_host:document.querySelector('[name=gitlab_host]')?.value||'',
  };
  setButtonLoading(button, true, 'Check token', 'Checking…');
  setCheckStatus(platform, '', '');
  try {
    const payload=await postDiscover('/discover/orgs', extra);
    if (platform==='github') fillSelect(document.querySelector('#github-org-select'), payload.items, 'Choose an organisation');
    else fillSelect(document.querySelector('#gitlab-group-select'), payload.items, 'Choose a group');
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    connected[platform]=true; accessibleMode[platform]=!!document.querySelector('#'+platform+'-accessible')?.checked;
    const count=payload.items.length;
    setCheckStatus(platform, 'ok', count
      ? '✓ Token works. '+count+' '+noun+(count===1 ? '' : 's')+' found: choose one below.'
      : '✓ Token works, but it belongs to no '+noun+'. Choose “Everything this token can access” below.');
    noteFileSource(platform);
  } catch (error) { resetDiscoveryResults(); setCheckStatus(platform, 'bad', error.message); showFormError(error.message); toast(error.message, 'error', 'Check failed'); }
  finally { setButtonLoading(button, false); renderOrgList(); updateGuide(); }
}
async function loadHostedRepos(){
  showFormError('');
  const platform=document.querySelector('#hosted-platform').value;
  const extra={
    hosted_platform:platform,
    tokens_file:DEFAULT_TOKENS_FILE,
    github_token:document.querySelector('[name=github_token]')?.value||'',
    gitlab_token:document.querySelector('[name=gitlab_token]')?.value||'',
    github_token_name:document.querySelector('[name=github_token_name]').value,
    gitlab_token_name:document.querySelector('[name=gitlab_token_name]').value,
    gitlab_host:document.querySelector('[name=gitlab_host]')?.value||'',
    bitbucket_token:document.querySelector('[name=bitbucket_token]')?.value||'',
    bitbucket_email:document.querySelector('[name=bitbucket_email]')?.value||'',
    bitbucket_token_name:document.querySelector('[name=bitbucket_token_name]').value,
    bitbucket_email_name:document.querySelector('[name=bitbucket_email_name]').value,
  };
  if (platform==='github') {
    extra.github_org=document.querySelector('#github-org-select').value;
    if (!extra.github_org) return;
  } else if (platform==='bitbucket') {
    extra.bitbucket_workspace=document.querySelector('#bitbucket-workspace').value.trim();
    if (!extra.bitbucket_workspace) { showFormError('Enter a Bitbucket workspace slug first.'); return; }
  } else {
    extra.gitlab_group=document.querySelector('#gitlab-group-select').value;
    if (!extra.gitlab_group) return;
  }
  showRepoPickerLoading('Loading repositories…');
  const bitbucketButton=platform==='bitbucket' ? document.querySelector('#load-bitbucket-repos') : null;
  setButtonLoading(bitbucketButton, true, 'Load repositories');
  if (platform==='bitbucket') setCheckStatus('bitbucket', '', '');
  try {
    const payload=await postDiscover('/discover/repos', extra);
    if (platform==='bitbucket') { connected.bitbucket=true; setCheckStatus('bitbucket', 'ok', '✓ '+payload.items.length+' repositor'+(payload.items.length===1 ? 'y' : 'ies')+' found.'); }
    rememberRepoChecks();
    renderRepoPicker(payload.items, platform==='gitlab' ? 'No projects found in this group.' : (platform==='bitbucket' ? 'No repositories found in this workspace.' : 'No repositories found for this selection.'));
    noteFileSource(platform);
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    if (platform==='bitbucket') setCheckStatus('bitbucket', 'bad', error.message);
    showFormError(error.message);
    toast(error.message, 'error', 'Load failed');
  } finally {
    setButtonLoading(bitbucketButton, false);
    updateGuide();
  }
}
async function loadAccessibleGithubRepos(){
  showFormError('');
  const extra={
    hosted_platform:'github',
    tokens_file:DEFAULT_TOKENS_FILE,
    github_token:document.querySelector('[name=github_token]')?.value||'',
    github_token_name:document.querySelector('[name=github_token_name]').value,
  };
  showRepoPickerLoading('Loading every repository this token can access…');
  try {
    const payload=await postDiscover('/discover/accessible-repos', extra);
    rememberRepoChecks();
    renderRepoPicker(
      payload.items,
      'No accessible repositories found for this token (owner, collaborator, or org member).'
    );
    noteFileSource('github');
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    showFormError(error.message);
    toast(error.message, 'error', 'Load failed');
  } finally {
    updateGuide();
  }
}
async function loadAccessibleGitlabProjects(){
  showFormError('');
  const extra={
    hosted_platform:'gitlab',
    tokens_file:DEFAULT_TOKENS_FILE,
    gitlab_token:document.querySelector('[name=gitlab_token]')?.value||'',
    gitlab_token_name:document.querySelector('[name=gitlab_token_name]').value,
    gitlab_host:document.querySelector('[name=gitlab_host]')?.value||'',
  };
  showRepoPickerLoading('Loading every GitLab project this token can access…');
  try {
    const payload=await postDiscover('/discover/accessible-repos', extra);
    rememberRepoChecks();
    renderRepoPicker(
      payload.items,
      'No accessible GitLab projects found for this token (membership).'
    );
    noteFileSource('gitlab');
  } catch (error) {
    document.querySelector('#repo-picker-wrap').classList.add('hidden');
    showFormError(error.message);
    toast(error.message, 'error', 'Load failed');
  } finally {
    updateGuide();
  }
}
function clearInvalid(){ document.querySelectorAll('.invalid').forEach(el=>el.classList.remove('invalid')); }
function markInvalid(name){ const el=document.querySelector('[name="'+name+'"],#'+name); if (!el) return; el.classList.add('invalid'); const fold=el.closest('details'); if (fold) fold.open=true; }
function validateForm(){
  clearInvalid();
  const data=readFormSettings();
  const errors=[];
  const isResume=!!(data.resume_run_dir||'').trim();
  if (data.mode==='svn' && !isResume) {
    if (!data.svn_url.trim() && !getManualRepos().length) errors.push(['svn-url','Enter the repository URL.']);
  }
  if (data.mode==='plastic' && !isResume) {
    if (!data.plastic_server.trim()) errors.push(['plastic-server','Enter the Plastic server (host:port or org@cloud).']);
    if (!getSelectedRepos().length && !getManualRepos().length) errors.push(['manual-repos','Load repositories and select some, or type repository names.']);
  }
  if (data.mode==='p4' && !isResume) {
    if (!data.p4_port.trim()) errors.push(['p4-port','Enter the Perforce server (P4PORT).']);
    if (!data.p4_user.trim()) errors.push(['p4-user','Enter the Perforce user name.']);
    if (!getSelectedRepos().length && !getManualRepos().length) errors.push(['manual-repos','Load depots and select paths, or paste depot paths such as //depot/project.']);
  }
  if (data.mode==='hosted') {
    if (data.hosted_platform==='github') {
      const ghToken=(document.querySelector('[name=github_token]')?.value||'').trim();
      if (!ghToken && !data.github_token_name.trim()) errors.push(['github_token','Paste a GitHub token, or enter the token key from your file.']);
      const hasOrg=!!data.github_org.trim();
      const hasSelected=getSelectedRepos().length>0;
      const hasManual=getManualRepos().length>0;
      const hasAccessible=!!data.github_accessible;
      if (!isResume && !hasOrg && !hasSelected && !hasManual && !hasAccessible) {
        errors.push(['org-list','Choose an organisation, or choose “Everything this token can access” and tick repositories (or “Analyse every accessible repository”), or type a manual list.']);
      }
    } else if (data.hosted_platform==='bitbucket') {
      const bbToken=(document.querySelector('[name=bitbucket_token]')?.value||'').trim();
      if (!bbToken && !data.bitbucket_token_name.trim()) errors.push(['bitbucket_token','Paste a Bitbucket token, or enter the token key from your file.']);
      const hasWorkspace=!!data.bitbucket_workspace.trim();
      const hasSelected=getSelectedRepos().length>0;
      const hasManual=getManualRepos().length>0;
      if (!isResume && !hasWorkspace && !hasSelected && !hasManual) {
        errors.push(['bitbucket-workspace','Enter a workspace slug, or paste workspace/repo paths in the manual list.']);
      }
    } else {
      const glToken=(document.querySelector('[name=gitlab_token]')?.value||'').trim();
      if (!glToken && !data.gitlab_token_name.trim()) errors.push(['gitlab_token','Paste a GitLab token, or enter the token key from your file.']);
      if (data.gitlab_host.trim() && !/^https?:\\/\\//i.test(data.gitlab_host.trim())) {
        errors.push(['gitlab-host','GitLab host must be a full URL, for example https://gitlab.example.com']);
      }
      const hasGroup=!!data.gitlab_group.trim();
      const hasSelected=getSelectedRepos().length>0;
      const hasManual=getManualRepos().length>0;
      const hasAccessible=!!data.gitlab_accessible;
      if (!isResume && !hasGroup && !hasSelected && !hasManual && !hasAccessible) {
        errors.push(['org-list','Choose a group, or choose “Everything this token can access” and tick projects (or “Analyse every accessible project”), or type a manual list.']);
      }
    }
  }
  if (data.llm_enabled && !document.querySelector('[name=openai_key]').value.trim()) errors.push(['openai_key','Enter an OpenAI API key to enable LLM analysis.']);
  if (!errors.length) return true;
  showFormError(errors[0][1]);
  errors.forEach(([name])=>markInvalid(name));
  document.querySelector('[name="'+errors[0][0]+'"],#'+errors[0][0])?.scrollIntoView({behavior:'smooth', block:'center'});
  return false;
}
function readFormSettings(){
  const form=document.querySelector('#extract-form');
  const data=new FormData(form);
  return {
    mode:data.get('mode')||'hosted',
    svn_url:data.get('svn_url')||'',
    svn_user:data.get('svn_user')||'',
    svn_tree_source:data.get('svn_tree_source')||'export',
    plastic_server:data.get('plastic_server')||'',
    plastic_user:data.get('plastic_user')||'',
    plastic_tree_source:data.get('plastic_tree_source')||'download',
    p4_port:data.get('p4_port')||'',
    p4_user:data.get('p4_user')||'',
    p4_tree_source:data.get('p4_tree_source')||'download',
    hosted_platform:data.get('hosted_platform')||'github',
    github_org:data.get('github_org')||'',
    github_token_name:data.get('github_token_name')||'data-lh2-github-token',
    gitlab_host:data.get('gitlab_host')||'',
    gitlab_group:data.get('gitlab_group')||'',
    gitlab_token_name:data.get('gitlab_token_name')||'gitlab_token',
    bitbucket_workspace:data.get('bitbucket_workspace')||'',
    bitbucket_token_name:data.get('bitbucket_token_name')||'bitbucket_token',
    bitbucket_email_name:data.get('bitbucket_email_name')||'',
    workers:data.get('workers')||'4',
    resume_run_dir:data.get('resume_run_dir')||'',
    llm_enabled:!!data.get('llm_enabled'),
    github_accessible:!!data.get('github_accessible'),
    gitlab_accessible:!!data.get('gitlab_accessible'),
    selected_repos:getSelectedRepos().join('\\n'),
    manual_repos:getManualRepos().join('\\n'),
  };
}
function restoreFormSettings(settings){
  if (!settings) return;
  const modeInput=document.querySelector('input[name=mode][value="'+(settings.mode!=='offline'&&settings.mode||'hosted')+'"]');
  if (modeInput) modeInput.checked=true;
  const setValue=(name,value)=>{ const el=document.querySelector('[name="'+name+'"]'); if (el && value!=null) el.value=value; };
  setValue('svn_url', settings.svn_url||'');
  setValue('svn_user', settings.svn_user||'');
  setValue('svn_tree_source', settings.svn_tree_source||'export');
  setValue('plastic_server', settings.plastic_server||'');
  setValue('plastic_user', settings.plastic_user||'');
  setValue('plastic_tree_source', settings.plastic_tree_source||'download');
  setValue('p4_port', settings.p4_port||'');
  setValue('p4_user', settings.p4_user||'');
  setValue('p4_tree_source', settings.p4_tree_source||'download');
  setValue('hosted_platform', settings.hosted_platform||'github');
  setValue('github_org', settings.github_org||'');
  setValue('github_token_name', settings.github_token_name||'data-lh2-github-token');
  setValue('gitlab_host', settings.gitlab_host||'');
  setValue('gitlab_group', settings.gitlab_group||'');
  setValue('gitlab_token_name', settings.gitlab_token_name||'gitlab_token');
  setValue('bitbucket_workspace', settings.bitbucket_workspace||'');
  setValue('bitbucket_token_name', settings.bitbucket_token_name||'bitbucket_token');
  setValue('bitbucket_email_name', settings.bitbucket_email_name!=null ? settings.bitbucket_email_name : 'bitbucket_email');
  setValue('workers', settings.workers||'4');
  setValue('manual_repos', settings.manual_repos||'');
  document.querySelector('#llm-enabled').checked=!!settings.llm_enabled;
  const accessible=document.querySelector('#github-accessible');
  if (accessible) accessible.checked=!!settings.github_accessible;
  const gitlabAccessible=document.querySelector('#gitlab-accessible');
  if (gitlabAccessible) gitlabAccessible.checked=!!settings.gitlab_accessible;
  accessibleMode.github=!!settings.github_accessible; accessibleMode.gitlab=!!settings.gitlab_accessible;
  savedRepoChecks=new Set((settings.selected_repos||'').split(/\\n+/).filter(Boolean));
  choose();
  if (settings.resume_run_dir) {
    const resumeSelect=document.querySelector('#resume-run-dir');
    if (resumeSelect && ![...resumeSelect.options].some(o=>o.value===settings.resume_run_dir)) {
      const opt=document.createElement('option');
      opt.value=settings.resume_run_dir;
      opt.textContent=settings.resume_run_dir.split('/').pop()+' (saved)';
      resumeSelect.appendChild(opt);
    }
    setValue('resume_run_dir', settings.resume_run_dir);
  }
}
async function loadResumableRuns(){
  const select=document.querySelector('#resume-run-dir');
  if (!select) return;
  const current=select.value;
  try {
    const payload=await fetch('/resumable').then(r=>r.json());
    const runs=payload.runs||[];
    select.innerHTML='<option value="">Start a new run</option>';
    runs.forEach(run=>{
      const opt=document.createElement('option');
      opt.value=run.run_dir;
      opt.textContent=run.name+' · ok '+run.ok+' · failed '+run.failed+' · pending '+run.pending;
      select.appendChild(opt);
    });
    if (current && [...select.options].some(o=>o.value===current)) select.value=current;
  } catch (_) {}
}
function persistFormSettings(settings){ try { localStorage.setItem(FORM_STORAGE_KEY, JSON.stringify(settings)); } catch (_) {} }
function loadStoredFormSettings(){ try { const raw=localStorage.getItem(FORM_STORAGE_KEY); return raw ? JSON.parse(raw) : null; } catch (_) { return null; } }
function showFormError(message){ const el=document.querySelector('#form-error'); if (!message) { el.textContent=''; el.classList.add('hidden'); return; } el.textContent=message; el.classList.remove('hidden'); }
function toast(message, type, title){
  const tray=document.querySelector('#toast-tray'); if(!tray) return;
  const el=document.createElement('div'); el.className='toast '+(type||'info');
  if(title){ const t=document.createElement('div'); t.className='tt'; t.textContent=title; el.appendChild(t); }
  const b=document.createElement('div'); b.textContent=message||''; el.appendChild(b);
  tray.appendChild(el);
  requestAnimationFrame(()=>el.classList.add('show'));
  const kill=()=>{ el.classList.remove('show'); setTimeout(()=>el.remove(),200); };
  el.addEventListener('click', kill);
  setTimeout(kill, type==='error' ? 7000 : 4500);
}
function tokenInField(platform){
  const name = platform==='gitlab' ? 'gitlab_token' : (platform==='bitbucket' ? 'bitbucket_token' : 'github_token');
  return (document.querySelector('[name='+name+']')?.value||'').trim();
}
// Validate token format and provide real-time feedback to user
function validateTokenFormat(platform){
  const token = tokenInField(platform);
  const feedbackId = platform === 'gitlab' ? 'gitlab-token-feedback' : 'github-token-feedback';
  const feedbackEl = document.getElementById(feedbackId);

  if (!token) {
    if (feedbackEl) feedbackEl.innerHTML = '<span class="info-text">Paste a token here, or leave blank to use the token file below</span>';
    return;
  }

  // GitHub token validation
  if (platform === 'github') {
    const isValid = /^(ghp_|github_pat_)[a-zA-Z0-9_]{36,255}$/.test(token);
    if (isValid) {
      if (feedbackEl) feedbackEl.innerHTML = '<span class="success-text">✓ Token format looks valid</span>';
    } else {
      if (feedbackEl) feedbackEl.innerHTML = '<span class="warning-text">⚠ Token format invalid. GitHub tokens should start with ghp_ or github_pat_</span>';
    }
  }
  // GitLab token validation
  else if (platform === 'gitlab') {
    const isValid = /^glpat-[a-zA-Z0-9_-]{20,}$/.test(token);
    if (isValid) {
      if (feedbackEl) feedbackEl.innerHTML = '<span class="success-text">✓ Token format looks valid</span>';
    } else {
      if (feedbackEl) feedbackEl.innerHTML = '<span class="warning-text">⚠ Token format invalid. GitLab tokens should start with glpat-</span>';
    }
  }
}
// Clears any previously loaded orgs/groups + the repo picker so a result from an
// old token can never linger after the token changes or a fresh load fails.
function resetDiscoveryResults(){
  const gh=document.querySelector('#github-org-select'); if(gh) fillSelect(gh, [], 'Choose an organisation');
  const gl=document.querySelector('#gitlab-group-select'); if(gl) fillSelect(gl, [], 'Choose a group');
  const wrap=document.querySelector('#repo-picker-wrap'); if(wrap) wrap.classList.add('hidden');
  const picker=document.querySelector('#repo-picker'); if(picker) picker.innerHTML='<p class="picker-empty">Load repositories to choose which ones to include.</p>';
  ['github','gitlab','bitbucket'].forEach(p=>{ connected[p]=false; setCheckStatus(p, '', ''); });
  renderOrgList(); updateGuide();
}
// After a successful hosted load/run, tell the user when the file credential was used.
function noteFileSource(platform){
  if(!tokenInField(platform)) toast('Using the token from your tokens file.', 'info', 'File credential');
}
document.querySelectorAll('input[name=mode]').forEach(e=>e.addEventListener('change',choose));
document.querySelector('#hosted-platform').addEventListener('change',choosePlatform);
document.querySelector('#llm-enabled').addEventListener('change',chooseLlm);
document.querySelector('#load-hg-repos').addEventListener('click', loadHgRepos);
document.querySelector('#load-p4-paths').addEventListener('click', loadP4Paths);
document.querySelector('#load-plastic-repos').addEventListener('click', loadPlasticRepos);
document.querySelector('#load-svn-paths').addEventListener('click', loadSvnPaths);
document.querySelector('#svn-tree-source').addEventListener('change', chooseSvnSource);
document.querySelector('#plastic-tree-source').addEventListener('change', choosePlasticSource);
document.querySelector('#p4-tree-source').addEventListener('change', chooseP4Source);
document.querySelector('#check-github-token').addEventListener('click', loadHostedOrgs);
document.querySelector('#check-gitlab-token').addEventListener('click', loadHostedOrgs);
document.querySelector('#load-bitbucket-repos').addEventListener('click', loadHostedRepos);
document.querySelectorAll('#platform-cards .seg-card').forEach(card=>card.addEventListener('click', ()=>{
  const select=document.querySelector('#hosted-platform');
  if (select.value===card.dataset.platform) return;
  select.value=card.dataset.platform;
  select.dispatchEvent(new Event('change', {bubbles:true}));
}));
// Enter in a credential box runs the check beside it instead of starting the analysis.
[['github_token', loadHostedOrgs], ['gitlab_token', loadHostedOrgs], ['gitlab_host', loadHostedOrgs], ['bitbucket_workspace', loadHostedRepos]].forEach(([name, run])=>{
  document.querySelector('[name='+name+']').addEventListener('keydown', e=>{ if (e.key==='Enter') { e.preventDefault(); run(); } });
});
document.querySelector('#github-org-select').addEventListener('change', loadHostedRepos);
document.querySelector('#gitlab-group-select').addEventListener('change', loadHostedRepos);
document.querySelector('#select-all-repos').addEventListener('click', ()=>{ visibleRepoBoxes().forEach(el=>el.checked=true); updateGuide(); });
document.querySelector('#clear-repos').addEventListener('click', ()=>{ visibleRepoBoxes().forEach(el=>el.checked=false); updateGuide(); });
document.querySelector('#repo-search').addEventListener('input', applyRepoSearch);
document.querySelector('#repo-search').addEventListener('keydown', e=>{ if (e.key==='Enter') { e.preventDefault(); applyRepoSearch(); } });
document.querySelector('#refresh-resumable').addEventListener('click', loadResumableRuns);
// Editing a token invalidates any orgs/repos loaded with the previous one.
// Also provide real-time token format validation feedback.
['github_token','gitlab_token','bitbucket_token'].forEach(function(n){
  const el=document.querySelector('[name='+n+']');
  if(el) {
    el.addEventListener('input', resetDiscoveryResults);
    // Add token format validation feedback
    el.addEventListener('input', ()=>{
      if (n === 'bitbucket_token') return;
      const platform = n === 'github_token' ? 'github' : 'gitlab';
      validateTokenFormat(platform);
    });
  }
});
document.querySelector('#extract-form').addEventListener('input', ()=>{ persistFormSettings(readFormSettings()); clearInvalid(); updateGuide(); });
document.querySelector('#extract-form').addEventListener('change', ()=>{ persistFormSettings(readFormSettings()); updateGuide(); });
document.querySelector('#extract-form').addEventListener('submit', async (event)=>{
  event.preventDefault();
  showFormError('');
  if (!validateForm()) return;
  // Client-side double-submit guard: block a second request while one is in
  // flight (complements the server's atomic run-slot claim).
  if (window.startInFlight) return;
  window.startInFlight=true;
  const startBtn=document.querySelector('#start'); if (startBtn) startBtn.disabled=true;
  const form=event.target;
  const body=new URLSearchParams(new FormData(form));
  try {
    const response=await fetch('/start', {method:'POST', headers:{'Content-Type':'application/x-www-form-urlencoded'}, body});
    const text=await response.text();
    if (!response.ok) { showFormError(text || 'Unable to start analysis.'); toast(text || 'Unable to start analysis.', 'error', 'Could not start'); if (startBtn) startBtn.disabled=false; return; }
    persistFormSettings(readFormSettings());
    window.loadedSummary=false;
    const startedMode=document.querySelector('input[name=mode]:checked')?.value;
    if (startedMode==='hosted') noteFileSource(document.querySelector('#hosted-platform')?.value);
    document.querySelector('#step-analysis').scrollIntoView({behavior:'smooth', block:'start'});
  } catch (err) {
    showFormError('Unable to start analysis.'); toast(String(err&&err.message||err), 'error', 'Could not start');
    if (startBtn) startBtn.disabled=false;
  } finally {
    window.startInFlight=false;
  }
});
async function refresh(){
  const data=await fetch('/status').then(r=>r.json());
  if (data.form_settings && !window.formRestoredFromServer) {
    restoreFormSettings(data.form_settings);
    persistFormSettings(data.form_settings);
    window.formRestoredFromServer=true;
  }
  let label;
  const isDone = !data.running && (data.phase==='completed' || data.phase==='failed' || data.returncode===0 || data.returncode===2);
  if (data.running) {
    label='Analysis running…';
  } else if (isDone && data.repos_ok!=null) {
    const ok=data.repos_ok, failed=data.repos_failed||0;
    const s = ok===1 ? '' : 's';
    label = failed>0
      ? ('Completed — '+ok+' successful run'+s+', '+failed+' failed')
      : ('Completed — '+ok+' successful run'+s);
  } else if (data.phase==='completed' || data.returncode===0 || data.returncode===2) {
    label='Completed';
  } else if (data.returncode===null && data.phase!=='failed') {
    label='Ready';
  } else {
    label='Finished with errors';
  }
  let statusClass;
  if (data.running || (data.returncode===null && data.phase!=='failed')) {
    statusClass='';  // running or idle
  } else {
    const ok=data.repos_ok||0, failed=data.repos_failed||0;
    const totalFailure = data.phase==='failed'
      || (data.returncode!=null && data.returncode!==0 && data.returncode!==2)
      || (ok===0 && failed>0);
    statusClass = totalFailure ? 'bad' : (failed>0 ? '' : 'good');  // green all-ok, neutral partial, red total fail
  }
  const status=document.querySelector('#status'); status.textContent=label; status.className='status '+statusClass;
  const meta=document.querySelector('#run-meta');
  const metaParts=[];
  if (data.started_at) metaParts.push('Started: '+new Date(data.started_at).toLocaleString());
  if (data.finished_at) metaParts.push('Finished: '+new Date(data.finished_at).toLocaleString());
  if (data.repos_ok!=null) metaParts.push('Repos OK: '+data.repos_ok);
  if (data.repos_failed!=null && data.repos_failed>0) metaParts.push('Repos failed: '+data.repos_failed);
  if (metaParts.length) { meta.textContent=metaParts.join(' · '); meta.classList.remove('hidden'); }
  else { meta.textContent=''; meta.classList.add('hidden'); }
  const progress=data.progress||{};
  const progressWrap=document.querySelector('#progress-wrap');
  const progressBar=document.querySelector('#progress-bar');
  const progressLabel=document.querySelector('#progress-label');
  const showProgress=(data.running || data.phase==='completed' || data.phase==='failed') && progress.total>0;
  progressWrap.classList.toggle('hidden', !showProgress);
  progressLabel.classList.toggle('hidden', !showProgress);
  if (showProgress) {
    progressBar.style.width=(progress.percent||0)+'%';
    const current=progress.current ? ' · current: '+progress.current : '';
    const classes=progress.error_classes && Object.keys(progress.error_classes).length
      ? ' · errors: '+Object.entries(progress.error_classes).map(([k,v])=>k+'='+v).join(', ')
      : '';
    progressLabel.textContent=(progress.done||0)+' / '+progress.total+' repositories'+current+classes;
  }
  document.querySelector('#log').textContent=(data.log||[]).join('\\n') || 'No analysis has started.';
  document.querySelector('#start').disabled=data.running;
  window.runIsActive=!!data.running;
  window.runIsDone=!data.running && data.phase==='completed';
  const hasRun=data.running || data.phase==='completed' || data.phase==='failed' || !!(data.log&&data.log.length) || !!data.run_dir || !!data.summary_path;
  document.querySelector('#analysis-body').classList.toggle('hidden', !hasRun);
  document.querySelector('#analysis-empty').classList.toggle('hidden', hasRun);
  updateGuide();
  showFormError(data.last_error||'');
  const token='csrf_token=__CSRF_TOKEN__';
  const supportEnabled=data.phase==='failed' || data.phase==='completed' || !!(data.log&&data.log.length);
  const supportLink=document.querySelector('#download-support-logs');
  if (supportLink) {
    if (supportEnabled) {
      supportLink.href='/download/support-logs?'+token;
      supportLink.classList.remove('disabled');
    } else {
      supportLink.href='#';
      supportLink.classList.add('disabled');
    }
  }
  const liveLink=document.querySelector('#download-live-log');
  if (liveLink) {
    if (data.run_dir) {
      liveLink.href='/download/live-log?'+token;
      liveLink.classList.remove('disabled');
    } else {
      liveLink.href='#';
      liveLink.classList.add('disabled');
    }
  }
  const canDownloadPartial=!!(data.summary_path || data.run_dir);
  const partialSummary=document.querySelector('#download-partial-summary');
  if (partialSummary) {
    if (canDownloadPartial) {
      partialSummary.href='/download/summary?'+token;
      partialSummary.classList.remove('disabled');
      partialSummary.textContent=data.running ? 'Download partial summary' : 'Download summary';
    } else {
      partialSummary.href='#';
      partialSummary.classList.add('disabled');
    }
  }
  const partialZip=document.querySelector('#download-partial-zip');
  if (partialZip) {
    if (canDownloadPartial) {
      partialZip.href='/download/zip?'+token;
      partialZip.classList.remove('disabled');
      partialZip.textContent=data.running ? 'Download partial archive zip' : 'Download archive zip';
    } else {
      partialZip.href='#';
      partialZip.classList.add('disabled');
    }
  }
  const results=document.querySelector('#results');
  const showCompleted=data.phase==='completed' && data.summary_path;
  const showFailed=data.phase==='failed';
  const showPartial=data.running && !!data.summary_path;
  results.classList.toggle('hidden', !(showCompleted || showFailed || showPartial));
  const paths=document.querySelector('#artifact-paths');
  if (showCompleted || showPartial) {
    const parts=[];
    if (showPartial) parts.push('<strong>Partial results available</strong> — summary and archive update after each repository.');
    if (data.xlsx_path) parts.push('<strong>Summary (Excel):</strong> <code>'+data.xlsx_path+'</code>');
    else if (data.summary_path) parts.push('<strong>Summary (CSV):</strong> <code>'+data.summary_path+'</code>');
    if (data.zip_path) parts.push('<strong>Archive zip:</strong> <code>'+data.zip_path+'</code>');
    if (data.run_dir) parts.push('<strong>Run folder:</strong> <code>'+data.run_dir+'</code>');
    if (data.host_output_hint) parts.push('<strong>Host folder:</strong> <code>'+data.host_output_hint+'</code>');
    if (data.repos_failed>0) parts.push('Some repositories failed even after the automatic retry (not found, no permission, or still timing out). See <strong>failures.json</strong> in the support logs.');
    paths.innerHTML=parts.join('<br>');
    paths.classList.toggle('hidden', parts.length===0);
  } else if (data.phase==='failed') {
    paths.innerHTML='<strong>Run failed.</strong> Download support logs and send that zip for help.' + (data.run_dir ? '<br><strong>Run folder:</strong> <code>'+data.run_dir+'</code><br>You can resume from this folder after fixing the issue.' : '');
    paths.classList.remove('hidden');
  } else {
    paths.classList.add('hidden');
  }
  if (data.summary_path && data.phase==='completed' && window.loadedSummaryFor!==data.summary_path) {
    window.loadedSummaryFor=data.summary_path;
    const csv=await fetch('/summary').then(r=>r.json());
    const table=document.createElement('table');
    table.style.cssText='border-collapse:collapse;width:100%;font-size:12px;margin-top:12px';
    csv.rows.forEach((row,index)=>{ const tr=document.createElement('tr'); row.forEach(cell=>{ const td=document.createElement(index?'td':'th'); td.textContent=cell; td.style.cssText='padding:7px 10px;border:1px solid var(--line);text-align:left;vertical-align:top'; tr.appendChild(td); }); table.appendChild(tr); });
    const target=document.querySelector('#csv-preview'); target.textContent=''; target.appendChild(table);
  }
  if (!data.summary_path || data.phase!=='completed') window.loadedSummaryFor=null;
}
restoreFormSettings(loadStoredFormSettings());
choose();
loadResumableRuns().then(updateGuide);
setInterval(refresh,1200); refresh();
</script></main></body></html>""".replace("__CSRF_TOKEN__", CSRF_TOKEN).replace(
        "__DOCKER_NOTICE__", docker_notice
    ).replace("__DEFAULT_HG_REPOS_DIR__", escape(default_hg)).replace(
        "__DEFAULT_TOKENS_FILE__", escape(default_tokens)
    )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format: str, *_args: Any) -> None:
        """Avoid noisy HTTP request logging in the extractor terminal."""

    def respond(self, status: int, content_type: str, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def respond_file(
        self,
        file_path: Path,
        download_name: str,
        content_type: str,
        *,
        attachment: bool = True,
    ) -> None:
        with file_path.open("rb") as handle:
            payload = handle.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        disposition = "attachment" if attachment else "inline"
        self.send_header("Content-Disposition", f'{disposition}; filename="{download_name}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        query = parse_qs(urlparse(self.path).query)
        if path == "/logo.svg":
            if not LOGO_PATH.is_file():
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Logo unavailable.")
                return
            self.respond_file(LOGO_PATH, "LH2-DataLabs.svg", "image/svg+xml", attachment=False)
            return
        if path == "/status":
            with LOCK:
                safe_state = {
                    key: value
                    for key, value in STATE.items()
                    if key != "command"
                }
                run_dir_value = safe_state.get("run_dir")
                # Keep summary_path fresh while a run is writing incrementally.
                if run_dir_value:
                    live_summary = Path(str(run_dir_value)) / "summary.csv"
                    if live_summary.is_file():
                        safe_state["summary_path"] = str(live_summary)
                safe_state["progress"] = compute_progress(
                    safe_state.get("log") or [],
                    run_dir=str(run_dir_value) if run_dir_value else None,
                )
                if is_docker_mode():
                    safe_state["host_output_hint"] = os.environ.get(
                        "HOST_OUTPUT_HINT", "./outputs/raw-extracts"
                    )
            self.respond(HTTPStatus.OK, "application/json", json.dumps(safe_state))
            return
        if path == "/resumable":
            self.respond(
                HTTPStatus.OK,
                "application/json",
                json.dumps({"runs": find_resumable_runs()}),
            )
            return
        if path == "/download/summary":
            if not secrets.compare_digest(query.get("csrf_token", [""])[0], CSRF_TOKEN):
                self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
                return
            with LOCK:
                summary_value = STATE.get("xlsx_path") or STATE.get("summary_path")
                run_dir_value = STATE.get("run_dir")
            if not summary_value and run_dir_value:
                candidate = Path(str(run_dir_value)) / "summary.csv"
                if candidate.is_file():
                    summary_value = str(candidate)
            if not summary_value:
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "No summary is available yet.")
                return
            summary_path = Path(summary_value)
            if not summary_path.is_file() or not is_under_archive(summary_path):
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Summary file is unavailable.")
                return
            if summary_path.suffix.lower() == ".xlsx":
                self.respond_file(summary_path, "summary.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            else:
                self.respond_file(summary_path, "summary.csv", "text/csv; charset=utf-8")
            return
        if path == "/download/live-log":
            if not secrets.compare_digest(query.get("csrf_token", [""])[0], CSRF_TOKEN):
                self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
                return
            log_file = live_log_path()
            if log_file is None:
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "No run log is available yet.")
                return
            # the whole file as it is right now (the run keeps appending); a snapshot, not a stream
            self.respond_file(log_file, f"extract-live-{datetime.now(timezone.utc).strftime('%H%M%S')}.log",
                              "text/plain; charset=utf-8")
            return
        if path == "/download/support-logs":
            if not secrets.compare_digest(query.get("csrf_token", [""])[0], CSRF_TOKEN):
                self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
                return
            try:
                bundle_path = build_support_bundle()
            except Exception as exc:
                ui_log("Failed to build support bundle", exc=exc)
                self.respond(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "text/plain",
                    f"Unable to build support logs: {exc}",
                )
                return
            if not bundle_path.is_file():
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Support logs unavailable.")
                return
            self.respond_file(
                bundle_path,
                bundle_path.name,
                "application/zip",
            )
            return
        if path == "/download/zip":
            if not secrets.compare_digest(query.get("csrf_token", [""])[0], CSRF_TOKEN):
                self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
                return
            with LOCK:
                zip_value = STATE.get("zip_path")
                run_dir_value = STATE.get("run_dir")
                running = bool(STATE.get("running"))
            run_dir = Path(run_dir_value) if run_dir_value else None
            zip_path = Path(zip_value) if zip_value else (
                run_dir.with_suffix(".zip") if run_dir else None
            )
            # Serialize build+read so two concurrent clicks can't rebuild the same
            # path on top of each other, and no request reads a half-written zip.
            payload: bytes | None = None
            served_name = "archive.zip"
            with ZIP_LOCK:
                # Only (re)build when a run is live (partial download must reflect
                # current progress) or when no final zip exists yet. A finished run
                # already has its archive — reuse it instead of re-zipping GBs per click.
                need_build = running or not (zip_path and zip_path.is_file())
                if need_build and run_dir and run_dir.is_dir() and is_under_archive(run_dir):
                    try:
                        zip_path = zip_run_dir(run_dir)
                        set_state(zip_path=str(zip_path), run_dir=str(run_dir))
                    except Exception as exc:
                        ui_log("Failed to build archive zip", exc=exc)
                        self.respond(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            "text/plain",
                            f"Unable to build archive zip: {exc}",
                        )
                        return
                if zip_path and zip_path.is_file() and is_under_archive(zip_path):
                    served_name = zip_path.name
                    with zip_path.open("rb") as handle:
                        payload = handle.read()
            if payload is None:
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "text/plain",
                    "No archive zip is available yet.",
                )
                return
            # Send outside the lock so the network transfer doesn't block other builds.
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{served_name}"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/summary":
            with LOCK:
                summary_value = STATE.get("summary_path")
            if not summary_value:
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "text/plain",
                    "No completed summary is available.",
                )
                return
            summary_path = Path(summary_value)
            try:
                with summary_path.open(newline="", encoding="utf-8") as handle:
                    rows = list(reader(handle))
            except OSError:
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "text/plain",
                    "Summary file is unavailable.",
                )
                return
            self.respond(
                HTTPStatus.OK,
                "application/json",
                json.dumps({"rows": rows[:501], "truncated": len(rows) > 501}),
            )
            return
        self.respond(HTTPStatus.OK, "text/html", page())

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in {
            "/start",
            "/open-output",
            "/discover/local",
            "/discover/orgs",
            "/discover/repos",
            "/discover/accessible-repos",
            "/discover/p4",
            "/discover/plastic",
            "/discover/svn",
        }:
            self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Not found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Invalid form submission.")
            return
        if length <= 0 or length > 100_000:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Invalid form submission.")
            return
        fields = parse_qs(self.rfile.read(length).decode("utf-8"))
        submitted_token = fields.get("csrf_token", [""])[0]
        if not secrets.compare_digest(submitted_token, CSRF_TOKEN):
            self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Invalid request token.")
            return
        if path == "/open-output":
            with LOCK:
                output_value = STATE.get("run_dir") or STATE.get("output_dir")
            if not output_value:
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "application/json",
                    json.dumps({"opened": False, "message": "No completed output folder is available."}),
                )
                return
            output_dir = Path(output_value)
            if not output_dir.is_dir() or not is_under_archive(output_dir):
                self.respond(
                    HTTPStatus.NOT_FOUND,
                    "application/json",
                    json.dumps({"opened": False, "message": "Output folder is unavailable."}),
                )
                return
            result = open_output_folder(output_dir)
            self.respond(HTTPStatus.OK, "application/json", json.dumps(result))
            return
        if path == "/discover/local":
            vcs = "hg" if fields.get("vcs", [""])[0] == "hg" else "git"
            local_dir = default_hg_repos_dir() if vcs == "hg" else default_local_repos_dir()
            if not local_dir or not Path(local_dir).is_dir():
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps(
                        {
                            "error": (
                                "Mounted Mercurial folder not found. Put full clones in "
                                "./hg-repos (or the LOCAL_HG_REPOS_DIR path from .env)."
                                if vcs == "hg"
                                else "Mounted repos folder not found. Put full clones in "
                                "./repos (or the LOCAL_REPOS_DIR path from .env)."
                            )
                        }
                    ),
                )
                return
            try:
                targets = discover_local_repositories(Path(local_dir).resolve(), vcs)
                items = [
                    {"id": target.full_name, "name": target.full_name}
                    for target in targets
                ]
                ui_log(f"Discover local ok path={local_dir!r} count={len(items)}")
            except Exception as exc:
                ui_log(f"Discover local failed path={local_dir!r}", exc=exc)
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)[:500]}),
                )
                return
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        if path == "/discover/svn":
            try:
                base = svn_metrics.normalize_url(fields.get("svn_url", [""])[0])
            except ValueError as exc:
                self.respond(HTTPStatus.BAD_REQUEST, "application/json", json.dumps({"error": str(exc)}))
                return
            try:
                conn = svn_metrics.SvnConn(
                    user=fields.get("svn_user", [""])[0].strip(),
                    password=fields.get("svn_password", [""])[0],
                    trust_cert=os.environ.get("SVN_TRUST_SERVER_CERT", "") == "1",
                )
                svn_metrics.connect(conn, base)
                items = [{"id": f"{base}/{d}", "name": d} for d in svn_metrics.list_children(conn, base)]
                ui_log(f"Discover svn ok url={base!r} count={len(items)}")
            except Exception as exc:  # noqa: BLE001 - svn errors are already credential-free
                ui_log(f"Discover svn failed url={base!r}", exc=exc)
                self.respond(HTTPStatus.BAD_REQUEST, "application/json", json.dumps({"error": str(exc)[:500]}))
                return
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        if path == "/discover/plastic":
            server = fields.get("plastic_server", [""])[0].strip()
            if not server:
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": "Enter the Plastic server first."}),
                )
                return
            conn = None
            try:
                conn = plastic_metrics.PlasticConn(
                    server=server,
                    user=fields.get("plastic_user", [""])[0].strip(),
                    password=fields.get("plastic_password", [""])[0],
                )
                plastic_metrics.connect(conn)
                items = [{"id": n, "name": n} for n in plastic_metrics.list_repositories(conn)]
                ui_log(f"Discover plastic ok server={server!r} count={len(items)}")
            except Exception as exc:  # noqa: BLE001 - plastic errors are already credential-free
                ui_log(f"Discover plastic failed server={server!r}", exc=exc)
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)[:500]}),
                )
                return
            finally:
                if conn is not None:
                    plastic_metrics.close(conn)
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        if path == "/discover/p4":
            port = fields.get("p4_port", [""])[0].strip()
            user = fields.get("p4_user", [""])[0].strip()
            if not port or not user:
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": "Enter the Perforce server (P4PORT) and user first."}),
                )
                return
            try:
                conn = p4_metrics.P4Conn(
                    port=port, user=user, password=fields.get("p4_password", [""])[0]
                )
                p4_metrics.connect(conn, fingerprint=fields.get("p4_fingerprint", [""])[0].strip())
                items: list[dict[str, str]] = []
                for depot in p4_metrics.list_depots(conn):
                    if depot["type"] not in ("local", "stream"):
                        continue  # spec / unload / archive / graph depots hold no project history
                    dirs = p4_metrics.list_top_dirs(conn, depot["name"])
                    for d in dirs or [f"//{depot['name']}"]:
                        items.append({"id": d, "name": d})
                ui_log(f"Discover p4 ok server={port!r} count={len(items)}")
            except Exception as exc:  # noqa: BLE001 - p4 errors are already credential-free
                ui_log(f"Discover p4 failed server={port!r}", exc=exc)
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)[:500]}),
                )
                return
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        if path == "/discover/orgs":
            platform = fields.get("hosted_platform", ["github"])[0]
            try:
                token = read_token_from_fields(fields, platform)
            except ValueError as exc:
                ui_log(f"Discover orgs token error platform={platform}", exc=exc)
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)}),
                )
                return
            try:
                if platform == "github":
                    items = list_github_orgs_for_token(token)
                elif platform == "gitlab":
                    gitlab_host = normalize_gitlab_host(
                        fields.get("gitlab_host", [""])[0]
                    )
                    items = list_gitlab_groups_for_token(
                        token, host=gitlab_host or "gitlab.com"
                    )
                else:
                    self.respond(
                        HTTPStatus.BAD_REQUEST,
                        "application/json",
                        json.dumps(
                            {
                                "error": "Bitbucket has no organisation listing; "
                                "enter a workspace slug and load its repositories."
                                if platform == "bitbucket"
                                else "Unknown hosted platform."
                            }
                        ),
                    )
                    return
                ui_log(
                    f"Discover orgs/groups ok platform={platform} "
                    f"host={fields.get('gitlab_host', [''])[0]!r} count={len(items)}"
                )
            except Exception as exc:
                ui_log(
                    f"Discover orgs/groups failed platform={platform} "
                    f"host={fields.get('gitlab_host', [''])[0]!r}",
                    exc=exc,
                )
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)[:500]}),
                )
                return
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        if path == "/discover/repos":
            platform = fields.get("hosted_platform", ["github"])[0]
            try:
                token = read_token_from_fields(fields, platform)
            except ValueError as exc:
                ui_log(f"Discover repos token error platform={platform}", exc=exc)
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)}),
                )
                return
            bb_email = (
                read_bitbucket_credentials(fields)[1] if platform == "bitbucket" else ""
            )
            try:
                if platform == "github":
                    org = fields.get("github_org", [""])[0].strip()
                    if not org:
                        self.respond(
                            HTTPStatus.BAD_REQUEST,
                            "application/json",
                            json.dumps({"error": "Choose a GitHub organisation."}),
                        )
                        return
                    items = list_github_repos_for_org(token, org)
                elif platform == "gitlab":
                    group = fields.get("gitlab_group", [""])[0].strip()
                    if not group:
                        self.respond(
                            HTTPStatus.BAD_REQUEST,
                            "application/json",
                            json.dumps({"error": "Choose a GitLab group."}),
                        )
                        return
                    gitlab_host = normalize_gitlab_host(
                        fields.get("gitlab_host", [""])[0]
                    )
                    items = list_gitlab_projects_for_group(
                        token, group, host=gitlab_host or "gitlab.com"
                    )
                elif platform == "bitbucket":
                    workspace = fields.get("bitbucket_workspace", [""])[0].strip()
                    if not workspace:
                        self.respond(
                            HTTPStatus.BAD_REQUEST,
                            "application/json",
                            json.dumps({"error": "Enter a Bitbucket workspace slug."}),
                        )
                        return
                    items = list_bitbucket_repos_for_workspace(
                        token, workspace, bb_email
                    )
                else:
                    self.respond(
                        HTTPStatus.BAD_REQUEST,
                        "application/json",
                        json.dumps({"error": "Unknown hosted platform."}),
                    )
                    return
                ui_log(
                    f"Discover repos/projects ok platform={platform} count={len(items)}"
                )
            except Exception as exc:
                ui_log(f"Discover repos/projects failed platform={platform}", exc=exc)
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)[:500]}),
                )
                return
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        if path == "/discover/accessible-repos":
            platform = fields.get("hosted_platform", ["github"])[0]
            try:
                token = read_token_from_fields(fields, platform)
            except ValueError as exc:
                ui_log(
                    f"Discover accessible token error platform={platform}",
                    exc=exc,
                )
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)}),
                )
                return
            try:
                if platform == "github":
                    items = list_github_accessible_repos(token)
                elif platform == "gitlab":
                    gitlab_host = normalize_gitlab_host(
                        fields.get("gitlab_host", [""])[0]
                    )
                    items = list_gitlab_accessible_projects(
                        token, host=gitlab_host or "gitlab.com"
                    )
                else:
                    self.respond(
                        HTTPStatus.BAD_REQUEST,
                        "application/json",
                        json.dumps({"error": "Unknown hosted platform."}),
                    )
                    return
                ui_log(
                    f"Discover accessible ok platform={platform} count={len(items)}"
                )
            except Exception as exc:
                ui_log(
                    f"Discover accessible failed platform={platform} "
                    f"host={fields.get('gitlab_host', [''])[0]!r}",
                    exc=exc,
                )
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "application/json",
                    json.dumps({"error": str(exc)[:500]}),
                )
                return
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return
        mode = fields.get("mode", ["hosted"])[0]
        form_settings = extract_form_settings(fields)
        selected_repos = extract_selected_repos(fields)
        manual_repos = parse_repo_selectors(fields.get("manual_repos", [""])[0])
        selected_repos = merge_repo_selectors(selected_repos, manual_repos)
        workers = fields.get("workers", ["4"])[0].strip()
        resume_run_dir = fields.get("resume_run_dir", [""])[0].strip()
        try:
            workers_number = int(workers)
        except ValueError:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Workers must be a whole number.")
            return
        if not 1 <= workers_number <= 20:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Workers must be between 1 and 20.")
            return
        if resume_run_dir:
            resume_path = Path(resume_run_dir)
            if not resume_path.is_dir() or not is_under_archive(resume_path):
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "text/plain",
                    "Resume run folder is missing or outside the output directory.",
                )
                return
        command = [
            sys.executable,
            str(EXTRACTOR),
            "--output-dir",
            str(DEFAULT_OUTPUT),
            "--workers",
            str(workers_number),
        ]
        if resume_run_dir:
            command.extend(["--resume", resume_run_dir])

        # Secrets (pasted tokens, OpenAI key) travel to the child via the
        # environment only — never argv — so they stay out of logs and archives.
        env_overrides: dict[str, str] = {}

        if mode == "hg":
            hg_dir = default_hg_repos_dir()
            if not resume_run_dir and (not hg_dir or not Path(hg_dir).is_dir()):
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "text/plain",
                    "Mounted Mercurial folder not found. Put full clones in ./hg-repos "
                    "(or the LOCAL_HG_REPOS_DIR path from .env).",
                )
                return
            command.extend(["--offline", "--hg"])
            if hg_dir:
                command.extend(["--local-repos-dir", hg_dir])
            if not resume_run_dir:
                for repo_name in selected_repos:
                    command.extend(["--local-repo", repo_name])
        elif mode == "svn":
            sv_base = fields.get("svn_url", [""])[0].strip()
            sv_user = fields.get("svn_user", [""])[0].strip()
            sv_urls = merge_repo_selectors(selected_repos, manual_repos) or ([sv_base] if sv_base else [])
            if not resume_run_dir and not sv_urls:
                self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Enter the repository URL.")
                return
            if not resume_run_dir:
                try:
                    sv_urls = [svn_metrics.normalize_url(u) for u in sv_urls]
                except ValueError as exc:
                    self.respond(HTTPStatus.BAD_REQUEST, "text/plain", str(exc))
                    return
            sv_copies = ""
            if fields.get("svn_tree_source", [""])[0] == "local":
                sv_copies = default_svn_workingcopies_dir()
                if not resume_run_dir and not Path(sv_copies).is_dir():
                    self.respond(
                        HTTPStatus.BAD_REQUEST,
                        "text/plain",
                        "Working copies folder not found. Put your updated working copies in ./svn-workingcopies "
                        "(or set DEFAULT_SVN_WORKINGCOPIES_DIR), or choose to export from the repository.",
                    )
                    return
            if resume_run_dir:
                command.extend(["--svn-url", "resume"])
            else:
                for u in sv_urls:
                    command.extend(["--svn-url", u])
            if sv_copies and not resume_run_dir:
                command.extend(["--svn-local-root", sv_copies])
            if sv_user:
                command.extend(["--svn-user", sv_user])
            secret = fields.get("svn_password", [""])[0].strip()
            if secret:
                env_overrides["SVN_PASSWORD"] = secret
        elif mode == "plastic":
            pl_server = fields.get("plastic_server", [""])[0].strip()
            pl_user = fields.get("plastic_user", [""])[0].strip()
            pl_repos = merge_repo_selectors(selected_repos, manual_repos)
            if not resume_run_dir and not (pl_server and pl_repos):
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "text/plain",
                    "Enter the Plastic server, and choose at least one repository.",
                )
                return
            pl_workspaces = ""
            if fields.get("plastic_tree_source", [""])[0] == "local":
                pl_workspaces = default_plastic_workspaces_dir()
                if not resume_run_dir and not Path(pl_workspaces).is_dir():
                    self.respond(
                        HTTPStatus.BAD_REQUEST,
                        "text/plain",
                        "Workspaces folder not found. Put your updated Plastic workspaces in ./plastic-workspaces "
                        "(or set DEFAULT_PLASTIC_WORKSPACES_DIR), or choose to download from the server.",
                    )
                    return
            command.extend(["--plastic-server", pl_server or "resume"])
            if pl_workspaces and not resume_run_dir:
                command.extend(["--plastic-local-root", pl_workspaces])
            if pl_user:
                command.extend(["--plastic-user", pl_user])
            if not resume_run_dir:
                for repo_name in pl_repos:
                    command.extend(["--plastic-repo", repo_name])
            secret = fields.get("plastic_password", [""])[0].strip()
            if secret:
                env_overrides["PLASTIC_PASSWORD"] = secret
        elif mode == "p4":
            p4_port = fields.get("p4_port", [""])[0].strip()
            p4_user = fields.get("p4_user", [""])[0].strip()
            p4_paths = merge_repo_selectors(selected_repos, manual_repos)
            if not resume_run_dir and not (p4_port and p4_user and p4_paths):
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "text/plain",
                    "Enter the Perforce server and user, and choose at least one depot path.",
                )
                return
            if not resume_run_dir and any(not p.startswith("//") for p in p4_paths):
                self.respond(
                    HTTPStatus.BAD_REQUEST, "text/plain", "Depot paths must start with // (e.g. //depot/project)."
                )
                return
            if fields.get("p4_tree_source", [""])[0] == "local":
                p4_workspaces = default_p4_workspaces_dir()
                if not resume_run_dir and (not p4_workspaces or not Path(p4_workspaces).is_dir()):
                    self.respond(
                        HTTPStatus.BAD_REQUEST,
                        "text/plain",
                        "Mounted workspaces folder not found. Put your synced Perforce workspaces in "
                        "./p4-workspaces (or the LOCAL_P4_WORKSPACES_DIR path from .env), or choose "
                        "to download from the server.",
                    )
                    return
            else:
                p4_workspaces = ""
            # A resumed run reads the server and paths from its repos.json; only the secret is needed again.
            command.extend(["--p4-port", p4_port or "resume"])
            if p4_workspaces and not resume_run_dir:
                command.extend(["--p4-local-root", p4_workspaces])
            if p4_user:
                command.extend(["--p4-user", p4_user])
            if not resume_run_dir:
                for depot_path in p4_paths:
                    command.extend(["--p4-path", depot_path])
            secret = fields.get("p4_password", [""])[0].strip()
            if secret:
                env_overrides["P4_PASSWORD"] = secret
            fingerprint = fields.get("p4_fingerprint", [""])[0].strip()
            if fingerprint:
                env_overrides["P4_FINGERPRINT"] = fingerprint
        elif mode == "hosted":
            platform = fields.get("hosted_platform", ["github"])[0]
            tokens_file = default_tokens_file()
            have_tokens_file = Path(tokens_file).is_file()
            pasted_field = {
                "github": "github_token",
                "bitbucket": "bitbucket_token",
            }.get(platform, "gitlab_token")
            pasted_token = fields.get(pasted_field, [""])[0].strip()
            if not pasted_token and not have_tokens_file:
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "text/plain",
                    "Paste a token above, or create the tokens file "
                    "(copy tokens.example to tokens and fill in credentials).",
                )
                return
            if have_tokens_file:
                command.extend(["--tokens-file", tokens_file])
            if platform == "github":
                org = fields.get("github_org", [""])[0].strip()
                # Key name is only meaningful for the file; default it so a
                # pasted-token run (no key entered) still resolves cleanly.
                token_name = fields.get("github_token_name", [""])[0].strip() or "ui-github-token"
                github_accessible = fields.get("github_accessible", [""])[0] == "on"
                if pasted_token:
                    env_overrides["EXTRACT_GITHUB_TOKEN"] = pasted_token
                if not resume_run_dir:
                    if selected_repos:
                        for repo_name in selected_repos:
                            command.extend(["--github-repo", repo_name])
                    elif github_accessible:
                        command.append("--github-accessible")
                    elif org:
                        command.extend(["--github-org", org])
                    else:
                        self.respond(
                            HTTPStatus.BAD_REQUEST,
                            "text/plain",
                            "Choose a GitHub organisation, select/paste repositories, "
                            "or enable “Analyse every accessible repository”.",
                        )
                        return
                command.extend(["--github-token-name", token_name])
            elif platform == "gitlab":
                group = fields.get("gitlab_group", [""])[0].strip()
                token_name = fields.get("gitlab_token_name", [""])[0].strip() or "gitlab_token"
                gitlab_accessible = fields.get("gitlab_accessible", [""])[0] == "on"
                try:
                    gitlab_host = normalize_gitlab_host(
                        fields.get("gitlab_host", [""])[0]
                    )
                except ValueError as exc:
                    self.respond(HTTPStatus.BAD_REQUEST, "text/plain", str(exc))
                    return
                if pasted_token:
                    env_overrides["EXTRACT_GITLAB_TOKEN"] = pasted_token
                if not resume_run_dir:
                    if selected_repos:
                        for project in selected_repos:
                            command.extend(["--gitlab-repo", project])
                    elif gitlab_accessible:
                        command.append("--gitlab-accessible")
                    elif group:
                        command.extend(["--gitlab-group", group])
                    else:
                        self.respond(
                            HTTPStatus.BAD_REQUEST,
                            "text/plain",
                            "Choose a GitLab group, select/paste projects, "
                            "or enable “Analyse every accessible project”.",
                        )
                        return
                command.extend(["--gitlab-token-name", token_name])
                if gitlab_host:
                    command.extend(["--gitlab-host", gitlab_host])
            elif platform == "bitbucket":
                workspace = fields.get("bitbucket_workspace", [""])[0].strip()
                token_name = (
                    fields.get("bitbucket_token_name", [""])[0].strip()
                    or "bitbucket_token"
                )
                email_name = fields.get("bitbucket_email_name", [""])[0].strip()
                if pasted_token:
                    env_overrides["EXTRACT_BITBUCKET_TOKEN"] = pasted_token
                    env_overrides["EXTRACT_BITBUCKET_EMAIL"] = fields.get(
                        "bitbucket_email", [""]
                    )[0].strip()
                if not resume_run_dir:
                    if selected_repos:
                        for repo_name in selected_repos:
                            command.extend(["--bitbucket-repo", repo_name])
                    elif workspace:
                        command.extend(["--bitbucket-workspace", workspace])
                    else:
                        self.respond(
                            HTTPStatus.BAD_REQUEST,
                            "text/plain",
                            "Enter a Bitbucket workspace slug or select/paste "
                            "workspace/repo paths.",
                        )
                        return
                command.extend(["--bitbucket-token-name", token_name])
                # An empty key is passed through on purpose: it opts out of the
                # CLI default so the token is sent as a Bearer (access tokens).
                command.extend(["--bitbucket-email-name", email_name])
            else:
                self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Unknown hosted platform.")
                return
        else:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", "Unknown mode.")
            return

        if fields.get("llm_enabled", [""])[0] == "on":
            openai_key = fields.get("openai_key", [""])[0].strip()
            if not openai_key:
                self.respond(
                    HTTPStatus.BAD_REQUEST,
                    "text/plain",
                    "Enter an OpenAI API key to enable LLM analysis.",
                )
                return
            command.append("--llm")
            # Keep the key out of command arguments, logs, and output archives.
            env_overrides["OPENAI_API_KEY"] = openai_key

        # Atomically claim the single run slot: check *and* set running under one
        # lock hold so two concurrent /start requests can't both pass the guard
        # (ThreadingHTTPServer handles each request on its own thread). set_state
        # re-acquires LOCK, so we mutate STATE directly here rather than call it.
        with LOCK:
            if STATE["running"]:
                self.respond(HTTPStatus.CONFLICT, "text/plain", "An extraction is already running.")
                return
            STATE["running"] = True
        ui_log(
            "Queued extraction "
            f"settings={json.dumps(safe_form_settings_for_logs(form_settings), ensure_ascii=False)} "
            f"command={redact_command_for_logs(command)}"
        )
        set_state(phase="running", running=True, form_settings=form_settings, last_error=None)
        threading.Thread(
            target=run_extraction,
            args=(command, env_overrides),
            daemon=True,
        ).start()
        self.respond(HTTPStatus.OK, "application/json", json.dumps({"ok": True}))


class LocalHTTPServer(ThreadingHTTPServer):
    """Permit a quick restart after the local UI is stopped."""

    allow_reuse_address = True


def serve(host: str = "127.0.0.1", port: int = 8766) -> None:
    """Host the local UI and open it in the default browser."""
    docker_mode = is_docker_mode()
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    if docker_mode:
        allowed_hosts.add("0.0.0.0")
    if host not in allowed_hosts:
        raise ValueError("The UI may only bind to localhost for credential safety.")
    load_persisted_state()
    log_ui_startup()
    server = LocalHTTPServer((host, port), Handler)
    if host == "0.0.0.0":
        url = f"http://localhost:{port}"
    else:
        url = f"http://{host}:{port}"
    print(f"Repository Evidence Extractor UI: {url}")
    print(f"Support log file: {UI_LOG_PATH}")
    if docker_mode:
        print("Docker mode: open the URL above in your browser on this computer.")
        print("On the host, support logs are under ./outputs/raw-extracts/support-logs/")
    elif host in {"127.0.0.1", "localhost"}:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        ui_log("UI stopped (KeyboardInterrupt)")
        print("\nUI stopped.")
    finally:
        server.server_close()
