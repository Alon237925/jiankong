#!/bin/zsh
cd -- "${0:A:h}" || exit 1

find_python() {
    local cand
    for cand in "$(command -v python3 2>/dev/null)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /opt/miniconda3/bin/python3; do
        if [[ -n "$cand" && -x "$cand" ]] && "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
            echo "$cand"
            return 0
        fi
    done
    return 1
}

PYTHON_BIN="$(find_python)"
if [[ -z "$PYTHON_BIN" ]]; then
    echo "未找到 Python 3.10 或更高版本，请先安装 Python 3.10+。" >&2
    exit 1
fi

exec "$PYTHON_BIN" server/app.py --open-dashboard
