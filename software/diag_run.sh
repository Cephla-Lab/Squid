#!/bin/bash
# Temporary: runs the test that crashes, in the variant $DIAG. Always ends with 0: read the RESULT lines.
F=tests/control/test_unified_mosaic_widget_pyramid.py
mkdir -p /tmp/diag
report() { # name, exit code, log
  echo "RESULT $DIAG | $1 | exit $2 | $(grep -oE '[0-9]+ (passed|failed|skipped).*' "$3" | tail -1) | $(grep -oE 'Fatal Python error.*' "$3" | head -1) | $(grep -oE 'line [0-9]+ in test_\w+' "$3" | head -1)"
}
crashed=0
for i in 1 2 3; do
  timeout 120 python3 -m pytest -q "$F" -k smaller_canvas > /tmp/diag/alone$i.log 2>&1; c=$?
  report "alone, run $i" $c /tmp/diag/alone$i.log
  [ $c -eq 139 ] || [ $c -eq 134 ] && crashed=1
done
timeout 300 python3 -m pytest -q "$F" > /tmp/diag/file.log 2>&1; report "whole test file" $? /tmp/diag/file.log
PYTHONPATH=. timeout 120 python3 -m pytest -s -q -p diag_draws "$F" -k smaller_canvas > /tmp/diag/draws.log 2>&1
report "alone, each draw logged" $? /tmp/diag/draws.log
echo "=== the last draws"; grep -vE "^Extension modules" /tmp/diag/draws.log | grep -nE "^DRAW|^  (attribute|texture|uniform|viewport)|NOT FINITE" | tail -75 | cut -c1-330
if [ "$DIAG" = new_mesa ]; then
  LIBGL_ALWAYS_SOFTWARE=true GALLIUM_DRIVER=softpipe timeout 200 python3 -m pytest -q "$F" -k smaller_canvas > /tmp/diag/soft.log 2>&1
  report "alone, the softpipe driver" $? /tmp/diag/soft.log
fi
if [ "$DIAG" = unchanged ]; then
  export DEBUGINFOD_URLS="https://debuginfod.ubuntu.com"
  what=(-k smaller_canvas); [ $crashed -eq 1 ] || what=()
  timeout 600 gdb -q -batch -iex "set debuginfod enabled on" -iex "set pagination off" -ex run -ex "echo === NATIVE STACK\n" -ex "bt 45" \
    -ex "info registers" -ex "x/8i \$pc-16" -ex "info threads" --args python3 -m pytest -q "$F" "${what[@]}" > /tmp/diag/gdb.log 2>&1
  echo "=== gdb"; grep -vE "New Thread|Thread .* exited|Downloading" /tmp/diag/gdb.log | sed -n '/received signal/,$p' | cut -c1-260 | head -190
fi
exit 0
