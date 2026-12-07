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

| Slow replies and connection errors after applying routes | **observed: cause found** | Each Apply re-saved the service's profile with its key; CODIE then marks the credential `untested` and reports `local_harness_ready: false` (`AI_PROVIDER_CREDENTIAL_UNTESTED`). In that state it was slow on both Ollama and Grok, and once switched back to the `cloud` backend by itself. The working state earlier in the day had the profile `valid` (tested after applying). Open27 now skips re-saving unchanged profiles and runs CODIE's test after a save |
| Thinking depth on `qwen3:14b` through Ollama 0.32 (direct requests from this PC) | **observed** | `low` and `high` don't reduce thinking (about 1,000 to 1,400 characters either way, 3 to 4 s); only `none` turns it off (2.2 s, 41 tokens). Forced tool call (`tool_choice: required`): 3.6 s with thinking, 0.5 s without, 4/4 tool calls either way. CODIE offers only low/medium/high for the OpenAI-compatible type |
| Context size | **observed: not the cause** | Ollama runs qwen3:14b with a 16,384-token context; CODIE's largest requests in the morning capture were about 9,000 tokens |

CR18 step 7, run 2026-12-05 through Open27's API with typed turns (`agent.message`, silent, retention `full`):

| Check | Result | Notes |
|---|---|---|
| Options set and read back | **pass** | Language on the relayed Ollama with thinking depth `low` and reply limit 800: CODIE stores `options_json` `{"max_output_tokens":800,"reasoning_effort":"low"}` and status reads it back |
| Options reach the model | **pass** | The relay sees `reasoning_effort: low` and `max_tokens: 800` (CODIE sends the reply limit as `max_tokens`). At CODIE's default it sends no reply limit at all |
| Thinking depth `low` on `qwen3:14b` | **observed: not followed** | Replies still thought first (946 and 1,343 characters of thinking). Status shows set and sent, with the thinking it observed, and claims no effect |
| Memory on CODE27's cloud | **pass** | `pipeline_llm` `company_cloud`; privacy `partial` with Memory `code27`; only the conversation request went through the relay |
| Memory "same as the language model" | **pass** | `pipeline_llm` `conversation`; Memory requests (forced tool call) come through the relay with Language's model and options; privacy lists Memory as local |
| Memory with a reply limit | **observed** | Memory inherits Language's options: with 800 tokens, qwen spent the whole budget thinking (`finish_reason: length`, 2,459 characters of thinking, no tool call), so the memory update failed. Don't set a low reply limit while thinking is on |
| When a change takes effect | **observed** | From the next turn: the typed turn sent right after Apply used the new route and options |
| Apply and Put everything back with options set | **pass** | Afterwards backend `cloud`, `chained`, every route and `options_json` identical to the state read before the test, Open27's profile removed (none left), CODIE in charge. The backup file is deleted after a successful restore |
| Thinking off (Open27 tweak) | **observed** | Every request reached Ollama with `reasoning_effort: none`; replies in 0.6 to 2.6 s. Without thinking, qwen copies its own earlier lines much more (see stage 6) |
| Spec re-downloaded and compared with the saved copy | not run | The saved spec has 161 operations; the update post says 159 |
| Memory on its own separate local model | not run | Covered in part: Memory routes to the cloud or with Language as expected |

## Stage 6: Why CODIE goes silent and repeats itself on qwen3:14b (diagnosis for CR23)

Captured 2026-12-05 with full request and reply copies, Ollama's server log and CODIE's own turn errors.

| Check | Result | Notes |
|---|---|---|
| Silent turns | **cause found** | `agent.message` error: `PROVIDER_ERROR … streaming tts requires speakable text`. qwen ends replies with emoji after the last sentence; CODIE streams the reply to CODE27's voice in pieces, a piece with only emoji is refused and the whole turn fails (state `Error` about 2.5 s after the reply arrives). The same text spoken in one piece with `voice.say` plays fine, so it depends on how the stream is split. Grok never ended replies with emoji |
| Emoji and markdown in replies | **observed** | 0 of 114 replies on Dec 4 had emoji; 16 of 16 in the last hour on Dec 5, spread through the history. Markdown (`*Ember Sweep*`) is read aloud as "asterisk" |
| Gestures | **not the cause** | The body-language request (`animation_select_action_tags`, tool not forced) sometimes comes back empty; turns spoke and failed either way, and CODIE starts talking before gestures arrive |
| Memory extraction | **cause found** | The tool requires `creates`, `updates` and `deletes` (strict schema, forced call). qwen sends only `creates`; CODIE rejects it (`"updates" is required and must not be null`). 3 of 3 failed. The dialogue-state and summary update was valid 3 of 3. No emoji involved |
| Repetition | **observed** | CODIE sends no sampling settings; Ollama's log shows temperature 1.0, top_p 1.0, repeat_penalty 1, presence_penalty 0. Two different questions got the same 41-token reply word for word. The dialogue state and summary were stuck at 3:13 pm and fed the same topics every turn; "Ember Sweep" is the light pattern's name (`light:template:normal-ember-sweep`) in the device state CODIE adds to each request |
| Prompt size and truncation | **observed: no truncation** | Conversation prompt 7,376 tokens (54 messages: 12 system sections, 20 exchanges of history, observations, the new words) in a 16,384-token context; Ollama reports `truncated = 0` |
| Ollama's prompt template | **observed** | System messages are placed in one block at the top, so CODIE's last-minute observations (placed just before the user's words) move ahead of the history |
| Same problem on v0.1.0 | **observed** | Rolled back to v0.1.0 (end of CR12): the same slow replies and drops, so CR13 to CR18 did not cause it |
| Sampling settings Ollama 0.32 honours | **observed** | Two marked requests, read from the sampler line in Ollama's log. OpenAI route (`/v1/chat/completions`, the one CODIE uses): `temperature`, `top_p`, `presence_penalty` and `frequency_penalty` are applied; `top_k` and `repeat_penalty` are ignored (log showed the model's top_k 20 and repeat_penalty 1.000). Ollama's own route (`/api/chat` with `options`) applies all six. CR23 offers only the four the OpenAI route honours |
| Strict tool schemas | **observed: not enforced** | Ollama passed qwen's memory-actions call that left out required fields, so CODIE received a call its schema rejects. Only a repair on the way back (CR23) fills them |

