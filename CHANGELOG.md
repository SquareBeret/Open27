# Changelog

All notable changes to Open27. Versions follow [semantic versioning](https://semver.org/); while the version starts with 0, the host interface may still change between minor versions.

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
