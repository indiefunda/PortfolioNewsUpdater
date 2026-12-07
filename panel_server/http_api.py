"""HTTP API server and VM action handlers for the local management panel."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from . import config_store, gcloud_cli

_AUTH_LOCK = threading.Lock()
_AUTH_SESSION: dict[str, Any] | None = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _origin_ok(self) -> bool:
        """
        Refuse DNS-rebinding and cross-site requests.

        Every request must present a loopback Host header matching our port, and
        any Origin/Referer present must be the panel's own loopback origin.
        """
        allowed_hosts = ("127.0.0.1", "localhost", "::1")
        our_port = int(getattr(self.server, "server_port", config_store.PORT) or config_store.PORT)

        raw_host = str(self.headers.get("Host") or "").strip()
        try:
            parsed_host = urlparse("http://" + raw_host)
            host = (parsed_host.hostname or "").lower()
            host_port = parsed_host.port
        except ValueError:
            host = ""
            host_port = None
        if host not in allowed_hosts or (host_port is not None and host_port != our_port):
            self._send_json(
                {"ok": False, "error":
                 "Refused: this endpoint only answers requests addressed to localhost."},
                403,
            )
            return False

        def same_origin(value: str | None) -> bool | None:
            if value is None:
                return None
            text = str(value).strip()
            if not text or text.lower() == "null":
                return False
            try:
                parsed = urlparse(text)
            except Exception:
                return False
            if parsed.scheme not in ("http", "https"):
                return False
            hostname = (parsed.hostname or "").lower()
            try:
                port = parsed.port
            except ValueError:
                return False
            if port is None:
                port = 443 if parsed.scheme == "https" else 80
            return hostname in allowed_hosts and port == our_port

        for header in ("Origin", "Referer"):
            verdict = same_origin(self.headers.get(header))
            if verdict is False:
                self._send_json(
                    {"ok": False, "error": "Refused: cross-site request blocked."},
                    403,
                )
                return False
        return True

    def _read_json_body(self) -> tuple[dict[str, Any] | None, str | None]:
        """Read+parse a JSON object body, returning (dict, error_message)."""
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            return None, "Bad Content-Length header."
        if length < 0 or length > 8 * 1024 * 1024:
            return None, "Request body missing or too large."
        try:
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            parsed = json.loads(raw) if raw.strip() else {}
        except Exception as exc:
            return None, "Could not parse the request body as JSON (%s)." % exc
        if not isinstance(parsed, dict):
            return None, "Request body must be a JSON object."
        return parsed, None

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if not self._origin_ok():
            return
        if parsed.path in config_store.POST_ONLY_API:
            self._send_json({"ok": False, "error": "This endpoint requires POST."}, 405)
            return
        if parsed.path in ("/", "/index.html"):
            self._send_html(config_store.load_panel_html())
        elif parsed.path == "/api/ping":
            self._send_json({"ok": True, "app": "portfolio-news-updater",
                             "panel_version": 2, "pnu_deploy": True})
        elif parsed.path == "/api/config":
            secrets = config_store.load_secrets()
            masked: dict[str, str] = {}
            for key in config_store.SECRET_KEYS:
                value = str(secrets.get(key) or "")
                masked[key] = config_store.SECRET_MASK if value else ""
            cfg_now = config_store.load_config()
            read_errors = config_store._current_read_errors()
            self._send_json({
                "config": cfg_now,
                "secrets": masked,
                "secrets_masked": True,
                "read_errors": read_errors,
                "defaults": config_store.DEFAULT_CONFIG,
            })
        elif parsed.path == "/api/status":
            self._send_json({
                "gcloud": gcloud_cli.gcloud_available(),
                "auth": gcloud_cli.auth_status(),
                "vm": gcloud_cli.vm_status(),
            })
        elif parsed.path == "/api/logs":
            logs, logs_error = gcloud_cli.fetch_vm_run_history()
            self._send_json({"ok": not logs_error, "logs": logs, "error": logs_error})
        elif parsed.path == "/api/cron":
            self._send_json({"ok": True, "cron": gcloud_cli.fetch_vm_cron_status()})
        elif parsed.path == "/api/news":
            self._handle_news()
        elif parsed.path == "/api/effective_meta":
            self._handle_effective_meta()
        elif parsed.path == "/api/lookup":
            self._handle_lookup()
        elif parsed.path == "/api/tavily":
            self._handle_tavily_usage()
        else:
            self._send_json({"error": "not found"}, 404)

    def _handle_auth(self) -> None:
        """Start `gcloud auth login --no-launch-browser` keeping the PKCE child alive."""
        global _AUTH_SESSION
        gcloud = gcloud_cli._find_gcloud()
        if not gcloud:
            self._send_json({
                "ok": False, "url": None, "authed": False, "account": None,
                "output": "gcloud not found. Install the Google Cloud CLI.",
            })
            return
        with _AUTH_LOCK:
            old = _AUTH_SESSION
            _AUTH_SESSION = None
        if old and old.get("proc") is not None:
            gcloud_cli._kill_process_tree(old["proc"])
        try:
            proc: subprocess.Popen[str] = subprocess.Popen(
                [gcloud, "auth", "login", "--no-launch-browser", "--brief"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            self._send_json({
                "ok": False, "url": None, "authed": False, "account": None,
                "output": f"Could not run gcloud: {exc}",
            })
            return

        ready = threading.Event()
        session: dict[str, Any] = {"proc": proc, "lines": [], "url": None, "thread": None}

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    session["lines"].append(line)
                    s = line.strip()
                    if (session["url"] is None and s.startswith("https://")
                            and ("accounts.google.com" in s or "oauth" in s.lower())):
                        session["url"] = s
                        ready.set()
            except Exception:
                pass
            finally:
                ready.set()

        t = threading.Thread(target=_reader, daemon=True)
        session["thread"] = t
        t.start()
        ready.wait(timeout=25)

        url = session["url"]
        text = "\n".join(session["lines"]).strip()
        if url and proc.poll() is None:
            with _AUTH_LOCK:
                _AUTH_SESSION = session
            try:
                webbrowser.open(url)
            except Exception:
                pass
        elif proc.poll() is None:
            gcloud_cli._kill_process_tree(proc)
            t.join(timeout=3)
            text = "\n".join(session["lines"]).strip()
        auto = gcloud_cli.auth_status()
        self._send_json({
            "ok": True,
            "url": url,
            "authed": bool(auto.get("authed")),
            "account": auto.get("account"),
            "output": text[-800:],
        })

    def _handle_auth_code(self) -> None:
        """Finish `gcloud auth login` by feeding the code to the live PKCE process."""
        global _AUTH_SESSION
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        code = str((data or {}).get("code") or "").strip()
        if not code:
            self._send_json({"ok": False, "error": "No verification code given."}, 400)
            return
        if not re.fullmatch(r"[A-Za-z0-9_/+\-=]{4,256}", code):
            self._send_json(
                {"ok": False, "error": "That does not look like a verification code."},
                400,
            )
            return
        with _AUTH_LOCK:
            session = _AUTH_SESSION
            _AUTH_SESSION = None
        proc = session.get("proc") if session else None
        if proc is None or proc.poll() is not None:
            self._send_json(
                {"ok": False, "error":
                 "Login session expired or not started - click Authenticate to Google again."},
                400,
            )
            return
        ok = False
        err_msg = ""
        try:
            assert proc.stdin is not None
            proc.stdin.write(code + "\n")
            proc.stdin.flush()
            proc.stdin.close()
            rc = proc.wait(timeout=60)
            ok = rc == 0
        except subprocess.TimeoutExpired:
            gcloud_cli._kill_process_tree(proc)
            err_msg = "Timed out waiting for gcloud to verify the code."
        except Exception as exc:
            gcloud_cli._kill_process_tree(proc)
            err_msg = f"Could not send code to gcloud: {exc}"
        if session and session.get("thread"):
            session["thread"].join(timeout=5)
        output = "\n".join((session or {}).get("lines") or []).strip()
        status = gcloud_cli.auth_status()
        authed = bool(ok and status.get("authed"))
        self._send_json({
            "ok": authed,
            "account": status.get("account"),
            "error": "" if authed else (err_msg or output[-400:] or "Login failed."),
            "output": output[-400:],
        })

    def _handle_create_vm(self) -> None:
        project = gcloud_cli.get_project()
        if not project:
            self._send_json({
                "ok": False,
                "error": (
                    "No Google Cloud project found. First open "
                    "https://console.cloud.google.com once, accept the terms and "
                    "enable billing (the Always-Free tier stays free), then come "
                    "back here and click Authenticate again."
                ),
            })
            return
        ok_api, out_api, err_api = gcloud_cli.run_gcloud(
            ["services", "enable", "compute.googleapis.com", "--project", project, "--quiet"],
            timeout=120,
        )
        api_note = ""
        if not ok_api:
            api_note = (
                f"  [warn] Could not enable Compute Engine API: "
                f"{(err_api or out_api).strip()[:200]}\n"
            )
        existing = gcloud_cli.vm_status()
        if existing:
            ok, out, err = self._deploy_to_vm(project)
            self._send_json({
                "ok": ok,
                "error": "" if ok else (err or out).strip()[-500:],
                "output": f"VM already exists (status: {existing}).\n" + out + err,
            })
            return
        ok, out, err = False, "", ""
        created_zone: str | None = None
        for zone in config_store.VM_ZONES:
            ok, out, err = gcloud_cli.run_gcloud(
                [
                    "compute", "instances", "create", config_store.VM_NAME,
                    "--zone", zone, "--machine-type", config_store.VM_MACHINE,
                    "--image-family", config_store.VM_IMAGE, "--image-project", "debian-cloud",
                    "--boot-disk-size", "10GB", "--tags", "http-server", "--quiet",
                ],
                timeout=300,
            )
            if ok:
                created_zone = zone
                break
            if "ZONE_RESOURCE_POOL_EXHAUSTED" not in err and "resource_availability" not in err:
                break
        if api_note:
            out = api_note + out
        if ok:
            ok2, out2, err2 = self._deploy_to_vm(project)
            ok = ok2
            out += out2
            err += err2
            if created_zone:
                out = f"(created in zone {created_zone})\n" + out
        self._send_json({
            "ok": ok,
            "error": "" if ok else (err or out).strip()[-500:],
            "output": out + err,
        })

    @staticmethod
    def _ssh_err(ok: bool, out: str, err: str) -> str:
        if ok:
            return ""
        combined = (err or "").strip() or (out or "").strip()
        return combined[-500:] if combined else "Remote command failed."

    def _deploy_to_vm(self, project: str) -> tuple[bool, str, str]:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            return False, "", "VM not found."
        running, why = gcloud_cli.ensure_vm_running(zone)
        if not running:
            return False, "", why
        home = gcloud_cli.get_vm_home(zone)
        if not home:
            return (
                False, "",
                "Could not determine the server's home directory over SSH (is the VM still booting?).",
            )
        out, err = "", ""
        # Deploy the modular `pnu/` package FIRST (atomic tarball swap via
        # `pnu.old`) so `news_updater.py` is never present on the VM without a
        # matching `pnu/` directory if cron fires mid-deploy or SCP fails.
        pnu_dir = os.path.join(config_store.BASE_DIR, "pnu")
        if not os.path.isdir(pnu_dir):
            return False, "", "Local pnu/ package directory is missing - refusing to deploy."
        if True:
            import tarfile
            import tempfile as _tf
            tar_path: str | None = None
            try:
                fd, tar_path = _tf.mkstemp(prefix="pnu_pkg_", suffix=".tar.gz")
                os.close(fd)
                with tarfile.open(tar_path, "w:gz") as tf:
                    def _filter(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
                        parts = ti.name.split("/")
                        if "__pycache__" in parts or ti.name.endswith(".pyc"):
                            return None
                        return ti
                    tf.add(pnu_dir, arcname="pnu", filter=_filter)
                ok, o, e = gcloud_cli.run_gcloud(
                    ["compute", "scp", "--zone", zone, tar_path,
                     f"{config_store.VM_NAME}:{home}/pnu_pkg.tar.gz", "--quiet"],
                    timeout=180,
                )
                out += o
                err += e
                if not ok:
                    return False, out, err + "\nUpload failed while copying pnu package."
                ok, o, e = gcloud_cli.run_gcloud(
                    ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
                     "--command",
                     "cd ~ && rm -rf pnu.new pnu.old && mkdir -p pnu.new && "
                     "tar -xzf pnu_pkg.tar.gz -C pnu.new && "
                     "(test ! -e pnu || mv pnu pnu.old) && "
                     "mv pnu.new/pnu pnu && rm -rf pnu.old pnu.new pnu_pkg.tar.gz",
                     "--quiet"],
                    timeout=120,
                )
                out += o
                err += e
                if not ok:
                    return False, out, err + "\nFailed to unpack pnu package on the server."
            finally:
                if tar_path and os.path.exists(tar_path):
                    try:
                        os.remove(tar_path)
                    except OSError:
                        pass
        files = [
            "news_updater.py", "news_web.py", "requirements.txt", "setup_cloud.sh",
            "config_local.json", "secrets_local.json",
        ]
        for f in files:
            src = os.path.join(config_store.BASE_DIR, f)
            if os.path.exists(src):
                ok, o, e = gcloud_cli.run_gcloud(
                    ["compute", "scp", "--zone", zone, src, f"{config_store.VM_NAME}:{home}/", "--quiet"],
                    timeout=180,
                )
                out += o
                err += e
                if not ok:
                    return False, out, err + "\nUpload failed while copying %s." % f
        ok, o, e = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", "cd ~ && chmod 600 secrets_local.json 2>/dev/null || true; bash setup_cloud.sh",
             "--quiet"],
            timeout=900,
        )
        out += o
        err += e
        return ok, out, err

    @staticmethod
    def _firebase_sync_suffix(reconcile: bool = False) -> str:
        """If Firebase hosting sync is active on the VM (web_sync_manifest.json
        exists), push DB changes immediately so the hosted page doesn't lag
        behind manual runs or purges until the next cron tick."""
        rec = " --reconcile" if reconcile else ""
        return (
            " && if [ -f ~/web_sync_manifest.json ]; then "
            f"python3 news_web.py --sync-firebase{rec} 2>&1 || true; fi"
        )

    def _handle_run_now(self, snapshot: bool = False) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        running, why = gcloud_cli.ensure_vm_running(zone)
        if not running:
            self._send_json({"ok": False, "error": why})
            return
        extra = " --snapshot" if snapshot else ""
        sync = self._firebase_sync_suffix(reconcile=False)
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", f"cd ~ && python3 news_updater.py --force{extra} 2>&1{sync}", "--quiet"],
            timeout=1800,
        )
        self._send_json({"ok": ok, "error": self._ssh_err(ok, out, err), "output": out + err})

    def _handle_effective_meta(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", "cd ~ && python3 news_updater.py --dump-effective-meta 2>/dev/null || echo '{}'",
             "--quiet"],
            timeout=180,
        )
        if not ok:
            self._send_json({"ok": False, "error": (err or "SSH failed").strip()[:300]})
            return
        try:
            data = json.loads(out)
        except Exception:
            self._send_json({"ok": False, "error": "Could not parse the effective metadata."})
            return
        self._send_json({"ok": True, "meta": data if isinstance(data, dict) else {}})

    def _handle_news(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", "cd ~ && python3 news_updater.py --dump-news 2>/dev/null", "--quiet"],
            timeout=90,
        )
        if not ok:
            self._send_json({"ok": False, "error": (err or "SSH failed").strip()[:400]})
            return
        try:
            data = json.loads(out)
            self._send_json({"ok": True, "news": data if isinstance(data, list) else []})
        except Exception:
            self._send_json({"ok": False, "error": "Could not parse stored news from the server."})

    def _handle_lookup(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", "cd ~ && python3 news_updater.py --dump-lookup 2>/dev/null || echo '{}'",
             "--quiet"],
            timeout=90,
        )
        if not ok:
            self._send_json({"ok": False, "error": (err or "SSH failed").strip()[:400]})
            return
        try:
            data = json.loads(out)
            self._send_json({"ok": True, "lookup": data if isinstance(data, dict) else {}})
        except Exception:
            self._send_json({"ok": False, "error": "Could not parse company lookup from the server."})

    def _handle_tavily_usage(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", "cd ~ && python3 news_updater.py --dump-usage 2>/dev/null || echo '{}'",
             "--quiet"],
            timeout=60,
        )
        if not ok:
            self._send_json({"ok": False, "error": (err or "SSH failed").strip()[:400]})
            return
        try:
            data = json.loads(out)
            if "tavily" in data and "exa" in data:
                data.setdefault("deepseek", {})
                self._send_json({"ok": True, "usage": data})
            else:
                self._send_json({"ok": True, "usage": {"tavily": data, "exa": {}, "deepseek": {}}})
        except Exception:
            self._send_json({"ok": False, "error": "Could not parse usage from the server."})

    def _handle_rediscover(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", "cd ~ && python3 news_updater.py --rediscover 2>&1", "--quiet"],
            timeout=600,
        )
        tail = (out + err).strip().splitlines()
        tail = tail[-15:] if len(tail) > 15 else tail
        self._send_json({"ok": ok, "error": self._ssh_err(ok, out, err), "output": "\n".join(tail)})

    def _handle_purge_junk(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        sync = self._firebase_sync_suffix(reconcile=True)
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", f"cd ~ && python3 news_updater.py --purge-junk 2>&1{sync}", "--quiet"],
            timeout=180,
        )
        tail = (out + err).strip().splitlines()
        tail = tail[-12:] if len(tail) > 12 else tail
        self._send_json({"ok": ok, "error": self._ssh_err(ok, out, err), "output": "\n".join(tail)})

    def _handle_purge_duplicates(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        dry = bool((data or {}).get("dry"))
        include_pushed = bool((data or {}).get("include_pushed"))
        flag = "--dry-run --purge-duplicates" if dry else "--purge-duplicates"
        if include_pushed:
            flag += " --include-pushed"
        sync = "" if dry else self._firebase_sync_suffix(reconcile=True)
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", f"cd ~ && python3 news_updater.py {flag} 2>&1{sync}", "--quiet"],
            timeout=240,
        )
        tail = (out + err).strip().splitlines()
        tail = tail[-24:] if len(tail) > 24 else tail
        self._send_json({
            "ok": ok, "error": self._ssh_err(ok, out, err), "dry": dry, "output": "\n".join(tail),
        })

    def _handle_regroup_events(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        dry = bool((data or {}).get("dry"))
        flag = "--dry-run --regroup-events" if dry else "--regroup-events"
        sync = "" if dry else self._firebase_sync_suffix(reconcile=True)
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", f"cd ~ && python3 news_updater.py {flag} 2>&1{sync}", "--quiet"],
            timeout=600,
        )
        tail = (out + err).strip().splitlines()
        tail = tail[-30:] if len(tail) > 30 else tail
        self._send_json({
            "ok": ok, "error": self._ssh_err(ok, out, err), "dry": dry, "output": "\n".join(tail),
        })

    def _handle_delete_news(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        payload, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return

        def clean(value: Any, allowed: set[str], maxlen: int) -> str:
            return "".join(ch for ch in str(value or "") if ch in allowed)[:maxlen]

        ticker = clean((payload or {}).get("ticker"), set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-~"), 24)
        source = clean(
            (payload or {}).get("source"),
            set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"),
            24,
        )
        item_hash = clean((payload or {}).get("item_hash"), set("0123456789abcdef"), 64)
        pushed = bool((payload or {}).get("pushed"))
        if not ticker or not item_hash:
            self._send_json({"ok": False, "error": "Missing ticker or item hash."})
            return
        mode = "--delete-news-pushed" if pushed else "--delete-news"
        arg = f"{ticker}|{source}|{item_hash}"
        sync = self._firebase_sync_suffix(reconcile=False)
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", f"cd ~ && python3 news_updater.py {mode}='{arg}' 2>&1{sync}", "--quiet"],
            timeout=180,
        )
        text = (out + err).strip()
        deleted = 0
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    deleted = int(json.loads(line).get("deleted", 0))
                    break
                except Exception:
                    continue
        self._send_json({
            "ok": ok and deleted > 0,
            "deleted": deleted,
            "error": "" if deleted else (text or "nothing deleted"),
            "output": text,
        })

    def _handle_adhoc_scan(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        ticker = "".join(
            ch for ch in str((data or {}).get("ticker") or "")
            if ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-"
        )[:12].upper()
        try:
            days = max(7, min(365, int((data or {}).get("days", 75))))
        except (TypeError, ValueError):
            days = 75
        if not ticker:
            self._send_json({"ok": False, "error": "No ticker given."}, 400)
            return
        running, why = gcloud_cli.ensure_vm_running(zone)
        if not running:
            self._send_json({"ok": False, "error": why})
            return
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", f"cd ~ && python3 news_updater.py --adhoc-scan={ticker}:{days} 2>&1",
             "--quiet"],
            timeout=900,
        )
        text = (out + err).strip()
        result = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    result = json.loads(line)
                    break
                except Exception:
                    continue
        if result is None:
            self._send_json({
                "ok": False,
                "error": "The scan produced no result.",
                "log": text.splitlines()[-20:],
            })
            return
        self._send_json(result)

    def _handle_translate(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, error = self._read_json_body()
        if error:
            self._send_json({"ok": False, "error": error}, 400)
            return
        texts = [str(t)[:500] for t in (data or {}).get("texts", []) if str(t).strip()][:20]
        if not texts:
            self._send_json({"ok": False, "error": "No text given."}, 400)
            return
        running, why = gcloud_cli.ensure_vm_running(zone)
        if not running:
            self._send_json({"ok": False, "error": why})
            return
        payload = json.dumps({"texts": texts}, ensure_ascii=False)
        cmd = (
            "cd ~ && tmp=$(mktemp /tmp/nu_texts.XXXXXX.json) && "
            "trap 'rm -f \"$tmp\"' EXIT && cat > \"$tmp\" && "
            "python3 news_updater.py --translate-texts=\"$tmp\" 2>&1"
        )
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME, "--command", cmd, "--quiet"],
            timeout=180,
            input_text=payload,
        )
        translations: list[str] = []
        for line in reversed((out + err).splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    translations = json.loads(line).get("translations", [])
                    break
                except Exception:
                    continue
        self._send_json({
            "ok": bool(translations),
            "translations": translations,
            "error": "" if translations else ((err or out).strip()[-300:]),
        })

    def _handle_translate_stored(self) -> None:
        zone = gcloud_cli.find_vm_zone()
        if not zone:
            self._send_json({"ok": False, "error": "VM not found. Create the server first."})
            return
        data, _ = self._read_json_body()
        try:
            limit = max(1, min(400, int((data or {}).get("limit", 150))))
        except (TypeError, ValueError):
            limit = 150
        running, why = gcloud_cli.ensure_vm_running(zone)
        if not running:
            self._send_json({"ok": False, "error": why})
            return
        ok, out, err = gcloud_cli.run_gcloud(
            ["compute", "ssh", "--zone", zone, config_store.VM_NAME,
             "--command", f"cd ~ && python3 news_updater.py --translate={limit} 2>&1", "--quiet"],
            timeout=600,
        )
        result: dict[str, Any] = {}
        for line in reversed((out + err).splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    result = json.loads(line)
                    break
                except Exception:
                    continue
        self._send_json({
            "ok": bool(result.get("ok")),
            "translated": result.get("translated", 0),
            "considered": result.get("considered", 0),
            "error": "" if result.get("ok") else ((err or out).strip()[-300:]),
        })

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._origin_ok():
            return
        ctype = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(
                {"ok": False, "error": "Refused: Content-Type must be application/json."},
                415,
            )
            return
        if parsed.path == "/api/adhoc_scan":
            self._handle_adhoc_scan()
            return
        if parsed.path == "/api/translate":
            self._handle_translate()
            return
        if parsed.path == "/api/translate_stored":
            self._handle_translate_stored()
            return
        if parsed.path == "/api/run_now":
            self._handle_run_now(snapshot="snapshot=1" in parsed.query)
            return
        if parsed.path == "/api/create_vm":
            if not config_store.CONFIG_LOCK.acquire(blocking=False):
                self._send_json(
                    {"ok": False, "error":
                     "Another deploy/upload is already running - wait for it to finish."},
                    409,
                )
                return
            try:
                self._handle_create_vm()
            finally:
                config_store.CONFIG_LOCK.release()
            return
        if parsed.path == "/api/purge_junk":
            self._handle_purge_junk()
            return
        if parsed.path == "/api/purge_duplicates":
            self._handle_purge_duplicates()
            return
        if parsed.path == "/api/regroup_events":
            self._handle_regroup_events()
            return
        if parsed.path == "/api/rediscover":
            self._handle_rediscover()
            return
        if parsed.path == "/api/auth":
            self._handle_auth()
            return
        if parsed.path == "/api/auth_code":
            self._handle_auth_code()
            return
        if parsed.path == "/api/delete_news":
            self._handle_delete_news()
            return
        if parsed.path == "/api/upload":
            data, error = self._read_json_body()
            if error or data is None:
                self._send_json({"ok": False, "error": error or "Invalid JSON body."}, 400)
                return
            if not config_store.CONFIG_LOCK.acquire(blocking=False):
                self._send_json(
                    {"ok": False, "error":
                     "Another upload is already running - wait for it to finish."},
                    409,
                )
                return
            try:
                self._handle_upload(data)
            finally:
                config_store.CONFIG_LOCK.release()
            return
        self._send_json({"error": "not found"}, 404)

    def _handle_upload(self, data: dict[str, Any]) -> None:
        cfg = config_store.load_config()
        secrets = config_store.load_secrets()
        read_errors = config_store._current_read_errors()
        if read_errors:
            bad = ", ".join(sorted(read_errors))
            self._send_json(
                {"ok": False, "error":
                 f"Refusing to overwrite {bad} because it could not be read "
                 f"({next(iter(read_errors.values()))}). Fix the JSON file first."},
                409,
            )
            return
        cfg["tickers"] = [
            "".join(c for c in str(t).strip().upper() if c.isascii() and (c.isalnum() or c in ".-"))
            for t in data.get("tickers", []) if str(t).strip()
        ]
        deduped: list[str] = []
        for t in cfg["tickers"]:
            if t and t not in deduped:
                deduped.append(t)
        if not deduped:
            self._send_json(
                {"ok": False, "error":
                 "Refusing to save an empty watchlist. Add at least "
                 "one ticker (or switch the updater off instead)."},
                400,
            )
            return
        cfg["tickers"] = deduped
        cfg["enabled"] = bool(data.get("enabled", True))
        for key, lo, hi in (
            ("initial_lookback_hours", 1, 720),
            ("max_items_per_run", 1, 500),
            ("max_digest_items", 1, 100),
            ("lookup_refresh_days", 1, 365),
        ):
            if key in data and data[key] is not None:
                try:
                    cfg[key] = max(lo, min(hi, int(data[key])))
                except (TypeError, ValueError):
                    pass
        cfg["ai_provider"] = data.get("ai_provider", cfg.get("ai_provider", "deepseek"))
        cfg["ai_model"] = data.get("ai_model", cfg.get("ai_model", "deepseek-v4-flash"))
        cfg["ai_base_url"] = data.get("ai_base_url", cfg.get("ai_base_url", "https://api.deepseek.com"))
        posted_meta = data.get("ticker_meta")
        if isinstance(posted_meta, dict):
            by_upper = {str(k).strip().upper(): v for k, v in posted_meta.items() if isinstance(v, dict)}
            cfg["ticker_meta"] = {t: by_upper[t] for t in deduped if t in by_upper}
        else:
            old_meta = {str(k).strip().upper(): v for k, v in (cfg.get("ticker_meta") or {}).items()}
            cfg["ticker_meta"] = {t: old_meta[t] for t in deduped if t in old_meta}
        feeds = cfg.get("rss_feeds") or {}
        by_upper_feeds = {str(k).strip().upper(): v for k, v in feeds.items()}
        cfg["rss_feeds"] = {t: by_upper_feeds[t] for t in deduped if t in by_upper_feeds}
        if "web_allowed_emails" in data:
            raw = data.get("web_allowed_emails")
            if isinstance(raw, str):
                raw = re.split(r"[,\s;]+", raw)
            emails: list[str] = []
            for e in (raw or []):
                e = str(e).strip().lower()
                if e and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e) and e not in emails:
                    emails.append(e)
            cfg["web_allowed_emails"] = emails
        cfg["push_mode"] = data.get("push_mode", cfg.get("push_mode", "all"))
        for key, lo, hi in (
            ("push_min_score", 1, 10),
            ("push_min_importance", 1, 10),
            ("push_max_per_ticker", 1, 20),
            ("news_retention_days", 1, 365),
            ("tavily_max_daily_searches", 0, 1000),
            ("tavily_max_monthly_searches", 0, 30000),
            ("tavily_min_free_items", 0, 50),
            ("deepseek_max_daily_searches", 0, 2000),
            ("deepseek_max_monthly_searches", 0, 60000),
        ):
            if key in data and data[key] is not None:
                try:
                    cfg[key] = max(lo, min(hi, int(data[key])))
                except (TypeError, ValueError):
                    pass
        news_ret = int(cfg.get("news_retention_days") or 21)
        if "seen_retention_days" in data and data["seen_retention_days"] is not None:
            try:
                cfg["seen_retention_days"] = max(news_ret, min(730, int(data["seen_retention_days"])))
            except (TypeError, ValueError):
                cfg["seen_retention_days"] = max(news_ret, int(cfg.get("seen_retention_days") or news_ret))
        else:
            cfg["seen_retention_days"] = max(news_ret, int(cfg.get("seen_retention_days") or news_ret))
        if "web_url" in data:
            wurl = str(data.get("web_url") or "").strip()
            if wurl and not re.match(r"^https?://", wurl, re.IGNORECASE):
                self._send_json(
                    {"ok": False, "error":
                     "web_url must start with http:// or https:// (or be empty)."},
                    400,
                )
                return
            cfg["web_url"] = wurl
            config_store.write_web_url_file(cfg["web_url"])
        for key in config_store.SECRET_KEYS:
            if key not in data:
                continue
            value = str(data[key] or "").strip()
            if value == config_store.SECRET_MASK:
                continue
            secrets[key] = value
        config_store.save_config(cfg)
        config_store.save_secrets(secrets)
        project = gcloud_cli.get_project()
        if not project:
            self._send_json({
                "ok": False,
                "saved_locally": True,
                "error": (
                    "Config saved on this PC, but no Google Cloud project was "
                    "found so nothing was uploaded. First open "
                    "https://console.cloud.google.com once, accept the terms and "
                    "enable billing (the Always-Free tier stays free), then click "
                    "Authenticate again."
                ),
            })
            return
        ok, out, err = self._deploy_to_vm(project)
        msg = err or ("" if ok else out)
        if not ok:
            msg = (
                "Config saved on this PC, but uploading to the server FAILED "
                "(some files may have been partially copied; re-upload once the "
                "server is reachable).\n\n" + msg
            )
        self._send_json({"ok": ok, "saved_locally": True, "error": msg, "output": out + err})


def main() -> None:
    if not gcloud_cli.gcloud_available():
        print("=" * 50)
        print(" gcloud is not installed.")
        print(" Install it: https://cloud.google.com/sdk/docs/install")
        print("=" * 50)
        return
    host = "127.0.0.1"
    server: ThreadingHTTPServer | None = None
    port = config_store.PORT

    def probe_panel(p: int) -> str:
        """Return 'current', 'stale', or '' for a panel listening on port `p`."""
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{p}/api/ping", timeout=3) as resp:
                raw = resp.read(512)
            if b"portfolio-news-updater" not in raw:
                return ""
            try:
                info = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(info, dict) and info.get("pnu_deploy") is True:
                    return "current"
            except Exception:
                pass
            return "stale"
        except Exception:
            return ""

    def write_panel_url(u: str) -> None:
        try:
            with open(os.path.join(config_store.BASE_DIR, config_store.PANEL_URL_FILE), "w",
                      encoding="utf-8") as f:
                f.write(u)
        except OSError:
            pass

    for candidate in (config_store.PORT, 8002, 8003):
        state_p = probe_panel(candidate)
        if state_p == "stale":
            url = f"http://localhost:{candidate}"
            print("=" * 64)
            print(f" An OLDER panel is still running on {url}")
            print(" It predates the modular pnu/ deploy and MUST NOT be reused")
            print(" (uploading from it would break news_updater.py on the VM).")
            print(" Close the old panel window (or: taskkill /F /IM python.exe)")
            print(" and run start_cloud.bat again.")
            print("=" * 64)
            sys.exit(1)
        if state_p == "current":
            url = f"http://localhost:{candidate}"
            write_panel_url(url)
            print("=" * 56)
            print(f" A panel is ALREADY running: {url}")
            print(" Reusing it (no second panel was started).")
            print("=" * 56)
            return

    for candidate in (config_store.PORT, 8002, 8003):
        try:
            server = ThreadingHTTPServer((host, candidate), Handler)
            port = candidate
            break
        except OSError as exc:
            if probe_panel(candidate):
                url = f"http://localhost:{candidate}"
                write_panel_url(url)
                print("=" * 56)
                print(f" A panel is ALREADY running on {url}")
                print(" Nothing was started, to avoid two panels fighting.")
                print(" Close the existing panel window (or: taskkill /F /IM python.exe)")
                print(" and run start_cloud.bat again.")
                print("=" * 56)
                return
            print(f"  port {candidate} unavailable ({exc}); trying the next one...")
    if server is None:
        print("=" * 50)
        print(" Could not start: ports 8001-8003 are all in use.")
        print(" Close whatever is using them and run this again.")
        print("=" * 50)
        return
    if port != config_store.PORT:
        print(f"  NOTE: using port {port} instead of {config_store.PORT}.")
    url = f"http://localhost:{port}"
    write_panel_url(url)
    print(f"PortfolioNewsUpdater panel: {url}")
    try:
        web = str(config_store.load_config().get("web_url") or "").strip()
        if web:
            config_store.write_web_url_file(web)
            print(f"News web app: {web}   (also in {config_store.WEB_URL_FILE})")
        else:
            print('No news-page link set yet - add "web_url" to config_local.json.')
    except Exception:
        pass
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