## Stage 7: Speakable, steady replies on qwen3:14b (CR23)

Live check 2026-12-05 against Ollama 0.32 on this computer, through a relay of its own (not CODIE yet).

| Check | Result | Notes |
|---|---|---|
| Speakable replies | **pass** | Streamed conversation reply with emoji and `*emphasis*` (the system prompt asked for them): 10 characters removed, CODIE would receive two plain sentences. Comms record `phase: cleanup`, `removed_chars: 10` |
| Language settings sent | **pass** | Conversation request carried `reasoning_effort: none`, temperature 0.7, top_p 0.8, presence_penalty 1.5 (`sampling_set: true` in the record) |
| Memory settings kept apart | **pass** | Memory request (CODIE's real memory-actions schema, forced tool) carried only Memory's temperature 0.3: no thinking override, no Language sampling |
| Memory repair | **pass** | qwen sent only `creates` again; the adapter filled `updates` and `deletes` with `[]` (`missing_fields_filled`), so CODIE would accept the update |
| With CODIE | **pass** | 2026-12-06, Capri with Language and Memory both on qwen3:14b through the relay; owner satisfied. Details below |

**With CODIE (2026-12-06).** Traffic recorded byte for byte at the relay (temporary diagnostic recorder, replaced by CR24) and CODIE's conversation state polled alongside.

| Check | Result | Notes |
|---|---|---|
| Thinking off holds | **pass** | Every conversation and memory request carried `reasoning_effort: none` |
| Reply time | **pass** | Each turn is four requests in a row on one connection: conversation about 2.2 s to first byte and 3 s complete; gesture choice about 1.2 s; the background summary about 15.5 s (about 1000 tokens), which runs while it speaks and isn't noticed; memory actions about 1.5 s |
| Spoken replies | **pass** | Replies spoken within a few seconds. The remaining turn errors started at speech onset and match CODIE's `DEVICE_INTERRUPTED` with reason `vad_start` (it heard a noise and gave up the reply); CODIE recovered each time |
| Memory updates | **pass** | The repair turned qwen's written `[]` into "no changes" in 6 of 12 memory replies (`empty_memory_actions`); no memory errors after that |
| Open27 unchanged otherwise | **pass** | Apart from speakable cleanup, the replies CODIE received were byte-identical to Ollama's |
| Cloud baseline | **pass** | Same conversation on Grok (direct, not relayed): no errors |
| Sampling values | **fixed** | Not sent during the check: the setup page saved sampling values only with a separate button, and its buttons closed the menu. Fixed in CR23: one Apply per job menu saves them with the route; the next request's values show under "On CODIE now" |
| Open item | not reproduced | One memory request at 09:49 was held about 30 s (the repair's wait limit) before the conversation that followed failed. Not seen again; suspected overlapping connections. Watch for it with CR24's capture |
| Old history | note | Replies saved before the cleanup kept teaching the model emoji until they left the history; CR25 adds a one-time clean-up of recent chat history |

## Stage 8: Traffic capture and chat-history clean-up (CR24, CR25)

Checked 2026-12-06 with CODIE on `qwen3:14b` through Open27's relay.

| Check | Result | Notes |
|---|---|---|
| Traffic capture on | **pass** | Every relayed request recorded from the next connection on; 14 requests in a few turns, all complete |
| Review page | **pass** | One card per request. Each turn is several requests on one connection: conversation 1–4 s, memory changes 0.5–3 s, diary update about 3 s, background update 14–15 s |
| What the review showed | **observed** | qwen sent an empty reply (no text, no tool call) to a diary update; CODIE then re-ran the same three memory requests about a minute later and the diary update worked. Open27 can't repair an empty reply |
| Delete captures, switch off | **pass** | Capture files removed; nothing written afterwards |
| 30 s hold from stage 7 | not seen | No held reply in the capture or in the CR23 recording when read per request |
| Clean-up: read and check | **pass** | Pairing credentials read the chat history (slot 5, 685 records). Checking the last 200 flagged 15 older replies (markdown, emoji, repeats); the last 63, about what CODIE sends, were clean |
| Clean-up: remove | not yet checked | Deleting records with pairing credentials hasn't been tried on hardware |
