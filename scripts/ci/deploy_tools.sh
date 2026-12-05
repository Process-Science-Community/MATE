#!/usr/bin/env bash
# Install the pinned deploy-validate tools (kustomize, kubeconform, conftest) for this host's
# OS/arch (linux|darwin, amd64|arm64) into $1 (default .venv/bin, which `uv run` puts on PATH),
# each sha256-verified against the release checksum pinned below. Used by the GitHub static job
# and by `make deploy-tools`.
set -euo pipefail

DEST="${1:-.venv/bin}"
KUSTOMIZE_VERSION=5.7.1
KUBECONFORM_VERSION=0.8.0
CONFTEST_VERSION=0.71.1

os="$(uname -s | tr '[:upper:]' '[:lower:]')"
case "$(uname -m)" in
  x86_64 | amd64) arch=amd64 ;;
  arm64 | aarch64) arch=arm64 ;;
  *) echo "unsupported arch $(uname -m)" >&2; exit 2 ;;
esac
case "$os" in linux | darwin) ;; *) echo "unsupported OS $os" >&2; exit 2 ;; esac
plat="${os}_${arch}"

# sha256 of each release archive, from the release's own checksum file.
sum() {  # tool platform
  case "$1/$2" in
    kustomize/darwin_amd64) echo 4a0dff80c5644df6bc8f51b342842969004cb6ba5f94dddaabbea7483493273d ;;
    kustomize/darwin_arm64) echo 073e9d16d5a235e2ff83e62d6b76edb5d962adbc33be1e4860c4b3f1f39b33b9 ;;
    kustomize/linux_amd64) echo ea375e7372f9aa029129d4b2d16c66b7750b7f1213c4f66f910d981c895818d8 ;;
    kustomize/linux_arm64) echo 4261a040217df3bd6896597c3986d1465925726e4f22a945304b5233a4dcdbda ;;
    kubeconform/darwin_amd64) echo 71dbc87ac9f24099a62b93570e65aa06312ba6ac8aea63b7f86e9d999edf5a92 ;;
    kubeconform/darwin_arm64) echo f84f4dfbebf4a6b0b230385fa065a39ea35e02608c2b50d025dcf64775a69d67 ;;
    kubeconform/linux_amd64) echo 9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883 ;;
    kubeconform/linux_arm64) echo 1f53fc8e81258197a35e8603054162a5af1de8c5af13746c71ab680d9534ed87 ;;
    conftest/darwin_amd64) echo a309853b5763c18486768157442d440248ee683b20a2aa1f6b28214e818bd780 ;;
    conftest/darwin_arm64) echo e1cc50d2590b6c5e3da6912666a71264bae82d60bdd62d7ae2b99971ccc8eedd ;;
    conftest/linux_amd64) echo c3f6b2a753bd56e377a1e51a95ae3e057f926f2e9139f7d5b5dfbbaf810f7985 ;;
    conftest/linux_arm64) echo 218c682e110ae7e826dc14a746a6f9b43eb782643dbe730b771fd305634e3f47 ;;
  esac
}

fetch() {  # url sha256 member
  local url=$1 want=$2 member=$3 tmp got
  tmp="$(mktemp -d)"
  curl -fsSL --retry 3 -o "$tmp/a.tgz" "$url"
  got="$( (command -v sha256sum >/dev/null && sha256sum "$tmp/a.tgz" || shasum -a 256 "$tmp/a.tgz") | cut -d' ' -f1)"
  if [ "$got" != "$want" ]; then
    echo "$url: sha256 $got != pinned $want" >&2
    rm -rf "$tmp"
    exit 1
  fi
  tar -xzf "$tmp/a.tgz" -C "$tmp" "$member"
  install -m 0755 "$tmp/$member" "$DEST/$member"
  rm -rf "$tmp"
}

# conftest names its archives Linux/Darwin and x86_64.
ct_os="$(tr '[:lower:]' '[:upper:]' <<<"${os:0:1}")${os:1}"
ct_arch="$([ "$arch" = amd64 ] && echo x86_64 || echo arm64)"

mkdir -p "$DEST"
fetch "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv${KUSTOMIZE_VERSION}/kustomize_v${KUSTOMIZE_VERSION}_${plat}.tar.gz" \
  "$(sum kustomize "$plat")" kustomize
fetch "https://github.com/yannh/kubeconform/releases/download/v${KUBECONFORM_VERSION}/kubeconform-${os}-${arch}.tar.gz" \
  "$(sum kubeconform "$plat")" kubeconform
fetch "https://github.com/open-policy-agent/conftest/releases/download/v${CONFTEST_VERSION}/conftest_${CONFTEST_VERSION}_${ct_os}_${ct_arch}.tar.gz" \
  "$(sum conftest "$plat")" conftest
"$DEST/kustomize" version
"$DEST/kubeconform" -v
"$DEST/conftest" --version
