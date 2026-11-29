# Hardware checks

Results of running Open27 against real devices. The simulator encodes our best reading of the specification. Where the real device differs, the device wins, and these notes record what to change.

## Stage 1: transport

Run `python examples/hardware_check.py <device-ip>` (port 8081 is the default) and paste its summary below.

| Check | Result | Notes |
|---|---|---|
| Default HTTP port | **8081** | Port 80 doesn't answer. Default changed to 8081 |
| `GET /auth/ping` and `/auth/bootstrap` | **pass** | Unsigned; bootstrap reports `user_id` and `device_logged_in: true` |
| Pairing: request, six-digit code on screen, confirm | **pass** | On first pairing the device shows "Workshop" terms (third-party apps at your own risk) to accept |
| Coexistence with the vendor's own web app | **pass** | The browser session stayed active after Open27 paired; pairing isn't exclusive |
| Several local pairings to one device (second machine or account), and whether a new pairing replaces an old one | pending | Test when a second host (e.g. another PC) pairs |
| Signed GET accepted (payload-mode token `empty`) | **pass** | `GET /data/user/system` returned HTTP 200 with saved credentials |
| Signed JSON write accepted (payload-mode token `json`) | **pass** | Brightness written back to its current value (`pytest -m hardware`, writes enabled) |
| Signed multipart upload (payload-mode token `multipart`) | **pass** | Multipart bodies aren't hashed: `X-Local-Body-Hash` must be the literal `UNSIGNED-PAYLOAD` (the spec doesn't say; first documented by a community project, see PRIOR_ART.md). Hashing the body gives `invalid multipart body hash`; `multipart/form-data` as the mode gives `invalid payload mode` |
| Events WebSocket handshake (query names `sig`, `timestamp`, `nonce`, `payload_mode`, `body_hash`, `user_id`, `session_id`) | **pass** | Upgrade accepted with the default names |
| Event message envelope (`{"type": topic, "data": …}`) | **pass** | `ready` then `result` (with `request_id`, `success`) then topic frames, exactly as assumed |
| Initial state after subscribing | **observed** | Right after `result`, the device sends the current state of each subscribed topic (e.g. the full `character_model` with morphs; a `chat_history` `sync` marker). The simulator doesn't do this yet (stage 2) |
| Revoked pairing gives `LOCAL_SECRET_MISMATCH` | pending | Remove the app on the device, then retry |
| mDNS service type | **`_codie-config._tcp.local.`** | Advertises the API port (8081) and TXT records `device_id`, `name`, `version`, `ipv4`. Now the default |

## Stage 2: body mode

Automated checks: `pytest -m hardware -v -s` with `OPEN27_HARDWARE=1` (read-only), plus `OPEN27_HARDWARE_WRITES=1`, `OPEN27_HARDWARE_AUDIBLE=1` or `OPEN27_HARDWARE_VISIBLE=1` as wanted.

| Check | Result | Notes |
|---|---|---|
| Body reads (characters, slot, brightness, lights, animation library, expression bindings, proactive config, media capabilities) | **pass** | |
| Animation library | **observed** | About 800 entries tagged with contexts (`calm`, `talk`, `dance_groove`…); good for choosing reactions by mood |
| Expression channels | **observed** | Include visemes (`aa`, `ih`, `ou`…) used for lip sync. A custom model without a mouth shows them as `supported: false`; test lip sync and expressions on a built-in character |
| Screen visual channel | **observed** | `media/sessions` reports `visual_unavailable_reason: "main_ui_visible"` while the main UI is up |
| Device feature flags | **observed** | `/system` `capabilities` are feature flags (e.g. `lab.custom_animations: false`) |
| Proactive suspend and restore | **pass** | Configuration identical after restore |
| Voice capture | **pass** | 3 s from the device mic returned as a 98 KB WAV (3,072 ms) |
| Playback final state | **pass** | A silent, muted clip reached `completed` (close reason `ended`) |
| Audible playback | **pass** | Test tone heard; voice round trip (record 3 s, play back) reached `completed` |
| Lip sync during playback | inconclusive, promising | Second run (setup page, speech on a built-in character): record and play back worked, "possibly with lip sync" |
| Light pattern preview | not visible | Previewing a saved project that's a plain gradient looks like nothing happened. The setup check now blinks the master switch instead |
| Animation preview (setup page) | **pass** | A distinctive animation (a big twirl the character doesn't usually do) played on request |
| Animation preview | **pass** | The device holds the request open until the animation finishes (2.2 s for a 1.73 s entry; a 23 s entry timed out at the old 10 s default). The timeout now scales with length. Previews can blend into the character's own idle animations |
| Morph preview | accepted, not visually confirmed | `mouth` morph set and reset without errors; the change wasn't clearly visible in a 2 s hold |
| Expression test | accepted, not visually confirmed | Viseme `aa` tested and the editor lock released; possibly seen. The visible test now holds 5 s and pauses for Enter before each step |

## Stage 3: your own AI model (provider routes)

Tested with a local Ollama server (OpenAI-compatible, `qwen3:14b`) through a `custom_openai_compatible` profile. Text turns used `retention: none` and `tools: none`, so nothing was saved on the device. Everything was restored afterwards and compared field by field.

| Check | Result | Notes |
|---|---|---|
| Profile connection test runs from the device | **pass** | `POST …/provider-profiles/{id}/test` called the server's `/v1/models` from CODIE and returned `models: ["qwen3:14b", "llama3.2:3b"]`, `llm: available`, `asr`/`tts: unavailable` (Ollama has no audio) |
| Unreachable server | **observed** | Test fails with `provider connectivity test failed`; `provider-errors/latest` gives `NETWORK_ERROR … i/o timeout`. That record isn't cleared by a later success, so check its `profile_id` and time |
| Routing only `llm` to the provider, backend left on `cloud` | **pass** | The turn was answered by the local model (requests seen at the server). `local_harness` isn't needed for llm-only routing |
| Backend `local_harness` with `asr`/`tts`/`vlm` left on `company_cloud` | **pass** | Switch accepted, routes unchanged, text turn answered by the local model, spoken reply completed on the device |
| What the device sends | **observed** | `POST /v1/chat/completions`, about 6 to 14 KB per request (the device's own system prompt and history) |
| Restore | **pass** | Backend, architecture, routes and profile list identical to before after deleting the test profile |
| Windows host serving the model | **observed** | Ollama listens on `127.0.0.1` by default; the device needs a LAN address (`OLLAMA_HOST=0.0.0.0`). Windows Firewall may block inbound connections per program (here `python.exe` was blocked, `pythonw.exe` allowed) |

So "your own AI model" with default settings means: the language model is yours; speech recognition and CODIE's voice still use CODE27's cloud unless they're routed to a provider that offers them.

Firmware build tested: `261125204` (mDNS `version` TXT record), Local Network API 1.6.0 per the spec.

Windows note: mDNS discovery needs Python allowed through the firewall on **private** networks; direct connections by IP don't.
