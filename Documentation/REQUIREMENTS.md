# Requirements

The baseline Open27 is built against. Each requirement lists where it came from and which roadmap CR delivers it (see [ROADMAP.md](ROADMAP.md)).

Sources:
- **Host plan:** the original device-integration plan of the first host project, generalized so it doesn't depend on that host.
- **Research:** the vendor's Local Network API documentation and observed device behaviour (see [HARDWARE_CHECKS.md](HARDWARE_CHECKS.md)).
- **Setup:** the goal of making Open27 usable without writing code.

## Requirements

| ID | Requirement | Source | CR |
|---|---|---|---|
| R1 | **Paired LAN transport.** Pair using the six-digit code shown on the device; sign every request (LocalHMAC); keep and send the session ID; ping as a sign of life. Secrets live outside the repository and are redacted from logs. A revoked pairing fails clearly. | Host plan | CR1 |
| R2 | **Push-to-talk capture** from the device microphone. 30-second cap; the WAV is delivered once. A lost stop response counts as a failed capture, never a replayed recording. | Host plan | CR3 |
| R3 | **Playback of host audio** through media sessions, reporting accepted, completed, cancelled, failed and unknown separately; safe cancel. | Host plan | CR3 |
| R4 | **Avatar control:** slot switch with loading confirmation, outfit apply, and probes for animation preview, morph preview and expression test, alone and alongside audio. A capability is advertised only once verified. | Host plan | CR3 |
| R5 | **Failure handling:** device offline or busy, timeouts, revoked pairing. Writes are never retried automatically. | Host plan | CR1 |
| R6 | **Correlation:** every command accepts a caller correlation ID and returns it with its result. | Host plan | CR1 |
| R7 | **Offline operation:** body mode works with the device's internet access blocked (to verify on hardware). | Host plan | CR3 |
| R8 | **Proactive control:** suspend the device's own proactive conversation while a host is in charge, and restore it exactly afterwards. | Host plan | CR3 |
| R9 | **Provider mode:** an OpenAI-compatible bridge (chat completions, audio transcriptions, audio speech) forwarding to host backends, plus configuring and restoring the device's `local_harness` setup. | Research | CR6 |
| R10 | **Events:** subscribe to `/v1/ws/events`, resubscribe after reconnecting, and recover state over HTTP before delivering new events. | Research | CR1 |
| R11 | **Lights and screen** as directly usable expression outputs. | Research | CR3 |
| R12 | **Capability report:** each feature is verified, documented-untested or unsupported, merged with the device's own capabilities. | Research | CR3 |
| R13 | **Host contract:** a host-neutral sense and act interface. Events and state go out; commands with correlation IDs and observed results come back. No host-specific concepts. | Host plan | CR1 (spec), CR5 (implementation) |
| R14 | **Two ways to run:** as a library in-process, and as a local service (`open27 serve`). | Setup | CR5 |
| R15 | **Setup without code:** a command-line tool and a guided browser setup page. | Setup | CR5 |
| R16 | **Simulated device** so development and CI run without hardware. | Setup | CR1 |

## Out of scope (host side)

Asset enrolment, permissions and per-user or per-persona access, action metadata such as severity or cost, deciding what to say or do, and memory all belong to the host application, not to Open27.

## How the original host plan maps

| Host plan item | Open27 requirement | Notes |
|---|---|---|
| Implement paired LAN transport (pairing code, spec-defined signing, secrets outside asset metadata, redacted diagnostics, ping, failure when pairing revoked) | R1, R5 | Storing secrets as references in the host's own asset registry is host-side |
| Voice round trip: push-to-talk capture, host speech-to-text, host text-to-speech playback with terminal status, safe cancel | R2, R3, R6 | Running speech-to-text and text-to-speech is host-side; Open27 moves the audio |
| Disable device proactive conversation in host-controlled mode | R8 | |
| Avoid the vendor's chat, hosted transcription, text-to-speech and voice cloning in this path | R2, R3, R7 | Body mode uses recording and media sessions only |
| Preserve the originating device and correlation through transcription and ingress | R6 | Routing into the host's ingress is host-side |
| Report completed, cancelled, failed and unknown playback separately from accepted submission; partial delivery only with device evidence | R3 | |
| Avatar: slot switch with loading confirmation, outfit apply, animation and expression probes alone and with audio, lip-sync observation; advertise only if repeatable | R4, R12 | |
| Validation: offline turn with WAN blocked | R7 | Hardware check in CR3 |
| Validation: revoked pairing, offline or busy, capture timeout, playback cancel, retry; credentials and audio out of logs; existing host assignments unaffected when disabled | R1, R2, R3, R5 | The last item is host-side |
| Validation: avatar check (character load, outfit, animation and expression during playback, mouth movement) | R4, R12 | Hardware check in CR3 |
| Validation: origin context (mic turn keeps its source; playback correlates and distinguishes delivery states) | R3, R6 | |

## Open hardware questions

Questions raised while reading the API documentation, with the requirement each affects:

| Question | Affects |
|---|---|
| 1. Does `local_harness` work with internet blocked, and are outbound connections attempted? | R7, R9 |
| 2. Does animation preview play during normal running and during media audio? | R4 |
| 3. Does morph preview hold, or does device animation override it? | R4 |
| 4. Is expression `test` usable outside the editor? | R4 |
| 5. Does the mouth animate during media-session audio? | R3, R4 |
| 6. What reaches the provider endpoint, and can device memory updates be turned off? | R9 |
| 7. Is there any motor or rotation control? | R4 |
| 8. How do the 30-second cap and lost stop responses behave? | R2 |

Transport details the spec leaves open, to confirm in CR1's hardware step: the payload-mode tokens, the WebSocket signing query-parameter names, the default HTTP port, and the mDNS service type. Open27 keeps these configurable (`SigningProfile`, client settings) until they're confirmed.
