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
| Light pattern preview | **pass** (2026-11-30) | The only saved project had no layers, which is why previewing it showed nothing. An unsaved draft (`{"project": {...}}`: one segment, one layer with `kind`/`type` `solid`, all 17 LEDs green) visibly changed colour; `preview/stop` returned to the applied template (`normal-ember-sweep`) |
| Show an image | **pass** (2026-11-30) | Shown over the character (an overlay, the character stays behind it) for the requested 5 s. The device refuses an image without `layout` ("layout is required for images and videos") and refuses a `playback` block on an image ("images do not accept playback"). Open27 sends full screen, `contain`, and no playback for images |
| Light master switch | **pass** (2026-11-30) | The first blink did nothing visible because `normalEnabled` overrides `enabled` (spec) and Open27 re-sent the current `normalEnabled: true`. Sending `enabled`, `normalEnabled` and `musicEnabled` all false turned the lights off; restoring all three turned them back on. Open27 now sends only the switches it changes |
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

## Stage 4: per-job services from the setup page (CR7)

Tested from the "Who does the thinking?" step on 2026-11-29, against the same device.

| Check | Result | Notes |
|---|---|---|
| Cloud service connection test (xAI, API key) | **pass** | The service test ran on CODIE and reported "reached, 12 models" |
| Language job routed to xAI (`grok-4.20` non-reasoning), backend left on `cloud` | **invalid, redo** | CODIE answered, but traffic wasn't measured. The later Ollama run showed that under the `cloud` backend spoken conversation doesn't use the provider route, so these answers most likely came from CODE27's cloud |
| Put everything back | **pass** | CODIE returned to its usual replies; no separate Apply needed |
| Local Ollama service on this Windows PC | blocked, not a defect | Ollama listened on `127.0.0.1:11434` only, so CODIE couldn't reach it ("not reachable"). Setting `OLLAMA_HOST=0.0.0.0` was rejected because `Start_Odysseus_Stack.bat` in Althea runs `ollama list`/`ollama pull`, which read that variable. Suggested alternative, not yet done: a `netsh interface portproxy` relay from the LAN address on port 11435 to `127.0.0.1:11434` |
| Local Ollama through Open27's relay (CR9) | **pass** | Ollama left on `127.0.0.1:11434`; relay on `192.168.76.156:11435`; CODIE's connection test came through the relay (connection from CODIE's address seen) and listed `qwen3:14b`, `llama3.2:3b` |
| OpenAI-compatible profile without a key | **observed** | CODIE refuses it: test fails with `provider credential is missing`, before connecting. Open27 now sends a placeholder key for local servers without one (Ollama ignores it) |
| Local server address without `/v1` | **observed** | CODIE asks for `<address>/models`; Ollama answers only under `/v1`. Open27 now adds `/v1` to a local server's address that has no path |
| Mixed two-service setup (different service per job) | not yet run | Needs a second service CODIE can reach |
| `asr`/`tts`/`vlm` routed to a provider under backend `cloud` | not yet run | |
| Spoken conversation with Language on a provider, backend `cloud` | **observed: provider not used** | Relay byte counts: only `/v1/models` checks (173 B in, 294 B out per turn); no chat request; Ollama loaded no model. Spoken conversation runs through CODE27's cloud under this backend. (The CR6 "llm-only routing works under `cloud`" result came from typed test turns.) Open27 now switches to `local_harness` while any job uses a provider, and privacy counts provider jobs as CODE27 under `cloud` |
| Spoken conversation with Language on a provider, backend `local_harness` | **pass** | `llama3.2:3b` through the relay: about 119 KB to the model, 63 KB back, 6 connections; model loaded on the GPU; CODIE spoke the reply (ASR and voice still CODE27) |
| Background context maintenance with a small model | **observed** | CODIE also asks the language model for a JSON dialogue-state update. `llama3.2:3b` failed it: `AI_PROVIDER_CONTEXT_MAINTENANCE_FAILED … dialogue_state must be a JSON object`; CODIE shows "background update failed, memories and diary may not be up to date" and a fragment of an earlier reply leaked into the next answer. Prefer a stronger model for Language |
| Routed service disappears mid-conversation (CR10) | **observed: no fallback** | Open27 stopped (relay gone), Language on the relay. After a long pause CODIE showed a written error and gave no answer; `provider-errors/latest`: `source: runtime`, `NETWORK_ERROR … dial tcp 192.168.76.156:11435: i/o timeout`. No silent move to CODE27's cloud. The on-screen text is the background-update message, not "can't reach the model". When the relay came back, CODIE's next turn went to the local model (about 78 KB) |

Setup page fixes found during this run: the provider type "Alibaba Cloud (Qwen)" had been labelled as a local server (now only the generic OpenAI-compatible type is), and the address box's example text showed the computer's real address, so it looked filled in (now a generic hint).

## Stage 5: Memory, route options and conversation mode (CR18)

Read-only checks on 2026-12-05 (GET only, nothing changed on the device), firmware `261125204`.

| Check | Result | Notes |
|---|---|---|
| Conversation mode and backend | **observed** | `architecture: chained` (Speech Pipeline), backend `local_harness` |
| Stored routes | **observed** | `llm` on the relayed Ollama profile (`qwen3:14b`, `openai_chat_completions`); `asr`, `tts`, `vlm` on CODE27's cloud; `pipeline_llm` (Memory) `target_type: conversation`, so the same model as Language; `realtime_llm` on CODE27's cloud; no `live_*` routes stored |
| Global system prompt | **observed: empty** | `prompt-settings.system_prompt` is `false`. The persona text seen in captured requests is the character profile, not the global prompt |
| Prompt sections | **observed** | About me, background model, character, conversation rules, dialogue state, diary, historical visual, history, memory, music, rendered visual, rolling summary, runtime and tools are on |
| Route options offered for the OpenAI-compatible type | **observed** | `max_output_tokens` (at least 1); `reasoning_effort` low, medium or high (no `none`; the Qwen type offers `none`); `speed` 0.25 to 4 for the voice; `web_search` only with the Responses format |
| Latest provider error | **observed** | `source: context_maintenance`, "memory extraction failed: provider returned no tool call when one was required", reported as `NETWORK_ERROR` |

| Slow replies and connection errors after applying routes | **observed: cause found** | Each Apply re-saved the service's profile with its key; CODIE then marks the credential `untested` and reports `local_harness_ready: false` (`AI_PROVIDER_CREDENTIAL_UNTESTED`). In that state she was slow on both Ollama and Grok, and once switched back to the `cloud` backend by herself. The working state earlier in the day had the profile `valid` (tested after applying). Open27 now skips re-saving unchanged profiles and runs CODIE's test after a save |
| Thinking depth on `qwen3:14b` through Ollama 0.32 (direct requests from this PC) | **observed** | `low` and `high` don't reduce thinking (about 1,000 to 1,400 characters either way, 3 to 4 s); only `none` turns it off (2.2 s, 41 tokens). Forced tool call (`tool_choice: required`): 3.6 s with thinking, 0.5 s without, 4/4 tool calls either way. CODIE offers only low/medium/high for the OpenAI-compatible type |
| Context size | **observed: not the cause** | Ollama runs qwen3:14b with a 16,384-token context; CODIE's largest requests in the morning capture were about 9,000 tokens |

Still to run, with someone talking to CODIE (CR18 step 7):

| Check | Result | Notes |
|---|---|---|
| Spec re-downloaded from CODIE and compared with the saved copy | not yet run | The saved spec has 161 operations; the update post says 159 |
| Memory on its own local model, Language unchanged | not yet run | Does a Memory-only route work in the Speech Pipeline? Watch the relay for Memory requests (a forced tool call) going to the Memory model |
| Memory on CODE27's cloud | not yet run | Privacy shows partial and names Memory; no Memory requests in the relay |
| Thinking depth low vs high on `qwen3:14b` | not yet run | Is `reasoning_effort` in the request the relay sees, and does the reply's thinking size (`reasoning_chars`) change? |
| When a route or option change takes effect | not yet run | Mid-conversation, or from the next session |
| Apply and Put everything back with options set | not yet run | Routes, Memory and options identical to the backup afterwards |
