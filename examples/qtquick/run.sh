#!/usr/bin/env bash
set -euo pipefail

if ! command -v qs >/dev/null; then
    printf '%s\n' '找不到 qs，请先安装 Quickshell。' >&2
    exit 127
fi

here=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
tmp=$(CDPATH= cd -- "${TMPDIR:-/tmp}" && pwd -P)
config=$(mktemp -d -- "$tmp/clavis-qtquick.XXXXXXXX")
pid=
cleanup() {
    if [[ -n $pid ]]; then
        kill -TERM "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
    fi
    rm -rf -- "$config"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Keep all QML imports inside one Quickshell configuration root.
mkdir -- "$config/agent"
cp -- "$here/shell.qml" "$config/"
cp -- "$here/../../aif/desktop/qml/"{AgentTree,ClavisAgentBridge}.qml "$config/agent/"
printf '请在另一个 Bash 终端执行以下命令\nexport CLAVIS_QS_PATH=%q\n' "$config"
qs -p "$config" &
pid=$!
status=0
wait "$pid" || status=$?
pid=
exit "$status"
