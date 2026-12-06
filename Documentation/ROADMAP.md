# Roadmap

Open27 is delivered in four stages. Each one is a complete, testable piece of work and ends with checks on a real device that update the verification table.

| Stage | Delivers | Requirements |
|---|---|---|
| **1. Foundation** | Requirements, host contract, package skeleton; discovery, pairing, request signing, session handling, typed errors, events WebSocket; a simulated device | R1, R5, R6, R10, R13 (contract), R16 |
| **2. Body mode** | Mic capture, audio playback with honest status, proactive suspend and restore; character, lights, screen, animation, morph and expression controls; capability report and verification table | R2, R3, R4, R7, R8, R11, R12 |
| **3. Host interface and setup** | Python host API, `open27 serve`, command-line tool, a guided setup page and dashboard; first release (v0.1.0) | R13, R14, R15 |
| **4. Provider mode** | OpenAI-compatible bridge; configuring and restoring the device's `local_harness` setup; a provider step in the setup page | R9 |

## Next release

- **Open27 message monitor (proposed).** See [Pathfinder CR15 specification](CR-001-MESSAGE-MONITOR.md) for commands, responses, device events and relay counters handled by Open27. Network sniffing and direct CODIE/cloud monitoring remain out of scope.

- **API keys in the OS keychain.** Keep saved services' API keys in Windows Credential Manager, the macOS Keychain or the Linux secret service (via the `keyring` package) instead of `services.json`, with a fallback to the file where no keychain exists (headless Linux, Raspberry Pi) and a one-time move of existing keys. Key access is already confined to `ServiceStore.key()` and its `api_key` arguments.
- **Sovereignty checks on hardware.** With all four jobs on local services: does conversation work with CODIE's internet blocked (R7), and which outside addresses does CODIE contact? Also: does CODIE still answer when spoken to directly while the app leads?

See [REQUIREMENTS.md](REQUIREMENTS.md) for the full requirement list and [HOST_CONTRACT.md](HOST_CONTRACT.md) for the interface hosts build against.

## Status

- **Stages 1–4: delivered in v0.1.0** (see [CHANGELOG.md](../CHANGELOG.md)).
- Next: the items under "Next release" above.
