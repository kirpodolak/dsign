"""DSign OTA self-update (backlog D1): git fetch + apply-install + service restart."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

DEFAULT_PROJECT_ROOT = Path("/opt/dsign")
DEFAULT_RUNTIME_ROOT = Path("/opt/dsign")
DEFAULT_GIT_CLONE_ROOT = Path("/opt/dsign")
DEFAULT_VENV = Path("/opt/dsign/.venv")
DEFAULT_OTA_DIR = Path("/var/lib/dsign/ota")
DEFAULT_OTA_ENV = Path("/etc/dsign/ota.env")
DEFAULT_BRANCH = "main"
DEFAULT_REMOTE = "origin"
DSIGN_USER = "dsign"
SIGNAGE_UNIT = "digital-signage.service"
OTA_TOOL_VERSION = "2026-12-15-x86-wayland-1"

RunFn = Callable[..., subprocess.CompletedProcess]


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load_env_file(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}
    out: Dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        out[key.strip()] = val.strip().strip('"').strip("'")
    return out


@dataclass
class OtaConfig:
    project_root: Path
    runtime_root: Path
    venv_dir: Path
    ota_dir: Path
    branch: str
    remote: str
    enabled: bool
    display_backend: str
    dsign_user: str

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "OtaConfig":
        base = dict(env if env is not None else os.environ)
        ota_env_path = Path(
            base.get("DSIGN_OTA_ENV", os.environ.get("DSIGN_OTA_ENV", str(DEFAULT_OTA_ENV)))
        )
        merged = {**_load_env_file(ota_env_path), **base}
        ota_dir = Path(merged.get("DSIGN_OTA_DIR", str(DEFAULT_OTA_DIR)))
        preferred_root = Path(merged.get("DSIGN_PROJECT_ROOT", str(DEFAULT_GIT_CLONE_ROOT)))
        git_root = _resolve_git_root(preferred_root)
        runtime_raw = merged.get("DSIGN_RUNTIME_ROOT", "").strip()
        if runtime_raw:
            runtime_root = Path(runtime_raw).resolve()
        else:
            runtime_root = git_root.resolve()
        return cls(
            project_root=git_root,
            runtime_root=runtime_root,
            venv_dir=Path(merged.get("DSIGN_VENV", str(DEFAULT_VENV))),
            ota_dir=ota_dir,
            branch=(merged.get("DSIGN_OTA_BRANCH", DEFAULT_BRANCH) or DEFAULT_BRANCH).strip(),
            remote=(merged.get("DSIGN_OTA_REMOTE", DEFAULT_REMOTE) or DEFAULT_REMOTE).strip(),
            enabled=_env_bool(merged.get("DSIGN_OTA_ENABLED"), default=True),
            display_backend=(merged.get("DSIGN_DISPLAY_BACKEND", "wayland") or "wayland").strip().lower(),
            dsign_user=(merged.get("DSIGN_USER", DSIGN_USER) or DSIGN_USER).strip(),
        )


def _env_bool(val: Optional[str], *, default: bool) -> bool:
    if val is None or str(val).strip() == "":
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _resolve_git_root(preferred: Path) -> Path:
    """Find the git repository root starting from preferred and its parent."""
    seen: set[Path] = set()
    candidates: list[Path] = []
    for base in (
        preferred,
        preferred.parent,
        preferred / "dsign",
        DEFAULT_PROJECT_ROOT,
    ):
        try:
            resolved = base.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        candidates.append(resolved)

    for cand in candidates:
        if (cand / ".git").is_dir():
            return cand
    return preferred.resolve() if preferred.exists() else preferred


def _state_path(cfg: OtaConfig) -> Path:
    return cfg.ota_dir / "state.json"


def _rollback_path(cfg: OtaConfig) -> Path:
    return cfg.ota_dir / "rollback.json"


def load_state(cfg: OtaConfig) -> Dict[str, Any]:
    path = _state_path(cfg)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(cfg: OtaConfig, state: Dict[str, Any]) -> None:
    cfg.ota_dir.mkdir(parents=True, exist_ok=True)
    _state_path(cfg).write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_rollback(cfg: OtaConfig) -> Optional[Dict[str, Any]]:
    path = _rollback_path(cfg)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_rollback(cfg: OtaConfig, commit: str, branch: str) -> None:
    cfg.ota_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "previous_commit": commit,
        "branch": branch,
        "saved_at": _utc_now(),
    }
    _rollback_path(cfg).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _run(
    cmd: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    user: Optional[str] = None,
    timeout: float = 120.0,
    check: bool = False,
    run_fn: Optional[RunFn] = None,
) -> subprocess.CompletedProcess:
    runner = run_fn or subprocess.run
    full_cmd: List[str] = list(cmd)
    if user:
        # -H: HOME for git. stdin=DEVNULL (requires /dev/null readable — chmod 666 on Pi if needed).
        full_cmd = ["sudo", "-n", "-H", "-u", user, *full_cmd]
    return runner(
        full_cmd,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


def _git(cfg: OtaConfig, *args: str, run_fn: Optional[RunFn] = None, timeout: float = 180.0) -> subprocess.CompletedProcess:
    return _run(
        ["git", "-C", str(cfg.project_root), *args],
        user=cfg.dsign_user,
        timeout=timeout,
        run_fn=run_fn,
    )


def _rev_parse(cfg: OtaConfig, ref: str, run_fn: Optional[RunFn] = None) -> str:
    proc = _git(cfg, "rev-parse", ref, run_fn=run_fn, timeout=30.0)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"git rev-parse {ref} failed").strip())
    return (proc.stdout or "").strip()


def _ensure_git_repo(cfg: OtaConfig) -> None:
    if (cfg.project_root / ".git").is_dir():
        return
    raise RuntimeError(
        f"not a git repository: {cfg.project_root} "
        f"(set DSIGN_PROJECT_ROOT in /etc/dsign/ota.env to the clone with .git/)"
    )


def _bootstrap_untracked_path(path: str) -> bool:
    """Paths allowed as untracked during OTA download (bootstrap / manual doc drop)."""
    p = path.strip()
    allowed = {
        "dsign/services/ota_update.py",
        "services/ota_update.py",
        "docs/D1_OTA.md",
    }
    if p in allowed:
        return True
    if p.startswith("services/"):
        return True
    return False


def _working_tree_clean(cfg: OtaConfig, run_fn: Optional[RunFn] = None) -> bool:
    proc = _git(cfg, "status", "--porcelain", run_fn=run_fn, timeout=30.0)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "git status failed").strip())
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    lines = [ln for ln in lines if not _bootstrap_untracked_path(ln[3:])]
    return not lines


def check_update(cfg: OtaConfig, *, run_fn: Optional[RunFn] = None) -> Dict[str, Any]:
    _ensure_git_repo(cfg)
    fetch = _git(cfg, "fetch", cfg.remote, cfg.branch, run_fn=run_fn)
    if fetch.returncode != 0:
        raise RuntimeError((fetch.stderr or fetch.stdout or "git fetch failed").strip())

    local = _rev_parse(cfg, "HEAD", run_fn=run_fn)
    remote_ref = f"{cfg.remote}/{cfg.branch}"
    remote = _rev_parse(cfg, remote_ref, run_fn=run_fn)
    update_available = local != remote

    state = load_state(cfg)
    state.update(
        {
            "last_check_at": _utc_now(),
            "branch": cfg.branch,
            "remote": cfg.remote,
            "local_commit": local,
            "remote_commit": remote,
            "update_available": update_available,
        }
    )
    save_state(cfg, state)

    return {
        "success": True,
        "update_available": update_available,
        "local_commit": local,
        "remote_commit": remote,
        "branch": cfg.branch,
        "remote": cfg.remote,
    }


def download_update(cfg: OtaConfig, *, run_fn: Optional[RunFn] = None) -> Dict[str, Any]:
    info = check_update(cfg, run_fn=run_fn)
    if not info.get("update_available"):
        return {**info, "downloaded": False, "message": "already up to date"}

    if not _working_tree_clean(cfg, run_fn=run_fn):
        raise RuntimeError("working tree has local changes — commit or reset before OTA download")

    local = info["local_commit"]
    save_rollback(cfg, local, cfg.branch)

    merge = _git(
        cfg,
        "merge",
        "--ff-only",
        f"{cfg.remote}/{cfg.branch}",
        run_fn=run_fn,
        timeout=300.0,
    )
    if merge.returncode != 0:
        raise RuntimeError((merge.stderr or merge.stdout or "git merge --ff-only failed").strip())

    new_head = _rev_parse(cfg, "HEAD", run_fn=run_fn)
    state = load_state(cfg)
    state.update(
        {
            "downloaded_at": _utc_now(),
            "downloaded_commit": new_head,
            "update_available": False,
        }
    )
    save_state(cfg, state)

    return {
        "success": True,
        "downloaded": True,
        "local_commit": new_head,
        "previous_commit": local,
        "branch": cfg.branch,
    }


def _pip_install(cfg: OtaConfig, run_fn: Optional[RunFn] = None) -> None:
    pip = cfg.venv_dir / "bin" / "pip"
    if not pip.is_file():
        raise RuntimeError(f"pip not found: {pip}")

    req = cfg.project_root / "requirements.txt"
    setup = cfg.project_root / "setup.py"
    if req.is_file():
        cmd = [str(pip), "install", "-r", str(req)]
    elif setup.is_file():
        cmd = [str(pip), "install", "-e", str(cfg.project_root)]
    else:
        raise RuntimeError("neither requirements.txt nor setup.py found in project root")

    proc = _run(cmd, user=cfg.dsign_user, cwd=cfg.project_root, timeout=600.0, run_fn=run_fn)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "pip install failed").strip())


def _apply_manifest(cfg: OtaConfig, run_fn: Optional[RunFn] = None) -> None:
    apply_bin = os.environ.get("DSIGN_APPLY_INSTALL", "dsign-apply-install")
    env = os.environ.copy()
    env["DSIGN_PROJECT_ROOT"] = str(cfg.project_root)
    env["DSIGN_VENV"] = str(cfg.venv_dir)
    env["DSIGN_DISPLAY_BACKEND"] = cfg.display_backend
    proc = (run_fn or subprocess.run)(
        [apply_bin, "-q"],
        capture_output=True,
        text=True,
        timeout=300.0,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "dsign-apply-install failed").strip())


def _clear_pycache(project_root: Path) -> int:
    """Remove stale bytecode so .py hotfixes take effect without a full reinstall."""
    removed = 0
    if not project_root.is_dir():
        return 0
    for cache_dir in project_root.rglob("__pycache__"):
        if not cache_dir.is_dir():
            continue
        try:
            removed += sum(1 for _ in cache_dir.iterdir())
            shutil.rmtree(cache_dir)
        except OSError:
            continue
    return removed


def purge_pycache(cfg: OtaConfig) -> Dict[str, Any]:
    count = _clear_pycache(cfg.project_root)
    extra = 0
    if cfg.runtime_root.resolve() != cfg.project_root.resolve() and cfg.runtime_root.is_dir():
        extra = _clear_pycache(cfg.runtime_root)
    return {
        "success": True,
        "project_root": str(cfg.project_root),
        "runtime_root": str(cfg.runtime_root),
        "pycache_entries_removed": count + extra,
    }


_RUNTIME_SKIP_DIRS = frozenset(
    {".git", "__pycache__", ".pytest_cache", "node_modules", "venv", ".egg-info"}
)
_RUNTIME_SKIP_SUFFIXES = (".pyc", ".pyo")


def _resolve_package_source(git_root: Path) -> Path:
    """Application tree inside git clone (nested dsign/ or flat services/)."""
    nested = git_root / "dsign"
    if (nested / "services").is_dir():
        return nested
    if (git_root / "services").is_dir():
        return git_root
    raise RuntimeError(f"cannot find application package (services/) under {git_root}")


def _copy_app_tree(src: Path, dest: Path) -> int:
    copied = 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in _RUNTIME_SKIP_DIRS]
        rel = Path(root).relative_to(src)
        target_dir = dest / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            if name.endswith(_RUNTIME_SKIP_SUFFIXES):
                continue
            shutil.copy2(Path(root) / name, target_dir / name)
            copied += 1
    return copied


def _chown_tree(path: Path, user: str, run_fn: Optional[RunFn] = None) -> None:
    if not path.is_dir():
        return
    proc = _run(["chown", "-R", f"{user}:{user}", str(path)], timeout=120.0, run_fn=run_fn)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"chown failed for {path}").strip())


def sync_runtime_from_git(cfg: OtaConfig, *, run_fn: Optional[RunFn] = None) -> Dict[str, Any]:
    """
    Copy Python app from git clone (DSIGN_PROJECT_ROOT) to prod runtime (DSIGN_RUNTIME_ROOT).

    Single-tree installs (/opt/dsign) skip this via same_tree; kept for two-tree upgrades.
    """
    git_root = cfg.project_root.resolve()
    runtime = cfg.runtime_root.resolve()
    if git_root == runtime:
        return {
            "synced": False,
            "reason": "same_tree",
            "runtime_root": str(runtime),
            "files_copied": 0,
        }

    src_pkg = _resolve_package_source(git_root)
    if not runtime.is_dir():
        runtime.mkdir(parents=True, exist_ok=True)

    files_copied = _copy_app_tree(src_pkg, runtime)

    root_run = git_root / "run.py"
    nested_run = src_pkg / "run.py"
    for candidate in (root_run, nested_run):
        if candidate.is_file():
            shutil.copy2(candidate, runtime / "run.py")
            files_copied += 1
            break

    _chown_tree(runtime, cfg.dsign_user, run_fn=run_fn)
    _clear_pycache(runtime)

    return {
        "synced": True,
        "runtime_root": str(runtime),
        "source": str(src_pkg),
        "files_copied": files_copied,
    }


def _ota_smoke_enabled(cfg: OtaConfig) -> bool:
    return _env_bool(os.environ.get("DSIGN_OTA_SMOKE_CHECK"), default=True)


def _ota_auto_rollback_enabled(cfg: OtaConfig) -> bool:
    return _env_bool(os.environ.get("DSIGN_OTA_AUTO_ROLLBACK"), default=True)


def _restart_wait_sec() -> float:
    raw = os.environ.get("DSIGN_OTA_RESTART_WAIT_SEC", "90")
    try:
        return max(10.0, float(raw))
    except ValueError:
        return 90.0


def _units_restart_order(cfg: OtaConfig) -> List[str]:
    """Dependencies first, digital-signage last (matches systemd After=/Wants=)."""
    return [
        "dsign-compositor.service",
        "dsign-logo.service",
        "dsign-mpv.service",
        SIGNAGE_UNIT,
    ]


def _wait_service_active(
    unit: str,
    *,
    timeout: float,
    run_fn: Optional[RunFn] = None,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        proc = _run(["systemctl", "is-active", unit], timeout=15.0, run_fn=run_fn)
        state = (proc.stdout or "").strip()
        if state == "active":
            return True
        if state == "failed":
            return False
        time.sleep(1.0)
    return False


def _smoke_check(cfg: OtaConfig, *, run_fn: Optional[RunFn] = None) -> Dict[str, Any]:
    """Compile Python app before restart — catches import/syntax errors early."""
    python = cfg.venv_dir / "bin" / "python"
    if not python.is_file():
        raise RuntimeError(f"python not found for smoke check: {python}")

    app_pkg = _resolve_package_source(cfg.project_root)
    proc = _run(
        [str(python), "-m", "compileall", "-q", str(app_pkg)],
        user=cfg.dsign_user,
        cwd=cfg.project_root,
        timeout=180.0,
        run_fn=run_fn,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "compileall smoke check failed").strip())

    checked_run: Optional[str] = None
    for candidate in (cfg.project_root / "run.py", app_pkg / "run.py", cfg.runtime_root / "run.py"):
        if candidate.is_file():
            rp = _run(
                [str(python), "-m", "py_compile", str(candidate)],
                user=cfg.dsign_user,
                timeout=60.0,
                run_fn=run_fn,
            )
            if rp.returncode != 0:
                raise RuntimeError((rp.stderr or rp.stdout or f"py_compile failed for {candidate}").strip())
            checked_run = str(candidate)
            break

    return {"success": True, "package": str(app_pkg), "run_py": checked_run}


def _restart_units(cfg: OtaConfig, run_fn: Optional[RunFn] = None) -> List[str]:
    units = _units_restart_order(cfg)
    wait_sec = _restart_wait_sec()
    restarted: List[str] = []
    for unit in units:
        proc = _run(["systemctl", "restart", "--no-block", unit], timeout=30.0, run_fn=run_fn)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f"systemctl restart {unit} failed").strip())
        if not _wait_service_active(unit, timeout=wait_sec, run_fn=run_fn):
            raise RuntimeError(f"{unit} did not become active within {wait_sec:.0f}s")
        restarted.append(unit)
    return restarted


def _ensure_ssh_enabled(run_fn: Optional[RunFn] = None) -> None:
    """Best-effort: fleet boxes must stay SSH-reachable for maintenance.

    Images cloned from a box with sshd stopped/masked would otherwise stay
    unreachable forever; every successful OTA apply re-enables it."""
    run = run_fn or subprocess.run
    try:
        if shutil.which("systemctl") is None:
            return
        proc = run(
            ["systemctl", "is-enabled", "--quiet", "ssh.service"],
            capture_output=True,
            timeout=10.0,
        )
        if proc.returncode == 0:
            proc = run(
                ["systemctl", "is-active", "--quiet", "ssh.service"],
                capture_output=True,
                timeout=10.0,
            )
            if proc.returncode == 0:
                return  # already enabled and running
        run(
            ["systemctl", "enable", "--now", "ssh.service"],
            capture_output=True,
            timeout=30.0,
        )
    except Exception:
        pass


def apply_update(
    cfg: OtaConfig,
    *,
    run_fn: Optional[RunFn] = None,
    auto_rollback: bool = True,
) -> Dict[str, Any]:
    _ensure_git_repo(cfg)
    commit = _rev_parse(cfg, "HEAD", run_fn=run_fn)
    smoke: Optional[Dict[str, Any]] = None

    try:
        _pip_install(cfg, run_fn=run_fn)
        runtime_sync = sync_runtime_from_git(cfg, run_fn=run_fn)
        _apply_manifest(cfg, run_fn=run_fn)
        pycache_removed = _clear_pycache(cfg.project_root)
        if cfg.runtime_root.resolve() != cfg.project_root.resolve():
            pycache_removed += _clear_pycache(cfg.runtime_root)
        if _ota_smoke_enabled(cfg):
            smoke = _smoke_check(cfg, run_fn=run_fn)
        restarted = _restart_units(cfg, run_fn=run_fn)
        _ensure_ssh_enabled(run_fn=run_fn)
    except Exception as exc:
        if auto_rollback and _ota_auto_rollback_enabled(cfg) and load_rollback(cfg):
            rb = _auto_rollback_after_failed_apply(cfg, run_fn=run_fn, reason=str(exc))
            raise RuntimeError(
                f"apply failed ({exc}); auto-rolled back to {rb.get('rolled_back_to', '?')[:8]}"
            ) from exc
        raise

    state = load_state(cfg)
    state.update(
        {
            "last_apply_at": _utc_now(),
            "applied_commit": commit,
            "restarted_units": restarted,
            "runtime_sync": runtime_sync,
            "smoke_check": smoke,
        }
    )
    save_state(cfg, state)

    return {
        "success": True,
        "applied_commit": commit,
        "runtime_sync": runtime_sync,
        "smoke_check": smoke,
        "pycache_entries_removed": pycache_removed,
        "restarted_units": restarted,
    }


def _auto_rollback_after_failed_apply(
    cfg: OtaConfig,
    *,
    run_fn: Optional[RunFn] = None,
    reason: str,
) -> Dict[str, Any]:
    rb = load_rollback(cfg)
    if not rb or not rb.get("previous_commit"):
        raise RuntimeError("no rollback point for auto-rollback")

    target = str(rb["previous_commit"])
    reset = _git(cfg, "reset", "--hard", target, run_fn=run_fn, timeout=60.0)
    if reset.returncode != 0:
        raise RuntimeError((reset.stderr or reset.stdout or "git reset --hard failed").strip())

    result = apply_update(cfg, run_fn=run_fn, auto_rollback=False)
    state = load_state(cfg)
    state["last_rollback_at"] = _utc_now()
    state["rolled_back_to"] = target
    state["auto_rollback_reason"] = reason
    save_state(cfg, state)
    return {**result, "rolled_back_to": target, "auto_rollback_reason": reason}


def rollback_update(cfg: OtaConfig, *, run_fn: Optional[RunFn] = None) -> Dict[str, Any]:
    rb = load_rollback(cfg)
    if not rb or not rb.get("previous_commit"):
        raise RuntimeError("no rollback point saved — run download/apply first")

    target = str(rb["previous_commit"])
    reset = _git(cfg, "reset", "--hard", target, run_fn=run_fn, timeout=60.0)
    if reset.returncode != 0:
        raise RuntimeError((reset.stderr or reset.stdout or "git reset --hard failed").strip())

    result = apply_update(cfg, run_fn=run_fn, auto_rollback=False)
    state = load_state(cfg)
    state["last_rollback_at"] = _utc_now()
    state["rolled_back_to"] = target
    save_state(cfg, state)

    return {**result, "rolled_back_to": target}


def status_report(cfg: OtaConfig) -> Dict[str, Any]:
    state = load_state(cfg)
    rb = load_rollback(cfg)
    git_ready = (cfg.project_root / ".git").is_dir()
    return {
        "success": True,
        "tool_version": OTA_TOOL_VERSION,
        "enabled": cfg.enabled,
        "project_root": str(cfg.project_root),
        "runtime_root": str(cfg.runtime_root),
        "git_ready": git_ready,
        "venv": str(cfg.venv_dir),
        "branch": cfg.branch,
        "remote": cfg.remote,
        "display_backend": cfg.display_backend,
        "state": state,
        "rollback": rb,
    }


def cmd_auto(cfg: OtaConfig, *, run_fn: Optional[RunFn] = None) -> Dict[str, Any]:
    if not cfg.enabled:
        return {"success": True, "skipped": True, "reason": "DSIGN_OTA_ENABLED=0"}

    info = check_update(cfg, run_fn=run_fn)
    if not info.get("update_available"):
        return {**info, "action": "none", "message": "up to date"}

    dl = download_update(cfg, run_fn=run_fn)
    applied = apply_update(cfg, run_fn=run_fn)
    return {
        "success": True,
        "action": "updated",
        "check": info,
        "download": dl,
        "apply": applied,
    }


def _build_parser() -> argparse.ArgumentParser:
    """CLI parser; ``--json`` may appear before or after the subcommand."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="JSON output")

    parser = argparse.ArgumentParser(description="DSign OTA self-update (D1)")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("check", "download", "apply", "rollback", "status", "auto", "purge-pycache", "sync-runtime"):
        sub.add_parser(name, parents=[common], help=f"OTA {name}")
    sub.add_parser("version", parents=[common], help="Print OTA tool version (deploy check)")
    return parser


