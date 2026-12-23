"""Cross-platform (macOS & Windows) Adobe Photoshop UXP plugin discovery and installation.

Supports:
- Discovering bundled PalantirPS.uxp in repo root, macOS .app Resources, or Windows portable dir.
- Inspecting installed status & file-level up-to-date check against Adobe UXP External plugins dir.
- Installing / updating / removing via Adobe's official UnifiedPluginInstallerAgent (UPI) with a
  generated .ccx archive (or clear guidance when UPI is unavailable).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from ._compat import IS_WINDOWS

PLUGIN_DIR_NAME = "PalantirPS.uxp"
PLUGIN_ID = "com.palantir.photoshop.bridge"
PLUGIN_DISPLAY_NAME = "Palantír PS Bridge"
SIGNATURE_FILES: tuple[str, ...] = (
    "manifest.json",
    "index.html",
    "main.js",
    "bridgeClient.js",
    "descriptors.js",
    "psHandlers.js",
)


def discover_bundled_ps_plugin() -> Path | None:
    explicit = os.environ.get("PALANTIR_PS_PLUGIN_DIR", "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if (p / "manifest.json").is_file():
            return p.resolve()

    candidates: list[Path] = []
    # 1. Near this module (source tree or PyInstaller sidecar)
    here = Path(__file__).resolve()
    for ancestor in here.parents:
        candidates.append(ancestor / PLUGIN_DIR_NAME)
        candidates.append(ancestor / "plugins" / PLUGIN_DIR_NAME)
        candidates.append(ancestor / "Resources" / PLUGIN_DIR_NAME)
        if len(candidates) >= 24:
            break
    # 2. Current working directory
    candidates.append(Path.cwd() / PLUGIN_DIR_NAME)
    candidates.append(Path.cwd() / "plugins" / PLUGIN_DIR_NAME)

    for cand in candidates:
        if (cand / "manifest.json").is_file():
            return cand.resolve()
    return None


def default_uxp_external_dir() -> Path:
    if IS_WINDOWS:
        appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return appdata / "Adobe" / "UXP" / "Plugins" / "External"
    return (
        Path.home()
        / "Library"
        / "Application Support"
        / "Adobe"
        / "UXP"
        / "Plugins"
        / "External"
    )


def find_upi_executable() -> Path | None:
    if IS_WINDOWS:
        bases = [
            os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files"),
            os.environ.get("CommonProgramFiles(x86)", r"C:\Program Files (x86)\Common Files"),
        ]
        for base in bases:
            cand = (
                Path(base)
                / "Adobe"
                / "Adobe Desktop Common"
                / "RemoteComponents"
                / "UPI"
                / "UnifiedPluginInstallerAgent"
                / "UnifiedPluginInstallerAgent.exe"
            )
            if cand.is_file():
                return cand
        return None
    cand = Path(
        "/Library/Application Support/Adobe/Adobe Desktop Common/RemoteComponents/UPI/"
        "UnifiedPluginInstallerAgent/UnifiedPluginInstallerAgent.app/Contents/MacOS/"
        "UnifiedPluginInstallerAgent"
    )
    return cand if cand.is_file() else None


def find_installed_ps_plugin_dir(external_dir: Path | None = None) -> Path | None:
    root = external_dir or default_uxp_external_dir()
    if not root.is_dir():
        return None
    matches = sorted(
        (
            p
            for p in root.iterdir()
            if p.is_dir() and p.name.startswith(f"{PLUGIN_ID}_") and (p / "manifest.json").is_file()
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    return matches[0] if matches else None


def _files_identical(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def inspect_ps_plugin_status(
    *,
    bundled: Path | None = None,
    external_dir: Path | None = None,
    upi_exe: Path | None = None,
) -> dict[str, Any]:
    src = bundled if bundled is not None else discover_bundled_ps_plugin()
    bundled_ok = src is not None and (src / "manifest.json").is_file()
    ext_dir = external_dir or default_uxp_external_dir()
    installed_dir = find_installed_ps_plugin_dir(ext_dir)
    installed = installed_dir is not None
    upi = upi_exe if upi_exe is not None else find_upi_executable()

    up_to_date = False
    if bundled_ok and installed and src is not None and installed_dir is not None:
        up_to_date = all(
            (not (src / rel).is_file())
            or (
                (installed_dir / rel).is_file()
                and _files_identical(src / rel, installed_dir / rel)
            )
            for rel in SIGNATURE_FILES
        )

    platform_label = "Windows" if IS_WINDOWS else "macOS"
    if not bundled_ok:
        message = "未在当前应用包或工作区中找到随附的 PalantirPS.uxp 插件目录。"
    elif not installed:
        if upi is not None:
            message = (
                f"尚未安装 Adobe Photoshop 联动插件（{platform_label}），"
                "点击一键安装即可通过 Adobe 官方插件安装器自动关联（支持 127.0.0.1:8770）。"
            )
        else:
            message = (
                f"尚未安装 Photoshop 插件且未检测到 Creative Cloud UPI（{platform_label}），"
                "可在 Adobe UXP Developer Tool 中加载随附的 PalantirPS.uxp/manifest.json。"
            )
    elif up_to_date:
        message = (
            f"Photoshop UXP 联动插件已是最新（{platform_label}）；"
            "打开 Adobe Photoshop 后 1-9 秒自动连上本地 Bridge（8770），无需手动操作。"
        )
    else:
        message = (
            f"检测到 Photoshop UXP 插件有新版本可更新（{platform_label}），"
            "点击一键更新即可同步最新蒙版、调整图层与导出能力。"
        )

    return {
        "ok": True,
        "platform": platform_label,
        "bundled": bundled_ok,
        "bundled_path": str(src) if bundled_ok and src is not None else None,
        "installed": installed,
        "installed_path": str(installed_dir) if installed_dir is not None else str(ext_dir),
        "up_to_date": up_to_date,
        "upi_available": upi is not None,
        "upi_path": str(upi) if upi is not None else None,
        "bridge_port": 8770,
        "message": message,
    }


def package_ccx(plugin_src: Path, output_ccx: Path) -> Path:
    with zipfile.ZipFile(output_ccx, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(plugin_src.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(plugin_src)
            if any(
                part in {".DS_Store", "__pycache__"} or part.startswith("._")
                for part in rel.parts
            ):
                continue
            zf.write(file_path, rel.as_posix())
    return output_ccx


def install_ps_plugin(
    *,
    bundled: Path | None = None,
    external_dir: Path | None = None,
    upi_exe: Path | None = None,
) -> dict[str, Any]:
    src = bundled if bundled is not None else discover_bundled_ps_plugin()
    if src is None or not (src / "manifest.json").is_file():
        return {
            "ok": False,
            "code": "plugin_not_bundled",
            "message": "未找到随附的 PalantirPS.uxp 插件目录，无法自动安装。",
        }
    upi = upi_exe if upi_exe is not None else find_upi_executable()
    if upi is None:
        return {
            "ok": False,
            "code": "upi_not_found",
            "bundled_path": str(src),
            "message": (
                "未检测到 Adobe UnifiedPluginInstallerAgent（请确认已安装 Creative Cloud / "
                f"Photoshop），或用 UXP Developer Tool 加载：{src / 'manifest.json'}"
            ),
        }

    with tempfile.TemporaryDirectory(prefix="palantir-ps-ccx-") as tmp_dir:
        ccx_path = package_ccx(src, Path(tmp_dir) / "PalantirPS.ccx")
        # Remove prior version first so UPI cleanly replaces with the latest files.
        subprocess.run(
            [str(upi), "--remove", PLUGIN_DISPLAY_NAME],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        proc = subprocess.run(
            [str(upi), "--install", str(ccx_path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        out_text = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            return {
                "ok": False,
                "code": "upi_install_failed",
                "message": f"Adobe 插件安装器返回错误（exit {proc.returncode}）：{out_text[:300]}",
            }

    st = inspect_ps_plugin_status(bundled=src, external_dir=external_dir, upi_exe=upi)
    return {
        "ok": True,
        "installed_path": st["installed_path"],
        "status": st,
        "message": (
            "Photoshop UXP 联动插件安装完成！如 Photoshop 已打开，请重启一次或在"
            "「增效工具 → Palantír PS Bridge」中启用。"
        ),
    }


def uninstall_ps_plugin(
    *,
    bundled: Path | None = None,
    external_dir: Path | None = None,
    upi_exe: Path | None = None,
) -> dict[str, Any]:
    upi = upi_exe if upi_exe is not None else find_upi_executable()
    if upi is None:
        return {
            "ok": False,
            "code": "upi_not_found",
            "message": "未检测到 Adobe UnifiedPluginInstallerAgent，无法自动卸载。",
        }
    proc = subprocess.run(
        [str(upi), "--remove", PLUGIN_DISPLAY_NAME],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    out_text = (proc.stdout or proc.stderr or "").strip()
    st = inspect_ps_plugin_status(bundled=bundled, external_dir=external_dir, upi_exe=upi)
    if proc.returncode != 0 and st["installed"]:
        return {
            "ok": False,
            "code": "upi_remove_failed",
            "message": f"移除 Photoshop 插件失败（exit {proc.returncode}）：{out_text[:300]}",
        }
    return {
        "ok": True,
        "status": st,
        "message": "已从 Adobe Photoshop 移除 Palantír PS Bridge 联动插件。",
    }
