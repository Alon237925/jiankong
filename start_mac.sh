#!/bin/zsh
cd -- "${0:A:h}" || exit 1
for python in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /opt/miniconda3/bin/python3 /opt/anaconda3/bin/python3; do
  if "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
    exec "$python" server/app.py --open-dashboard
  fi
done
echo "请先安装 Python 3.10 或更高版本。" >&2
exit 1
