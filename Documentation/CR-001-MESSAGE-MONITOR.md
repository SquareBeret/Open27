# Open27 message monitor — Pathfinder CR15

- Tracking: Pathfinder Plan > Change requests > CR15 (authoritative lifecycle)
- Status: Approved; implementation in progress
- Scope extension approved in conversation: opt-in diagnostics for HTTP JSON/SSE traffic already traversing Open27 provider relays, including Ollama and CodieAnswers when routed through a relay. This supersedes the original aggregate-only relay restriction below.
- Requested: 2026-12-04
- Scope: Traffic handled by Open27; no CODIE firmware changes

## Problem and outcome

Open27 has selected activity records, device events and relay counters, but no unified view of messages entering or leaving its own interfaces. Add a Monitor view that helps the owner inspect commands, responses and device events, including their observed origin and destination.

This is an operational message monitor, not a network privacy assurance tool. It cannot establish whether CODIE independently contacts cloud services.

## Included

1. Observe commands received by the host service, their results, HTTP requests/responses made by DeviceClient, and events received by EventStream. Distinguish logical commands from their individual transport attempts and avoid presenting them as separate user actions.
2. Record timestamp, device ID, direction, observed origin/destination, command or endpoint/topic, transport, status, elapsed time where applicable, and available correlation/request/turn IDs. For retries, record attempt number. Record timeout/unknown outcomes accurately; acceptance does not prove execution or playback completed.
3. Show a live Monitor view with pause/resume, filters for device, direction, type and failures, and expandable sanitized details. Pausing the view must have clear semantics separate from stopping collection.
4. Provide bounded local history and a host interface for querying and subscribing to monitor records. Use a dedicated monitor store so verbose transport records do not displace the existing activity log. Document retention limits, clear-history behavior and any export interface.
5. Attribute host commands to an authenticated app identity when one exists. Otherwise show the observed peer/interface or unknown. Treat caller-supplied names as unverified labels. Never infer the originating app from CODIE's conversation history.
6. Display existing relay connection/byte counters as aggregates. Observe HTTP/1 request/response boundaries on relays without altering raw forwarding. Opt-in content previews include model, tool definitions/choice, parallel-tool settings, messages and returned tool arguments. Reassemble OpenAI SSE deltas for inspection; do not present TCP chunks as messages. Parsing failures, unsupported formats and truncation must be visible, never interrupt forwarding, and never trigger replay.

## Privacy and collection

- Capture metadata by default. Message text and payload previews require an explicit opt-in, with a visible collection indicator and bounded retention. Disabling content capture must not silently retain new raw payloads.
- Remove credentials, authorization headers, cookies, signed URL query values and secrets before records reach storage, browser subscribers or exports. Use allowlisted metadata and endpoint-aware sanitization rather than relying only on matching field names.
- Exclude raw audio, images and binary bodies. Record their type and size where available.
- Apply the existing host access controls to history, live subscriptions, clearing and export.
- Keep collection bounded and nonblocking. Slow viewers or storage failures must not interrupt device communication; expose dropped-record counts or gaps.

## Coverage and limitations

The Monitor must prominently state: "Shows traffic handled by Open27. Direct CODIE internet traffic is not observed."

Separate observed endpoints from configured routing destinations. A configured provider route is not proof that a particular message reached that provider. Host correlation IDs are available, but device events do not automatically preserve them; link native IDs only when supported by evidence and otherwise leave the association unknown. Reconnects, collection start/stop and dropped records must appear as coverage gaps or lifecycle records.

## Out of scope

- Packet capture, message sniffing, router/gateway/hotspot operation or router integration.
- Intercepting or decrypting HTTPS, installing interception certificates or changing firmware.
- Monitoring CODIE's direct cloud connections, cloud payloads or all LAN traffic.
- New firewall, destination allowlist/blocklist or egress enforcement features.
- Interception of traffic that does not already traverse an Open27 relay; TLS decryption and non-HTTP/1 payload diagnostics.
- Claims that no observed traffic means CODIE sent nothing externally.

## Implementation starting points

- `open27/transport/client.py`: HTTP attempts, responses and failures.
- `open27/transport/events.py`: received events and connection lifecycle.
- `open27/host/server.py`: incoming host commands, publication and protected monitor interfaces.
- `open27/host/api.py`: command results and native request/turn identifiers.
- `open27/provider/relay.py`: aggregate counters and passive HTTP/1 JSON/SSE diagnostics.
- `open27/host/activity.py`: existing activity conventions; keep its curated log useful.
- `open27/setup_ui/`: Monitor view and coverage indicator.
- `Documentation/HOST_CONTRACT.md`: document record schema and interfaces during implementation.

These are investigation targets, not a requirement to refactor existing interfaces.

## Acceptance criteria

- A host command can be followed from its observed caller through device HTTP attempts to its result, using supported identifiers.
- Incoming chat events show CODIE as the source and Open27 as the receiving system; missing original speaker/app identity remains unknown.
- Failures, retries, accepted and unknown outcomes remain distinguishable.
- Filters, live updates and bounded history work across page reloads; collection and retention settings are explicit.
- Automated checks cover secret removal across storage/live/export, content opt-in, retention limits, slow consumers and failed device requests. Simulator scenarios verify command/event flows; hardware verification is reported separately.
- Relay counters remain aggregates. Passive HTTP/1 JSON/SSE observation preserves exact forwarding, handles message boundaries and fragmented tool calls, and omits content without consent. No packet capture is introduced.
- Every monitor surface explains its coverage. Direct CODIE/cloud traffic is never implied to be monitored.

## External tools for a separate network investigation

These are research options, not dependencies or deliverables for this CR. They need traffic visibility through a gateway, mirrored port or equivalent capture point; installing them on an unrelated computer does not expose CODIE's direct traffic.

| Option | Useful for | Limits |
|---|---|---|
| [Wireshark](https://www.wireshark.org/docs/wsug_html/) | Interactive packet inspection, destination addresses, timing and traffic volume | TLS content requires session secrets or a workable decryption setup; capture placement still matters. |
| [Zeek](https://docs.zeek.org/en/current/reference/logs/index.html) | Ongoing structured connection and protocol metadata logs, including connection, DNS and TLS logs | Requires a visible traffic feed and log analysis; encrypted application content remains hidden. |
| [OpenWrt adblock](https://github.com/openwrt/packages/blob/master/net/adblock/README.md) and [banIP](https://github.com/openwrt/packages/blob/master/net/banip/README.md) | Router-based DNS reporting/domain blocking and IP-based blocking/reporting | Requires a suitable OpenWrt router. DNS reports are partial evidence and do not account for every connection or reveal encrypted message content. |

References checked 2026-12-04. Start with Wireshark for a focused experiment; consider Zeek for sustained observation or OpenWrt when the router itself should provide controls.
