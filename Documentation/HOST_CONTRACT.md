# Host contract (v1, draft)

The interface a **host**, meaning the application that does the thinking, uses to work with a device through Open27. It's the same whether Open27 is imported as a Python library or reached through the local service (`open27 serve`, stage 3).

The contract is deliberately host-neutral. It has no notion of users' personas, memory, prompts, permissions or decision-making; those belong to the host. Open27 reports what happened; the host decides what it means.

## Concepts

- **Device:** a paired CODE27 unit, identified by its `device_id`.
- **Sense:** information flowing *out* of Open27: events, state, the capability report.
- **Act:** commands flowing *in*: record, play, show, set, preview. Each one returns an observed result.
- **Mode:** `body` (the host drives audio and expressions) or `provider` (the device runs its own pipeline on the host's models; stage 4).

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
| Auth | n/a (in process) | Local token; localhost-only by default |

The semantics are identical; the service is a thin layer over the library.

### Your own AI model

The device routes each capability (`llm`, `vlm`, `asr`, `tts`) to CODE27's cloud or to a provider profile stored on the device. Open27 backs up the backend, architecture, routes and profile list before its first change and restores them exactly. API keys go to the device only; Open27 never stores, logs or returns them. Status reports `uses_code27_cloud`, the capabilities still served by CODE27's cloud, so hosts can say so plainly. Apply and restore also publish `provider.applied` and `provider.restored` events.

## Versioning

This is contract **v1 (draft)**. Breaking changes after the first release bump the version, and the service exposes it at `/v1/`.
