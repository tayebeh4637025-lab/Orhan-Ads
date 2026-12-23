import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ENSURE_NODE = ROOT / "scripts" / "ensure-node.sh"
NODE_VERSION = "22.24.0"
NODE_SHA256 = {
    "amd64": "d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2",
    "arm64": "2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152",
}


class EnsureNodeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.temp_path = Path(self.temp.name)
        self.node_version_file = self.temp_path / "node-version"
        self.node_version_file.write_text("v18.19.1\n", encoding="utf-8")
        self.managed_root = self.temp_path / "managed-node"
        self.url_log = self.temp_path / "download-url"
        self.digest_log = self.temp_path / "digest-input"
        self.link_log = self.temp_path / "link-args"
        self.env = os.environ.copy()
        self.env.update(
            {
                "NODE_VERSION_FILE": str(self.node_version_file),
                "NODE_ARCHITECTURE": "amd64",
                "NODE_MISSING": "0",
                "FRAGMENT_ADS_NODE_ROOT": str(self.managed_root),
                "NODE_URL_LOG": str(self.url_log),
                "NODE_DIGEST_LOG": str(self.digest_log),
                "NODE_LINK_LOG": str(self.link_log),
                "NODE_SHA256_EXPECTED": NODE_SHA256["amd64"],
                "NODE_SHA256_FAIL": "0",
            }
        )
        self.bash = shutil.which("bash")
        if self.bash is None:
            self.skipTest("bash is required for Node provisioning tests")

    def run_main(self, *args):
        script = (
            'node() { cat "$NODE_VERSION_FILE"; }\n'
            'command() { if [[ "${NODE_MISSING:-0}" == 1 && "$1" == "-v" '
            '&& "$2" == node ]]; then return 1; fi; builtin command "$@"; }\n'
            'dpkg() { printf "%s\\n" "$NODE_ARCHITECTURE"; }\n'
            'curl() { local output="" request="$*"; while (($#)); do '
            'if [[ "$1" == "--output" ]]; then shift; output="$1"; fi; shift; done; '
            'printf "fixture archive\\n" > "$output"; '
            'printf "%s\\n" "$request" > "$NODE_URL_LOG"; }\n'
            'sha256sum() { local line hash file; IFS= read -r line; '
            'printf "%s\\n" "$line" > "$NODE_DIGEST_LOG"; '
            'read -r hash file <<<"$line"; '
            '[[ "${NODE_SHA256_FAIL:-0}" != 1 && "$hash" == "$NODE_SHA256_EXPECTED" ]]; }\n'
            'xz() { return 0; }\n'
            'install() { :; }\n'
            'tar() { local archive="" destination=""; '
            'while (($#)); do case "$1" in -xJf) shift; archive="$1" ;; '
            '-C) shift; destination="$1" ;; esac; shift; done; '
            '[[ -f "$archive" ]] || return 1; '
            'local arch="$NODE_ARCHITECTURE"; [[ "$arch" == amd64 ]] && arch=x64; '
            'local bin="$destination/node-v22.24.0-linux-$arch/bin"; '
            'mkdir -p "$bin"; for name in node npm npx; do '
            'printf "#!/bin/sh\\nexit 0\\n" > "$bin/$name"; chmod 755 "$bin/$name"; done; '
            'printf "v22.24.0\\n" > "$NODE_VERSION_FILE"; export NODE_MISSING=0; }\n'
            'ln() { printf "%s\\n" "$*" >> "$NODE_LINK_LOG"; }\n'
            'source "$1"\n'
            'is_root() { return 0; }\n'
            'main "${@:2}"\n'
        )
        return subprocess.run(
            [self.bash, "-c", script, "ensure-node-test", str(ENSURE_NODE), *args],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )

    def test_replaces_noble_node_18_with_official_sha256_verified_node_22(self):
        result = self.run_main()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("installing verified Node.js v22.24.0 outside apt", result.stdout)
        self.assertEqual(
            self.node_version_file.read_text(encoding="utf-8").strip(),
            "v22.24.0",
        )
        self.assertIn(
            "https://nodejs.org/dist/v22.24.0/node-v22.24.0-linux-x64.tar.xz",
            self.url_log.read_text(encoding="utf-8"),
        )
        self.assertIn(
            NODE_SHA256["amd64"],
            self.digest_log.read_text(encoding="utf-8"),
        )
        self.assertEqual(len(self.link_log.read_text(encoding="utf-8").splitlines()), 3)

    def test_provisions_node_when_apt_node_packages_are_not_installed(self):
        self.env["NODE_MISSING"] = "1"

        result = self.run_main()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Node.js is not installed; installing verified Node.js v22.24.0", result.stdout)
        self.assertIn(
            "https://nodejs.org/dist/v22.24.0/node-v22.24.0-linux-x64.tar.xz",
            self.url_log.read_text(encoding="utf-8"),
        )

    def test_uses_pinned_arm64_archive_and_checksum(self):
        self.env["NODE_ARCHITECTURE"] = "arm64"
        self.env["NODE_SHA256_EXPECTED"] = NODE_SHA256["arm64"]

        result = self.run_main()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "https://nodejs.org/dist/v22.24.0/node-v22.24.0-linux-arm64.tar.xz",
            self.url_log.read_text(encoding="utf-8"),
        )
        self.assertIn(
            NODE_SHA256["arm64"],
            self.digest_log.read_text(encoding="utf-8"),
        )

    def test_rejects_corrupt_archive_before_extracting_or_linking(self):
        self.env["NODE_SHA256_FAIL"] = "1"

        result = self.run_main()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("failed SHA-256 verification", result.stderr)
        self.assertFalse(self.link_log.exists())
        self.assertEqual(
            self.node_version_file.read_text(encoding="utf-8").strip(),
            "v18.19.1",
        )

    def test_node_22_is_idempotent_and_check_mode_does_not_download(self):
        self.node_version_file.write_text("v22.22.1\n", encoding="utf-8")

        result = self.run_main()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Node.js 22 or newer is ready", result.stdout)
        self.assertFalse(self.url_log.exists())
        self.assertFalse(self.link_log.exists())

    def test_check_mode_rejects_noble_node_18(self):
        result = self.run_main("--check")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Node.js 22 or newer is required; found major 18", result.stderr)
        self.assertFalse(self.url_log.exists())


if __name__ == "__main__":
    unittest.main()
