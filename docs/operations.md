# Simulator and service acceptance

Start with Python 3.11+ on Linux or macOS. From the repository root, in a new working copy, use a dedicated configuration directory outside Git.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
mkdir -m 700 "$HOME/heater-sandbox"
.venv/bin/heaterctl init "$HOME/heater-sandbox/config.json"
.venv/bin/heaterctl serve "$HOME/heater-sandbox/config.json"
```

Init creates a private file with a random API token and one simulator. It refuses to overwrite files. To test multiple units, add another entry such as `"second": {"connector":"simulator"}` under heaters before starting. Each logical ID owns a persistent schedule and journal. Never reuse IDs or simulator databases for physical heaters. The simulator resets live state on restart and does not model combustion or room temperature.

In another terminal, query the simulator without printing the token.

```sh
python3 - <<'PY'
import json, pathlib, urllib.request
cfg = json.loads((pathlib.Path.home() / 'heater-sandbox/config.json').read_text())
req = urllib.request.Request(f"http://127.0.0.1:{cfg['port']}/v1/heaters",
    headers={'Authorization': 'Bearer ' + cfg['token']})
with urllib.request.urlopen(req, timeout=3) as response:
    print(json.load(response))
PY
```

Verify simulated is true, connected is true and observedAt advances. Keep the API on loopback. Every holder of the token can access all enabled operations. Never publish the file, token, database or radio identifiers.

## Service templates

These are examples for review. Building packages does not install a running service.

- [OpenPlotter Linux](../services/diesel-heater-controller.service) expects an unprivileged heater account, Python environment at /opt/diesel-heater and a private config and writable database under /var/lib/diesel-heater owned by that account. Verify the host clock, zone data, BlueZ access through the system bus and permissions under the actual service account. Use the service journal for process failures and the API history for command results.
- [macOS LaunchAgent](../services/org.hackmare.heater.plist) requires absolute paths replacing /REPLACE. Test Bluetooth permission in the actual launch context. An interactive terminal test cannot establish agent permission. Logout and sleep can interrupt scheduling.
- Use one process per database. Do not run two hosts against a single heater. Stopping this service leaves the factory controller in charge. A failed connection may leave the last heating setting active.

## Acceptance gates

1. Run the simulator restart test. Inspect scheduled attempts, outcomes and isolated histories. Test loss of Signal K, sleep, reboot and clock synchronization on the intended host. Check that expired commands are never replayed.
2. Use a fresh private database and one read-only device. Compare physical controller readings, including supply voltage, mode and stopped target. Verify stale indications, reconnects and fault handling. Repeat separately per model.
3. Before enabling any operation, arrange local supervision and independent physical control. Verify individual readbacks and factory cooldown. Auto Start/Stop can initiate ignition following a target change. Confirm factory timer precedence and rest periods independently. The service cannot enforce a shutdown during loss of connectivity.
4. Check multi-device isolation on the intended radio, test authenticated Signal K access and missed-command notification, then conduct monitored 24-hour and 72-hour trials. Hardware scheduling remains disabled by default. Require operator acceptance before relying on unattended operation.

For rollback, disable scheduled changes and verify the physical state locally. Stop the service and preserve its private configuration and database together before reverting software. Never infer heater shutdown from service shutdown.
