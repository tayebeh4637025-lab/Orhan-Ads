import importlib.util
import io
import os
import signal
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run-with-build-memory.py"
SPEC = importlib.util.spec_from_file_location("build_memory", SCRIPT)
build_memory = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_memory)


class BuildMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.proc_meminfo = self.root / "meminfo"
        self.cgroup = self.root / "cgroup"
        self.cgroup.mkdir()
        self.proc_meminfo.write_text(
            "MemAvailable: 4096 kB\nSwapFree: 2048 kB\n",
            encoding="ascii",
        )
        self.enterContext(mock.patch.object(build_memory, "PROC_MEMINFO", self.proc_meminfo))
        self.enterContext(mock.patch.object(build_memory, "CGROUP_ROOT", self.cgroup))

    def test_available_memory_uses_memavailable_plus_swapfree(self):
        self.assertEqual(build_memory.available_memory_bytes(), 6 * 1024 * 1024)

    def test_available_memory_obeys_cgroup_v2_memory_and_swap_limits(self):
        (self.cgroup / "memory.max").write_text(str(2 * 1024 * 1024), encoding="ascii")
        (self.cgroup / "memory.current").write_text(str(1024 * 1024), encoding="ascii")
        (self.cgroup / "memory.swap.max").write_text(str(1024 * 1024), encoding="ascii")
        (self.cgroup / "memory.swap.current").write_text("0", encoding="ascii")

        self.assertEqual(build_memory.available_memory_bytes(), 2 * 1024 * 1024)

    def test_available_memory_obeys_cgroup_v1_combined_limit(self):
        memory = self.cgroup / "memory"
        memory.mkdir()
        (memory / "memory.limit_in_bytes").write_text(str(4 * 1024 * 1024), encoding="ascii")
        (memory / "memory.usage_in_bytes").write_text(str(3 * 1024 * 1024), encoding="ascii")
        (memory / "memory.memsw.limit_in_bytes").write_text(
            str(5 * 1024 * 1024), encoding="ascii"
        )
        (memory / "memory.memsw.usage_in_bytes").write_text(
            str(4 * 1024 * 1024), encoding="ascii"
        )

        self.assertEqual(build_memory.available_memory_bytes(), 1024 * 1024)

    def test_cpu_quota_is_rounded_up_for_single_core_throttling(self):
        (self.cgroup / "cpu.max").write_text("50000 100000\n", encoding="ascii")

        self.assertEqual(build_memory._cpu_quota_count(), 1)

    def test_sufficient_memory_does_not_create_temporary_swap(self):
        with mock.patch.object(
            build_memory, "available_memory_bytes", return_value=build_memory.MIN_AVAILABLE_BYTES
        ), mock.patch.object(build_memory, "_create_swap_file") as create_swap:
            self.assertIsNone(build_memory.prepare_swap())
        create_swap.assert_not_called()

    def test_low_memory_creates_swap_and_removes_it_after_build(self):
        swap_path = self.root / "fragment-ads-build-swap.test"
        available = [build_memory.MIN_AVAILABLE_BYTES - 1, build_memory.MIN_AVAILABLE_BYTES]
        popen = mock.Mock()
        popen.wait.return_value = 0
        with (
            mock.patch.object(build_memory, "available_memory_bytes", side_effect=available),
            mock.patch.object(build_memory, "_create_swap_file", return_value=swap_path),
            mock.patch.object(build_memory, "cleanup_swap", return_value=True) as cleanup,
            mock.patch.object(build_memory, "_available_cpus", return_value=1),
            mock.patch.object(build_memory, "_cpu_quota_count", return_value=None),
            mock.patch.object(build_memory.subprocess, "Popen", return_value=popen) as launch,
            redirect_stdout(io.StringIO()),
        ):
            result = build_memory.run_build(["vite", "build"])

        self.assertEqual(result, 0)
        cleanup.assert_called_once_with(swap_path)
        self.assertEqual(launch.call_args.kwargs["env"]["GOMAXPROCS"], "1")
        self.assertEqual(launch.call_args.kwargs["env"]["UV_THREADPOOL_SIZE"], "1")
        self.assertEqual(launch.call_args.kwargs["start_new_session"], os.name == "posix")

    def test_failed_build_still_cleans_temporary_swap(self):
        swap_path = self.root / "fragment-ads-build-swap.test"
        available = [build_memory.MIN_AVAILABLE_BYTES - 1, build_memory.MIN_AVAILABLE_BYTES]
        popen = mock.Mock()
        popen.wait.return_value = 137
        with (
            mock.patch.object(build_memory, "available_memory_bytes", side_effect=available),
            mock.patch.object(build_memory, "_create_swap_file", return_value=swap_path),
            mock.patch.object(build_memory, "cleanup_swap", return_value=True) as cleanup,
            mock.patch.object(build_memory, "_available_cpus", return_value=2),
            mock.patch.object(build_memory, "_cpu_quota_count", return_value=None),
            mock.patch.object(build_memory.subprocess, "Popen", return_value=popen),
            redirect_stdout(io.StringIO()),
        ):
            result = build_memory.run_build(["npm", "run", "build"])

        self.assertEqual(result, 137)
        cleanup.assert_called_once_with(swap_path)

    def test_reports_low_disk_space_without_creating_a_swap_file(self):
        with (
            mock.patch.object(build_memory.os, "geteuid", return_value=0, create=True),
            mock.patch.object(
                build_memory, "SWAP_DIR", self.root
            ),
            mock.patch.object(
                build_memory.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=build_memory.TEMP_SWAP_BYTES),
            ),
            mock.patch.object(build_memory.tempfile, "mkstemp") as mkstemp,
        ):
            with self.assertRaisesRegex(build_memory.BuildMemoryError, "needs at least"):
                build_memory._create_swap_file()
        mkstemp.assert_not_called()

    def test_creates_private_swap_file_and_disables_it_before_removal(self):
        swap_dir = self.root / "swap"
        swap_dir.mkdir()
        calls = []

        def run_command(command, **_kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        with (
            mock.patch.object(build_memory.os, "geteuid", return_value=0, create=True),
            mock.patch.object(build_memory, "SWAP_DIR", swap_dir),
            mock.patch.object(
                build_memory.shutil,
                "disk_usage",
                return_value=SimpleNamespace(
                    free=build_memory.TEMP_SWAP_BYTES + build_memory.DISK_RESERVE_BYTES
                ),
            ),
            mock.patch.object(build_memory.subprocess, "run", side_effect=run_command),
        ):
            path = build_memory._create_swap_file()
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(build_memory.cleanup_swap(path))

        self.assertFalse(path.exists())
        self.assertEqual(
            [command[0] for command in calls],
            ["fallocate", "mkswap", "swapon", "swapoff"],
        )

    def test_swap_creation_failure_removes_only_its_own_file(self):
        swap_dir = self.root / "swap"
        swap_dir.mkdir()
        existing = swap_dir / "existing-swap"
        existing.write_text("keep", encoding="ascii")
        with (
            mock.patch.object(build_memory.os, "geteuid", return_value=0, create=True),
            mock.patch.object(build_memory, "SWAP_DIR", swap_dir),
            mock.patch.object(
                build_memory.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=build_memory.TEMP_SWAP_BYTES
                                             + build_memory.DISK_RESERVE_BYTES),
            ),
            mock.patch.object(
                build_memory.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=1, stderr="swapon denied", stdout=""),
            ),
        ):
            with self.assertRaisesRegex(build_memory.BuildMemoryError, "write temporary swap"):
                build_memory._create_swap_file()

        self.assertEqual(existing.read_text(encoding="ascii"), "keep")
        self.assertEqual(list(swap_dir.iterdir()), [existing])

    def test_swapoff_failure_preserves_active_swap_file(self):
        path = self.root / "active-swap"
        path.write_bytes(b"swap data")
        with mock.patch.object(
            build_memory.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stderr="busy", stdout=""),
        ), redirect_stderr(io.StringIO()):
            self.assertFalse(build_memory.cleanup_swap(path))
        self.assertTrue(path.exists())

    def test_interrupt_is_forwarded_and_temporary_swap_is_cleaned(self):
        swap_path = self.root / "fragment-ads-build-swap.test"
        available = [build_memory.MIN_AVAILABLE_BYTES - 1, build_memory.MIN_AVAILABLE_BYTES]
        child = mock.Mock()
        child.poll.return_value = None
        child.pid = 1234
        child.wait.side_effect = lambda: (
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None) or -signal.SIGTERM
        )
        with (
            mock.patch.object(build_memory, "available_memory_bytes", side_effect=available),
            mock.patch.object(build_memory, "_create_swap_file", return_value=swap_path),
            mock.patch.object(build_memory, "cleanup_swap", return_value=True) as cleanup,
            mock.patch.object(build_memory, "_available_cpus", return_value=1),
            mock.patch.object(build_memory, "_cpu_quota_count", return_value=None),
            mock.patch.object(build_memory.subprocess, "Popen", return_value=child),
            mock.patch.object(build_memory.os, "killpg", create=True) as kill_group,
            redirect_stdout(io.StringIO()),
        ):
            result = build_memory.run_build(["npm", "run", "build"])

        self.assertEqual(result, 128 + signal.SIGTERM)
        cleanup.assert_called_once_with(swap_path)
        if os.name == "posix":
            kill_group.assert_called_once_with(child.pid, signal.SIGTERM)
        else:
            child.send_signal.assert_called_once_with(signal.SIGTERM)

    def test_main_reports_action_when_low_memory_swap_cannot_be_created(self):
        stderr = io.StringIO()
        with (
            mock.patch.object(
                build_memory, "available_memory_bytes", return_value=512 * 1024 * 1024
            ),
            mock.patch.object(
                build_memory,
                "_create_swap_file",
                side_effect=build_memory.BuildMemoryError("swapon is unavailable"),
            ),
            mock.patch.object(build_memory.subprocess, "Popen") as launch,
            redirect_stderr(stderr),
            redirect_stdout(io.StringIO()),
        ):
            result = build_memory.main(["--", "npm", "run", "build"])

        self.assertEqual(result, 2)
        self.assertIn("swapon is unavailable", stderr.getvalue())
        self.assertIn("No persistent swap configuration is changed", stderr.getvalue())
        launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
