# diesel-heater-controller

Define the shared API and keep scheduling independent of Signal K and device protocols.

Use feature branches and pull requests. Preserve review gates and administrator bypass.
Agents must not merge or deploy. Keep CI offline with respect to physical devices.
Never commit credentials, local device bindings, screenshots or private telemetry.
Document interface changes and test their effects on the other packages.

Run `python3 -m unittest discover -s tests` before requesting review.
