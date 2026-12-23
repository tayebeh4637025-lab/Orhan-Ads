#!/usr/bin/env python3
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path


MIB = 1024 * 1024
MIN_AVAILABLE_BYTES = 2 * 1024 * MIB
TEMP_SWAP_BYTES = 2 * 1024 * MIB
DISK_RESERVE_BYTES = 512 * MIB
PROC_MEMINFO = Path(os.environ.get("FRAGMENT_ADS_PROC_MEMINFO", "/proc/meminfo"))
CGROUP_ROOT = Path(os.environ.get("FRAGMENT_ADS_CGROUP_ROOT", "/sys/fs/cgroup"))
SWAP_DIR = Path(os.environ.get("FRAGMENT_ADS_BUILD_SWAP_DIR", "/var/tmp"))


class BuildMemoryError(RuntimeError):
    pass


def _read_kib_values(path):
    values = {}
    for line in path.read_text(encoding="ascii").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1].isdigit():
            values[fields[0].rstrip(":")] = int(fields[1]) * 1024
    return values


def _read_limit(path):
    try:
        value = path.read_text(encoding="ascii").strip()
    except OSError:
        return None
    if value == "max":
        return None
    try:
        limit = int(value)
    except ValueError:
        return None
    return None if limit >= 1 << 60 else limit


def available_memory_bytes():
    try:
        meminfo = _read_kib_values(PROC_MEMINFO)
        available_ram = meminfo["MemAvailable"]
        available_swap = meminfo.get("SwapFree", 0)
    except (OSError, KeyError, UnicodeError) as error:
        raise BuildMemoryError(f"Could not read available memory from {PROC_MEMINFO}: {error}")

    host_available = available_ram + available_swap
    v2_memory_file = CGROUP_ROOT / "memory.max"
    if v2_memory_file.exists():
        v2_limit = _read_limit(v2_memory_file)
        try:
            current = int((CGROUP_ROOT / "memory.current").read_text(encoding="ascii"))
        except (OSError, ValueError):
            current = 0
        cgroup_ram = (
            available_ram
            if v2_limit is None
            else min(available_ram, max(0, v2_limit - current))
        )
        swap_limit = _read_limit(CGROUP_ROOT / "memory.swap.max")
        if swap_limit is None:
            cgroup_swap = available_swap
        else:
            try:
                swap_current = int(
                    (CGROUP_ROOT / "memory.swap.current").read_text(encoding="ascii")
                )
            except (OSError, ValueError):
                swap_current = 0
            cgroup_swap = min(available_swap, max(0, swap_limit - swap_current))
        return min(host_available, cgroup_ram + cgroup_swap)

    memory_root = CGROUP_ROOT / "memory"
    v1_limit = _read_limit(memory_root / "memory.limit_in_bytes")
    if v1_limit is not None:
        try:
            current = int((memory_root / "memory.usage_in_bytes").read_text(encoding="ascii"))
        except (OSError, ValueError):
            current = 0
        cgroup_ram = min(available_ram, max(0, v1_limit - current))
        memsw_limit = _read_limit(memory_root / "memory.memsw.limit_in_bytes")
        if memsw_limit is not None:
            try:
                memsw_current = int(
                    (memory_root / "memory.memsw.usage_in_bytes").read_text(encoding="ascii")
                )
            except (OSError, ValueError):
                memsw_current = 0
            return min(host_available, max(0, memsw_limit - memsw_current))
        return min(host_available, cgroup_ram + available_swap)

    return host_available


def _run_checked(command, description):
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        raise BuildMemoryError(f"Could not {description}: {error}") from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        suffix = f": {detail}" if detail else ""
        raise BuildMemoryError(f"Could not {description}{suffix}")


def _create_swap_file():
    if os.geteuid() != 0:
        raise BuildMemoryError(
            "The panel build has under 2 GiB available RAM and swap. "
            "Rerun the installer as root to create temporary build swap."
        )
    try:
        disk_free = shutil.disk_usage(SWAP_DIR).free
    except OSError as error:
        raise BuildMemoryError(f"Could not check free space in {SWAP_DIR}: {error}") from error
    required_disk = TEMP_SWAP_BYTES + DISK_RESERVE_BYTES
    if disk_free < required_disk:
        raise BuildMemoryError(
            f"The build has low memory and {SWAP_DIR} needs at least "
            f"{required_disk // MIB} MiB free for temporary swap; "
            f"only {disk_free // MIB} MiB is available. Free disk space or build elsewhere."
        )

    try:
        descriptor, filename = tempfile.mkstemp(
            prefix="fragment-ads-build-swap.", dir=SWAP_DIR
        )
    except OSError as error:
        raise BuildMemoryError(f"Could not create temporary swap in {SWAP_DIR}: {error}") from error
    os.close(descriptor)
    path = Path(filename)

    try:
        _run_checked(
            ["fallocate", "-l", str(TEMP_SWAP_BYTES), str(path)],
            "allocate temporary swap",
        )
    except BuildMemoryError:
        try:
            _run_checked(
                [
                    "dd",
                    "if=/dev/zero",
                    f"of={path}",
                    "bs=1M",
                    f"count={TEMP_SWAP_BYTES // MIB}",
                    "conv=fsync",
                    "status=none",
                ],
                "write temporary swap",
            )
        except BuildMemoryError:
            path.unlink(missing_ok=True)
            raise

    try:
        os.chmod(path, 0o600)
        _run_checked(["mkswap", str(path)], "format temporary swap")
        _run_checked(["swapon", "--priority", "100", str(path)], "enable temporary swap")
    except (BuildMemoryError, OSError) as error:
        path.unlink(missing_ok=True)
        if isinstance(error, BuildMemoryError):
            raise
        raise BuildMemoryError(f"Could not prepare temporary swap: {error}") from error
    return path


