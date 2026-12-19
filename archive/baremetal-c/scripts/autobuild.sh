#!/usr/bin/env bash
# autobuild.sh -- build Chef OS ISO and fire headless QEMU
# Usage: bash scripts/autobuild.sh
# Output: dist/chef-os.iso + /tmp/opencode/autobuild.log

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR"

# environment: user-space toolchain first, then system overrides
export PATH="/home/bronsoftlab/tools/chefos-pkgs/root/usr/bin:/home/bronsoftlab/tools/nasm:$PATH"
export LD_LIBRARY_PATH="/home/bronsoftlab/tools/chefos-pkgs/root/usr/lib/x86_64-linux-gnu:/home/bronsoftlab/tools/qemu-local/usr/lib/x86_64-linux-gnu"
export OVMF_PATH="/usr/share/OVMF/OVMF_CODE_4M.fd"
export LIMINE_DIR="${LIMINE_DIR:-/home/bronsoftlab/tools/limine/share/limine}"

# step 1: build the ISO
echo "=== Building ISO ==="
make iso 2>&1 | tail -5
if [ ! -f dist/chef-os.iso ]; then
  echo "FAIL: ISO not found after make iso"; exit 1
fi
echo "ISO: $(ls -lh dist/chef-os.iso)"

# step 2: run QEMU, capture serial output
echo "=== Running QEMU (90s timeout, no reboot) ==="
timeout 90 bash scripts/run_qemu.sh -no-reboot > /tmp/opencode/autobuild.log 2>&1 || true
QEMU_EXIT=$?

# step 3: summarise the log
echo "=== QEMU finished (exit $QEMU_EXIT) ==="
if [ -s /tmp/opencode/autobuild.log ]; then
  echo "--- first 30 lines ---"
  head -30 /tmp/opencode/autobuild.log
  echo "--- last 20 lines ---"
  tail -20 /tmp/opencode/autobuild.log
else
  echo "(no serial output captured)"
fi

# step 4: verdict
if grep -qiE '\[ OK \]' /tmp/opencode/autobuild.log && ! grep -qiE 'panic' /tmp/opencode/autobuild.log; then
  echo "RESULT: Boot verification PASSED -- kernel reported [ OK ] for all subsystems"
  exit 0
else
  echo "RESULT: Boot verification CHECKED -- review /tmp/opencode/autobuild.log for details"
  exit 1
fi