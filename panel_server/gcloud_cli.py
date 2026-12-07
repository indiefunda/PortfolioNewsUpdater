"""gcloud CLI wrappers and remote VM inspection helpers."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any

from . import config_store

GCLOUD_CANDIDATES: list[str] = [
    r"$USERPROFILE\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
    r"$USERPROFILE\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud",
    r"C:\Program Files\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
    r"$LOCALAPPDATA\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
]


def _find_gcloud() -> str | None:
    found = shutil.which("gcloud")
    if found:
        return found
    localappdata = os.environ.get("LOCALAPPDATA", "")
    userprofile = os.environ.get("USERPROFILE", "")
    for cand in GCLOUD_CANDIDATES:
        if cand.startswith("$LOCALAPPDATA"):
            if not localappdata:
                continue
            cand = cand.replace("$LOCALAPPDATA", localappdata)
        if cand.startswith("$USERPROFILE"):
            if not userprofile:
                continue
            cand = cand.replace("$USERPROFILE", userprofile)
        if cand and os.path.isfile(cand):
            return cand
    return None


def gcloud_available() -> bool:
    return _find_gcloud() is not None


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Kill a process AND its children (needed for Windows gcloud.cmd wrappers)."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        else:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def run_gcloud(
    args: list[str],
    timeout: int = 120,
    stdin_devnull: bool = False,
    input_text: str | None = None,
) -> tuple[bool, str, str]:
    """Run gcloud and capture (ok, stdout, stderr), bounded by `timeout`."""
    gcloud = _find_gcloud()
    if not gcloud:
        return False, "", "gcloud not found. Install the Google Cloud CLI."
    cmd = [gcloud] + args
    stdin_arg = (
        subprocess.PIPE
        if input_text is not None
        else (subprocess.DEVNULL if stdin_devnull else None)
    )
    try:
        proc: subprocess.Popen[str] = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=stdin_arg,
            start_new_session=(os.name != "nt"),
        )
    except FileNotFoundError:
        return False, "", "gcloud not found. Install the Google Cloud CLI."
    except OSError as exc:
        return False, "", f"Could not run gcloud: {exc}"
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
        return proc.returncode == 0, out or "", err or ""
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            out, err = proc.communicate(timeout=15)
        except Exception:
            out, err = "", ""
        return False, out or "", (err or "Command timed out (still waiting?).")
    except Exception as exc:
        _kill_process_tree(proc)
        return False, "", f"Could not run gcloud: {exc}"


def get_project() -> str | None:
    ok, out, _ = run_gcloud(["config", "get-value", "project", "--quiet"])
    if ok and out.strip() and out.strip() != "(unset)":
        return out.strip()
    ok2, out2, _ = run_gcloud(
        ["projects", "list", "--format=value(projectId)", "--limit=1", "--quiet"],
        timeout=60,
    )
    if ok2 and out2.strip():
        project = out2.strip().splitlines()[0].strip()
        run_gcloud(["config", "set", "project", project, "--quiet"], timeout=60)
        return project
    return None


def auth_status() -> dict[str, Any]:
    if not gcloud_available():
        return {"installed": False, "authed": False, "account": None}
    ok, out, _ = run_gcloud(
        ["auth", "list", "--filter=status:ACTIVE", "--format=value(account)", "--quiet"],
        timeout=60,
    )
    account = out.strip() if ok and out.strip() else None
    return {"installed": True, "authed": bool(account), "account": account}


def find_vm_zone() -> str | None:
    project = get_project()
    if not project:
        return None
    ok, out, _ = run_gcloud(
        ["compute", "instances", "list", "--filter=name=" + config_store.VM_NAME,
         "--format=value(zone)", "--quiet"],
        timeout=60,
    )
    if ok and out.strip():
        zone = out.strip().splitlines()[0].strip()
        if "/" in zone:
            zone = zone.rstrip("/").split("/")[-1]
        return zone
    return None


def vm_status() -> str | None:
    zone = find_vm_zone()
    if not zone:
        return None
    ok, out, _ = run_gcloud(
        ["compute", "instances", "describe", config_store.VM_NAME, "--zone", zone,
         "--format=value(status)", "--quiet"],
        timeout=60,
    )
    if ok and out.strip():
        return out.strip()
    return None


def ensure_vm_running(zone: str) -> tuple[bool, str]:
    """Ensure the VM is RUNNING before SSHing into it. Returns (ok, message)."""
    status = (vm_status() or "").upper()
    if not status:
        return False, "Could not determine the server status."
    if status == "RUNNING":
        return True, ""
    if status in ("TERMINATED", "STOPPED", "SUSPENDED"):
        print(f"  server is {status} - starting it...")
        ok, out, err = run_gcloud(
            ["compute", "instances", "start", config_store.VM_NAME, "--zone", zone, "--quiet"],
            timeout=180,
        )
        if not ok:
            return False, (
                "The server is %s and could not be started: %s"
                % (status, (err or out).strip()[:300])
            )
        status = (vm_status() or "").upper()
        if status != "RUNNING":
            return False, (
                "The server was started but is still %s - try again in a minute." % status
            )
        return True, ""
    if status in ("STAGING", "PROVISIONING", "REPAIRING"):
        return False, ("The server is %s - give it a minute and try again." % status)
    return True, ""


def get_vm_home(zone: str) -> str:
    ok, home, _ = run_gcloud(
        ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
         "--command", "printf '%s\\n' \"$HOME\"", "--quiet"],
        timeout=60,
    )
    if ok and home:
        for line in reversed(home.splitlines()):
            cand = line.strip()
            if re.fullmatch(r"/[A-Za-z0-9._/\-]+", cand):
                return cand
    return ""


def fetch_vm_run_history() -> tuple[list[Any], str]:
    """Return (logs, error)."""
    zone = find_vm_zone()
    if not zone:
        return [], "No server found."
    ok, out, err = run_gcloud(
        ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
         "--command", "cat ~/news_run_history.json 2>/dev/null || echo '[]'", "--quiet"],
        timeout=60,
    )
    if not ok:
        return [], (err or out or "Could not read the run history.").strip()[:300]
    try:
        data = json.loads(out)
        return (data if isinstance(data, list) else []), ""
    except Exception:
        return [], "The run history on the server is not valid JSON."


def fetch_vm_cron_status() -> dict[str, Any] | None:
    """Report what is actually scheduled on the VM, or None when unreachable."""
    zone = find_vm_zone()
    if not zone:
        return None
    ok_active, active, _ = run_gcloud(
        ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
         "--command", "systemctl is-active cron 2>/dev/null || true", "--quiet"],
        timeout=60,
    )
    ok, out, _ = run_gcloud(
        ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
         "--command", (
             "crontab -l 2>/dev/null | grep -v '^[[:space:]]*#' | grep -F news_updater; "
             "sudo cat /etc/cron.d/news-summer /etc/cron.d/news-winter "
             "2>/dev/null | grep -v '^[[:space:]]*#' | grep -F news_updater; true"
         ),
         "--quiet"],
        timeout=60,
    )
    if not ok_active and not ok:
        return None
    active_lines = [ln.strip() for ln in (active or "").splitlines() if ln.strip()]
    cron_active = (active_lines[-1] if active_lines else "inactive") if ok_active else "unknown"
    cron_line = out.strip() if ok else ""
    installed = bool(cron_line)
    daemon_ok = cron_active == "active"
    return {
        "active": "active" if (installed and daemon_ok) else "inactive",
        "installed": installed,
        "cron_daemon_active": cron_active,
        "cron_line": cron_line,
    }