def cleanup_swap(path):
    try:
        result = subprocess.run(
            ["swapoff", str(path)], capture_output=True, text=True, check=False
        )
    except OSError as error:
        result = None
        detail = str(error)
    else:
        detail = (result.stderr or result.stdout).strip()
    if result is None or result.returncode:
        message = f"Temporary swap could not be disabled; leaving it at {path}"
        if detail:
            message += f": {detail}"
        print(f"WARNING: {message}", file=sys.stderr)
        return False
    try:
        path.unlink()
    except OSError as error:
        print(f"WARNING: Temporary swap was disabled but {path} could not be removed: {error}", file=sys.stderr)
        return False
    print("Temporary build swap was disabled and removed.")
    return True


def prepare_swap():
    available = available_memory_bytes()
    if available >= MIN_AVAILABLE_BYTES:
        print(f"Build memory check passed ({available // MIB} MiB RAM and swap available).")
        return None

    print(
        f"Only {available // MIB} MiB RAM and swap are available; "
        "adding 2048 MiB of temporary swap for the panel build."
    )
    path = _create_swap_file()
    try:
        after = available_memory_bytes()
    except BuildMemoryError:
        cleanup_swap(path)
        raise
    if after < MIN_AVAILABLE_BYTES:
        cleanup_swap(path)
        raise BuildMemoryError(
            f"Only {after // MIB} MiB of build memory is available after adding temporary "
            "swap; ensure at least 2048 MiB RAM and swap are available or build elsewhere."
        )
    return path


def _available_cpus():
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def _cpu_quota_count():
    quota_file = CGROUP_ROOT / "cpu.max"
    try:
        quota, period = quota_file.read_text(encoding="ascii").split()
        if quota != "max":
            quota_value = int(quota)
            period_value = int(period)
            return max(1, (quota_value + period_value - 1) // period_value)
    except (OSError, ValueError, ZeroDivisionError):
        pass

    cpu_root = CGROUP_ROOT / "cpu"
    try:
        quota = int((cpu_root / "cpu.cfs_quota_us").read_text(encoding="ascii"))
        period = int((cpu_root / "cpu.cfs_period_us").read_text(encoding="ascii"))
        if quota > 0 and period > 0:
            return max(1, (quota + period - 1) // period)
    except (OSError, ValueError, ZeroDivisionError):
        pass
    return None


def run_build(command):
    child = None
    received_signal = None
    environment = os.environ.copy()
    cpu_count = _available_cpus()
    quota_count = _cpu_quota_count()
    if quota_count is not None:
        cpu_count = min(cpu_count, quota_count)
    if cpu_count <= 1:
        environment["GOMAXPROCS"] = "1"
        environment["UV_THREADPOOL_SIZE"] = "1"

    def forward_signal(signum, _frame):
        nonlocal received_signal
        received_signal = signum
        if child is not None and child.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(child.pid, signum)
                else:
                    child.send_signal(signum)
            except ProcessLookupError:
                pass

    previous_handlers = {}
    signals = tuple(
        getattr(signal, name)
        for name in ("SIGINT", "SIGTERM", "SIGHUP")
        if hasattr(signal, name)
    )
    for signum in signals:
        previous_handlers[signum] = signal.signal(signum, forward_signal)
    swap_path = None
    try:
        swap_path = prepare_swap()
        if received_signal is not None:
            return_code = 128 + received_signal
        else:
            child = subprocess.Popen(
                command,
                env=environment,
                start_new_session=(os.name == "posix"),
            )
            if received_signal is not None:
                forward_signal(received_signal, None)
            return_code = child.wait()
    except OSError as error:
        print(f"ERROR: Could not start the panel build command: {error}", file=sys.stderr)
        return_code = 127
    finally:
        cleanup_succeeded = swap_path is None or cleanup_swap(swap_path)
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)

    if received_signal is not None:
        return 128 + received_signal
    if not cleanup_succeeded and return_code == 0:
        return 1
    return return_code


def main(argv):
    if len(argv) < 2 or argv[0] != "--":
        print("Usage: run-with-build-memory.py -- COMMAND [ARG ...]", file=sys.stderr)
        return 2
    try:
        return run_build(argv[1:])
    except BuildMemoryError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        print(
            "The panel build needs at least 2048 MiB available RAM plus swap. "
            "No persistent swap configuration is changed.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
