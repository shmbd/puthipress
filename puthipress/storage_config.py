"""Cross-platform storage configuration, drive discovery, temp-dir redirection,
cross-drive migration, and native OS folder/save-file dialogs for PuthiPress."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def default_os_data_dir() -> Path:
    sys_name = platform.system()
    if sys_name == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "PuthiPress"
    if sys_name == "Darwin":
        return Path.home() / "Library" / "Application Support" / "PuthiPress"
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "puthipress"


def config_file_path() -> Path:
    sys_name = platform.system()
    if sys_name == "Windows":
        return default_os_data_dir() / "config.json"
    if sys_name == "Darwin":
        return default_os_data_dir() / "config.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "puthipress" / "config.json"


def detect_portable_data_dir() -> Optional[Path]:
    """When running as a frozen Portable ZIP (portable.flag or sibling data/ folder next to the exe),
    keep all working data inside that portable directory so C: drive is untouched."""
    if not getattr(sys, "frozen", False):
        return None
    exe_dir = Path(sys.executable).resolve().parent
    if (exe_dir / "portable.flag").is_file() or (exe_dir / "data").is_dir():
        return exe_dir / "data"
    return None


def load_storage_config() -> Dict[str, str]:
    cfg_path = config_file_path()
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "data_dir": str(raw.get("data_dir") or "").strip(),
                "output_dir": str(raw.get("output_dir") or "").strip(),
            }
    except Exception:
        pass
    return {}


def save_storage_config(data_dir: Optional[str] = None, output_dir: Optional[str] = None) -> Path:
    cfg_path = config_file_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cur = load_storage_config()
    if data_dir is not None:
        cur["data_dir"] = str(data_dir).strip()
    if output_dir is not None:
        cur["output_dir"] = str(output_dir).strip()
    tmp = cfg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(cfg_path)
    return cfg_path


def validate_writable_dir(path_input: str | Path) -> Dict:
    raw = str(path_input or "").strip()
    if not raw:
        raise ValueError("Please enter or select a valid folder path.")
    target = Path(raw).expanduser()
    try:
        target = target.resolve()
    except Exception:
        target = Path(os.path.abspath(str(target)))
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / f".puthipress_probe_{uuid.uuid4().hex[:8]}"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
    except Exception as e:
        raise ValueError(f"Cannot write to folder '{target}': {e}") from e
    usage = shutil.disk_usage(str(target))
    return {
        "path": str(target),
        "free_bytes": int(usage.free),
        "total_bytes": int(usage.total),
    }


def resolve_storage_dirs(cli_data_dir: Optional[Path] = None) -> Tuple[Path, Path, bool]:
    """Return (data_dir, output_dir, is_portable).
    Explicit CLI --data-dir stays self-contained (used by tests and custom scripts)."""
    if cli_data_dir is not None:
        d = Path(cli_data_dir).expanduser().resolve()
        d.mkdir(parents=True, exist_ok=True)
        return d, d / "output", False

    env_dir = (os.environ.get("PUTHIPRESS_DATA_DIR") or "").strip()
    if env_dir:
        d = Path(env_dir).expanduser().resolve()
        d.mkdir(parents=True, exist_ok=True)
        return d, d / "output", False

    cfg = load_storage_config()
    portable_dir = detect_portable_data_dir()
    is_portable = False

    data_dir: Optional[Path] = None
    if cfg.get("data_dir"):
        try:
            info = validate_writable_dir(cfg["data_dir"])
            data_dir = Path(info["path"])
        except Exception:
            data_dir = None

    if data_dir is None:
        if portable_dir is not None:
            try:
                info = validate_writable_dir(portable_dir)
                data_dir = Path(info["path"])
                is_portable = True
            except Exception:
                data_dir = None

    if data_dir is None:
        if getattr(sys, "frozen", False):
            data_dir = default_os_data_dir()
        else:
            data_dir = Path(__file__).resolve().parent.parent / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

    output_dir = data_dir / "output"
    if cfg.get("output_dir"):
        try:
            out_info = validate_writable_dir(cfg["output_dir"])
            output_dir = Path(out_info["path"])
        except Exception:
            output_dir = data_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    return data_dir, output_dir, is_portable


def sweep_temp_dir(tmp_dir: Path) -> int:
    """Remove leftover temporary files/directories safely and return freed bytes."""
    freed = 0
    if not tmp_dir.is_dir():
        return 0
    for item in list(tmp_dir.iterdir()):
        try:
            if item.is_dir():
                for sub in item.rglob("*"):
                    if sub.is_file():
                        freed += sub.stat().st_size
                shutil.rmtree(item, ignore_errors=True)
            else:
                freed += item.stat().st_size
                item.unlink(missing_ok=True)
        except Exception:
            continue
    return freed


def configure_process_temp(data_dir: Path) -> Path:
    """Redirect process TMP/TEMP/TMPDIR into data_dir/.tmp so uploads & OCR temp files stay on the chosen drive."""
    tmp_dir = Path(data_dir) / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    sweep_temp_dir(tmp_dir)
    tstr = str(tmp_dir)
    os.environ["TMP"] = tstr
    os.environ["TEMP"] = tstr
    os.environ["TMPDIR"] = tstr
    tempfile.tempdir = tstr
    return tmp_dir


def get_drive_root(path: Path) -> str:
    resolved = Path(path).resolve()
    if platform.system() == "Windows":
        drv = resolved.drive.upper()
        return f"{drv}\\" if drv else str(resolved.anchor)
    return str(resolved.anchor or "/")


def is_on_system_drive(path: Path) -> bool:
    if platform.system() != "Windows":
        return False
    sys_drv = (os.environ.get("SystemDrive") or "C:").upper().rstrip("\\")
    cur_drv = Path(path).resolve().drive.upper().rstrip("\\")
    return bool(cur_drv) and cur_drv == sys_drv


def list_available_drives() -> List[Dict]:
    """Return available writable local drives / mount roots with free space and suggested PuthiPress folders."""
    drives: List[Dict] = []
    sys_name = platform.system()

    if sys_name == "Windows":
        import ctypes

        sys_drv = (os.environ.get("SystemDrive") or "C:").upper().rstrip("\\")
        kernel32 = ctypes.windll.kernel32
        bitmask = kernel32.GetLogicalDrives()
        for i in range(26):
            if not (bitmask & (1 << i)):
                continue
            letter = chr(ord("A") + i)
            root = f"{letter}:\\"
            try:
                dtype = kernel32.GetDriveTypeW(root)
                # 2 = DRIVE_REMOVABLE, 3 = DRIVE_FIXED
                if dtype not in (2, 3):
                    continue
                usage = shutil.disk_usage(root)
            except Exception:
                continue
            is_sys = f"{letter}:" == sys_drv
            sug_data = str(default_os_data_dir()) if is_sys else f"{letter}:\\PuthiPressData"
            sug_out = str(default_os_data_dir() / "output") if is_sys else f"{letter}:\\PuthiPressEPUBs"
            drives.append({
                "root": root,
                "label": f"{letter}:\\",
                "is_system": is_sys,
                "is_removable": dtype == 2,
                "free_bytes": int(usage.free),
                "total_bytes": int(usage.total),
                "suggested_data_path": sug_data,
                "suggested_output_path": sug_out,
            })
        drives.sort(key=lambda d: (d["is_system"], -d["free_bytes"]))
        return drives

    # Linux / macOS mount points with distinct device IDs
    seen_devs = set()
    candidates: List[Tuple[str, Path, bool]] = [("Home", Path.home(), True)]
    if sys_name == "Darwin":
        vol_root = Path("/Volumes")
        if vol_root.is_dir():
            for v in sorted(vol_root.iterdir()):
                if v.is_dir() and not v.is_symlink():
                    candidates.append((v.name, v, False))
    else:
        for base_mount in (Path("/mnt"), Path("/media")):
            if not base_mount.is_dir():
                continue
            for child in sorted(base_mount.iterdir()):
                if not child.is_dir():
                    continue
                if base_mount.name == "media":
                    for sub in sorted(child.iterdir()):
                        if sub.is_dir():
                            candidates.append((sub.name, sub, False))
                else:
                    candidates.append((child.name, child, False))

    for label, mp, is_home in candidates:
        try:
            st = mp.stat()
            if st.st_dev in seen_devs:
                continue
            if not os.access(str(mp), os.W_OK):
                continue
            usage = shutil.disk_usage(str(mp))
            seen_devs.add(st.st_dev)
            sug_data = str(default_os_data_dir()) if is_home else str(mp / "PuthiPressData")
            sug_out = str(default_os_data_dir() / "output") if is_home else str(mp / "PuthiPressEPUBs")
            drives.append({
                "root": str(mp),
                "label": label if is_home else str(mp),
                "is_system": is_home,
                "is_removable": not is_home,
                "free_bytes": int(usage.free),
                "total_bytes": int(usage.total),
                "suggested_data_path": sug_data,
                "suggested_output_path": sug_out,
            })
        except Exception:
            continue
    return drives


def _win_no_window_kwargs() -> Dict:
    if platform.system() == "Windows" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _ps_escape(val: str) -> str:
    return (val or "").replace("'", "''")


def pick_folder_native(initial_dir: Optional[str] = None, title: str = "Select Folder") -> Dict:
    """Open native OS folder picker dialog and return {'supported', 'cancelled', 'path'}."""
    sys_name = platform.system()
    init_str = str(initial_dir or "")
    try:
        if sys_name == "Windows":
            ps = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$owner = New-Object System.Windows.Forms.Form; "
                "$owner.TopMost = $true; $owner.StartPosition = 'CenterScreen'; "
                "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                f"$dlg.Description = '{_ps_escape(title)}'; "
                "$dlg.ShowNewFolderButton = $true; "
                f"$init = '{_ps_escape(init_str)}'; "
                "if ($init -and (Test-Path $init)) { $dlg.SelectedPath = $init }; "
                "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }; "
                "$owner.Dispose()"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                **_win_no_window_kwargs(),
            )
            chosen = (proc.stdout or "").strip()
            return {"supported": True, "cancelled": not bool(chosen), "path": chosen or None}

        if sys_name == "Darwin":
            script = f'POSIX path of (choose folder with prompt "{title.replace(chr(34), "")}")'
            proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=180)
            chosen = (proc.stdout or "").strip().rstrip("/")
            return {"supported": True, "cancelled": proc.returncode != 0 or not chosen, "path": chosen or None}

        # Linux desktop dialog fallback
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return {"supported": False, "cancelled": False, "path": None}
        if shutil.which("zenity"):
            cmd = ["zenity", "--file-selection", "--directory", f"--title={title}"]
            if init_str and Path(init_str).is_dir():
                cmd.append(f"--filename={init_str.rstrip('/')}/")
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            chosen = (proc.stdout or "").strip()
            return {"supported": True, "cancelled": proc.returncode != 0 or not chosen, "path": chosen or None}
        if shutil.which("kdialog"):
            cmd = ["kdialog", "--getexistingdirectory", init_str if (init_str and Path(init_str).is_dir()) else str(Path.home())]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            chosen = (proc.stdout or "").strip()
            return {"supported": True, "cancelled": proc.returncode != 0 or not chosen, "path": chosen or None}
        return {"supported": False, "cancelled": False, "path": None}
    except subprocess.TimeoutExpired:
        return {"supported": True, "cancelled": True, "path": None}
    except Exception:
        return {"supported": False, "cancelled": False, "path": None}


def pick_save_file_native(default_name: str, initial_dir: Optional[str] = None, title: str = "Save EPUB As") -> Dict:
    """Open native OS Save File dialog for an .epub file and return {'supported', 'cancelled', 'path'}."""
    sys_name = platform.system()
    fname = default_name if default_name.lower().endswith(".epub") else f"{default_name}.epub"
    init_str = str(initial_dir or "")
    try:
        if sys_name == "Windows":
            ps = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$owner = New-Object System.Windows.Forms.Form; "
                "$owner.TopMost = $true; $owner.StartPosition = 'CenterScreen'; "
                "$dlg = New-Object System.Windows.Forms.SaveFileDialog; "
                f"$dlg.Title = '{_ps_escape(title)}'; "
                "$dlg.Filter = 'EPUB Books (*.epub)|*.epub|All Files (*.*)|*.*'; "
                "$dlg.DefaultExt = 'epub'; $dlg.AddExtension = $true; "
                f"$dlg.FileName = '{_ps_escape(fname)}'; "
                f"$init = '{_ps_escape(init_str)}'; "
                "if ($init -and (Test-Path $init)) { $dlg.InitialDirectory = $init }; "
                "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.FileName }; "
                "$owner.Dispose()"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                **_win_no_window_kwargs(),
            )
            chosen = (proc.stdout or "").strip()
            return {"supported": True, "cancelled": not bool(chosen), "path": chosen or None}

        if sys_name == "Darwin":
            safe_fn = fname.replace('"', "")
            script = f'POSIX path of (choose file name with prompt "{title.replace(chr(34), "")}" default name "{safe_fn}")'
            proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=180)
            chosen = (proc.stdout or "").strip()
            return {"supported": True, "cancelled": proc.returncode != 0 or not chosen, "path": chosen or None}

        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return {"supported": False, "cancelled": False, "path": None}
        if shutil.which("zenity"):
            target = str(Path(init_str) / fname) if (init_str and Path(init_str).is_dir()) else fname
            cmd = ["zenity", "--file-selection", "--save", "--confirm-overwrite", f"--title={title}", f"--filename={target}"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            chosen = (proc.stdout or "").strip()
            return {"supported": True, "cancelled": proc.returncode != 0 or not chosen, "path": chosen or None}
        if shutil.which("kdialog"):
            target = str(Path(init_str) / fname) if (init_str and Path(init_str).is_dir()) else fname
            cmd = ["kdialog", "--getsavefilename", target, "*.epub|EPUB Books"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            chosen = (proc.stdout or "").strip()
            return {"supported": True, "cancelled": proc.returncode != 0 or not chosen, "path": chosen or None}
        return {"supported": False, "cancelled": False, "path": None}
    except subprocess.TimeoutExpired:
        return {"supported": True, "cancelled": True, "path": None}
    except Exception:
        return {"supported": False, "cancelled": False, "path": None}


def open_folder_native(target: Path) -> bool:
    """Open the system file manager highlighting the saved EPUB file (or opening its folder)."""
    sys_name = platform.system()
    try:
        if sys_name == "Windows":
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target.resolve())])
            else:
                folder = target if target.is_dir() else target.parent
                subprocess.Popen(["explorer", str(folder.resolve())])
            return True
        if sys_name == "Darwin":
            if target.is_file():
                subprocess.Popen(["open", "-R", str(target.resolve())])
            else:
                subprocess.Popen(["open", str((target if target.is_dir() else target.parent).resolve())])
            return True
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False
        folder = target.parent if target.is_file() else target
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(folder.resolve())])
            return True
        return False
    except Exception:
        return False


def _is_nested_path(a: Path, b: Path) -> bool:
    ra, rb = a.resolve(), b.resolve()
    return ra == rb or ra in rb.parents or rb in ra.parents


def migrate_storage_dirs(old_data: Path, new_data: Path, old_out: Path, new_out: Path) -> Dict[str, int]:
    """Move jobs/ and output/*.epub across drives safely while pruning legacy renders/ & build/ bloat first."""
    moved_jobs = 0
    moved_epubs = 0

    old_jobs = old_data / "jobs"
    new_jobs = new_data / "jobs"
    if old_jobs.is_dir() and not _is_nested_path(old_jobs, new_jobs):
        new_jobs.mkdir(parents=True, exist_ok=True)
        for item in list(old_jobs.iterdir()):
            if not item.is_dir():
                continue
            # Strip bloated legacy renders/ & build/ before moving across drives
            shutil.rmtree(item / "renders", ignore_errors=True)
            shutil.rmtree(item / "build", ignore_errors=True)
            dest = new_jobs / item.name
            if dest.exists():
                continue
            shutil.move(str(item), str(dest))
            moved_jobs += 1

    if old_out.is_dir() and not _is_nested_path(old_out, new_out):
        new_out.mkdir(parents=True, exist_ok=True)
        for ep in list(old_out.glob("*.epub")):
            dest = new_out / ep.name
            if dest.exists():
                stem = ep.stem
                idx = 2
                while (new_out / f"{stem}_{idx}.epub").exists():
                    idx += 1
                dest = new_out / f"{stem}_{idx}.epub"
            shutil.move(str(ep), str(dest))
            moved_epubs += 1

    # Clean up old temp directory on previous drive
    sweep_temp_dir(old_data / ".tmp")
    return {"moved_jobs": moved_jobs, "moved_epubs": moved_epubs}
