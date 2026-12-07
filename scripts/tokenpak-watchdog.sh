#!/bin/bash
# An HTTP error still means the proxy answered the probe.
# Keep -q first so the user's curl config cannot turn that response into an error.
if ! curl -q -s --max-time 5 http://localhost:8766/health >/dev/null 2>&1; then
    echo "[$(date)] Proxy down — restarting" >> ~/tokenpak/watchdog.log
    systemctl --user restart tokenpak-proxy
fi
