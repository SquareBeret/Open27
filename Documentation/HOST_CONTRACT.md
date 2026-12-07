# Host contract (v1, draft)

The interface a **host**, meaning the application that does the thinking, uses to work with a device through Open27. It's the same whether Open27 is imported as a Python library or reached through the local service (`open27 serve`, stage 3).

The contract is deliberately host-neutral. It has no notion of users' personas, memory, prompts, permissions or decision-making; those belong to the host. Open27 reports what happened; the host decides what it means.

## Concepts

- **Device:** a paired CODE27 unit, identified by its `device_id`.
- **Sense:** information flowing *out* of Open27: events, state, the capability report.
- **Act:** commands flowing *in*: record, play, show, set, preview. Each one returns an observed result.
- **Orchestrator** (the API calls it `in_charge`): `app` (stored mode `body`: the host drives listening, speech and expressions; the device's proactive triggers are suspended) or `codie` (stored mode `provider`: the device runs its own conversation and uses the services chosen for each job). The device has no switch for its own listening, so in `app` mode it can still answer when spoken to directly, using whatever each job is routed to.
- **Job:** one of the device's four AI capabilities: `llm` (language model), `asr` (speech recognition), `tts` (voice), `vlm` (vision). Each job runs in CODE27's cloud or on a saved service.
- **Service:** a model server, AI service or the host's own OpenAI-compatible app, saved by Open27 on this computer.

## Commands and results

Every command accepts an optional `correlation_id`. If the caller omits it, Open27 generates one. The same ID comes back on the result and on any events the command causes.

```json
{ "device_id": "abc", "command": "voice.play", "correlation_id": "op-42", "params": { "audio": "…" } }
```

```json
{
  "correlation_id": "op-42",
  "state": "completed",
  "data": { },
  "error": null
}
```

`state` is one of:

| State | Meaning |
|---|---|
| `accepted` | The device took the command (HTTP 202 or a queued 200). It has **not** necessarily happened yet. |
| `completed` | Open27 observed the command finish (for example, playback reached its end). |
| `cancelled` | The command was cancelled before finishing. |
| `failed` | The device or Open27 reported a failure; see `error`. |
| `unknown` | Open27 lost track of the outcome (for example, the media session vanished without a final state). Treat it as not done. |

`error`, when present:

```json
{ "code": "DEVICE_BUSY", "kind": "busy", "message": "…", "retryable": false }
```

`kind` is Open27's stable category: `offline`, `busy`, `timeout`, `unauthorized`, `signature`, `clock_skew`, `model_changed`, `conflict`, `unsupported`, `invalid`, `not_ready` or `device`. `code` is the device's own error code when it gave one. `message` is diagnostic text only, so don't match on it.

**Rules**
- Open27 never retries a write automatically. A failed or `unknown` write is reported, and the host decides whether to try again.
- Reads may be retried once on a network error.
- A result is never `completed` unless completion was observed.

## Events

```json
{
  "device_id": "abc",
  "source": "device",
  "topic": "chat_turn",
  "data": { },
  "correlation_id": null,
  "at_ms": 1764300000000
}
```

- `source: "device"` events come from the device's events WebSocket (`chat_turn`, `chat_history`, `character_model`, `bluetooth_state`, `music_*`). Their `data` is passed through as the device sent it.
- `source: "open27"` events report Open27's own view:

| Topic | When |
|---|---|
| `connection.ready` | Connected and subscribed |
| `connection.lost` | The events connection dropped |
| `connection.recovered` | Reconnected, resubscribed and state recovered. Sent **before** any new device events. |
| `pairing.revoked` | The device rejected the stored credentials |
| `command.result` | A command reached `completed`, `cancelled`, `failed` or `unknown` after first being `accepted` |
| `provider.applied` / `provider.restored` | Job routing was applied, or the original AI settings were put back (`data` is the routing status) |
| `provider.backend` | CODIE's backend stopped (or started again) using the services jobs are routed to: `data` has `backend`, `services_ignored` and `jobs`. Published by the health watch when it changes |
| `in_charge.changed` | The orchestrator changed (`data.in_charge` is `codie` or `app`; `data.reason` is `user`, or `app_timeout` when an app's lease ran out) |
| `route.health` | A job routed to a service changed health (`data.job`, `data.state`: `ok`, `checking`, `unreachable`, `error` or `fell_back`, `data.detail`) |

## Capability report

```json
{
  "device_id": "abc",
  "api_version": "1.6.0",
  "capabilities": [
    { "id": "voice.capture", "category": "voice", "status": "verified", "device_supported": true, "notes": "" },
    { "id": "body.animation_preview", "category": "expression", "status": "documented_untested", "device_supported": true, "notes": "editor-style call" },
    { "id": "body.rotate", "category": "movement", "status": "unsupported", "device_supported": false, "notes": "no documented endpoint" }
  ]
}
```

- `status`: `verified` (checked on real hardware for this API version), `documented_untested` (in the spec, not yet checked) or `unsupported`.
- `category`: `voice`, `expression`, `movement`, `screen` or `system`.
- Hosts should offer only `verified` capabilities to end users unless they explicitly opt in.

## Library and service

| | Library | Service (stage 3) |
|---|---|---|
| Commands | `await device.<command>(…, correlation_id=…)` returning a result object | `POST /v1/devices/{device_id}/commands` |
| Events | `async for event in device.events()` | WebSocket `/v1/events` |
| Capabilities | `await device.capabilities()` | `GET /v1/devices/{device_id}/capabilities` |
| Your own AI model: status | `await device.provider.status()` | `GET /v1/devices/{device_id}/provider` |
| Providers the device supports | `await device.provider.catalog()` | `GET /v1/devices/{device_id}/provider/catalog` (plus `this_computer`, the address to use instead of localhost) |
| Save a profile and test it from the device | `save_profile(…)` then `test_profile(id)` | `POST /v1/devices/{device_id}/provider/profile` |
| Route capabilities to it (default: `llm` only) | `await device.provider.apply(profile_id, model, capabilities=…)` | `POST /v1/devices/{device_id}/provider/apply` |
| Put everything back | `await device.provider.restore()` | `POST /v1/devices/{device_id}/provider/restore` (the service also hands control back to CODIE if an app was in charge, `in_charge.changed` reason `restore`, and returns the routing status) |
| Saved services | `ServiceStore().list()`, `create(…)`, `update(…)`, `delete(id)` | `GET`/`POST /v1/services`, `PUT`/`DELETE /v1/services/{service_id}` |
| Test a service from the device | `await device.provider.test_service(service_id, store)` | `POST /v1/devices/{device_id}/services/{service_id}/test` |
| Where each job runs, with privacy | `await device.provider.status(store)` | `GET /v1/devices/{device_id}/routing` (plus `in_charge`, `proactive_suspended`) |
| Route jobs to services | `await device.provider.apply_routes(routes, store)` | `POST /v1/devices/{device_id}/routing` with `{"routes": {...}}` |
| CODIE's global system prompt and prompt sections (read-only) | `await device.provider.prompt_settings()` | `GET /v1/devices/{device_id}/prompt-settings` |
| Orchestrator | `device.proactive.suspend()` / `restore()` plus the stored mode | `PUT /v1/devices/{device_id}/in-charge` with `{"who": "codie" or "app"}` |
| Lead with a lease (handed back if the app goes quiet) | `async with HostLease(url, token, device_id, lease_s=30): …` | `PUT /v1/devices/{device_id}/in-charge` with `{"who": "app", "lease_s": 30}`, then `POST …/in-charge/heartbeat` |
| Health of the jobs routed to services | `await service.watcher.check(device_id)` | `GET /v1/devices/{device_id}/health` (checks now); also `health` in routing status |
| Automatic fallback to CODE27's cloud (off by default) | `Settings().auto_fallback = True` | `PUT /v1/settings` with `{"auto_fallback": true}` |
| Saved configurations (routing per job plus the orchestrator, kept on this computer) | `ServiceStore().configurations()`, `save_configuration(name, routes, orchestrator)`, `delete_configuration(id)` | `GET`/`POST /v1/configurations`, `DELETE /v1/configurations/{id}` |
| Does the device answer now | `await device.online()` | `GET /v1/devices/{device_id}/online` (also `online` per device in `GET /v1/devices`) |
| Quick checks (see below) | `await run_check(device, name, params)` | `POST /v1/devices/{device_id}/checks/{name}`, optional body `{"params": {...}}`; the reply adds `confirms` (capabilities it tries out) and `auto` |
| Choices for a check's parameters | `await check_options(device, name, params)` | `GET /v1/devices/{device_id}/checks/{name}/options` (`?context=` for animations in one context): `{"options": [{"value", "label"}], "default"}`, plus `applies: false` and `reason` when it can't run on the current character |
| Setup finished (the setup page then opens on its dashboard) | `Settings().setup_finished(id)`, `set_setup_finished(id, finished)` | `setup_finished` per device in `GET /v1/devices`; `PUT /v1/devices/{device_id}/setup` with `{"finished": true or false}`; cleared on unpair |
| Activity log (kept by the service across restarts, newest first, about the last 500 entries; never keys or media) | `service.activity.query(...)` | `GET /v1/log` with optional `device_id`, `level` (`info`, `warning`, `problem`: that level and above), `since` (entry id) and `limit`; also returns `interval_s` |
| How often new log information is picked up (CODIE's error record; the health checks keep their own 30 s) | `Settings().log_interval_s = 30` | `PUT /v1/settings` with `{"log_interval_s": n}`, whole seconds, at least 1 |
| Speakable replies, one switch for all of Open27 (on by default; relayed services only) | `Settings().speakable_replies = False` | `PUT /v1/settings` with `{"speakable_replies": false}` |
| Repair response formats (on by default) | `Settings().repair_responses = False` | `PUT /v1/settings` with `{"repair_responses": false}`; `PUT /v1/comms` `{"repair": ...}` still works |
| Read Open27's settings | `Settings()` properties | `GET /v1/settings`: `mode`, `auto_fallback`, `log_interval_s`, `speakable_replies`, `repair_responses` (also in `GET /v1/service`) |
| Show an image or video | `await device.media.show_image(data, layout=...)` | `screen.image` command with optional `layout` (`x_percent`, `y_percent`, `width_percent`, `height_percent`, `fit`: contain, cover or stretch). CODIE refuses images and video without one; Open27 sends full screen, `contain`, when none is given |
| CODIE's latest AI service error | `await device.provider.latest_error()` | `GET /v1/devices/{device_id}/provider/latest-error` (`{"error": null}` when none; CODIE keeps it after later successes, so check `occurred_at_ms`) |
| Auth | n/a (in process) | Local token; localhost-only by default |

The semantics are identical; the service is a thin layer over the library.

**Checks.** Each puts back what it changed, except `character`. Parameters in brackets.

| Check | Does | Confirms |
|---|---|---|
| `tone` | Short tone through the speaker | `voice.playback` |
| `roundtrip` | Record 3 s, play it back | `voice.capture`, `voice.playback` |
| `proactive` | Suspend CODIE's own conversation, check, restore exactly (self-verifying) | `system.proactive_control` |
| `screen` | Screen off 2 s, then on | `screen.power` |
| `dim` | Brightness down (or up) 2 s, then back | `screen.brightness` |
| `image` | Open27 test card for 5 s | `screen.image` |
| `character` [`slot`] | Switch character and wait for it to load; one-way | `character.switch` |
| `outfit` [`cloth`] | Another outfit for 4 s, then the original | `character.outfit` |
| `lights` | All three light switches off 3 s (`normalEnabled` overrides `enabled`), checked by read-back, then restored | `lights.switch` |
| `light_pattern` [`project`] | Preview a saved project, or `open27` (an unsaved solid-green draft), for 5 s, then stop | `lights.projects` |
| `animate` [`animation_id`, `context`] | Play the chosen animation, or the shortest distinctive one | `animation.find`, `animation.preview` |
| `preference` | Tag one animation, check it reads back, restore its tags (self-verifying) | `animation.preferences` |
| `morph` [`morph`: index] | Blend shape fully on 2 s, then reset | `morph.preview` |
| `expression` [`channel`] | Hold an expression channel 3 s | `expression.test` |
| `brightness`, `library` | Read-only: used by the setup page's automatic Check step | none |

Self-verifying checks (`auto: true`) record their result as the answer for the capabilities they confirm. For the others, the host asks the user and posts to `confirmations`.

**Apps should use the service.** An app such as a companion or assistant that drives CODIE should run Open27 as its background service and talk to it through a thin client (HTTP plus the event stream), not load the library into its own process. Some things must keep running when the app stops, crashes or restarts: relays to local models, the health checks, and handing control back to CODIE when the app's lease runs out. One service also means one owner of the device connection, shared by the setup page, the command line and the app. Use the library for scripts and tests.

### When something CODIE depends on stops answering

Every 30 seconds the service checks each job routed to a saved service: from this computer it checks that the service answers (for a relayed service, that the relay runs and the server behind it answers), and it reads CODIE's own error record (`provider-errors/latest`). CODIE keeps that record after later successes and its clock may differ from this computer's, so only a record that changed since the previous check counts. A job is `unreachable` after two misses in a row (one is treated as a blip) and `error` when CODIE reported a new failure for that job's profile. Changes are published as `route.health`.

Nothing moves to CODE27's cloud by itself unless `auto_fallback` is on. Otherwise the setup page offers a one-click switch, which is an ordinary routing change (`{"routes": {"llm": {"target": "cloud"}}}`). With `auto_fallback` on, an unreachable job is moved to the cloud, recorded in routing status `fallbacks` and announced with `route.health` (`fell_back`). What CODIE itself does when a routed service disappears mid-conversation is recorded in `HARDWARE_CHECKS.md` once tested.

**Leases.** An app that takes charge with `lease_s` (10 to 3600 seconds) must call the heartbeat before the lease runs out (the `HostLease` helper beats every third of the lease). If it doesn't, the service hands control back to CODIE (CODIE's own behaviour switched back on), publishes `in_charge.changed` with reason `app_timeout`, and routing status shows `handback`. Taking charge without `lease_s` (as the setup page's toggle does, since it's a person's choice) never expires.

### Running the service: health, restart, stop and updates

| | Service | Command line |
|---|---|---|
| Is it running, and on which code | `GET /v1/health` (no token): `version`, `contract`, `pid`, `build` (the code this process started with), `build_on_disk` and `update_ready` (they differ: Open27 was updated since it started) | |
| Restart (same port and LAN setting) | `POST /v1/restart`, replies `{"restarting": true, "pid": …}`; the process stops, then starts a fresh copy once the port is free | `open27 restart` |
| Stop | `POST /v1/shutdown` | `open27 stop` |

`build` is a short fingerprint of the package's file names, sizes and modification times, not a release number. Wait for a restart by polling `/v1/health` until `pid` changes. `GET /v1/service` adds `can_restart` and `can_stop` (false when the service is embedded, as in tests). The double-click launcher restarts a running service whose `build` doesn't match the installed code (or that doesn't report one) before it opens the page. The setup page has Restart and Stop in its header menu and shows a banner when `update_ready` is true. None of these touch the device's settings, backups or pairing.

### Your own AI model

The device routes each job (`llm`, `vlm`, `asr`, `tts`, plus `memory`, below) to CODE27's cloud or to a provider profile stored on the device. Open27 backs up the backend, architecture, every native route (options included) and the profile list before its first change and restores them exactly. Memory set to "same as the language model" follows Language wherever it goes, an app included. Status reports `uses_code27_cloud`, the jobs whose effective target is CODE27's cloud, so hosts can say so plainly.

**Conversation mode.** CODIE has three conversation architectures: `chained` (Speech Pipeline), `realtime` (Unified speech model) and `live` (Speech model + reasoning backend). Routing status reports `architecture`, `architecture_name`, `editable` and `native_routes` (every route CODIE stores). Open27 changes routes only in the Speech Pipeline: in the other modes every write (apply, apply routes) is refused with `INVALID_REQUEST` and a plain reason before anything is sent, and status is read-only. Choosing the mode is CODIE's own setting.

**Memory.** `memory` is the model CODIE uses for summaries, memories and the diary (the native Maintenance Model: `pipeline_llm`, `realtime_llm` or `live_llm` by mode; each route in status carries its `native` name). It defaults to `{"target": "language"}`, "same as the language model" (native `target_type: conversation`), and can also go to `cloud` or a `service` like any other job; `language` is accepted for `memory` only. Privacy, health and `uses_code27_cloud` count Memory by where it effectively runs, so a setup with every job local except Memory on CODE27's cloud is `partial`. When `auto_fallback` moves an unreachable Memory service, it goes to `language`, not the cloud, and the fallback record says `"to": "language"`.

**Route options.** A route can carry `options`, settings CODIE passes to the model: for example `reasoning_effort` (thinking depth), `max_output_tokens` (reply length) or `speed` (speech). The controls offered depend on the provider and its request format and come from the device catalog: each catalog entry and each status route carries `controls`, a list of `{key, value_type, choices | min/max, …}` for that job (Memory uses the language model's controls). `options` is validated against them before any write; an unknown key or a value outside the choices or range is refused. Options are kept when a route keeps its target, service and format, and cleared when it moves. Open27 always sends `options_json` explicitly so CODIE never keeps stale options. Setting an option is real control (CODIE reads back what it stores); whether a model honours it depends on the model and its server, which is why routing status also reports evidence (below).

**Thinking off.** CODIE's catalog offers no "off" for `reasoning_effort` (only low, medium and high, which some models such as qwen3 on Ollama ignore). For `llm` and `memory` on a relayed service, Open27 adds `"off"` as the first choice in that control. Choosing it keeps `reasoning_effort` out of CODIE's route and saves it on the service for that job only (`job_settings.llm.thinking_off` or `job_settings.memory.thinking_off`); the relay then sets `reasoning_effort: "none"` on that job's chat requests, overriding what CODIE asked for. Language and Memory are kept apart even on the same server: Language off with Memory on `medium` works. That's the same switch other apps use to turn thinking off. Status reports it as `options.reasoning_effort: "off"`. Choosing any other depth, or clearing it, turns it back off; changing only the model keeps it. A service that isn't relayed can't have it, because its traffic doesn't pass through Open27. With sampling settings (below) these are the exceptions to the relay forwarding requests unchanged: the relay holds each `POST …/chat/completions` JSON request until it is complete (at most 8 MiB), edits only those fields, and corrects `Content-Length`. Any other request, and anything it can't follow, passes through untouched. A service saved before per-job settings had one `thinking_off`; it reads as both jobs off. The service's `thinking_off` field now reports Language's.

**Per-job settings on a relayed service (CR23).** `PUT /v1/services/{id}` takes `job_settings: {"llm": {...}, "memory": {...}}`. Each job may set `thinking_off` (boolean) and the sampling fields `temperature` (0 to 2), `top_p` (0 to 1), `presence_penalty` and `frequency_penalty` (−2 to 2); `null` removes a field, and a field left out is not sent, so the model's own default applies. The relay adds Language's settings (`llm`) to conversation requests and Memory's to requests with a forced tool call. These are the four fields Ollama's OpenAI-compatible endpoint honours (checked against its sampler log on Ollama 0.32); it ignores `top_k` and `repeat_penalty` sent that way, so they are refused. Only relayed services take them. The setup page offers no preset values: the owner enters their own, and they are saved by the job menu's Apply together with CODIE's route.

**Speakable replies (CR23, one switch since CR26).** `speakable_replies` in Open27's settings (on by default) applies to every service reached through the relay and removes emoji and markdown markers from the text of conversation replies as they come back through the relay. CODIE speaks a streamed reply in pieces, and CODE27's voice refuses a piece without words (`streaming tts requires speakable text`), which failed whole turns when a reply ended in emoji; markdown `*` was read out as "asterisk". Removed: pictographic emoji with their joiners and variation selectors, `*` and backticks, and `#` at the start of a line. Where an emoji goes, the space before following punctuation goes too, and a stray full stop after a finished sentence. Words, punctuation, quotes, dashes and ellipses stay. Only chunked `text/event-stream` and plain JSON chat completions answering a conversation request are cleaned, one event at a time (a stream is never held back beyond the event being read); tool calls, thinking, errors and every other reply pass as the exact bytes received, and anything the relay can't follow turns cleaning off for the rest of that connection. Each cleaned reply that had something removed adds a Comms record (`phase: "cleanup"`, `removed_chars`).

**Evidence of what was sent.** For `llm` and `memory` routes on a relayed service, status includes `evidence`: `{"observable": true, "sent": {...}, "reply": {...}}` from the latest request of that kind that passed through Open27's relay. `sent` has the settings the model received: `reasoning_effort`, `think`, `max_tokens`, and `length_field`, which says which reply length limit CODIE sent (`max_tokens`, `max_completion_tokens`, `max_output_tokens`) or `none`. With thinking off it also has `thinking_off: true` and, when CODIE asked for another depth, `codie_reasoning_effort`. When Open27 set sampling values, `sent` also has `sampling_set: true` and the values. `reply` has counts only (`finish_reason`, `tool_calls`, `content_chars`, `reasoning_chars`). Conversation evidence may have `cleaned: {"removed_chars", "at_ms"}` from the latest reply speakable replies changed; Memory evidence may have `repair: {"tool", "outcome", "at_ms"}` from the response adapter. Requests are told apart by shape: a forced tool call (`tool_choice` required or named) is a Memory request, anything else conversation. `sent` is settings, not conversation text, so the relay records it without message capture; `reply` needs message capture in the Communications monitor and is absent with capture off. For services that aren't relayed, `{"observable": false}`: Open27 can't see that traffic and claims nothing. Three different facts, never merged: set on CODIE (read back), sent to the model (evidence `sent`), and followed (what the reply shows, for example thinking present or absent).

**Prompt settings (read-only).** `GET /v1/devices/{device_id}/prompt-settings` returns `system_prompt`, the global prompt CODIE adds to requests to non-CODE27 models (relayed ones included), and `sections`, the on/off map of the context sections CODIE builds into each request (`history`, `memory`, `character`, `tools`, …). Open27 never writes either; persona and prompt policy belong to the owner or the host.

**Services and keys.** Saved services live in `services.json` in the Open27 config folder, next to `credentials.json` and protected the same way (owner-only on POSIX, the user profile's permissions on Windows). API keys are stored only there and sent only to the device; they are never logged or returned (responses carry `has_key`). Because the device calls services directly, the key of every service a job uses is also stored on the device. Only `ServiceStore.key()` reads keys, so a later move to the OS keychain stays inside that module.

**Backend drift and readiness.** CODIE runs its local brain only while every routed profile's key has passed its own connection test: saving a profile with its key marks it `untested`, and until it's tested the backend reports `local_harness_ready: false` (`AI_PROVIDER_CREDENTIAL_UNTESTED`), and it may switch back to the `cloud` backend by itself. So Open27 doesn't save an unchanged profile again (it remembers a fingerprint of what it sent) and runs CODIE's test after any save that leaves the key untested. Routing status reports `local_harness_ready`, `local_harness_block_key`, and `services_ignored: true` with `services_ignored_reason` (`cloud_backend` or the block key) when jobs point at services that conversation doesn't use. The health watch publishes `provider.backend` when that starts and stops, and `POST /v1/devices/{device_id}/routing` with `{"routes": {}}` changes no job: it tests any untested key of a service in use and puts the backend back in step (the setup page's "Use my services again"). The setup page's Apply is always available: with nothing changed it re-sends the whole setup, routes and who's in charge.

**Backend.** Under the device's `cloud` backend, spoken conversation keeps running through CODE27's cloud even when a job is routed to a provider (on hardware CODIE only checked the provider's model list). So when no `backend` is given, applying routes switches to `local_harness` while any job uses a provider and back to the original backend once every job is on CODE27's cloud again, and `privacy` counts provider jobs as `code27` while the backend is `cloud`.

**Per-job routing.** `routes` maps each job to `{"target": "cloud"}`, `{"target": "language"}` (`memory` only) or `{"target": "service", "service_id": "…", "model": "…", "voice": "…", "options": {…}}` (`voice` applies to `tts` only, `options` as above); jobs left out stay as they are. Everything is validated before any change: a service can take only the jobs its provider type supports (from the device catalog), and a model is required. Each service in use gets one device profile named `Open27 · <name>`; Open27's own profiles that no job uses any more are removed. Profiles the user created on the device are never touched.

**Relay for a server on this computer.** Ollama, LM Studio and similar servers listen on `127.0.0.1` by default, which CODIE can't reach. A service saved with `"relay": true` and its local address (for example `http://127.0.0.1:11434/v1`) is reached through Open27 instead: the service listens on this computer's address on CODIE's network, on the next free port after the server's (11435 for Ollama), and passes each connection through unchanged, streaming included. Only the paired CODIE and this computer are let through; that's a filter by address, not authentication. CODIE's profile gets the relay's address, and the service reports it as `relay_address`. Relays start when the service is tested or a job is routed to it, and again when the background service starts. If this computer's address changes, Open27 moves the relay and updates CODIE's profile (checked every minute). They close when no job uses them (after Apply or Put everything back), when the service is deleted, and when Open27 stops. A job on a relayed service only works while Open27 runs, so routing status includes `needs_open27` and `relays`.

| | Service |
|---|---|
| Can a server be reached, from this computer and at its network address | `POST /v1/reachability` with `{"base_url": …, "device_id": …}` returns `local`, `network`, `this_computer` and `suggest_relay` (true when it answers on `127.0.0.1` only) |
| Start the service when the user logs in | `GET /v1/autostart`, `PUT /v1/autostart` with `{"enabled": true}`; command line `open27 autostart on`, `off` or `status` |

Starting at login uses the Startup folder on Windows, a LaunchAgent on macOS and an XDG autostart entry on Linux, and runs the launcher with `--no-browser` (no window, no page).

**Your own app as a service.** A service with `is_app` is the host's own app: the OpenAI-compatible server type, at an address the app chooses (relayed when it listens only on this computer). As with any other service, the key comes from the app: the app issues it, the user saves it with the service, and CODIE sends it with every request so the app can turn away anything else. Open27 never shows it again. Pairing (below) does the same without copying anything; entering the address and key by hand stays for apps that don't offer pairing. The setup page offers "Your own app" as a service type and shows on the app's card what the app needs from Open27: its address, the host token, the device ID, the service's own ID, and the address CODIE uses to reach the app (the relay's, when relayed). The host token and the app's key are separate: one lets the app call Open27, the other lets CODIE call the app.

**Pairing with your own app** (pairing contract version 1). An app on this computer can offer pairing, so the user doesn't copy an address and key by hand. Open27 starts the pairing, the app's user approves it in the app, and the app issues the key, as it does for manual entry. Open27 knows no app by name: any app that follows this contract can pair. Apps that don't, or that run on another computer, are set up by hand.

1. **Discovery.** `GET {address}/.well-known/open27-pairing`, where `{address}` is the app's own address as the user typed it (scheme, host and port; any path is ignored). The app answers `200` with `{"open27_pairing": 1, "app_name": "…", "requests": "/…"}`. `requests` is a path on the same address, beginning with a single `/`. Open27 sends nothing more unless the reply has exactly this shape and version 1.
2. **Request.** `POST {requests}` with `{"device_id": "…", "device_name": "…", "code": "123456", "verifier": "…", "host": {"name": "Open27", "version": "…"}}`. `code` is six digits that Open27 shows on its setup page; the app shows the same code next to the device name and asks its user to approve or deny. `verifier` is a random secret of at least 32 characters, made fresh for each request; the app keeps only a hash of it. The app answers `202` with `{"request_id": "…", "expires_in_s": n, "poll_after_s": n}`. `request_id` is random and unguessable. The app chooses `expires_in_s`, at most 300; Open27 stops waiting when it runs out.
3. **Status.** `GET {requests}/{request_id}` answers `{"state": "pending" | "approved" | "denied" | "expired"}`, plus an optional `reason` (one sentence for the user) when denied or expired. Open27 polls no faster than `poll_after_s`. Status never carries the key.
4. **Collect.** Once the request is approved, `POST {requests}/{request_id}/collect` with `{"verifier": "…"}` answers `200` with `{"key": "…", "base_url": "…", "service_name": "…"}`. This works once: a second collect, a wrong verifier or a collect after expiry gets `410` (or `403` for a wrong verifier) and ends the request. `key` is what CODIE sends the app with every request. `base_url` is the OpenAI-compatible address CODIE should reach the app at, on this computer. `service_name` is optional and is the suggested name for the saved service. If the key isn't collected before the request expires, the app discards it.
5. **Cancel.** `DELETE {requests}/{request_id}` with `{"verifier": "…"}` ends a pending request, for example when the user closes Open27's Pair screen.

| Rule | |
|---|---|
| Where | Open27 pairs only with addresses on this computer (`127.0.0.1`, `::1` or `localhost`) over `http` or `https`. `base_url` must be on this computer too. The app should accept pairing requests only from this computer. |
| Requests | Open27 follows no redirects, waits at most 5 seconds for each reply and reads at most 64 KiB. |
| One at a time | An app holds at most one pending request; it answers another one with `409`. It may limit how often requests are made and answer `429`. |
| Errors | Any `4xx` or `5xx` reply carries `{"error": {"code": "…", "message": "…"}}`. Open27 shows `message` to the user as the app's reason and records it in the activity log. |
| Keys | The collected key goes straight into `services.json`. It is never shown on the setup page, returned by the service or written to the activity log. Neither side logs the key or the verifier. |
| What the app agrees to | Pairing only connects the two. What the app takes on, and whether it ever takes charge, is the app's own setting, and the user still chooses which jobs go to the app and who is in charge. An app that refuses a job explains why in its error `message`. |
| Version | `open27_pairing` is the pairing contract's own version, separate from this contract's. Open27 refuses versions it doesn't know. |

When collect succeeds, Open27 saves the service as the host's own app (`is_app`), with the collected key, `base_url` as its address and relay on (the app listens on this computer only, so CODIE reaches it through Open27). If an app service with the same address already exists, Open27 updates that service (key, address and name) instead of adding a second one, and the Pair screen says so before the request is sent. Open27 checks nothing else and the user tests the service as usual.

| | Service |
|---|---|
| Does an address support pairing, and which saved service would it update | `POST /v1/app-pairing/check` with `{"address": …}` returns `{"supported", "app_name", "replaces", "replaces_name"}` (`replaces` is a service id or `null`; `supported: false` comes with `reason`) |
| Start pairing a device with an app | `POST /v1/app-pairing` with `{"address": …, "device_id": …}` returns `{"pairing_id", "code", "app_name", "replaces", "expires_in_s"}`; Open27 then waits for the app's answer by itself |
| Follow a pairing | `GET /v1/app-pairing/{pairing_id}` returns `{"state": "pending" | "saved" | "denied" | "expired" | "failed" | "cancelled", "reason", "service_id", "app_name", "replaces"}` (`service_id` once saved; `code` and `expires_in_s` while pending) |
| Cancel a pairing | `DELETE /v1/app-pairing/{pairing_id}` (also cancels it at the app) |

Open27 also publishes `pairing.changed` with the same fields as the status reply, without the code. These are separate from pairing Open27 with CODIE (`/v1/pairing`).

**Saved configurations.** A configuration stores `routes` in the same shape as applying routes (service ids, models and voices, never keys) and an `orchestrator` (`codie` or `app`). Listing reports `problems`: jobs whose saved service has since been deleted. Loading one is up to the host: the setup page fills its diagram and changes nothing on the device until the user applies it.

**Privacy.** With saved services, status includes `privacy`: `jobs` maps each job to `code27`, `local` (an address on this network), `outside` or `app` (the host's own app, a service with `is_app`). `level` is `private` (all four `local`), `app` (none goes to CODE27's cloud or an outside service, and at least one goes to the app), `code27` (all four in CODE27's cloud) or `partial`. Other services are judged by address. A job routed to the app is the app's to handle, and the orchestrator says how: while CODIE orchestrates, the app serves the job with its own service for it; while the app orchestrates, the job goes into the app's own thinking and the app decides whether it goes further. Open27 doesn't look past the app. `privacy.background_connections` is always `not_controlled`: the device's own background connections (sign-in, updates) aren't part of the jobs, haven't been measured, and Open27 can't block them, so hosts shouldn't present `private` as verified.

**What a setup means.** The setup page explains the chosen orchestrator together with the routes: which jobs the app handles, what CODIE still does on its own, and where each job's data goes. It warns, without blocking, when the app orchestrates but jobs still leave the network outside the app: CODIE has no switch for its own listening, and an app can't control a job that isn't routed to it.

## Versioning

This is contract **v1 (draft)**. Breaking changes after the first release bump the version, and the service exposes it at `/v1/`.

## Working alongside CODIE's own agent

These commands let a host talk to CODIE as a separate AI, ask it to speak, and check whether it's busy. They don't take control, need no lease and change no routing. How a host uses them (who may send what, how messages are attributed, whether replies are answered) is the host's policy, not Open27's.

**CODIE is single-user.** Its conversation has no idea who is speaking: an agent message arrives as the owner's own turn. Put attribution in the text (for example `[Althea] …`). Anything kept with `retention` `chat` or `full` is stored as if the owner had said it.

### `agent.message`

One native text turn to the current character. Params:

| Param | Values | Default | Effect |
|---|---|---|---|
| `text` | 1–4000 characters | required | The message. |
| `retention` | `none`, `chat`, `full` | `none` | `none`: nothing kept (CODIE still reads its existing history and memory). `chat`: kept in chat history. `full`: also updates memory, summaries and diary. |
| `speech` | `none`, `device` | `none` | `device`: CODIE speaks its reply aloud; the turn completes when playback ends. |
| `tools` | `none`, `all` | `none` | `all`: CODIE may use its device tools and external tools while answering, so the message can cause real actions. |
| `timeout` | 5–180 seconds | 35, or 90 with `speech: device` | How long to wait for a final state. |

The turn never interrupts: if CODIE is busy it fails with `DEVICE_BUSY`. `data` has `turn_id`, `request_id`, `text` (the reply) and, while unfinished, `native_state`. If submission or status is lost, or the timeout passes, the result is `unknown`: don't resend; use `agent.status` or `agent.cancel` with the `turn_id` (when one was returned). The same `correlation_id` maps to the same native request ID, so repeating a call with identical params returns the original turn, and changed params fail with `conflict`.

When an app opts into `speech`, `retention` or `tools`, the activity log records it.

### `agent.status` and `agent.cancel`

Both take `{ "turn_id": … }`. `agent.status` returns the turn's final state, or `accepted` while it's still running. `agent.cancel` asks CODIE to cancel and reports what it then observes within 10 seconds: `cancelled`, `accepted` (still cancelling), or the final state if the turn had already finished. A turn CODIE no longer has (expired after 30 minutes, device restart, created by another pairing) is `unknown`.

### `conversation.state`

`data.state` is CODIE's global state: `Idle`, `Recording`, `Thinking`, `Working`, `Talking` or `Error`, with `updated_at_ms` (time of the last change). Check it before speaking or messaging to take turns politely. It describes CODIE as a whole, not a particular turn.

### `voice.say`, `voice.say.status`, `voice.say.cancel`

`voice.say` speaks `text` (1–16000 characters) exactly, in the current character's voice, without a language model and without writing chat history. Params: `wait` (default `true`) and `timeout` (5–180 s, default 60). With `wait`, the result is `completed` once synthesis and playback have finished, or `accepted` if still running at the timeout. `data` has `utterance_id`, `request_id` and `native_state`. A busy CODIE fails with `busy`. Status and cancel take `{ "utterance_id": … }` and behave like the agent turn versions. A task can last up to 180 seconds.

### `media.status`

`{ "session_id": … }` reads a media session started by `voice.play` or `screen.image`: its final state, or `accepted` while it plays. A session that no longer exists is `unknown`. Use it after `voice.play` returned `accepted`.

### Verification

`agent.message` with the defaults was verified on a paired device on 2026-12-02 (a completed text reply to an attributed connection check). Spoken replies, retention, tools, cancel, conversation state, `voice.say` and `media.status` are covered by simulator tests only until checked on hardware; the capability report says so.

## Communications monitor (CR15)

The Testing & diagnostics screen has sibling **Errors / activity** and **Comms** tabs. The curated activity log retains its existing behavior. Comms is a separate, bounded local journal of observations, not a delivery guarantee or a network sniffer.

| Interface | Behavior |
|---|---|
| `GET /v1/comms` | Newest first; optional `device_id`, `kind`, `phase`, `since` (exclusive record ID), and `limit` (1–500, default 500). Also returns collection settings, generation, oldest ID, gap/drop/storage-error indicators, coverage text and current aggregate relay totals. |
| `PUT /v1/comms` | Boolean `enabled` and/or `content`. Metadata collection starts enabled. Content requires explicit opt-in and resets off when the service restarts. Collection enablement also resets on restart. Settings are service-wide. |
| `DELETE /v1/comms` | Clears retained monitor records and changes generation. The bounded disk snapshot is replaced asynchronously; future traffic can immediately add new records. Does not clear the activity log. |
| WebSocket `/v1/comms/events?token=…` | Protected incremental snapshots about once per second; optional `device_id`. A generation change resets the subscription history. No unbounded subscriber queues; slow sends disconnect after five seconds. |

All interfaces use the existing host/token protections. HTTP responses disable caching. The UI polls incrementally every two seconds while the Comms tab is active. **Pause view** freezes UI updates, not collection; **Stop collection** stops new records and closes the dedicated device-event collector at its next maintenance cycle. Collection lifecycle records mark starts/stops and service restarts. Ring-buffer eviction or a slow viewer may lose history; check `history_gap`, `oldest_id` and `generation` when consuming increments.

Records contain `id`, `at_ms`, `kind` (`command`, `http`, `event`, `relay`, `lifecycle`) and available fields: `phase`, `device_id`, `origin`, `destination`, `transport`, `endpoint`, `topic`, `method`, `status`, `status_code`, `duration_ms`, `attempt`, `correlation_id`, `operation_id`, native IDs, `bytes`, `model`, `truncated` and `error_type`. Host command records and HTTP attempts are different levels of the same operation; correlation IDs link them. An `operation_id` groups a relay request and response or one HTTP attempt. Incoming device events do not acquire invented command associations. Caller IPs are observed peers, not authenticated app identities; the shared host token alone does not identify an app.

With content enabled, a `preview` may contain sanitized conversation text, model settings, tool definitions/choice and returned arguments. Configuration/pairing HTTP bodies, headers, raw audio/images and binary bodies are excluded. URL queries/userinfo and recognized credential fields are removed; known paired-device, host and relayed-service secrets are redacted. User-authored free text can still be private: opt-in is required and previews are not intended for unrestricted sharing. Disabling content prevents new previews but does not erase existing ones; use Clear history to remove those.

The journal retains the last 500 records in `comms.json` next to service settings, with a background writer and process-local content consent. Preview structure is bounded by depth/list/string limits and 12,000 encoded characters per record. Oversized previews retain model/choice settings and a compact completion summary (finish reasons and tool names), with `preview_truncated: true`; shortened strings carry a truncation marker. Relay body copies are capped at 512 KiB; oversized, unsupported or malformed data is omitted or marked truncated/unparsed. OpenAI HTTP/1 JSON and SSE are supported, including chunked transfer and reassembled content/tool-call deltas. Parsing is passive: apart from thinking off (above), the original bytes continue through the relay unchanged, with no automatic replay or buffering of delivery while awaiting a complete response. Encrypted/compressed or unsupported streams are not decrypted. Consent changes during a message discard its incomplete body copy.

**Coverage:** Shows traffic handled by Open27. Direct CODIE internet traffic is not observed. This includes CodieAnswers only when its requests actually traverse an Open27 relay. A configured route is not proof of delivery. An HTTP response, including 202 acceptance, is not proof that speech or rendering completed. Relay totals are aggregates, not message counts. Simulator checks verify behavior separately from hardware verification.

### Traffic capture (CR24)

The deepest recording level, last in the Recording panel of Diagnostics > Communications. Content capture keeps sanitized previews in the Communications list; traffic capture keeps the exact bytes of every relayed connection, for a review page. Off by default; the switch is saved with the service settings (`relay_capture`) and kept across restarts, and takes effect for connections opened after the change.

| Interface | Behavior |
|---|---|
| `GET /v1/capture` | `enabled`, `full`, `bytes` held, `days` (the day files held, as `YYYYMMDD`), `day_cap`, `total_cap`, `keep_days`. |
| `PUT /v1/capture` | Exactly `{"enabled": bool}`; returns the status. |
| `DELETE /v1/capture` | Removes every capture file and clears `full`; returns `deleted_files` and the status. |
| `GET /v1/capture/review` | `{"html": ...}`: a self-contained page with one card per request, several of which can share one connection (kind and the forced tool's name, first-byte and done times from that request, last user message, the reply as CODIE received it, tool calls, streamed pieces, what Open27 changed in the request, request headers and fields, raw reply). Optional `day=YYYYMMDD`; the latest day by default; the newest 200 requests. |

While on, each relayed connection's four directions (`from_codie`, `to_server`, `from_server`, `to_codie`) are written as they cross, plus `open` (the peer address) and `*_eof` when a side closes. Files are JSON lines, one per day, `capture/YYYYMMDD.jsonl` next to `service.json`; each line is `{"t": unix seconds, "conn": id, "dir": direction, "len": bytes, "data": the bytes as latin-1 text}`. Writes go through a background thread so the relay is never held up. Limits: 64 MiB a day and 256 MiB in all; at either cap recording stops, `full` is set and the page says so until captures are deleted. Days older than 7 are removed when a new day's file starts.

**Privacy:** the bytes include CODIE's character prompt, chat history, memories and replies, and any credentials the relayed request carries (the relay itself adds none; the review page hides `Authorization`, `X-Api-Key`, `Api-Key` and `Cookie` values, the files do not). They stay on this computer, under the same token protection as the rest of the API. Only relayed connections are captured.

### Clean up recent chat history (CR25)

A one-time action in Settings > Maintenance, for when CODIE keeps repeating something broken. CODIE sends its recent chat history with every conversation request, so one bad reply keeps teaching the model the same habit until it falls out of the history. Nothing runs automatically.

| Interface | Behavior |
|---|---|
| `POST /v1/devices/{id}/history-cleanup/scan` | Optional `{"limit": n}` (records, 1–1000, default 60: about what CODIE sends with each conversation request; older replies aren't sent to the model). Reads the newest records of CODIE's current slot and returns `{slot, checked, limit, found}`. Changes nothing. |
| `POST /v1/devices/{id}/history-cleanup/apply` | `{"chat_ids": [...], "slot": n, "limit": n}` from the scan. Refused with a conflict, removing nothing, if CODIE switched character or a chosen record is no longer among the newest `limit`. Saves the chosen records' text to `cleanup/removed-<time>-slot<n>.json` next to `service.json`, then deletes them in batches of at most 500. Returns `removed`, `not_removed`, `backup`, and `error` when CODIE refused part way (for example while it is busy). Each clean-up adds an Activity log line. |

`found` lists assistant text replies, oldest first, each with `chat_id`, `created_at`, `content`, `reasons` (`formatting`: emoji or markdown, by the same test as Speakable replies; `empty`: no letters or digits; `repeat`: at least 90% the same as an earlier reply in the window, for replies of 25 characters or more), `why` (plain text for each reason) and `answered`: the user message just before it, if any, which the page can remove with it. User, system and non-text records are never flagged.

CODIE has no way to edit a saved message or put one back: removal is final, and deleting a record also updates CODIE's running conversation context. The backup file holds private conversation text, stays on this computer and is not a restore.


### Optional maintenance response adapter (CR16)

`PUT /v1/comms` accepts a boolean `repair` setting, also returned by GET and live snapshots.
The setup page's Settings tab offers **Repair response formats**; `PUT /v1/settings` takes `repair_responses`. It is on by default since CR26
(so memory updates work without anyone finding the switch); an explicit off is kept across restarts (saved with the service settings), independently of content capture, which still resets. It applies across Open27
provider relays, including existing connections; disabling it abandons any pending repair and
releases the original bytes. Original requests are never altered or replayed.

Only a POST to a chat/completions endpoint with exactly one function named
`context_apply_memory_actions` or `context_apply_background_update`, explicitly required by
`tool_choice`, is eligible. The declared object schema must require the corresponding memory
arrays or dialogue/summary fields. Ordinary conversation, optional tools, and device actions
(including face tracking) remain unchanged.

Valid tool calls are passed through. A plain JSON argument object may be wrapped as that
single tool call only if it validates against the request's schema. For the memory contract
alone, a bare empty array may become empty `creates`, `updates`, and `deletes` arrays, again
subject to validation. Prose, incomplete output, ambiguous choices, duplicate JSON keys,
unknown tools, invalid arguments and unsupported schema constraints are never guessed or
repaired. Such responses remain unchanged for CODIE to reject using its existing checks.
The conservative schema subset covers typed objects/arrays/scalars, required/properties,
additionalProperties, enum/const, item/string length bounds and numeric bounds; unsupported
keywords prevent repair. Shape validation does not establish truth or permission to save.

Eligible HTTP/1 JSON and OpenAI SSE responses are buffered up to 512 KiB of wire data and
30 seconds after response headers. Complete SSE requires `[DONE]`. Successful repairs get
corrected HTTP framing and a single structured completion (SSE remains SSE); valid/unchanged
responses retain their exact original wire bytes. Oversized, compressed, malformed,
incomplete or timed-out responses are passed through without repair. Timeout/overflow/parser
failure disables adaptation for the remainder of that connection. No corrective model
request is issued, and the adapter never executes tools. Buffering can delay streamed
maintenance output until completion; ordinary conversational streams are not buffered.

Comms records of kind `adapter` identify the tool and result (`valid`, `json_arguments`,
`empty_memory_actions`, `missing_fields_filled`, or a validation/coverage reason).
`missing_fields_filled` (CR23): a memory-actions call that has at least one of `creates`,
`updates` and `deletes` but leaves the others out or `null` gets them as `[]` ("no change"),
only when `[]` fits each one's schema and the whole call then matches; present values are
never touched, and `{}` is not guessed. Ollama doesn't enforce `strict` tool schemas, and
qwen3 often sends only `creates`, which CODIE rejects. Original and adapted sanitized
previews require content capture consent for the entire buffered response and obey the
existing retention/truncation limits. Disable collection to stop audit storage; repair is a
separate switch. A format failure is not a connectivity failure and is not marked as one.
The adapter makes no claim to observe or modify CODIE traffic outside Open27 relays.

The sidebar provides direct Testing, Comms, and Errors/activity shortcuts below the setup
phases. Log shortcuts bypass the feature-test panel and do not run checks. Returning through
Who does the thinking retains unapplied route drafts; log filters, pause state and expanded
Comms rows are retained in the page session.


### Native-provider review before enabling CR16 repair

Review on 2026-12-05 of https://code27.tech/blogs/updates/code27-update-november-25-2026,
the locally supplied OpenAPI spec, live signed GET /data/user/ai/backend,
/capability-routes, /providers/catalog, and the device-served provider UI module found:

- Native architectures are chained (Speech Pipeline), realtime (Unified Speech Model),
  and live (Speech Model + Reasoning Backend). These are distinct from reasoning-effort
  or reply-length settings.
- Native UI labels pipeline_llm, realtime_llm, and live_llm as Maintenance Model;
  live_backend is Reasoning Model. In chained mode, pipeline_llm target_type=conversation
  means Use Conversation. The observed conversation route llm selected qwen3:14b and
  pipeline_llm inherited it. No independent maintenance provider was selected.
- Open27 currently exposes only llm/vlm/asr/tts, filters other native routes from status,
  and does not surface the native route options. Its original backup contains all raw
  routes, but its displayed routing/health/privacy summary is incomplete for other modes
  and inherited maintenance. Preserve the full native configuration during further work.
- The live custom-provider catalog exposes chat-completions and Responses for llm, plus
  realtime/live protocols for speech architectures and options such as reasoning_effort,
  max_output_tokens and speech speed. Catalog support is not proof that every configured
  server/model supports those controls or protocols.

Prefer exposing and testing native maintenance selection, conversation architecture and
catalog-supported controls before relying on response repair or introducing a scheduler.
The adapter remains a disabled-by-default compatibility fallback for its exact supported
contracts, not a replacement for CODIE's native pipeline. Do not claim that reasoning_effort
will disable Qwen thinking without checking the actual server behavior. Native settings were
read only during this review; no device routes, architecture, or options were changed.
