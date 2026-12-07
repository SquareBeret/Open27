# Changelog

All notable changes to Open27. Versions follow [semantic versioning](https://semver.org/); while the version starts with 0, the host interface may still change between minor versions.

## 0.2.0

### Local models that behave
- **Speakable replies** (one switch, on by default): Open27's relay takes emoji and markdown out of conversation replies on the way back to CODIE, so nothing is read out as "asterisk" and the voice never gets a reply without words. Memory updates and tool calls are never touched.
- **Repair response formats** (on by default): when a model answers a memory update in the wrong shape (a written `[]`, missing lists), Open27 puts it back in the form CODIE asked for, so the update saves. It never guesses content.
- **Thinking and sampling per job** for services reached through the relay: turn thinking off and set temperature, top_p, presence and frequency penalty separately for Language and Memory, saved with one Apply.
- **Clean up recent chat history** (Settings > Maintenance): a one-time check of the last 60 messages, about what CODIE sends the model each turn, for replies that keep teaching the model a bad habit (emoji or markdown, empty replies, near-identical repeats). Nothing is removed until you confirm, and Open27 keeps a copy of the removed text on this computer.

### Who does the thinking
- Memory is a job of its own (CODIE's memory and summary updates), with route options and the conversation mode shown, and a privacy summary that says where each job really goes.

### Working with your own app
- Cooperation hooks: a host app can send messages to CODIE's own agent, follow its status and the conversation state, speak through CODIE and read media status.
- Pair with your own app: Open27 asks, your app approves and issues the key Open27 uses. Keys are write-only.

### Settings and diagnostics
- A **Settings** tab for how Open27 behaves. Diagnostics is now Testing, Activity and Communications, with every recording switch in one place.
- **Communications**: a local journal of the traffic Open27 handles (host commands, device requests and events, relayed model requests, response checks). Metadata by default; message content only if you opt in.
- **Traffic capture**: the exact bytes of relayed requests and replies, read on a review page with one card per request. Off by default, kept on this computer, capped at 64 MB a day and 256 MB in all, removed after 7 days or with Delete captures.

### Changed
- Speakable replies used to be set per service; existing settings move to the one switch automatically.
- The setup page and docs refer to CODIE as "it".

### Confirmed on a real CODIE
- Language and Memory on `qwen3:14b` through Ollama on the same computer, via Open27's relay: thinking off held, replies spoken within a few seconds, memory updates saved with the repair. Traffic capture on, review and delete. See [HARDWARE_CHECKS.md](Documentation/HARDWARE_CHECKS.md), stages 7 and 8.

### Known limitations
- Removing chat history hasn't been exercised on a real CODIE yet (reading and checking it has). If CODIE refuses, the page says so and nothing is removed.
- On `qwen3:14b` CODIE's background summary takes about 15 s per turn; it runs while CODIE speaks.
- API keys for saved services are still kept in a settings file in your user profile; moving them to the system keychain is planned.
- Blend shapes, expressions, outfits and character switching are still not confirmed on hardware.

## 0.1.0 (first public release)

### Setup and service
- Local service (`open27 serve`) with a setup page: find CODIE on the network, pair with the code on its screen, choose who does the thinking, then an automatic check before finishing.
- Double-click launcher, desktop shortcut, start at login, restart and stop from the page, and updates picked up without a forced reload.
- The page opens on the dashboard once setup is finished, in any browser, and shows when CODIE stops answering and when it's back.
- Fonts are bundled: the setup page makes no requests outside this computer.

### Who does the thinking
- Route each of CODIE's four AI jobs (language, speech recognition, voice, vision) to CODE27's cloud or to a service you choose: a model server on your network (Ollama, LM Studio, llama.cpp), a cloud provider, or your own app.
- A relay inside Open27 lets CODIE reach a model server that only listens on this computer.
- Orchestrator: CODIE leads, or your app leads (with a lease that hands control back if the app goes quiet).
- Saved configurations, a privacy summary, health checks for the services CODIE depends on, optional automatic fallback, and "Put everything back" to restore CODIE's original settings exactly.

### Body mode
- Microphone capture and playback through CODIE, screen, brightness, images, character and outfit, lights and light patterns, animations, blend shapes and expressions, and suspending CODIE's own conversation.

### Testing and diagnostics
- Feature Test: a test for every documented feature, with a status per feature (works, didn't work, not tested, doesn't apply) and when it was last tested.
- Automatic checks, and an activity log kept across restarts (CODIE's AI service errors, health changes, routing changes, offline and back, test results).

### Confirmed on a real CODIE (firmware 261125204)
- Voice capture and playback, brightness, animation search and preview, suspending and restoring CODIE's own conversation, the light switch, light pattern preview and showing an image. See [HARDWARE_CHECKS.md](Documentation/HARDWARE_CHECKS.md).

### Known limitations
- API keys for saved services are stored in a settings file in your user profile; moving them to the system keychain is planned.
- Blend shapes, expressions, outfits and character switching are documented by CODE27 but not yet confirmed on hardware.
