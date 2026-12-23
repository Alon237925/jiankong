#!/bin/zsh
cd -- "${0:A:h}" || exit 1
exec /opt/miniconda3/bin/python3 server/app.py --open-dashboard
