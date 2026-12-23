#!/usr/bin/env bash
set -Eeuo pipefail

NODE_MAJOR=22
NODE_SOURCE_KEY_URL="https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key"
NODE_SOURCE_KEY_FINGERPRINT="6F71F525282841EEDAF851B42F59B5F99B1BE0B4"
NODE_SOURCE_KEYRING="/usr/share/keyrings/nodesource.gpg"
NODE_SOURCE_LIST="/etc/apt/sources.list.d/nodesource.sources"
NODE_WORK_DIR=""

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

cleanup_node_work_dir() {
    [[ -z "${NODE_WORK_DIR}" || ! -d "${NODE_WORK_DIR}" ]] \
        || rm -rf -- "${NODE_WORK_DIR}"
}

read_node_version() {
    local version
    version="$(node --version 2>/dev/null)" \
        || die "Node.js is required to build the panel."
    [[ "${version}" =~ ^v?([0-9]+)\. ]] \
        || die "Could not parse the installed Node.js version: ${version}"
    printf '%s\n' "${BASH_REMATCH[1]}"
}

check_node_version() {
    local major
    major="$(read_node_version)"
    (( major >= NODE_MAJOR )) \
        || die "Node.js ${NODE_MAJOR} or newer is required; found major ${major}."
    printf 'Node.js %s or newer is ready.\n' "${NODE_MAJOR}"
}

provision_node22() {
    local architecture key_file keyring_file source_file fingerprints candidate
    architecture="$(dpkg --print-architecture)" \
        || die "Could not determine the Debian package architecture."
    [[ "${architecture}" == amd64 || "${architecture}" == arm64 ]] \
        || die "Node.js ${NODE_MAJOR} provisioning supports amd64 and arm64, not ${architecture}."
    command -v curl >/dev/null || die "curl is required to provision Node.js ${NODE_MAJOR}."
    command -v gpg >/dev/null || die "gnupg is required to verify Node.js ${NODE_MAJOR} packages."
    command -v apt-get >/dev/null || die "apt-get is required to provision Node.js ${NODE_MAJOR}."

    NODE_WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/fragment-ads-node.XXXXXX")"
    key_file="${NODE_WORK_DIR}/nodesource.key"
    keyring_file="${NODE_WORK_DIR}/nodesource.gpg"
    source_file="${NODE_WORK_DIR}/nodesource.sources"

    curl --proto '=https' --tlsv1.2 --fail --silent --show-error --location \
        --retry 3 --connect-timeout 15 --max-time 60 \
        --output "${key_file}" "${NODE_SOURCE_KEY_URL}" \
        || die "Could not download the NodeSource signing key."
    fingerprints="$(gpg --batch --show-keys --with-colons "${key_file}" \
        | awk -F: '$1 == "pub" { primary = 1; next } $1 == "sub" { primary = 0 } $1 == "fpr" && primary { print toupper($10); primary = 0 }')" \
        || die "Could not inspect the NodeSource signing key."
    [[ "${fingerprints}" == "${NODE_SOURCE_KEY_FINGERPRINT}" ]] \
        || die "The NodeSource signing key fingerprint did not match the pinned key."
    gpg --batch --yes --dearmor --output "${keyring_file}" "${key_file}" \
        || die "Could not prepare the verified NodeSource signing key."

    install -d -o root -g root -m 0755 /usr/share/keyrings /etc/apt/sources.list.d
    install -o root -g root -m 0644 "${keyring_file}" "${NODE_SOURCE_KEYRING}"
    printf 'Types: deb\nURIs: https://deb.nodesource.com/node_22.x\nSuites: nodistro\nComponents: main\nArchitectures: %s\nSigned-By: %s\n' \
        "${architecture}" "${NODE_SOURCE_KEYRING}" >"${source_file}"
    install -o root -g root -m 0644 "${source_file}" "${NODE_SOURCE_LIST}"

    apt-get update || die "Could not update package indexes for Node.js ${NODE_MAJOR}."
    candidate="$(apt-cache policy nodejs \
        | awk '/^[[:space:]]*Candidate:/ { print $2; exit }')" \
        || die "Could not inspect the Node.js ${NODE_MAJOR} package candidate."
    [[ "${candidate}" =~ ^22\. ]] \
        || die "NodeSource did not provide a Node.js 22 package (candidate: ${candidate:-none})."
    apt-get install -y --no-install-recommends nodejs \
        || die "Could not install Node.js ${NODE_MAJOR} from the verified NodeSource repository."
    hash -r
    local installed_major
    installed_major="$(read_node_version)"
    (( installed_major >= NODE_MAJOR )) \
        || die "Node.js provisioning completed, but the installed major is ${installed_major}."
}

is_root() {
    (( EUID == 0 ))
}

main() {
    trap cleanup_node_work_dir EXIT
    if [[ "$#" -eq 1 && "$1" == "--check" ]]; then
        check_node_version
        return
    fi
    [[ "$#" -eq 0 ]] || die "Usage: ensure-node.sh [--check]"

    local major
    major="$(read_node_version)"
    if (( major >= NODE_MAJOR )); then
        printf 'Node.js %s or newer is ready.\n' "${NODE_MAJOR}"
        return
    fi
    is_root \
        || die "Node.js ${NODE_MAJOR} provisioning requires root; rerun the installer with sudo."
    printf 'Ubuntu provides Node.js %s; provisioning the pinned Node.js %s repository.\n' \
        "${major}" "${NODE_MAJOR}"
    provision_node22
    check_node_version
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
