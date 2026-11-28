# Prior art

Community projects found on GitHub that use the CODE27 / CODIE Local Network API. Checked on 2026-11-28 by reading their public READMEs and file lists only; no code was reviewed or copied.

| Project | Language | License | What it does | Brain |
|---|---|---|---|---|
| [TheBigDumbSwede/codiebridge](https://github.com/TheBigDumbSwede/codiebridge) | Python | **none** | A Raspberry Pi gateway: registers tools the device can call over the tool-executor WebSocket, turns MQTT, Pub/Sub, doorbell and Home Assistant events into speech, and adds a Discord connector, image display and a web console. Reference setup: API 1.6.0. | The device's own assistant |
| [DGdev91/Codie-GameBuddy-Linux](https://github.com/DGdev91/Codie-GameBuddy-Linux) | JavaScript (+ a Go spike) | **none** | A Linux port of *CodieGameBuddy* 0.1.17, a game-commentary app. It includes `codie_host`, a host SDK and background service with mDNS discovery, pairing, signing, a device client, chat turns, tool hosting and agent hosting. The app has commentary triggers, throttling, remark memory and a turn lock. | The device's own assistant (chat turns with screenshots and prompts) |

Unrelated name collisions: `mikes28/codie-server`, `sanchomuzax/codie`, `zbettenbuk/codiejs` and similar projects target the 2016 *Codie* educational BLE robot, a different product.

## How Open27 differs

Both related projects make the device's own model the brain and extend it. Open27 serves hosts that bring their **own** model: body mode (host-driven audio and expressions) and provider mode (the device's pipeline calling an OpenAI-compatible server the user runs).

## Facts learned from their documentation

Protocol facts aren't copyrightable, and we credit where we learned them:

- **Multipart body hash:** multipart requests sign the literal `UNSIGNED-PAYLOAD` instead of a body hash. This is recorded in the public design documents of `codie_host` (Codie-GameBuddy-Linux) and was confirmed on a real device before Open27 used it.

## Licensing

Open27 itself is open source (© Square Beret; see the repository LICENSE). Neither related project has a license file, so all rights are reserved by default. Open27 doesn't copy their code. Their public design documents may be read to understand device behaviour. If their authors add a license, collaboration or reuse can be reconsidered, with credit.
