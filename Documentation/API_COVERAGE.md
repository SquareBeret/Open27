# Vendor API coverage

What Open27 uses of the CODE27 Local Network API (spec 1.6.0), what it deliberately leaves alone, and what's still to be found out. Recorded for CR13, December 2026. Counts are per operation (method and path).

## Summary

| | Count |
|---|---|
| Operations in the vendor spec | 161, plus 4 WebSockets |
| Operations Open27 calls | 60 |
| WebSockets Open27 uses | 1 (events) |
| Host commands offered to apps | 28 |

Open27 is the bridge between host apps and CODIE, not a replacement for CODIE's own settings app. An operation is wrapped when a host app (an AI or tool driving or working with CODIE) needs it, not because a person might want to click it.

## Used

| Family | Used / total | What for |
|---|---|---|
| Pairing and ping (`auth`) | 5 / 5 | Pairing, signing, online checks |
| AI providers and routing (`ai`) | 12 / 18 | Setup: services, per-job routes (Memory and route options included), backend switch, provider errors. Not offered to apps. |
| Prompt settings (read only) | 2 / 8 | `GET system-prompt` and `GET prompt-settings`, shown on the setup page and through `GET /v1/devices/{id}/prompt-settings`; never written |
| Character and model | 8 / 16 | Character list and switch, outfit, model controls, animation and expression previews |
| Slot | 2 / 2 | Current character |
| Native turns (`chat`) | 3 / 10 | `agent.message`, `agent.status`, `agent.cancel` |
| Conversation state | 1 / 1 | `conversation.state` |
| Standalone speech (`tts`) | 3 / 3 | `voice.say`, `voice.say.status`, `voice.say.cancel` |
| Screen and device | 5 / 6 | Screen power, brightness, device state |
| Lights | 7 / 12 | Master switch, apply, preview, stop |
| Media sessions | 6 / 6 | `voice.play`, `screen.image`, `media.status`, `media.cancel` |
| Proactive | 2 / 2 | Suspend and restore CODIE's own greetings and reactions |
| Recording (`voice_clone/device_record`) | 3 / 8 | `voice.capture` (push-to-talk, 30 s cap) |
| System | 1 / 1 | Capability report |
| Events WebSocket | 1 / 1 | Device events, passed on through Open27's own events |

## Follow-ups (not built)

**Coop: lending tools to CODIE.** CODIE has a native external-tools system: `tool-integrations` (4 operations) registers up to 16 tools (protocol v1), and CODIE calls them over the executor WebSocket (`/v1/ws/tool-integrations/{id}/executor`), expecting `succeeded`, `failed` or `needs_clarification`. It isn't MCP. Open27 would hold the WebSocket and pass calls to the host app. Still open: how the host app receives calls (plain HTTP, or MCP to let any MCP tool server lend tools), schemas, effects and permissions, async results, cancellation. Registered tools are frozen into each new conversation session.

**Data hooks: chat images, memory, history.** For a host app that wants CODIE to keep little of its own memory, and for a "what has CODIE photographed" audit: `resources/user/chat-images`, memory cards (4), chat history (6), diary (4). They read and delete the owner's data, so each needs a deliberate permission design first.

**Prompt and persona settings** (`system-prompt`, `prompt-settings`, `about-me`, `ai-language`: 6 left; the two reads are used, CR18). Writing them is relevant only if a host app should reshape CODIE's own persona. Today a host app that wants to be CODIE's brain does it by taking CODIE's language job through routing instead.

**Streaming turns.** The turn-audio WebSocket (`/v1/ws/chat/turns/{id}/audio`) and `input/complete` would let an app stream speech into a turn or receive CODIE's reply as audio. Not needed yet.

## How Open27 maps CODIE's AI routes (CR18)

CODIE stores one route per native capability. Open27 shows five jobs in the Speech Pipeline (`chained`): Language (`llm`), Hearing (`asr`), Voice (`tts`), Vision (`vlm`) and Memory, which is the native Maintenance Model (`pipeline_llm`; `realtime_llm` or `live_llm` in the other modes). Memory's `target_type: conversation` is "same as the language model". The Reasoning Model (`live_backend`) and the other modes' routes are read and kept in backups, but shown read-only: Open27 writes routes only in the Speech Pipeline. Route `options_json` (thinking depth, reply length, speed, web search) is offered only where the catalog's `route_options` list it for the provider, job and format, and Open27 always sends it explicitly.

Spec provenance: the saved spec (2026-11-26) lists 161 operations; the 1.6.0 update post says 159. Re-download from CODIE (Lab, API documentation) and compare before relying on the difference (HARDWARE_CHECKS, stage 5).

## Facts to establish on hardware

- **What CODIE sends to the brain.** Capture one language request through the relay: system prompt, memory, history, tool list, images. This decides how a host app should handle CODIE's context when it takes CODIE's language job, and whether CODIE offers its device tools through function calling.
- **Camera use.** CODIE comments on the room and on people, so it photographs during conversation, and those pictures go to the vision job. The spec also lists `realtime_conversation` and `live_conversation` capabilities, which may stream video. Confirm which happens and when.
- **Chat images.** Can the folder be listed, or only fetched by ID? This decides whether an audit is possible.
- **Background connections.** With every job local and the device's internet blocked: does conversation still work, and what does CODIE try to reach? Pairing requires a signed-in device (`DEVICE_NOT_LOGGED_IN`), so the account can't be avoided.
- **The new CR13 commands:** state transitions, cancel, `voice.say`, spoken replies, retention.

## Left to CODIE's own app

| Family | Operations |
|---|---|
| Music, Bluetooth, dance mode | 17 |
| Alarms and memos | 11 |
| Outfit and model upload/export (`cloth`) | 11 |
| Render presets | 9 |
| Voice cloning and voice preview | 7 |
| Light project editing (create, edit, delete, compile, read one) | 5 |
| Character settings, model loading state, outfit thumbnail | 4 |
| Character reset | 4 |
| Portraits and thumbnails | 3 |
| Sound effects, music/character mode switch, voice groups | 3 |
| Queued spoken result (`agent/results`; saved to chat history, so `voice.say` is used instead) | 1 |

Together with the 60 used and the 26 follow-ups (4 tool integrations, 1 chat images, 4 memory, 6 history, 4 diary, 6 prompt settings, 1 input completion), that accounts for all 161.

Any of these can be wrapped later if a host app needs to drive it (for example, dancing when music starts). That is a request to make when the need appears, not a gap to fill now.

## Not available in the API

- Switching off CODIE's own listening or wake word. A host app that orchestrates can't stop CODIE answering when spoken to directly.
- A live microphone feed (only the 30-second recorder).
- Camera frames for a client.
- Base rotation or motor control.
- Recognising who is speaking. CODIE is single-user: every turn is the owner's.
