#!/usr/bin/env bash
# Installs everything the evaluation system needs, inside this folder only.
# Run once per server, and again when requirements.txt changes. No root needed.
set -euo pipefail                      # stop at the first error
cd "$(dirname "${BASH_SOURCE[0]}")"    # work from this folder, wherever it is

PYTHON_VERSION=3.12
export UV_PYTHON_INSTALL_DIR="$PWD/.tools/python"
export UV_CACHE_DIR="$PWD/.tools/cache"
UV="$PWD/.tools/uv"

echo "1/4 uv (installs Python and packages)"
if [ ! -x "$UV" ]; then
    curl -LsSf https://astral.sh/uv/install.sh | env UV_UNMANAGED_INSTALL="$PWD/.tools" sh
fi

echo "2/4 Python $PYTHON_VERSION in .venv/"
if [ ! -x .venv/bin/python ]; then
    "$UV" venv --managed-python --python "$PYTHON_VERSION" .venv
fi

echo "3/4 packages from requirements.txt"
"$UV" pip install --python .venv/bin/python -r requirements.txt

echo "4/4 check that the MCP servers answer"
.venv/bin/python check_servers.py

echo "Setup finished."