def _parse_cli_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    raw = list(argv) if argv is not None else sys.argv[1:]
    json_flag = "--json" in raw
    if json_flag:
        raw = [a for a in raw if a != "--json"]
    args = _build_parser().parse_args(raw)
    args.json = json_flag
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_cli_args(argv)
    cfg = OtaConfig.from_env()

    handlers = {
        "check": lambda: check_update(cfg),
        "download": lambda: download_update(cfg),
        "apply": lambda: apply_update(cfg),
        "rollback": lambda: rollback_update(cfg),
        "status": lambda: status_report(cfg),
        "auto": lambda: cmd_auto(cfg),
        "purge-pycache": lambda: purge_pycache(cfg),
        "sync-runtime": lambda: sync_runtime_from_git(cfg),
        "version": lambda: {
            "success": True,
            "tool_version": OTA_TOOL_VERSION,
            "project_root": str(cfg.project_root),
            "runtime_root": str(cfg.runtime_root),
            "git_ready": (cfg.project_root / ".git").is_dir(),
        },
    }

    try:
        if args.command in ("apply", "rollback") and os.geteuid() != 0:
            raise PermissionError(f"sudo required for: dsign-update {args.command}")
        result = handlers[args.command]()
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            _print_human(args.command, result)
        if args.command == "check" and result.get("update_available"):
            return 1
        return 0
    except Exception as exc:
        payload = {"success": False, "error": str(exc), "command": args.command}
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"dsign-update: {exc}", file=sys.stderr)
        return 2


