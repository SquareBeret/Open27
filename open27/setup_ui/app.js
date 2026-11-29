/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/.
 *
 * Copyright (c) 2026 Square Beret
 *
 * Setup page. Served by `open27 serve`, it talks to the local service (the
 * token is embedded in the page for this computer only). Opened as a plain
 * file, it runs on sample data so the design can be reviewed without a device.
 */
(function () {
  "use strict";

  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var meta = document.querySelector('meta[name="open27-token"]');
  var TOKEN = meta ? meta.getAttribute("content") : "";
  var LIVE = !!TOKEN;
  var view = $("#view");

  var CAP_NAMES = {
    "voice.capture": "Voice capture", "voice.playback": "Voice playback", "system.proactive_control": "Proactive control",
    "screen.image": "Show image", "screen.power": "Screen power", "screen.brightness": "Brightness",
    "character.switch": "Character switch", "character.outfit": "Outfits", "lights.switch": "Light switch",
    "lights.projects": "Light patterns", "animation.find": "Find animations", "animation.preview": "Animation preview",
    "animation.preferences": "Animation preferences", "animation.custom": "Custom animations",
    "morph.preview": "Morph preview", "expression.test": "Expression test", "movement.rotate": "Rotate base",
    "movement.face_tracking": "Face tracking"
  };
  var STATUS_CLASS = { verified: "verified", documented_untested: "untested", unsupported: "unsupported" };

  var STEPS = [
    { key: "find", title: "Find your device", sub: "On this network" },
    { key: "pair", title: "Pair", sub: "Code on the screen" },
    { key: "check", title: "Check what works", sub: "Capability report" },
    { key: "mode", title: "Choose a mode", sub: "Who does the thinking" },
    { key: "brain", title: "Connect your brain", sub: "Your models" },
    { key: "test", title: "Test", sub: "Hear, see, light up" }
  ];

  var state = { step: 0, done: -1, mode: "body", dashboard: false };
  var data = {
    found: [], scanned: false, selected: null, pairingId: null, deviceId: null, device: null,
    capabilities: null, service: { address: "http://127.0.0.1:2727", mode: "body" },
    results: {}, answers: {}, events: [], busy: "", error: "", note: "",
    // "Your own AI model" form. The API key is never kept here: it's read from its field when sent.
    prov: { catalog: null, thisComputer: null, providerId: "custom_openai_compatible", baseUrl: "", profileId: null,
            test: null, model: "", vision: false, status: null, worked: null }
  };

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  /* ----- data layer: the real service, or sample data ----- */
  function api(method, path, body) {
    return fetch(path, {
      method: method,
      headers: Object.assign({ Authorization: "Bearer " + TOKEN }, body ? { "Content-Type": "application/json" } : {}),
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (json) {
        if (!r.ok) throw new Error((json.error && json.error.message) || "Request failed (" + r.status + ")");
        return json;
      });
    });
  }

  var wait = function (ms, value) { return new Promise(function (res) { setTimeout(function () { res(value); }, ms); }); };
  var MOCK_CAPS = Object.keys(CAP_NAMES).map(function (id) {
    var verified = ["voice.capture", "voice.playback", "system.proactive_control", "screen.brightness", "animation.find", "animation.preview"];
    var unsupported = ["animation.custom", "movement.rotate", "movement.face_tracking"];
    return { id: id, category: id.split(".")[0] === "lights" || id.split(".")[0] === "animation" || id.split(".")[0] === "morph" ||
      id.split(".")[0] === "expression" || id.split(".")[0] === "character" ? "expression" : id.split(".")[0],
      status: verified.indexOf(id) >= 0 ? "verified" : unsupported.indexOf(id) >= 0 ? "unsupported" : "documented_untested" };
  });

  var MOCK_PROV = { backend: "cloud", architecture: "chained", applied: false, uses_code27_cloud: ["llm", "vlm", "asr", "tts"],
    routes: ["llm", "vlm", "asr", "tts"].map(function (c) { return { capability: c, target: "company_cloud", model: null, provider: null }; }) };
  var CAP_PLAIN = { llm: "language model", vlm: "vision", asr: "speech recognition", tts: "CODIE's voice" };

  var MOCK_CONFIRMS = { tone: ["voice.playback"], roundtrip: ["voice.capture", "voice.playback"], lights: ["lights.switch"],
                        animate: ["animation.preview"], screen: ["screen.power"], expression: ["expression.test"] };
  // Which check can try out each capability (the "Try it" buttons on the Check step).
  var TRY = { "voice.playback": "tone", "voice.capture": "roundtrip", "lights.switch": "lights",
              "animation.preview": "animate", "screen.power": "screen", "expression.test": "expression" };

  var backend = LIVE ? {
    service: function () { return api("GET", "/v1/service"); },
    devices: function () { return api("GET", "/v1/devices").then(function (r) { return r.devices; }); },
    discover: function () { return api("POST", "/v1/discover").then(function (r) { return r; }); },
    probe: function (host, port) { return api("POST", "/v1/probe", { host: host, port: port }); },
    startPairing: function (d) { return api("POST", "/v1/pairing", { host: d.host, port: d.port }); },
    confirm: function (id, code) { return api("POST", "/v1/pairing/" + id + "/confirm", { code: code }).then(function (r) { return r.device; }); },
    capabilities: function (id) { return api("GET", "/v1/devices/" + id + "/capabilities").then(function (r) { return r.capabilities; }); },
    setMode: function (mode) { return api("PUT", "/v1/settings", { mode: mode }); },
    check: function (id, name) { return api("POST", "/v1/devices/" + id + "/checks/" + name); },
    unpair: function (id) { return api("DELETE", "/v1/devices/" + id); },
    recordWorks: function (id, caps, works) { return api("POST", "/v1/devices/" + id + "/confirmations", { capabilities: caps, works: works }); },
    provCatalog: function (id) { return api("GET", "/v1/devices/" + id + "/provider/catalog"); },
    provStatus: function (id) { return api("GET", "/v1/devices/" + id + "/provider"); },
    provProfile: function (id, body) { return api("POST", "/v1/devices/" + id + "/provider/profile", body); },
    provApply: function (id, body) { return api("POST", "/v1/devices/" + id + "/provider/apply", body); },
    provRestore: function (id) { return api("POST", "/v1/devices/" + id + "/provider/restore"); },
    stop: function () { return api("POST", "/v1/shutdown"); }
  } : {
    service: function () { return wait(50, { address: "http://127.0.0.1:2727", mode: "body", token_hint: "o27_9f3…b71a" }); },
    devices: function () { return wait(50, []); },
    discover: function () { return wait(600, { devices: [{ host: "192.168.1.42", port: 8081, name: "CODIE", firmware: "261125204", logged_in: true }] }); },
    probe: function (host, port) { return wait(300, { host: host, port: port, logged_in: true }); },
    startPairing: function () { return wait(300, { pairing_id: "mock" }); },
    confirm: function () { return wait(500, { device_id: "mock-device", name: "CODIE", host: "192.168.1.42", port: 8081, firmware: "261125204" }); },
    capabilities: function () { return wait(300, MOCK_CAPS); },
    setMode: function (mode) { return wait(100, { mode: mode }); },
    provCatalog: function () {
      return wait(200, { this_computer: "192.168.1.20", providers: [
        { id: "custom_openai_compatible", name: "Custom OpenAI-compatible", capabilities: ["llm", "vlm", "asr", "tts"], default_base_url: "", editable_base_url: true, key: "optional" },
        { id: "xai", name: "xAI (Grok)", capabilities: ["llm", "vlm"], default_base_url: "https://api.x.ai/v1", editable_base_url: false, key: "required" }] });
    },
    provStatus: function () { return wait(100, MOCK_PROV); },
    provProfile: function (id, body) {
      var bad = /localhost|127\.0\.0\.1/.test(body.base_url || "");
      return wait(700, { profile: { id: "mock-profile", provider_id: body.provider_id },
        test: bad ? { ok: false, models: [], error: "i/o timeout", hint: "CODIE can't use 'localhost': that means the device itself. Use this computer's network address." }
                  : { ok: true, models: ["qwen3:14b", "llama3.2:3b"], capabilities: { llm: "available", vlm: "unverified" } } });
    },
    provApply: function (id, body) {
      MOCK_PROV.applied = true;
      MOCK_PROV.routes.forEach(function (r) { if (body.capabilities.indexOf(r.capability) >= 0) { r.target = "provider"; r.model = body.model; r.provider = "custom_openai_compatible"; } });
      MOCK_PROV.uses_code27_cloud = MOCK_PROV.routes.filter(function (r) { return r.target === "company_cloud"; }).map(function (r) { return r.capability; });
      return wait(500, MOCK_PROV);
    },
    provRestore: function () {
      MOCK_PROV.applied = false;
      MOCK_PROV.routes.forEach(function (r) { r.target = "company_cloud"; r.model = null; r.provider = null; });
      MOCK_PROV.uses_code27_cloud = ["llm", "vlm", "asr", "tts"];
      return wait(400, Object.assign({ restored: true }, MOCK_PROV));
    },
    check: function (id, name) { return wait(900, { state: "completed", confirms: MOCK_CONFIRMS[name] || [] }); },
    recordWorks: function (id, caps, works) {
      if (works) MOCK_CAPS.forEach(function (c) { if (caps.indexOf(c.id) >= 0) { c.status = "verified"; c.confirmed_here = true; } });
      return wait(150, { recorded: caps });
    },
    unpair: function () { return wait(200, { removed: true }); },
    stop: function () { return wait(200, { stopping: true }); }
  };

  function run(label, promise) {
    data.busy = label; data.error = ""; render();
    return promise.then(function (v) { data.busy = ""; render(); return v; }, function (e) {
      data.busy = ""; data.error = e.message || String(e); render(); throw e;
    });
  }

  /* ----- rendering ----- */
  function renderTrack() {
    $("#track").innerHTML = STEPS.map(function (s, i) {
      var cls = i <= state.done ? "done" : i === state.step && !state.dashboard ? "current" : "upcoming";
      var mark = i <= state.done ? "&#10003;" : String(i + 1);
      return '<li class="' + cls + '"><button class="step" type="button" data-step="' + i + '"' +
        (i === state.step && !state.dashboard ? ' aria-current="step"' : "") + ">" +
        '<span class="hex-node">' + mark + "</span>" +
        '<span class="text"><span class="label">' + s.title + '</span><span class="sub">' + s.sub + "</span></span></button></li>";
    }).join("");
  }

  function header(i, title, lede) {
    return '<div><p class="eyebrow">Step ' + (i + 1) + " of 6</p><h1>" + title + '</h1><p class="lede">' + lede + "</p></div>";
  }

  function messages() {
    return (data.error ? '<div class="notice error" role="alert"><span><b>Something went wrong.</b> ' + esc(data.error) + "</span></div>" : "") +
      (data.note ? '<div class="notice"><span>' + esc(data.note) + "</span></div>" : "") +
      (data.busy ? '<div class="notice ok" role="status"><span>' + esc(data.busy) + "…</span></div>" : "");
  }

  function nav(nextLabel, disabled) {
    return '<div class="row" style="justify-content:space-between">' +
      (state.step > 0 ? '<button class="btn ghost" data-act="back" type="button">Back</button>' : "<span></span>") +
      '<button class="btn primary" data-act="next" type="button"' + (disabled || data.busy ? " disabled" : "") + ">" + nextLabel + "</button></div>";
  }

  // "Run" button and "Did it work?" question, shared by the Check and Test steps.
  function tryButton(check, label) {
    var r = data.results[check];
    return '<button class="btn ghost" type="button" data-check="' + check + '" style="min-height:32px;padding:0 12px"' +
      (r === "running" ? " disabled" : "") + ">" + (r === "running" ? "Running…" : label || "Try it") + "</button>";
  }
  function verdict(check) {
    var r = data.results[check];
    if (!r || r === "running") return "";
    if (r.state !== "completed") return '<span class="result fail">' + esc(r.error ? r.error.message : r.state) + "</span>";
    if (data.answers[check] === true) return '<span class="result ok">Confirmed</span>';
    if (data.answers[check] === false) return '<span class="result fail">Noted: didn\'t work</span>';
    return '<span class="row" style="gap:6px"><span class="muted" style="font-size:12.5px">Did it work?</span>' +
      '<button class="btn ghost" type="button" data-answer="yes" data-check="' + check + '" style="min-height:30px;padding:0 10px">Yes</button>' +
      '<button class="btn ghost" type="button" data-answer="no" data-check="' + check + '" style="min-height:30px;padding:0 10px">No</button></span>';
  }

  function hexIcon(path) {
    return '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + path + "</svg>";
  }

  var VIEWS = {
    find: function () {
      var several = data.found.length > 1;
      var list = data.found.map(function (d, i) {
        var chosen = data.selected === d;
        // Only offer selection when there's a choice to make.
        var attrs = several ? ' data-select="' + i + '" role="button" tabindex="0" aria-pressed="' + chosen + '" style="cursor:pointer"' : "";
        var tag = d.paired_device_id ? '<span class="tag accent">Paired</span>' : '<span class="tag">Not paired</span>';
        var actions = d.paired_device_id
          ? '<button class="btn ghost" type="button" data-act="unpair-card" style="min-height:34px;padding:0 14px">Unpair</button>' : "";
        return '<div class="panel sm' + (chosen ? " selected" : "") + '"' + attrs + '><div class="panel-body device-card" style="grid-template-columns:56px 1fr auto">' +
          '<span class="avatar">27</span><div><h3>' + esc(d.name || "CODIE") + '</h3><div class="kv"><span><b class="mono">' + esc(d.host) + ":" + esc(d.port) + "</b></span>" +
          (d.firmware ? "<span>Firmware <b>" + esc(d.firmware) + "</b></span>" : "") +
          "<span>Logged in <b>" + (d.logged_in === false ? "no" : "yes") + "</b></span></div></div>" +
          '<div class="row" style="justify-content:flex-end">' + tag + actions + "</div></div></div>";
      }).join("");
      var title = !data.scanned ? "Looking…" : data.found.length ? "Found " + data.found.length + " device" + (data.found.length > 1 ? "s" : "") : "No devices found";
      return header(0, "Find your device", "Open27 looks for CODE27 devices on your local network. Nothing leaves this network.") +
        messages() +
        '<div class="panel"><div class="panel-body stack">' +
        '<div class="row" style="justify-content:space-between"><h2>' + title + '</h2><button class="btn ghost" type="button" data-act="rescan"' + (data.busy ? " disabled" : "") + ">Scan again</button></div>" +
        list +
        (data.scanned && !data.found.length ? '<div class="notice warn"><span>Make sure CODIE is on and on the same network. On Windows, allow Python through the firewall for <b>private</b> networks, or enter its address below.</span></div>' : "") +
        '<hr class="divider"><details' + (data.scanned && !data.found.length ? " open" : "") + '><summary class="muted">Not listed? Enter its address</summary><div class="grid-2" style="margin-top:14px">' +
        '<div class="field"><label for="host">Address</label><input id="host" class="input mono" placeholder="192.168.1.42"></div>' +
        '<div class="field"><label for="port">Port</label><input id="port" class="input mono" value="8081"></div></div>' +
        '<div class="row" style="margin-top:12px"><button class="btn ghost" type="button" data-act="probe">Check address</button></div></details>' +
        "</div></div>" + nav(data.selected && data.selected.paired_device_id ? "Continue" : "Pair this device", !data.selected);
    },
    pair: function () {
      if (data.selected && data.selected.paired_device_id && !data.pairingId) {
        return header(1, "Already paired", "This computer and CODIE already trust each other, so there's nothing to do here.") +
          messages() +
          '<div class="panel"><div class="panel-body stack"><div class="notice ok"><span><b>Paired.</b> Open27 can talk to ' +
          esc(data.selected.name || "CODIE") + " at " + esc(data.selected.host) + ".</span></div>" +
          '<p class="muted" style="margin:0">Only pair again if CODIE stopped accepting this computer (for example after removing the app on the device).</p>' +
          '<div class="row"><button class="btn ghost" type="button" data-act="repair">Pair again</button></div></div></div>' +
          nav("Continue");
      }
      var boxes = "";
      for (var i = 0; i < 6; i++) boxes += '<input inputmode="numeric" maxlength="1" autocomplete="one-time-code" aria-label="Digit ' + (i + 1) + '">';
      return header(1, "Pair with CODIE", "Your device is now showing a six-digit code. Type it below. It proves you're standing next to it.") +
        messages() +
        '<div class="panel"><div class="panel-body stack">' +
        '<div class="field"><label>Pairing code</label><div class="code-boxes" id="code">' + boxes + "</div></div>" +
        '<div class="notice"><span>The first time, CODIE asks you to accept its <b>Workshop</b> terms on the screen. The code stays valid for 5 minutes, so there\'s no rush.</span></div>' +
        (data.pairingId ? "" : '<div class="row"><button class="btn ghost" type="button" data-act="restart-pairing">Show a new code</button></div>') +
        "</div></div>" + nav("Pair", !data.pairingId);
    },
    check: function () {
      var caps = data.capabilities || [];
      if (!caps.length) {
        return header(2, "Check what works", "Reading what this CODIE can do…") + messages() +
          '<div class="panel"><div class="panel-body"><p class="muted" style="margin:0">Reading the capability report…</p></div></div>' + nav("Continue", true);
      }
      var ready = caps.filter(function (c) { return c.status === "verified"; });
      var unconfirmed = caps.filter(function (c) { return c.status === "documented_untested"; });
      var unavailable = caps.filter(function (c) { return c.status === "unsupported"; });

      function badge(c, extra) {
        var cls = STATUS_CLASS[c.status] || "untested";
        var state = c.confirmed_here ? "Confirmed on this device" : cls === "verified" ? "Ready" : cls === "untested" ? "Not confirmed yet" : "Not available";
        return '<div class="cap ' + cls + '" title="' + esc(c.notes || "") + '"><span class="badge" aria-hidden="true"></span><span style="display:grid;gap:4px">' +
          '<span class="name">' + esc(CAP_NAMES[c.id] || c.id) + '</span><span class="state">' + state + "</span>" +
          '<span class="muted" style="font-size:12.5px;line-height:1.35">' + esc(c.description || "") + "</span>" + (extra || "") + "</span></div>";
      }
      function tryControls(c) {
        var check = TRY[c.id];
        if (!check) return '<span class="muted" style="font-size:12px">No quick test yet</span>';
        return '<span class="row" style="gap:8px;margin-top:4px">' + tryButton(check) + verdict(check) + "</span>";
      }
      return header(2, "Check what works",
        "This is what Open27 can do with your CODIE. Features marked “not confirmed yet” are in CODE27's documentation but haven't been checked on a real device. Try them here; your answers are remembered for this device.") +
        messages() +
        '<div class="panel sm"><div class="panel-body row" style="gap:28px">' +
        '<div class="stat"><span class="v">' + ready.length + '</span><span class="k">Ready</span></div>' +
        '<div class="stat"><span class="v">' + unconfirmed.length + '</span><span class="k">Not confirmed yet</span></div>' +
        '<div class="stat"><span class="v">' + unavailable.length + '</span><span class="k">Not available</span></div></div></div>' +
        (ready.length ? '<div class="cap-group"><h3>Ready to use</h3><div class="caps">' + ready.map(function (c) { return badge(c); }).join("") + "</div></div>" : "") +
        (unconfirmed.length ? '<div class="cap-group"><h3>Not confirmed yet: try them</h3><div class="caps">' +
          unconfirmed.map(function (c) { return badge(c, tryControls(c)); }).join("") + "</div></div>" : "") +
        (unavailable.length ? '<div class="cap-group"><h3>Not available</h3><p class="muted" style="margin:0 0 8px;font-size:13.5px">' +
          unavailable.map(function (c) { return esc(CAP_NAMES[c.id] || c.id) + (c.notes ? " (" + esc(c.notes) + ")" : ""); }).join(" · ") + "</p></div>" : "") +
        nav("Continue");
    },
    mode: function () {
      function card(key, title, icon, tag, points) {
        return '<div class="panel mode-card' + (state.mode === key ? " selected" : "") + '" data-mode="' + key + '" role="radio" tabindex="0" aria-checked="' + (state.mode === key) + '"><div class="panel-body">' +
          '<div class="row" style="justify-content:space-between"><span class="icon">' + icon + '</span><span class="tag' + (tag === "Recommended" ? " accent" : "") + '">' + tag + "</span></div>" +
          "<h2>" + title + "</h2><ul>" + points.map(function (p) { return "<li>" + p + "</li>"; }).join("") + "</ul></div></div>";
      }
      return header(3, "Choose a mode", "Who does the thinking? You can switch later, and both can be undone.") + messages() +
        '<div class="grid-2" role="radiogroup" aria-label="Mode">' +
        card("provider", "Your own AI model", hexIcon('<rect x="4" y="4" width="16" height="16" rx="2"/><path d="M9 9h6v6H9z"/>'), "No programming",
          ["CODIE keeps listening, talking, reacting and lip-syncing as it does now", "Its language model is one you pick: a server on your network (Ollama, LM Studio…) or a service such as Grok or OpenAI",
           "Speech recognition and CODIE's voice still use CODE27's cloud unless you route them elsewhere", "One button puts everything back"]) +
        card("body", "Your own app", hexIcon('<path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2M12 19v3"/>'), "For developers",
          ["Your own program does the thinking", "It records through CODIE's microphone, decides what to say, and speaks and moves through CODIE",
           "For people building their own companion software"]) +
        "</div>" + nav("Continue");
    },
    brain: function () {
      if (state.mode === "provider") return providerView();
      var masked = TOKEN ? TOKEN.slice(0, 7) + "…" + TOKEN.slice(-4) : (data.service.token_hint || "o27_…");
      return header(4, "Connect your brain", "Point your own app at Open27. It does the thinking; CODIE does the talking.") + messages() +
        '<div class="panel"><div class="panel-body stack">' +
        "<h2>Connect your application</h2><p class=\"muted\" style=\"margin:0\">Your application talks to Open27 with this token. Keep it private; anyone with it can control CODIE.</p>" +
        '<div class="field"><label for="token">Host token</label><div class="row" style="flex-wrap:nowrap"><input id="token" class="input mono" readonly value="' + esc(masked) + '"><button class="btn ghost" type="button" data-act="copy">Copy</button></div></div>' +
        '<div class="grid-2"><div class="field"><label>Service address</label><div class="input mono" style="display:flex;align-items:center">' + esc(data.service.address) + "</div></div>" +
        '<div class="field"><label>Reachable from</label><div class="input" style="display:flex;align-items:center">' + (data.service.lan ? "This network (token required)" : "This computer only") + "</div></div></div>" +
        '<div class="field"><label>Try it</label><div class="input mono" style="height:auto;white-space:pre-wrap;font-size:12.5px">curl -H "Authorization: Bearer &lt;token&gt;" ' + esc(data.service.address) + "/v1/devices</div></div>" +
        "</div></div>" + nav("Continue");
    },
    test: function () {
      function tile(title, desc, check) {
        var r = data.results[check];
        var note = r && r.data && r.data.name ? "Played: " + r.data.name + (r.data.context ? " (" + r.data.context + ")" : "") : "";
        return '<div class="panel test-tile"><div class="panel-body"><h3>' + title + '</h3><p class="muted" style="margin:0;font-size:13.5px">' + desc + "</p>" +
          '<div class="row" style="justify-content:space-between;gap:10px">' + tryButton(check, "Run") + verdict(check) + "</div>" +
          (note ? '<p class="muted mono" style="margin:0;font-size:12px">' + esc(note) + "</p>" : "") + "</div></div>";
      }
      return header(5, "Test it", "A few quick checks on the real device. Each one is safe and puts everything back afterwards. Tell us whether it worked; your answers fill in “Check what works”.") + messages() +
        '<div class="grid-2">' +
        tile("Play a tone", "A short, quiet tone through CODIE's speaker.", "tone") +
        tile("Record and play back", "Records 3 seconds from CODIE's microphone, then plays it back. Start talking right after pressing Run.", "roundtrip") +
        tile("Blink the lights", "Switches CODIE's lights off for a moment, then back on.", "lights") +
        tile("Move", "Plays a distinctive animation, like a dance or a spin.", "animate") +
        "</div>" + nav("Finish setup");
    }
  };

  /* ----- your own AI model ----- */
  function cloudLine(status) {
    var left = (status && status.uses_code27_cloud) || ["llm", "vlm", "asr", "tts"];
    if (!left.length) return "Nothing uses CODE27's cloud AI.";
    return "Still using CODE27's cloud: " + left.map(function (c) { return CAP_PLAIN[c] || c; }).join(", ") + ".";
  }

  function brainSummary(status) {
    var llm = status && status.routes ? status.routes.filter(function (r) { return r.capability === "llm"; })[0] : null;
    return llm && llm.target === "provider" ? (llm.model || "your model") : "CODE27's cloud";
  }

  var PLAIN_LABEL = "gap:8px;flex-wrap:nowrap;align-items:flex-start;text-transform:none;letter-spacing:normal;font-size:14px;font-weight:400";

  function providerView() {
    var p = data.prov;
    if (!p.catalog) {
      return header(4, "Connect your brain", "Reading which AI providers CODIE supports…") + messages() + nav("Continue", true);
    }
    var choice = p.catalog.filter(function (c) { return c.id === p.providerId; })[0] || p.catalog[0];
    var local = choice && choice.editable_base_url;
    var ip = p.thisComputer || "192.168.x.x";
    var options = p.catalog.map(function (c) {
      var label = c.editable_base_url ? "A server on your network (Ollama, LM Studio, llama.cpp…)" : c.name;
      return '<option value="' + esc(c.id) + '"' + (c.id === choice.id ? " selected" : "") + ">" + esc(label) + "</option>";
    }).join("");
    var t = p.test;
    var testBlock = !t ? "" : t.ok
      ? '<div class="notice ok"><span><b>CODIE reached it.</b> ' + t.models.length + " model" + (t.models.length === 1 ? "" : "s") + " available.</span></div>"
      : '<div class="notice error" role="alert"><span><b>CODIE couldn\'t use it.</b> ' + esc(t.error || "") + (t.hint ? "<br>" + esc(t.hint) : "") + "</span></div>";
    var applyBlock = "";
    if (t && t.ok) {
      var vlmOk = choice.capabilities.indexOf("vlm") >= 0;
      applyBlock = '<hr class="divider"><div class="grid-2">' +
        '<div class="field"><label for="prov-model">Model</label><select id="prov-model" class="input" data-prov="model">' +
        t.models.map(function (m) { return '<option' + (m === p.model ? " selected" : "") + ">" + esc(m) + "</option>"; }).join("") + "</select></div>" +
        '<div class="field"><label>What uses it</label><div class="stack" style="gap:6px">' +
        '<label class="row" style="' + PLAIN_LABEL + '"><input type="checkbox" checked disabled> Language model (what CODIE says)</label>' +
        (vlmOk ? '<label class="row" style="' + PLAIN_LABEL + '"><input type="checkbox" data-prov="vision"' + (p.vision ? " checked" : "") + "> Vision (what CODIE sees), if the model supports images</label>" : "") +
        "</div></div></div>" +
        '<p class="muted" style="margin:0;font-size:13.5px">' + esc(cloudLine({ uses_code27_cloud: ["asr", "tts"].concat(p.vision ? [] : ["vlm"]) })) +
        " Open27 saves CODIE's current settings first.</p>" +
        '<div class="row"><button class="btn primary" type="button" data-act="prov-apply"' + (data.busy ? " disabled" : "") + ">Use this model</button></div>";
    }
    var s = p.status;
    var statusBlock = !s || !s.applied ? "" :
      '<div class="panel sm"><div class="panel-body stack">' +
      '<div class="row" style="justify-content:space-between"><h3 style="margin:0">CODIE is thinking with ' + esc(brainSummary(s)) + '</h3><span class="tag accent">Active</span></div>' +
      '<p class="muted" style="margin:0;font-size:13.5px">' + esc(cloudLine(s)) + "</p>" +
      '<p style="margin:0">Say something to CODIE. ' + (p.worked === true ? '<span class="result ok">Confirmed</span>' : p.worked === false ? '<span class="result fail">Noted: didn\'t work</span>' :
        '<span class="row" style="gap:6px;display:inline-flex"><span class="muted">Did she answer?</span>' +
        '<button class="btn ghost" type="button" data-act="prov-yes" style="min-height:30px;padding:0 10px">Yes</button>' +
        '<button class="btn ghost" type="button" data-act="prov-no" style="min-height:30px;padding:0 10px">No</button></span>') + "</p>" +
      '<div class="row"><button class="btn ghost" type="button" data-act="prov-restore">Restore CODIE\'s previous settings</button></div></div></div>';
    return header(4, "Connect your brain", "Pick the AI model CODIE thinks with. CODIE connects to it directly, so it must be reachable from CODIE, not just from this computer.") + messages() +
      statusBlock +
      (s && s.applied ? '<details' + (p.test ? " open" : "") + '><summary class="muted">Change model or provider</summary><div style="margin-top:12px">' : "") +
      '<div class="panel"><div class="panel-body stack">' +
      '<div class="field"><label for="prov-id">Where is your model?</label><select id="prov-id" class="input" data-prov="providerId">' + options + "</select></div>" +
      (local ? '<div class="field"><label for="prov-url">Server address</label><input id="prov-url" class="input mono" data-prov="baseUrl" value="' + esc(p.baseUrl) +
        '" placeholder="http://' + esc(ip) + ':11434/v1"></div>' +
        '<div class="row" style="gap:8px"><button class="btn ghost" type="button" data-act="prov-ollama" style="min-height:32px;padding:0 12px">Ollama on this computer</button>' +
        '<button class="btn ghost" type="button" data-act="prov-lmstudio" style="min-height:32px;padding:0 12px">LM Studio on this computer</button></div>' +
        '<div class="notice"><span>Use this computer\'s network address (<b class="mono">' + esc(ip) + "</b>), not <span class=\"mono\">localhost</span>: to CODIE, localhost means itself. " +
        "The server must listen on the network: for Ollama, set <span class=\"mono\">OLLAMA_HOST=0.0.0.0</span> and restart it; in LM Studio, turn on “Serve on local network”. Your firewall must allow it too.</span></div>" : "") +
      '<div class="field"><label for="prov-key">API key ' + (choice.key === "required" ? "" : "(optional)") + '</label><input id="prov-key" class="input mono" type="password" autocomplete="off" spellcheck="false" placeholder="' +
      (choice.key === "required" ? "Required for this service" : "Leave empty for most local servers") + '"></div>' +
      '<p class="muted" style="margin:-6px 0 0;font-size:12.5px">The key is sent to CODIE and stored there. Open27 doesn\'t keep it.</p>' +
      '<div class="row"><button class="btn ' + (t && t.ok ? "ghost" : "primary") + '" type="button" data-act="prov-connect"' + (data.busy ? " disabled" : "") + ">Connect and test</button></div>" +
      testBlock + applyBlock + "</div></div>" + (s && s.applied ? "</div></details>" : "") + nav("Continue");
  }

  function loadProvider() {
    if (!data.deviceId) return Promise.resolve();
    return run("Reading CODIE's AI settings", Promise.all([backend.provCatalog(data.deviceId), backend.provStatus(data.deviceId)])).then(function (r) {
      data.prov.catalog = r[0].providers; data.prov.thisComputer = r[0].this_computer; data.prov.status = r[1];
      if (!data.prov.catalog.some(function (c) { return c.id === data.prov.providerId; }) && data.prov.catalog.length) data.prov.providerId = data.prov.catalog[0].id;
      render();
    });
  }

  function providerAction(a) {
    var p = data.prov;
    if (a === "prov-ollama" || a === "prov-lmstudio") {
      p.baseUrl = "http://" + (p.thisComputer || "192.168.x.x") + (a === "prov-ollama" ? ":11434/v1" : ":1234/v1"); render();
    } else if (a === "prov-connect") {
      var choice = p.catalog.filter(function (c) { return c.id === p.providerId; })[0];
      var keyField = $("#prov-key"), key = keyField ? keyField.value.trim() : "";
      if (choice.editable_base_url && !p.baseUrl.trim()) { data.error = "Enter the server's address."; render(); return; }
      if (choice.key === "required" && !key && !p.profileId) { data.error = "This service needs an API key."; render(); return; }
      var body = { provider_id: p.providerId, base_url: choice.editable_base_url ? p.baseUrl.trim() : undefined, api_key: key || undefined,
                   capabilities: choice.capabilities.indexOf("vlm") >= 0 ? ["llm", "vlm"] : ["llm"] };
      if (keyField) keyField.value = "";
      run("Asking CODIE to connect", backend.provProfile(data.deviceId, body)).then(function (r) {
        p.profileId = r.profile.id; p.test = r.test;
        if (r.test.ok && r.test.models.indexOf(p.model) < 0) p.model = r.test.models[0] || "";
        render();
      }, function () {});
    } else if (a === "prov-apply") {
      run("Switching CODIE to " + p.model, backend.provApply(data.deviceId, { profile_id: p.profileId, model: p.model, capabilities: p.vision ? ["llm", "vlm"] : ["llm"] }))
        .then(function (s) { p.status = s; p.worked = null; p.test = null; render(); }, function () {});
    } else if (a === "prov-restore") {
      run("Restoring CODIE's previous settings", backend.provRestore(data.deviceId)).then(function (s) {
        p.status = s; p.test = null; p.profileId = null; p.worked = null; data.note = "CODIE's previous AI settings are back."; render();
      }, function () {});
    } else if (a === "prov-yes" || a === "prov-no") { p.worked = a === "prov-yes"; render(); }
  }

  function dashboard() {
    var caps = data.capabilities || [];
    var verified = caps.filter(function (c) { return c.status === "verified"; }).length;
    var d = data.device || {};
    var ps = data.prov.status;
    var lede = state.mode === "provider"
      ? (ps && ps.applied ? "CODIE is thinking with <b>" + esc(brainSummary(ps)) + "</b>. " + esc(cloudLine(ps))
         : "Your own AI model isn't connected yet. Open “Connect your brain” to set it up.")
      : "Open27 is running in <b>body mode</b>. Your application can now use CODIE as its body.";
    var brainPanel = ps && ps.applied
      ? '<div class="panel sm"><div class="panel-body row" style="justify-content:space-between"><span><b>Brain:</b> ' + esc(brainSummary(ps)) +
        ' <span class="muted">(Open27 changed CODIE\'s AI settings)</span></span><button class="btn ghost" type="button" data-act="prov-restore">Restore previous settings</button></div></div>' : "";
    return '<div><p class="eyebrow">Ready</p><h1>' + esc(d.name || "CODIE") + ' is connected</h1><p class="lede">' + lede + "</p></div>" +
      messages() + brainPanel +
      '<div class="stats">' +
      '<div class="panel sm"><div class="panel-body stat"><span class="v">' + (d.online === false ? "Offline" : "Online") + '</span><span class="k">' + esc(d.host || "Device") + "</span></div></div>" +
      '<div class="panel sm"><div class="panel-body stat"><span class="v">' + verified + " / " + caps.length + '</span><span class="k">Verified features</span></div></div>' +
      '<div class="panel sm"><div class="panel-body stat"><span class="v">' + esc(state.mode.charAt(0).toUpperCase() + state.mode.slice(1)) + '</span><span class="k">Mode</span></div></div>' +
      '<div class="panel sm"><div class="panel-body stat"><span class="v mono" style="font-size:18px">' + esc(data.service.address.replace(/^https?:\/\//, "")) + '</span><span class="k">Service</span></div></div></div>' +
      '<div class="panel"><div class="panel-body stack"><div class="row" style="justify-content:space-between"><h2>Recent events</h2><span class="tag accent">' + (LIVE ? "Live" : "Sample") + "</span></div>" +
      (data.events.length ? data.events.map(function (e) {
        return '<div class="row mono muted" style="gap:14px"><span class="tag">' + esc(e.time) + "</span>" + esc(e.text) + "</div>";
      }).join("") : '<p class="muted" style="margin:0">Waiting for events… talk to CODIE or run a test.</p>') +
      '</div></div><div class="row" style="justify-content:space-between"><div class="row"><button class="btn ghost" type="button" data-act="restart">Run setup again</button>' +
      '<button class="btn ghost" type="button" data-act="unpair">Unpair</button></div>' +
      '<button class="btn ghost" type="button" data-act="stop" title="Stops the Open27 service on this computer">Stop Open27</button></div>';
  }

  function render() {
    renderTrack();
    var pill = $("#device-status");
    var paired = !!data.deviceId;
    pill.className = "status-pill" + (paired ? " online" : data.selected ? " warn" : "");
    $(".txt", pill).textContent = paired ? ((data.device && data.device.name) || "CODIE") + " online" : data.selected ? "Not paired" : "No device";
    var focused = document.activeElement && document.activeElement.closest && document.activeElement.closest("#code") ? Array.prototype.indexOf.call($("#code").children, document.activeElement) : -1;
    var codes = $("#code") ? Array.prototype.map.call($("#code").children, function (i) { return i.value; }) : null;
    view.innerHTML = '<div class="stack">' + (state.dashboard ? dashboard() : VIEWS[STEPS[state.step].key]()) + "</div>";
    if ($("#code")) {
      var inputs = $("#code").children;
      if (codes) Array.prototype.forEach.call(inputs, function (input, i) { input.value = codes[i] || ""; });
      (inputs[focused >= 0 ? focused : 0] || inputs[0]).focus();
    }
  }

  /* ----- flows ----- */
  function scan() {
    data.scanned = false; data.note = "";
    return run("Looking for devices", backend.discover()).then(function (r) {
      data.found = r.devices || []; data.scanned = true;
      if (r.note) data.note = r.note;
      if (data.found.length === 1) data.selected = data.found[0];
      render();
    }, function () { data.scanned = true; render(); });
  }

  function startPairing() {
    data.pairingId = null;
    return run("Asking CODIE for a code", backend.startPairing(data.selected)).then(function (r) { data.pairingId = r.pairing_id; render(); });
  }

  function loadCapabilities() {
    if (!data.deviceId) return Promise.resolve();
    return run("Reading the capability report", backend.capabilities(data.deviceId)).then(function (caps) { data.capabilities = caps; render(); });
  }

  function enter(step) {
    state.step = step; state.dashboard = false; data.error = ""; render();
    if (STEPS[step].key === "find" && !data.scanned) scan();
    if (STEPS[step].key === "pair" && !data.pairingId && data.selected && !data.selected.paired_device_id) startPairing().catch(function () {});
    if (STEPS[step].key === "check" && !data.capabilities) loadCapabilities().catch(function () {});
    if (STEPS[step].key === "brain" && state.mode === "provider" && !data.prov.catalog) loadProvider().catch(function () {});
  }

  function finishSetup() {
    state.done = STEPS.length - 1; state.dashboard = true;
    try { localStorage.setItem("open27-setup-done", "1"); } catch (e) {}
    render();
    openEvents();
    if (data.deviceId) backend.provStatus(data.deviceId).then(function (s) { data.prov.status = s; render(); }, function () {});
  }

  var socket = null;
  function eventText(e) {
    if (e.topic === "command.result" && e.data) return e.data.command + ": " + e.data.state;
    if (e.topic === "character_model" && e.data) return "character: slot " + e.data.slot_number + (e.data.loading ? " loading" : " loaded");
    if (e.topic === "chat_turn" && e.data) return "conversation: " + (e.data.state || "update");
    if (e.topic === "provider.applied" || e.topic === "provider.restored") {
      if (e.data) data.prov.status = e.data;
      return e.topic === "provider.applied" ? "brain: " + brainSummary(e.data) : "brain: previous settings restored";
    }
    return (e.source === "device" ? "device: " : "") + e.topic;
  }
  function openEvents() {
    if (!LIVE || socket || !data.deviceId) return;
    var url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/v1/events?token=" + encodeURIComponent(TOKEN) +
      "&device_id=" + encodeURIComponent(data.deviceId) + "&topics=chat_turn,chat_history,character_model";
    socket = new WebSocket(url);
    socket.onmessage = function (m) {
      var e = JSON.parse(m.data), t = new Date(e.at_ms || Date.now());
      data.events.unshift({ time: ("0" + t.getHours()).slice(-2) + ":" + ("0" + t.getMinutes()).slice(-2), text: eventText(e) });
      data.events = data.events.slice(0, 8);
      if (state.dashboard) render();
    };
    socket.onclose = function () { socket = null; if (state.dashboard) setTimeout(openEvents, 3000); };
  }

  document.addEventListener("click", function (e) {
    var t = e.target;
    var stepBtn = t.closest("[data-step]");
    if (stepBtn) { enter(+stepBtn.dataset.step); return; }
    var pick = t.closest("[data-select]");
    if (pick) { data.selected = data.found[+pick.dataset.select]; data.pairingId = null; render(); return; }
    var modeCard = t.closest("[data-mode]");
    if (modeCard) { state.mode = modeCard.dataset.mode; render(); return; }
    var answer = t.closest("[data-answer]");
    if (answer) {
      var which = answer.dataset.check, works = answer.dataset.answer === "yes", res = data.results[which];
      data.answers[which] = works; render();
      backend.recordWorks(data.deviceId, (res && res.confirms) || [], works).then(function () {
        return backend.capabilities(data.deviceId);
      }).then(function (caps) { data.capabilities = caps; render(); }, function (err) { data.error = err.message; render(); });
      return;
    }
    var checkBtn = t.closest("[data-check]");
    if (checkBtn) {
      var name = checkBtn.dataset.check;
      delete data.answers[name];
      data.results[name] = "running"; render();
      backend.check(data.deviceId, name).then(function (r) { data.results[name] = r; render(); },
        function (err) { data.results[name] = { state: "failed", error: { message: err.message } }; render(); });
      return;
    }
    var act = t.closest("[data-act]");
    if (!act) return;
    var a = act.dataset.act;
    if (a.indexOf("prov-") === 0) { providerAction(a); return; }
    if (a === "back") enter(Math.max(0, state.step - 1));
    else if (a === "rescan") scan();
    else if (a === "restart-pairing" || a === "repair") startPairing().catch(function () {});
    else if (a === "unpair-card") {
      var target = data.selected && data.selected.paired_device_id;
      if (!target) return;
      run("Unpairing", backend.unpair(target)).then(function () {
        try { localStorage.removeItem("open27-setup-done"); } catch (err) {}
        data.selected.paired_device_id = null;
        data.deviceId = null; data.device = null; data.capabilities = null; data.pairingId = null;
        data.results = {}; data.answers = {}; state.done = -1;
        if (socket) { socket.onclose = null; socket.close(); socket = null; }
        render();
      }, function () {});
    }
    else if (a === "probe") {
      var host = ($("#host").value || "").trim(), port = +($("#port").value || 8081);
      if (!host) { data.error = "Enter the device's address."; render(); return; }
      run("Checking " + host, backend.probe(host, port)).then(function (r) {
        var d = { host: host, port: port, name: "CODIE", logged_in: r.logged_in };
        data.found.push(d); data.selected = d; data.scanned = true; render();
      }, function () {});
    } else if (a === "copy") {
      (navigator.clipboard ? navigator.clipboard.writeText(TOKEN || "o27_sample_token") : Promise.reject()).then(function () {
        data.note = "Token copied."; render();
      }, function () { data.note = "Copy didn't work here; run `open27 token` in a terminal instead."; render(); });
    } else if (a === "restart") { state.dashboard = false; enter(0); }
    else if (a === "unpair") {
      run("Unpairing", backend.unpair(data.deviceId)).then(function () {
        try { localStorage.removeItem("open27-setup-done"); } catch (err) {}
        data.deviceId = null; data.device = null; data.capabilities = null; data.selected = null; data.pairingId = null;
        state.done = -1; if (socket) socket.close(); enter(0);
      }, function () {});
    } else if (a === "stop") {
      run("Stopping Open27", backend.stop()).then(function () {
        if (socket) { socket.onclose = null; socket.close(); }
        view.innerHTML = '<div class="stack"><div><p class="eyebrow">Stopped</p><h1>Open27 has stopped</h1>' +
          '<p class="lede">You can close this tab. Start it again with the Open27 shortcut, or <span class="mono">open27 serve --open</span>.</p></div></div>';
        $("#device-status").className = "status-pill";
        $(".txt", $("#device-status")).textContent = "Stopped";
      }, function () {});
    } else if (a === "next") next();
  });

  function next() {
    var key = STEPS[state.step].key;
    if (key === "find") {
      var paired = data.selected && data.selected.paired_device_id;
      state.done = Math.max(state.done, 0);
      if (paired) { data.deviceId = paired; data.device = data.selected; data.capabilities = null; }
      enter(1);
    } else if (key === "pair") {
      if (!$("#code")) { state.done = Math.max(state.done, 1); enter(2); return; } // already paired
      var code = Array.prototype.map.call($("#code").children, function (i) { return i.value; }).join("");
      if (!/^\d{6}$/.test(code)) { data.error = "Type all six digits shown on CODIE."; render(); return; }
      run("Pairing", backend.confirm(data.pairingId, code)).then(function (device) {
        data.device = device; data.deviceId = device.device_id; data.pairingId = null;
        if (data.selected) data.selected.paired_device_id = device.device_id;
        state.done = Math.max(state.done, 1); data.capabilities = null; enter(2);
      }, function () {});
    } else if (key === "mode") {
      run("Saving", backend.setMode(state.mode)).then(function () { state.done = Math.max(state.done, 3); enter(4); },
        function () { state.mode = "body"; render(); });
    } else if (key === "test") finishSetup();
    else { state.done = Math.max(state.done, state.step); enter(state.step + 1); }
  }

  // Provider form fields keep their values across re-renders (the API key field is deliberately not kept).
  function provField(e) {
    var f = e.target.dataset && e.target.dataset.prov;
    if (!f) return false;
    var p = data.prov;
    if (f === "vision") p.vision = e.target.checked;
    else p[f] = e.target.value;
    if (f === "providerId") { p.test = null; p.profileId = null; p.baseUrl = ""; data.error = ""; render(); }
    else if (f === "vision") render();
    return true;
  }
  document.addEventListener("change", provField);

  document.addEventListener("input", function (e) {
    if (e.target.dataset && e.target.dataset.prov === "baseUrl") { data.prov.baseUrl = e.target.value; return; }
    if (!e.target.closest("#code")) return;
    var input = e.target, digits = input.value.replace(/\D/g, "");
    if (digits.length > 1) { // pasted code: spread it across the boxes
      var boxes = $("#code").children;
      for (var i = 0; i < 6; i++) boxes[i].value = digits[i] || "";
      boxes[Math.min(digits.length, 6) - 1].focus();
      return;
    }
    input.value = digits;
    if (digits && input.nextElementSibling) input.nextElementSibling.focus();
  });

  document.addEventListener("keydown", function (e) {
    var card = e.target.closest("[data-mode]");
    if (card && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); state.mode = card.dataset.mode; render(); }
    var sel = e.target.closest("[data-select]");
    if (sel && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); sel.click(); }
    if (e.target.closest("#code")) {
      if (e.key === "Backspace" && !e.target.value && e.target.previousElementSibling) e.target.previousElementSibling.focus();
      if (e.key === "Enter") next();
    }
  });

  /* ----- colours: hue / saturation / brightness, presets, drift ----- */
  var root = document.documentElement;
  var DEFAULT_COLOURS = { h: 150, s: 76, v: 45, drift: false };
  var colours = Object.assign({}, DEFAULT_COLOURS);
  try { Object.assign(colours, JSON.parse(localStorage.getItem("open27-colours") || "{}")); } catch (err) {}
  var reduceMotion = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  var driftFrame = null, lastTick = 0, lastSave = 0;

  function lightness() {
    // Brightness maps to a range that keeps text readable in each theme.
    return root.getAttribute("data-theme") === "light" ? 20 + colours.v * 0.25 : 38 + colours.v * 0.4;
  }

  function applyColours() {
    var l = lightness();
    root.style.setProperty("--h", String(Math.round(colours.h) % 360));
    root.style.setProperty("--s", colours.s + "%");
    root.style.setProperty("--l", l.toFixed(1) + "%");
    root.style.setProperty("--accent-ink", l > 50 ? "hsl(" + Math.round(colours.h) + " 60% 7%)" : "#ffffff");
    $("#hue").value = Math.round(colours.h) % 360;
    $("#sat").value = colours.s;
    $("#lit").value = colours.v;
    $("#hue-out").textContent = Math.round(colours.h) % 360 + "°";
    $("#sat-out").textContent = colours.s + "%";
    $("#lit-out").textContent = colours.v + "%";
    $("#drift").checked = !!colours.drift && !reduceMotion;
  }

  function saveColours() {
    try { localStorage.setItem("open27-colours", JSON.stringify(colours)); } catch (err) {}
  }

  function tick(now) {
    if (!colours.drift) { driftFrame = null; return; }
    if (lastTick) colours.h = (colours.h + (now - lastTick) * 0.006) % 360; // one full cycle per minute
    lastTick = now;
    applyColours();
    if (now - lastSave > 3000) { saveColours(); lastSave = now; }
    driftFrame = requestAnimationFrame(tick);
  }

  function setDrift(on) {
    colours.drift = on && !reduceMotion;
    lastTick = 0;
    if (colours.drift && !driftFrame) driftFrame = requestAnimationFrame(tick);
    applyColours();
    saveColours();
  }

  [["hue", "h"], ["sat", "s"], ["lit", "v"]].forEach(function (pair) {
    $("#" + pair[0]).addEventListener("input", function (e) {
      if (pair[1] === "h" && colours.drift) setDrift(false); // grabbing the hue stops the drift
      colours[pair[1]] = +e.target.value;
      applyColours();
      saveColours();
    });
  });

  $("#drift").addEventListener("change", function (e) { setDrift(e.target.checked); });

  $("#presets").addEventListener("click", function (e) {
    var btn = e.target.closest("[data-preset]");
    if (!btn) return;
    if (btn.dataset.preset === "drift") { setDrift(true); return; }
    var p = btn.dataset.preset.split(",").map(Number);
    colours.h = p[0]; colours.s = p[1]; colours.v = p[2];
    setDrift(false);
  });

  $("#reset-colours").addEventListener("click", function () {
    colours = Object.assign({}, DEFAULT_COLOURS);
    setDrift(false);
  });

  if (reduceMotion) {
    $("#drift").disabled = true;
    $("#drift-note").textContent = "Off because your system asks for reduced motion";
  }

  var panel = $("#customizer"), opener = $("#customize-toggle");
  function showPanel(open) {
    panel.hidden = !open;
    opener.setAttribute("aria-expanded", String(open));
    if (open) $("#hue").focus();
  }
  opener.addEventListener("click", function () { showPanel(panel.hidden); });
  $("#close-customizer").addEventListener("click", function () { showPanel(false); opener.focus(); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !panel.hidden) { showPanel(false); opener.focus(); } });
  document.addEventListener("pointerdown", function (e) {
    if (!panel.hidden && !panel.contains(e.target) && !opener.contains(e.target)) showPanel(false);
  });

  $("#theme-toggle").addEventListener("click", function () {
    var nextTheme = root.getAttribute("data-theme") === "light" ? "dark" : "light";
    root.setAttribute("data-theme", nextTheme);
    try { localStorage.setItem("open27-theme", nextTheme); } catch (err) {}
    applyColours(); // brightness range differs per theme
  });

  applyColours();
  if (colours.drift && !reduceMotion) driftFrame = requestAnimationFrame(tick);

  /* ----- start ----- */
  Promise.all([backend.service(), backend.devices()]).then(function (r) {
    data.service = Object.assign(data.service, r[0] || {});
    state.mode = data.service.mode || "body";
    var devices = r[1] || [];
    if (devices.length) {
      data.device = devices[0]; data.deviceId = devices[0].device_id;
      data.selected = { host: devices[0].host, port: devices[0].port, name: devices[0].name, firmware: devices[0].firmware,
                        logged_in: true, paired_device_id: devices[0].device_id };
      data.found = [data.selected]; data.scanned = true; state.done = 1;
      var setupDone = false;
      try { setupDone = localStorage.getItem("open27-setup-done") === "1"; } catch (e) {}
      if (setupDone) { loadCapabilities().then(finishSetup, finishSetup); return; }
      enter(2);
    } else enter(0);
  }, function (err) { data.error = err.message; enter(0); });
})();
