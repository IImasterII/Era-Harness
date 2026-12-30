"""Local installation check. Run with .venv/Scripts/python.exe -I -B tools/check_setup.py."""
from __future__ import annotations

import argparse
import importlib.metadata as metadata
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
CLI = VENV / "Scripts" / "era.exe"


def webview_version():
    if os.name != "nt":
        return None
    import winreg

    suffix = r"\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for hive, branch in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node"),
                         (winreg.HKEY_CURRENT_USER, "Software")):
        try:
            with winreg.OpenKey(hive, branch + suffix) as key:
                version = winreg.QueryValueEx(key, "pv")[0]
                if version and version != "0.0.0.0":
                    return version
        except OSError:
            pass
    return None


def check_cli(*, smoke=True, project=False):
    # Use an empty database and a separate working directory, even if ERA_* is inherited.
    with tempfile.TemporaryDirectory(prefix="era-check-") as tmp:
        root = Path(tmp).resolve()
        cfg = root / "config.yaml"
        cfg.write_text(json.dumps({
            "workdir": str(root / "workspace"),
            "brain": {"base_url": "http://127.0.0.1:9/v1", "dialog_engine": "native"},
            "agent": {"backend": "native", "allow_shell": False},
            "studio": {"enabled": False},
            "audio": {"always_listen": False, "speak": False, "self_voice": False},
        }), encoding="utf-8")
        env = dict(os.environ, ERA_DATA_DIR=str(root / "data"), ERA_CONFIG=str(cfg),
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
        for key in ("PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
        checks = {}
        if smoke:
            for key, query, expected in (("help", "--help", "--voice"),
                                         ("empty_queue", "Список задач", "Задач пока нет."),
                                         ("arithmetic", "Сколько будет 17 * 23?", "391")):
                result = subprocess.run([str(CLI), query], cwd=root, env=env, capture_output=True,
                                        text=True, encoding="utf-8", errors="replace", timeout=45)
                checks[key] = result.returncode == 0 and expected in result.stdout
        if project:
            for stage in ("create", "restore", "reopen"):
                result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", PROJECT, stage],
                                        cwd=root, env=env, capture_output=True, text=True,
                                        encoding="utf-8", errors="replace", timeout=45)
                checks["project_" + stage] = result.returncode == 0 and "OK" in result.stdout
                if result.returncode:
                    break
        return checks


PROJECT = """
import sys
from pathlib import Path
from era import config, project_space as space, workmode
root = Path.cwd().resolve()
if (Path(config.DATA_DIR).resolve() != root / "data"
        or Path(config.workdir()).resolve() != root / "workspace"):
    raise RuntimeError("Isolation")
stage = sys.argv[1]
if stage == "create":
    path = workmode.project_create(workmode.activate("video"), "Проверка переноса")
    (path / "sources" / "метка.txt").write_bytes(b"era")
    _, key, _ = space.current()
    space.owner_edit("save", dict(key=key, rev=0, content=dict(space.empty(), goal="Первая")))
    space.owner_edit("save", dict(key=key, rev=1, content=dict(space.empty(), goal="Вторая")))
else:
    path, key, info = space.current()
    before = space.view(key, info)
    if stage == "restore":
        if before["rev"] != 2 or before["content"]["goal"] != "Вторая":
            raise RuntimeError("Second revision")
        space.owner_edit("restore", dict(key=key, rev=2, version=1))
    now = space.view(key, info)
    if (now["rev"] != 3 or now["content"]["goal"] != "Первая"
            or space.act("history", dict(key=key, version=2))["content"]["goal"] != "Вторая"
            or (path / "sources" / "метка.txt").read_bytes() != b"era"):
        raise RuntimeError("Round trip")
print("OK")
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="Run three isolated CLI checks.")
    parser.add_argument("--project", action="store_true",
                        help="Create a temporary project, restore a plan revision and reopen it.")
    parser.add_argument("--capabilities", action="store_true",
                        help="Check configured tools locally without starting any model.")
    parser.add_argument("--nodes", action="store_true",
                        help="Also compare with /object_info on an already running local ComfyUI.")
    args = parser.parse_args()
    spec = importlib.util.find_spec("era")
    checks = {
        "windows_x64": sys.platform == "win32" and platform.machine().lower() in ("amd64", "x86_64")
                       and sys.maxsize > 2**32,
        "project_venv": Path(sys.prefix).resolve() == VENV.resolve(),
        "project_import": bool(spec and spec.origin and
                               Path(spec.origin).resolve() == ROOT / "era/__init__.py"),
        "era_exe": CLI.is_file(),
        "source_tree": all((ROOT / name).is_file() for name in (
            "uv.lock", "config.example.yaml", "start_era.bat", "era/ui/index.html",
            "modes/video/mode.yaml", "assets/video/techniques.json", "plugins/README.md")),
    }
    report = {
        "python": platform.python_version(),
        "core": checks,
        "webview2_registry": webview_version(),
        "on_path": {name: bool(shutil.which(name)) for name in
                    ("uv", "ffmpeg", "ffprobe", "nvidia-smi", "strata")},
        "overrides": {name: bool(os.getenv(name)) for name in
                      ("ERA_CONFIG", "ERA_DATA_DIR", "UV_PROJECT_ENVIRONMENT")},
        "config_in_root": (ROOT / "config.yaml").is_file(),
        "free_disk_gib": round(shutil.disk_usage(ROOT).free / 2**30, 1),
    }
    packages = {}
    for name in ("era-harness", "deepseek-harness-sdk", "deepseek-harness-runtime-bin",
                 "numpy", "opencv-python-headless", "torch", "pywebview", "playwright", "cadquery", "nlopt",
                 "python-pptx"):
        try:
            packages[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            packages[name] = None
    report["packages"] = packages
    if (args.capabilities or args.nodes) and all(checks.values()):
        try:
            from era import capabilities

            report["capabilities"] = capabilities.report(nodes=args.nodes)
        except Exception as error:
            # A YAML error may include arbitrary personal values. Never dump it.
            report["capabilities_error"] = type(error).__name__
            checks["capabilities"] = False
    if (args.smoke or args.project) and all(checks.values()):
        try:
            checks.update(check_cli(smoke=args.smoke, project=args.project))
        except (OSError, subprocess.SubprocessError) as error:
            # Do not serialize user paths or subprocess logs into a report.
            report["smoke_error"] = type(error).__name__
            checks["smoke"] = False
    report["smoke_ran"] = "help" in checks
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
