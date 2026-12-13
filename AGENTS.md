# AGENTS
- Target: ESP32-C3 + MicroPython 1.25, single-threaded; ~128KB heap, one TLS handshake needs ~40KB contiguous.
- Keep main.py small and never add BLE (BLE+WiFi crashes this firmware).
- Deploy: `mpremote cp config.py main.py :` then `machine.reset()`; `soft-reset` is a no-op on this board.
- Test from flash, not `mpremote run` (the extra source in RAM causes TLS ENOMEM).
- Bind web listeners to concrete IPs; never 0.0.0.0 while the AP is on (responses take the wrong netif).
- Command replies and `help` are English; commands: help/status/ap/test/reboot/m/p.
- Preserve `last_id` persistence and the `esp32-reply` self-filter (no reply loops).
- Web UI exists only in AP mode (192.168.4.1); the LAN listener was removed on purpose.
- After behavior changes, update README.md and DEVELOP.md.