def _print_human(command: str, result: Dict[str, Any]) -> None:
    if command == "check":
        if result.get("update_available"):
            print(
                f"update available: {result.get('local_commit', '?')[:8]} "
                f"-> {result.get('remote_commit', '?')[:8]} ({result.get('branch')})"
            )
        else:
            print(f"up to date ({result.get('local_commit', '?')[:8]})")
    elif command == "download":
        if result.get("downloaded"):
            print(f"downloaded {result.get('local_commit', '?')[:8]}")
        else:
            print(result.get("message", "already up to date"))
    elif command == "apply":
        print(f"applied {result.get('applied_commit', '?')[:8]}")
        sync = result.get("runtime_sync") or {}
        if sync.get("synced"):
            print(
                f"synced {sync.get('files_copied', 0)} files "
                f"{sync.get('source', '?')} -> {sync.get('runtime_root', '?')}"
            )
        removed = result.get("pycache_entries_removed")
        if removed:
            print(f"cleared {removed} pycache entries")
        units = result.get("restarted_units") or []
        if units:
            print("restarted:", ", ".join(units))
    elif command == "purge-pycache":
        print(
            f"cleared {result.get('pycache_entries_removed', 0)} pycache entries "
            f"(git={result.get('project_root')}, runtime={result.get('runtime_root')})"
        )
    elif command == "sync-runtime":
        if result.get("synced"):
            print(
                f"synced {result.get('files_copied', 0)} files to {result.get('runtime_root')}"
            )
        else:
            print(f"no sync needed ({result.get('reason', 'same_tree')})")
    elif command == "rollback":
        print(f"rolled back to {result.get('rolled_back_to', '?')[:8]}")
    elif command == "status":
        st = result.get("state") or {}
        print(f"branch={result.get('branch')} enabled={result.get('enabled')}")
        if st.get("local_commit"):
            print(f"local={st['local_commit'][:8]} remote={str(st.get('remote_commit', ''))[:8]}")
        if st.get("last_apply_at"):
            print(f"last_apply={st['last_apply_at']}")
    elif command == "auto":
        print(result.get("message") or result.get("action", "done"))
    elif command == "version":
        print(result.get("tool_version", OTA_TOOL_VERSION))


if __name__ == "__main__":
    raise SystemExit(main())