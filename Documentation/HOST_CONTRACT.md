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
| Put everything back | `await device.provider.restore()` | `POST /v1/devices/{device_id}/provider/restore` |
| Saved services | `ServiceStore().list()`, `create(…)`, `update(…)`, `delete(id)` | `GET`/`POST /v1/services`, `PUT`/`DELETE /v1/services/{service_id}` |
| Test a service from the device | `await device.provider.test_service(service_id, store)` | `POST /v1/devices/{device_id}/services/{service_id}/test` |
| Where each job runs, with privacy | `await device.provider.status(store)` | `GET /v1/devices/{device_id}/routing` (plus `in_charge`, `proactive_suspended`) |
| Route jobs to services | `await device.provider.apply_routes(routes, store)` | `POST /v1/devices/{device_id}/routing` with `{"routes": {...}}` |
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

The device routes each job (`llm`, `vlm`, `asr`, `tts`) to CODE27's cloud or to a provider profile stored on the device. Open27 backs up the backend, architecture, routes and profile list before its first change and restores them exactly. Status reports `uses_code27_cloud`, the jobs still served by CODE27's cloud, so hosts can say so plainly.

**Services and keys.** Saved services live in `services.json` in the Open27 config folder, next to `credentials.json` and protected the same way (owner-only on POSIX, the user profile's permissions on Windows). API keys are stored only there and sent only to the device; they are never logged or returned (responses carry `has_key`). Because the device calls services directly, the key of every service a job uses is also stored on the device. Only `ServiceStore.key()` reads keys, so a later move to the OS keychain stays inside that module.

**Backend.** Under the device's `cloud` backend, spoken conversation keeps running through CODE27's cloud even when a job is routed to a provider (on hardware CODIE only checked the provider's model list). So when no `backend` is given, applying routes switches to `local_harness` while any job uses a provider and back to the original backend once every job is on CODE27's cloud again, and `privacy` counts provider jobs as `code27` while the backend is `cloud`.

**Per-job routing.** `routes` maps each job to `{"target": "cloud"}` or `{"target": "service", "service_id": "…", "model": "…", "voice": "…"}` (`voice` applies to `tts` only); jobs left out stay as they are. Everything is validated before any change: a service can take only the jobs its provider type supports (from the device catalog), and a model is required. Each service in use gets one device profile named `Open27 · <name>`; Open27's own profiles that no job uses any more are removed. Profiles the user created on the device are never touched.

**Relay for a server on this computer.** Ollama, LM Studio and similar servers listen on `127.0.0.1` by default, which CODIE can't reach. A service saved with `"relay": true` and its local address (for example `http://127.0.0.1:11434/v1`) is reached through Open27 instead: the service listens on this computer's address on CODIE's network, on the next free port after the server's (11435 for Ollama), and passes each connection through unchanged, streaming included. Only the paired CODIE and this computer are let through; that's a filter by address, not authentication. CODIE's profile gets the relay's address, and the service reports it as `relay_address`. Relays start when the service is tested or a job is routed to it, and again when the background service starts. If this computer's address changes, Open27 moves the relay and updates CODIE's profile (checked every minute). They close when no job uses them (after Apply or Put everything back), when the service is deleted, and when Open27 stops. A job on a relayed service only works while Open27 runs, so routing status includes `needs_open27` and `relays`.

| | Service |
|---|---|
| Can a server be reached, from this computer and at its network address | `POST /v1/reachability` with `{"base_url": …, "device_id": …}` returns `local`, `network`, `this_computer` and `suggest_relay` (true when it answers on `127.0.0.1` only) |
| Start the service when the user logs in | `GET /v1/autostart`, `PUT /v1/autostart` with `{"enabled": true}`; command line `open27 autostart on`, `off` or `status` |

Starting at login uses the Startup folder on Windows, a LaunchAgent on macOS and an XDG autostart entry on Linux, and runs the launcher with `--no-browser` (no window, no page).

**Saved configurations.** A configuration stores `routes` in the same shape as applying routes (service ids, models and voices, never keys) and an `orchestrator` (`codie` or `app`). Listing reports `problems`: jobs whose saved service has since been deleted. Loading one is up to the host: the setup page fills its diagram and changes nothing on the device until the user applies it.

**Privacy.** With saved services, status includes `privacy`: `jobs` maps each job to `code27`, `local` (an address on this network) or `outside`, and `level` is `private` (all four `local`), `code27` (all four in CODE27's cloud) or `partial`. It's inferred from addresses only. The device's own background connections (sign-in, updates) haven't been measured, so hosts shouldn't present `private` as verified.

## Versioning

This is contract **v1 (draft)**. Breaking changes after the first release bump the version, and the service exposes it at `/v1/`.
