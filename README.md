# Open27

**Bring your own brain to a CODE27 / CODIE companion device.**

Open27 is an open-source Python client and bridge for the CODE27 **Local Network API**. It lets any host application use the device as a body (microphone, speaker, screen, lights and animated character) while the thinking is done by a model you control, on your own hardware, instead of the vendor's cloud.

> **Status: early development (stage 1 of 4).** The transport layer (pairing, request signing, events) and a simulated device exist and are tested; nothing has been verified on real hardware yet. See the [roadmap](Documentation/ROADMAP.md).

## Why

Existing community projects extend the device's *own* assistant: they register tools for it or send it prompts. Open27 is for the opposite case. Your own model, memory and decision-making stay in charge, and the device is the body:

- **Sovereign by default.** Nothing in Open27 depends on the vendor's cloud. Each feature is documented as local-only, cloud-dependent, or redirectable.
- **Transport, not personality.** Open27 handles discovery, pairing, signed requests, recording, playback and avatar control. It contains no prompts, memory or decision logic.
- **Two ways to connect a brain:**
  - **Body mode:** your host records from the device microphone, decides what to say, and plays its own audio and expressions through the device.
  - **Provider mode:** the device keeps running its own conversation pipeline (listening, interruption, lip sync, proactive triggers), but its speech-to-text, LLM and text-to-speech calls are routed to an OpenAI-compatible endpoint that you run, through the device's `local_harness` backend.
- **A simple sense and act interface** for hosts: device events and state out, commands and observed results back.

## Planned scope

| Area | Contents |
|---|---|
| Transport | mDNS discovery, pairing (six-digit code on the device), HMAC-SHA256 request signing, session keepalive, the events WebSocket |
| Voice I/O | Push-to-talk recording from the device microphone, audio/image/video playback through media sessions, playback status |
| Body | Character slot and outfit, lights, screen and brightness, animation preview, morph (blend shape) preview, expression bindings |
| Provider bridge | An OpenAI-compatible endpoint (chat completions, audio transcriptions, audio speech) that forwards to the host's own models, plus helpers to configure `local_harness` routes |
| Host interface | A small, documented event and command API that a host application can adapt to its own architecture |

Each capability will be marked **verified on hardware**, **documented but untested**, or **unsupported**. Hardware verification includes running with the device's internet access blocked.

## Documentation

- [Documentation/ROADMAP.md](Documentation/ROADMAP.md): the four stages and where things stand
- [Documentation/REQUIREMENTS.md](Documentation/REQUIREMENTS.md): what Open27 must do, and why
- [Documentation/HOST_CONTRACT.md](Documentation/HOST_CONTRACT.md): the interface host applications build against
- [Documentation/HARDWARE_CHECKS.md](Documentation/HARDWARE_CHECKS.md): results from real devices
- [Documentation/RESEARCH_NOTES.md](Documentation/RESEARCH_NOTES.md): what the API offers, what runs locally and what touches the cloud, and open questions for hardware testing
- [Documentation/PRIOR_ART.md](Documentation/PRIOR_ART.md): related community projects and how Open27 differs
- [Documentation/ENDPOINTS.md](Documentation/ENDPOINTS.md): an index of every documented endpoint, generated from the spec

The vendor's API specification itself isn't redistributed here. It's available from your device's Local Network API documentation.

## Clean-room policy

Open27 is written from the public API specification and from observed device behaviour. Code from other projects is not copied unless its license allows it and it is credited.

## Disclaimer

Open27 is an independent community project. It is not affiliated with, endorsed by or supported by CODE27 or the makers of CODIE. Product names belong to their owners. Using the Local Network API is subject to the device's own terms. Pairing gives an app the same access as the paired user, so review what any app stores or forwards.

## License

Copyright © 2026 Square Beret. Licensed under the [Mozilla Public License 2.0](LICENSE).

In short: you may use Open27 in any project, including commercial and closed-source ones. If you change Open27's own files and distribute them, those changes must stay open under the MPL. Contributions are welcome.
