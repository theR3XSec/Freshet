#!/bin/bash
# Double-click this on a Mac. Freshet keeps running after the Terminal window is closed.
cd "$(dirname "$0")" || exit 1
if ! command -v python3 >/dev/null; then
  echo "Freshet needs Python 3. Get it from https://www.python.org/downloads/ and try again."
  exit 1
fi
log=$(mktemp) || exit 1
nohup python3 -u app/freshet.py "$@" >"$log" 2>&1 &
for _ in $(seq 75); do                  # up to 15 seconds for a yes or a no
  grep -q "Freshet is running" "$log" && break
  if ! kill -0 $! 2>/dev/null; then
    wait $! && break                    # it was already running and has shown its window
    echo "Freshet couldn't start:"
    cat "$log"
    exit 1
  fi
  sleep 0.2
done
rm -f "$log"
echo "Freshet is running. You can close this window."
