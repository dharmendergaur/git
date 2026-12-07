"""System inspection helpers: mounts, block devices, memory, locking."""
import contextlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

try:  # fcntl is POSIX only; the boards run Linux.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

LOCK_NAME = ".serenity_bench.lock"


class LockError(RuntimeError):
    """Another benchmark is already running on this test directory."""


def run_cmd(cmd: list, timeout: float = 10) -> Tuple[int, str, str]:
    """Run a helper command; never raises. Returns (returncode, stdout, stderr)."""
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------- filesystem
def mount_info(path: Path) -> Dict[str, Any]:
    """Filesystem backing ``path`` according to ``findmnt``."""
    if shutil.which("findmnt") is None:
        return {"error": "findmnt not found"}
    rc, out, err = run_cmd(["findmnt", "-J", "-T", str(path), "-o", "SOURCE,TARGET,FSTYPE,OPTIONS"])
    if rc != 0:
        return {"error": err.strip() or f"findmnt exited with {rc}"}
    try:
        fs = json.loads(out)["filesystems"][0]
    except (ValueError, KeyError, IndexError):
        return {"error": "could not parse findmnt output"}
    source = fs.get("source")
    if isinstance(source, str):
        source = source.split("[")[0]  # btrfs: /dev/sda1[/subvol]
    return {"source": source, "target": fs.get("target"),
            "fstype": fs.get("fstype"), "options": fs.get("options")}


def block_device_info(source: Optional[str]) -> Dict[str, Any]:
    """Physical device chain (device and its parents) according to ``lsblk``."""
    if not source or not source.startswith("/dev/"):
        return {"error": f"not a block device: {source!r}"}
    if shutil.which("lsblk") is None:
        return {"error": "lsblk not found"}
    rc, out, err = run_cmd(["lsblk", "-J", "-s", "-o",
                            "NAME,TYPE,MODEL,SERIAL,SIZE,ROTA,TRAN,FSTYPE,MOUNTPOINT", source])
    if rc != 0:
        return {"error": err.strip() or f"lsblk exited with {rc}"}
    try:
        return json.loads(out)
    except ValueError:
        return {"error": "could not parse lsblk output"}


def is_rotational(block_info: Dict[str, Any]) -> bool:
    """True if any device in an lsblk tree reports ROTA=1."""
    def walk(nodes: list) -> bool:
        for node in nodes:
            if str(node.get("rota")).lower() in ("1", "true"):
                return True
            if walk(node.get("children") or []):
                return True
        return False
    return walk(block_info.get("blockdevices") or [])


def free_space_mb(path: Path) -> float:
    return shutil.disk_usage(path).free / (1024 * 1024)


def available_memory_mb() -> Optional[float]:
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def supports_direct_io(directory: Path) -> Tuple[bool, str]:
    """Probe whether uncached I/O works in ``directory``.

    Linux: open with O_DIRECT. macOS has no O_DIRECT; FIO's direct=1 uses
    fcntl(F_NOCACHE) there, so that is what is probed.
    """
    flag = getattr(os, "O_DIRECT", None)
    if flag is None and not (sys.platform == "darwin" and fcntl is not None):
        return False, "direct I/O is not available on this platform"
    fd, probe = tempfile.mkstemp(prefix=".sbprobe", dir=str(directory))
    try:
        if flag is not None:
            os.close(os.open(probe, os.O_RDONLY | flag))
            return True, "ok"
        fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)  # 48 = F_NOCACHE on macOS
        return True, "ok (macOS F_NOCACHE; no O_DIRECT on this platform)"
    except OSError as exc:
        return False, f"uncached open failed: {exc}"
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(probe)


@contextlib.contextmanager
def exclusive_lock(directory: Path) -> Iterator[None]:
    """Prevent two benchmarks from running against the same SSD directory."""
    if fcntl is None:  # pragma: no cover
        yield
        return
    lock_path = directory / LOCK_NAME
    try:
        fh = open(lock_path, "w")
    except OSError as exc:
        raise LockError(f"cannot create lock file {lock_path}: {exc}") from exc
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LockError(
                f"another benchmark is already running on {directory} (lock: {lock_path})"
            ) from exc
        yield
    finally:
        fh.close()
        with contextlib.suppress(OSError):
            os.unlink(lock_path)


# ------------------------------------------------------------- system info
def _os_release() -> str:
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.platform()


def _cpu_model() -> Optional[str]:
    rc, out, _ = run_cmd(["lscpu"])
    if rc == 0:
        for line in out.splitlines():
            if line.startswith("Model name:"):
                return line.split(":", 1)[1].strip()
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as fh:
            for line in fh:
                key = line.split(":", 1)[0].strip()
                if key in ("model name", "Model", "Hardware", "Processor") and ":" in line:
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return None


def fio_version(binary: str) -> str:
    """Return e.g. ``fio-3.36``; raise RuntimeError if fio is not usable."""
    if shutil.which(binary) is None:
        raise RuntimeError(f"FIO binary {binary!r} not found in PATH (install fio or set storage.fio.binary)")
    rc, out, err = run_cmd([binary, "--version"])
    if rc != 0:
        raise RuntimeError(f"`{binary} --version` failed: {err.strip() or rc}")
    return out.strip()


def collect_system_info() -> Dict[str, Any]:
    avail = available_memory_mb()
    mem_total = None
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    mem_total = round(int(line.split()[1]) / 1024)
                    break
    except (OSError, ValueError):
        pass
    return {
        "hostname": platform.node(),
        "os": _os_release(),
        "kernel": platform.release(),
        "kernel_version": platform.version(),
        "architecture": platform.machine(),
        "cpu_model": _cpu_model(),
        "cpu_count": os.cpu_count(),
        "memory_total_mb": mem_total,
        "memory_available_mb": None if avail is None else round(avail),
        "python": platform.python_version(),
    }
