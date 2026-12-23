#!/usr/bin/env bash
set -Eeuo pipefail

NODE_MAJOR=22
NODE_VERSION="22.24.0"
NODE_INSTALL_ROOT="${FRAGMENT_ADS_NODE_ROOT:-/usr/local/lib/nodejs}"
NODE_X64_SHA256="d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2"
NODE_ARM64_SHA256="2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152"
NODE_WORK_DIR=""

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

cleanup_node_work_dir() {
    [[ -z "${NODE_WORK_DIR}" || ! -d "${NODE_WORK_DIR}" ]] \
        || rm -rf -- "${NODE_WORK_DIR}"
}

read_node_version() {
    local version
    if ! command -v node >/dev/null 2>&1; then
        printf '0\n'
        return
    fi
    version="$(node --version 2>/dev/null)" \
        || die "Node.js is required to build the panel."
    [[ "${version}" =~ ^v?([0-9]+)\. ]] \
        || die "Could not parse the installed Node.js version: ${version}"
    printf '%s\n' "${BASH_REMATCH[1]}"
}

check_node_version() {
    local major
    major="$(read_node_version)"
    (( major > 0 )) || die "Node.js ${NODE_MAJOR} or newer is required; Node.js is not installed."
    (( major >= NODE_MAJOR )) \
        || die "Node.js ${NODE_MAJOR} or newer is required; found major ${major}."
    printf 'Node.js %s or newer is ready.\n' "${NODE_MAJOR}"
}

install_node_link() {
    local name source target
    name="$1"
    source="${NODE_BIN_DIR}/${name}"
    target="/usr/local/bin/${name}"
    [[ -x "${source}" ]] || die "The verified Node.js archive is missing ${name}."
    if [[ -e "${target}" && ! -L "${target}" ]]; then
        die "Refusing to replace unmanaged executable ${target}."
    fi
    ln -sfn -- "${source}" "${target}" \
        || die "Could not install the managed ${name} command."
}

provision_node22() {
    local architecture node_arch archive_name archive_url expected_sha256 archive
    architecture="$(dpkg --print-architecture)" \
        || die "Could not determine the Debian package architecture."
    case "${architecture}" in
        amd64)
            node_arch="x64"
            expected_sha256="${NODE_X64_SHA256}"
            ;;
        arm64)
            node_arch="arm64"
            expected_sha256="${NODE_ARM64_SHA256}"
            ;;
        *)
            die "Node.js ${NODE_MAJOR} provisioning supports amd64 and arm64, not ${architecture}."
            ;;
    esac

    command -v curl >/dev/null || die "curl is required to provision Node.js ${NODE_MAJOR}."
    command -v sha256sum >/dev/null || die "sha256sum is required to verify Node.js ${NODE_MAJOR}."
    command -v tar >/dev/null || die "tar is required to unpack Node.js ${NODE_MAJOR}."
    command -v xz >/dev/null || die "xz is required to unpack Node.js ${NODE_MAJOR}."

    NODE_WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/fragment-ads-node.XXXXXX")"
    archive_name="node-v${NODE_VERSION}-linux-${node_arch}.tar.xz"
    archive="${NODE_WORK_DIR}/${archive_name}"
    archive_url="https://nodejs.org/dist/v${NODE_VERSION}/${archive_name}"
    curl --proto '=https' --proto-redir '=https' --tlsv1.2 \
        --fail --silent --show-error --location \
        --retry 3 --connect-timeout 15 --max-time 180 \
        --output "${archive}" "${archive_url}" \
        || die "Could not download the official Node.js ${NODE_VERSION} archive."
    printf '%s  %s\n' "${expected_sha256}" "${archive}" \
        | sha256sum --check --status - \
        || die "The official Node.js ${NODE_VERSION} archive failed SHA-256 verification."

    install -d -o root -g root -m 0755 "${NODE_INSTALL_ROOT}" /usr/local/bin
    tar -xJf "${archive}" -C "${NODE_INSTALL_ROOT}" \
        || die "Could not unpack the verified Node.js ${NODE_VERSION} archive."
    NODE_INSTALL_DIR="${NODE_INSTALL_ROOT}/node-v${NODE_VERSION}-linux-${node_arch}"
    NODE_BIN_DIR="${NODE_INSTALL_DIR}/bin"
    [[ -x "${NODE_BIN_DIR}/node" && -x "${NODE_BIN_DIR}/npm" ]] \
        || die "The verified Node.js ${NODE_VERSION} archive is incomplete."

    install_node_link node
    install_node_link npm
    install_node_link npx
    hash -r
    [[ "$(node --version)" == "v${NODE_VERSION}" ]] \
        || die "The installed Node.js runtime did not match v${NODE_VERSION}."
}

is_root() {
    (( EUID == 0 ))
}

main() {
    trap cleanup_node_work_dir EXIT
    export PATH="/usr/local/bin:${PATH}"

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
    if (( major > 0 )); then
        printf 'Ubuntu provides Node.js %s; installing verified Node.js v%s outside apt.\n' \
            "${major}" "${NODE_VERSION}"
    else
        printf 'Node.js is not installed; installing verified Node.js v%s outside apt.\n' \
            "${NODE_VERSION}"
    fi
    provision_node22
    check_node_version
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
