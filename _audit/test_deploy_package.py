#!/usr/bin/env python3
"""Verify VM deployment packaging for the modularized pnu/ package and setup_cloud.sh."""

import importlib.util
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

spec = importlib.util.spec_from_file_location("cm", os.path.join(ROOT, "cloud_manager.py"))
assert spec and spec.loader
cm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cm)

fails = []


def check(label, cond, detail=""):
    if cond:
        print(f"  [PASS] {label}")
    else:
        print(f"  [FAIL] {label}" + (f" -- {detail}" if detail else ""))
        fails.append(label)


# 1. setup_cloud.sh passes bash -n
p_sh = subprocess.run(["bash", "-n", os.path.join(ROOT, "setup_cloud.sh")],
                      capture_output=True, text=True)
check("setup_cloud.sh passes bash -n syntax check", p_sh.returncode == 0, p_sh.stderr)

# 2. _deploy_to_vm packages pnu/ cleanly (no __pycache__ / .pyc) and unpacks atomically
with tempfile.TemporaryDirectory() as stage_dir:
    captured_cmds = []
    tar_members = []
    unpacked_ok = False

    def fake_run_gcloud(args, timeout=120):
        captured_cmds.append(list(args))
        # Intercept the pnu tarball upload BEFORE _deploy_to_vm cleans up the temp file
        if len(args) >= 5 and args[:2] == ["compute", "scp"] and "pnu_pkg.tar.gz" in args[5]:
            local_tar = args[4]
            with tarfile.open(local_tar, "r:gz") as tf:
                tar_members.extend(tf.getnames())
                tf.extractall(stage_dir, filter="data")
        return True, "ok\n", ""

    handler = cm.Handler.__new__(cm.Handler)
    with patch.object(cm.gcloud_cli, "get_vm_home", return_value="/home/testuser"), \
         patch.object(cm.gcloud_cli, "run_gcloud", side_effect=fake_run_gcloud):
        ok, out, err = handler._deploy_to_vm("us-central1-a")

    check("_deploy_to_vm returns ok=True", ok is True, f"err={err!r}")
    check("pnu tarball includes pnu/__init__.py and pnu/pipeline.py",
          "pnu/__init__.py" in tar_members and "pnu/pipeline.py" in tar_members
          and "pnu/fetchers/sec.py" in tar_members,
          f"members={tar_members[:10]}")
    check("pnu tarball excludes __pycache__ and .pyc files",
          not any("__pycache__" in m or m.endswith(".pyc") for m in tar_members),
          str([m for m in tar_members if "__pycache__" in m or m.endswith(".pyc")]))
    ssh_cmds = [" ".join(c) for c in captured_cmds if c[:2] == ["compute", "ssh"]]
    check("VM unpacks pnu/ atomically via pnu.new + pnu.old -> mv pnu.new/pnu pnu",
          any("pnu.new" in c and "pnu.old" in c and "mv pnu.new/pnu pnu" in c for c in ssh_cmds),
          str(ssh_cmds))
    pnu_unpack_idx = next((i for i, c in enumerate(captured_cmds)
                           if c[:2] == ["compute", "ssh"] and "mv pnu.new/pnu pnu" in " ".join(c)), -1)
    nu_scp_idx = next((i for i, c in enumerate(captured_cmds)
                       if c[:2] == ["compute", "scp"] and c[4].endswith("news_updater.py")), -1)
    check("pnu/ is unpacked BEFORE news_updater.py is copied (no broken-import window)",
          0 <= pnu_unpack_idx < nu_scp_idx,
          f"pnu_unpack_idx={pnu_unpack_idx} nu_scp_idx={nu_scp_idx}")

    # 3. Copy news_updater.py next to unpacked pnu/ in isolated dir and run setup_cloud.sh's exact import check
    shutil.copy2(os.path.join(ROOT, "news_updater.py"), os.path.join(stage_dir, "news_updater.py"))
    monitor = os.path.join(stage_dir, "news_updater.py")
    p_imp = subprocess.run(
        [sys.executable, "-c",
         f"import importlib.util; s=importlib.util.spec_from_file_location('nu',{monitor!r}); "
         f"m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
         f"assert hasattr(m, 'main') and hasattr(m, 'select_push_items')"],
        cwd=tempfile.gettempdir(),
        capture_output=True, text=True, timeout=30,
    )
    check("unpacked VM bundle passes setup_cloud.sh import smoke test from /tmp",
          p_imp.returncode == 0, p_imp.stderr)

    p_cli = subprocess.run(
        [sys.executable, monitor, "--dump-news", "--no-write"],
        cwd=stage_dir, capture_output=True, text=True, timeout=30,
    )
    check("unpacked VM bundle runs --dump-news --no-write cleanly",
          p_cli.returncode == 0 and p_cli.stdout.strip() == "[]",
          f"rc={p_cli.returncode} out={p_cli.stdout!r} err={p_cli.stderr!r}")

print()
print("RESULT: " + ("ALL CHECKS PASSED" if not fails else f"{len(fails)} FAILURE(S)"))
sys.exit(1 if fails else 0)
