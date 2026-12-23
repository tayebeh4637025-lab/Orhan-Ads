import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ENSURE_NODE = ROOT / "scripts" / "ensure-node.sh"
NODE_SOURCE_FINGERPRINT = "6F71F525282841EEDAF851B42F59B5F99B1BE0B4"


class EnsureNodeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.temp_path = Path(self.temp.name)
        self.node_version_file = self.temp_path / "node-version"
        self.node_version_file.write_text("v18.19.1\n", encoding="utf-8")
        self.apt_log = self.temp_path / "apt-args"
        self.install_log = self.temp_path / "install-args"
        self.sources_capture = self.temp_path / "nodesource.sources"
        self.env = os.environ.copy()
        self.env.update(
            {
                "NODE_VERSION_FILE": str(self.node_version_file),
                "APT_LOG": str(self.apt_log),
                "INSTALL_LOG": str(self.install_log),
                "SOURCES_CAPTURE": str(self.sources_capture),
                "NODE_SOURCE_FINGERPRINT": NODE_SOURCE_FINGERPRINT,
                "NODE_SOURCE_BAD_FINGERPRINT": "0",
                "APT_NODE_CANDIDATE": "22.22.0-1nodesource1",
            }
        )
        self.bash = shutil.which("bash")
        if self.bash is None:
            self.skipTest("bash is required for Node provisioning tests")

    def run_main(self, *args):
        script = (
            'node() { cat "$NODE_VERSION_FILE"; }\n'
            'dpkg() { printf "amd64\\n"; }\n'
            'curl() { while (($#)); do if [[ "$1" == "--output" ]]; then shift; '
            'printf "fixture key\\n" > "$1"; return 0; fi; shift; done; return 2; }\n'
            'gpg() { if [[ "$*" == *"--show-keys"* ]]; then '
            'fingerprint="$NODE_SOURCE_FINGERPRINT"; '
            '[[ "${NODE_SOURCE_BAD_FINGERPRINT:-0}" != 1 ]] '
            '|| fingerprint="0000000000000000000000000000000000000000"; '
            'printf "pub:-:4096:1:keyid::::::\\nfpr:::::::::%s:\\n" "$fingerprint"; '
            'printf "sub:-:4096:1:subkeyid::::::\\nfpr:::::::::AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA:\\n"; '
            'return 0; fi; '
            'while (($#)); do if [[ "$1" == "--output" ]]; then shift; '
            'printf "verified fixture keyring\\n" > "$1"; return 0; fi; shift; done; return 2; }\n'
            'install() { printf "%s\\n" "$*" >> "$INSTALL_LOG"; '
            'if [[ "${@: -1}" == "/etc/apt/sources.list.d/nodesource.sources" ]]; '
            'then cat "${@: -2:1}" > "$SOURCES_CAPTURE"; fi; }\n'
            'apt-get() { printf "%s\\n" "$*" >> "$APT_LOG"; '
            'if [[ "$1" == "install" ]]; then printf "v22.22.0\\n" > "$NODE_VERSION_FILE"; fi; }\n'
            'apt-cache() { printf "nodejs:\\n  Installed: 18.19.1+dfsg-6ubuntu5\\n'
            '  Candidate: %s\\n" "$APT_NODE_CANDIDATE"; }\n'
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

    def apt_args(self):
        if not self.apt_log.exists():
            return []
        return self.apt_log.read_text(encoding="utf-8").splitlines()

    def test_replaces_ubuntu_18_node_with_verified_node_22_source(self):
        result = self.run_main()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("provisioning the pinned Node.js 22 repository", result.stdout)
        self.assertEqual(self.node_version_file.read_text(encoding="utf-8").strip(), "v22.22.0")
        self.assertEqual(self.apt_args(), ["update", "install -y --no-install-recommends nodejs"])
        self.assertIn(
            "URIs: https://deb.nodesource.com/node_22.x",
            self.sources_capture.read_text(encoding="utf-8"),
        )
        self.assertIn(
            "Architectures: amd64",
            self.sources_capture.read_text(encoding="utf-8"),
        )

    def test_rejects_an_untrusted_signing_key_before_using_apt(self):
        self.env["NODE_SOURCE_BAD_FINGERPRINT"] = "1"

        result = self.run_main()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fingerprint did not match", result.stderr)
        self.assertEqual(self.apt_args(), [])

    def test_rejects_non_node_22_package_candidate(self):
        self.env["APT_NODE_CANDIDATE"] = "18.19.1+dfsg-6ubuntu5"

        result = self.run_main()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not provide a Node.js 22 package", result.stderr)
        self.assertEqual(self.apt_args(), ["update"])

    def test_node_22_is_idempotent_and_check_mode_does_not_reconfigure_apt(self):
        self.node_version_file.write_text("v22.22.0\n", encoding="utf-8")

        result = self.run_main()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Node.js 22 or newer is ready", result.stdout)
        self.assertEqual(self.apt_args(), [])

    def test_check_mode_rejects_ubuntu_18_node(self):
        result = self.run_main("--check")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Node.js 22 or newer is required; found major 18", result.stderr)
        self.assertEqual(self.apt_args(), [])


if __name__ == "__main__":
    unittest.main()
