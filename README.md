![Open27](Documentation/images/open27-banner.png)

# Open27

**Open27 gives CODE27 owners control over who runs the conversation.**

Square Beret is releasing Open27, an open-source app for CODE27 owners and a toolkit for developers building with the device.

Open27 gives you two choices you can make independently: which system orchestrates the interaction, and which services handle listening, thinking, speaking, and vision. You can keep CODIE in charge and choose the services it uses. You can also let your own app lead the conversation while keeping selected functions on CODIE's native routes.

The first release includes guided pairing, configurable routing, a relay for local model servers, and a documented host interface for using CODIE's microphone, speaker, and avatar controls.

## Get started

You need Python 3.10 or later, and a CODIE on the same network as your computer.

1. **Install** with [pipx](https://pipx.pypa.io/), which keeps Open27 in its own space:
   ```
   pipx install https://github.com/SquareBeret/open27/releases/download/v0.2.0/open27-0.2.0-py3-none-any.whl
   ```
   Plain `pip install` with the same address also works.
2. **Add a desktop shortcut** (optional): `open27 shortcut`. Double-click it to start Open27.
3. **Start it**: double-click the shortcut, or run `open27 serve --open`. The setup page opens in your browser.
4. **Follow the setup page**: find CODIE, pair with the six-digit code on its screen, choose who does the thinking, and let Open27 check that everything works.

Afterwards, the dashboard shows where each of CODIE's jobs runs. **Testing & diagnostics** tests every feature and keeps an activity log. **Put everything back** restores CODIE's original settings exactly.

### Other ways to install

All of these need Python 3.10 or later too.

- **From the downloaded package:** on the [releases page](https://github.com/SquareBeret/open27/releases), download `open27-0.2.0-py3-none-any.whl` (the ready-built package), then in that folder run `pip install open27-0.2.0-py3-none-any.whl` (or `pipx install` with the file name). Handy for installing offline or checking the file first: `SHA256SUMS.txt` lists its checksum.
- **From the source code:** download **Source code (zip)** from the release page, or clone the repository, then in the project folder run `pip install .`. Use this to read or change the code.

The **Source code** archives on a release are the project files, not the ready-built package; pip builds them when it installs.

## Your choices

**Who orchestrates.** CODIE keeps listening, talking and reacting on its own. Or your app takes the lead through Open27's local service, and CODIE becomes its body: microphone, speaker, screen, lights and animated character.

**Where each job runs.** CODIE has four AI jobs: speech recognition, the language model, its voice, and vision. Each can stay on CODE27's cloud, or go to:
- a model server on your network (Ollama, LM Studio, llama.cpp and other OpenAI-compatible servers). If it only listens on your computer, Open27 can relay CODIE's requests to it.
- a cloud provider you choose (OpenAI, Anthropic, xAI, Alibaba Cloud and others CODIE supports)
- your own app

The setup page shows a privacy summary of which jobs stay on your network.

## For developers

Open27 runs a local service your app can use instead of talking to CODIE directly. It handles pairing, request signing, events, recording and playback, and the body controls. It also hands control back to CODIE if your app goes quiet. There's a Python library for scripts and tests too.

- [Host contract](Documentation/HOST_CONTRACT.md): the service's endpoints, events and checks
- [Hardware checks](Documentation/HARDWARE_CHECKS.md): what's confirmed on a real CODIE, and how
- [Changelog](CHANGELOG.md) and [roadmap](Documentation/ROADMAP.md)
- [Prior art](Documentation/PRIOR_ART.md): related community projects and how Open27 differs

The vendor's API specification isn't redistributed here; it's available from your device's Local Network API documentation.

## Good to know

- **Status: 0.2.0.** Confirmed on a real CODIE: voice capture and playback, brightness, showing images, the light switch and light patterns, animations, suspending CODIE's own conversation, routing jobs to local and cloud services, and Language and Memory on a local model (`qwen3:14b` through Ollama) with speakable replies and memory repair. Some body controls documented by CODE27 (blend shapes, expressions, outfits, character switching) are not yet confirmed on hardware.
- **Privacy.** The setup page and service run on your computer, and the page makes no requests outside it. Where CODIE's jobs go is up to you. API keys for saved services are kept in a settings file in your user profile; moving them to the system keychain is planned.
- **Pairing** gives Open27 the same access to CODIE as you have, so treat the host token like a password.

## Disclaimer

Open27 is an independent community project. It is not affiliated with, endorsed by or supported by CODE27 or the makers of CODIE. Product names belong to their owners. Using the Local Network API is subject to the device's own terms.

Open27 is written from the public API specification and observed device behaviour. Code from other projects isn't copied unless its license allows it and it's credited.

## License

Copyright © 2026 Square Beret. Licensed under the [Mozilla Public License 2.0](LICENSE).

You may use Open27 in any project, including commercial and closed-source ones. If you change Open27's own files and distribute them, those changes must stay open under the MPL. Contributions are welcome.
