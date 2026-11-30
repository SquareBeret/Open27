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
    { key: "brain", title: "Who does the thinking", sub: "Jobs, services, privacy" },
    { key: "check", title: "Check", sub: "Automatic, hands-off" }
  ];
  var STEP_INDEX = {};
  STEPS.forEach(function (s, i) { STEP_INDEX[s.key] = i; });

  // state.diag: the Testing & diagnostics screen, opened from the dashboard.
  var state = { step: 0, done: -1, mode: "body", dashboard: false, diag: false };
  var data = {
    found: [], scanned: false, selected: null, pairingId: null, deviceId: null, device: null,
    capabilities: null, service: { address: "http://127.0.0.1:2727", mode: "body" },
    results: {}, answers: {}, events: [], busy: "", error: "", note: "",
    // online: does CODIE answer right now (null until first asked). auto: the automatic checks.
    online: null, auto: { running: false, items: [] },
    // "Who does the thinking": saved services and where each job runs. API keys are never kept here:
    // they're read from their field when a service is saved.
    brain: { loaded: false, catalog: null, thisComputer: null, services: [], status: null, draft: null,
             models: {}, tests: {}, form: null, menu: null, worked: null }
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

  // Sample data for the page without a running service.
  var MOCK_CATALOG = [
    { id: "custom_openai_compatible", name: "Custom OpenAI-compatible", capabilities: ["llm", "vlm", "asr", "tts"], default_base_url: "", editable_base_url: true, local_server: true, key: "optional" },
    { id: "qwen", name: "Alibaba Cloud (Qwen)", capabilities: ["llm", "vlm", "asr", "tts"], default_base_url: "https://dashscope-intl.aliyuncs.com", editable_base_url: true, local_server: false, key: "required" },
    { id: "anthropic", name: "Anthropic (Claude)", capabilities: ["llm", "vlm"], default_base_url: "https://api.anthropic.com/v1", editable_base_url: false, key: "required" },
    { id: "openai", name: "OpenAI", capabilities: ["llm", "vlm", "asr", "tts"], default_base_url: "https://api.openai.com/v1", editable_base_url: false, key: "required" },
    { id: "xai", name: "xAI (Grok)", capabilities: ["llm", "vlm"], default_base_url: "https://api.x.ai/v1", editable_base_url: false, key: "required" }];
  var MOCK_SERVICES = [
    { id: "s-ollama", name: "Ollama on my PC", provider_id: "custom_openai_compatible", base_url: "http://192.168.1.20:11434/v1", is_app: false, has_key: false },
    { id: "s-grok", name: "Grok", provider_id: "xai", base_url: "", is_app: false, has_key: true }];
  var MOCK_ROUTES = { llm: { target: "provider", service_id: "s-ollama", model: "qwen3:14b" }, vlm: { target: "company_cloud" },
                      asr: { target: "company_cloud" }, tts: { target: "company_cloud" } };
  var mockApplied = true;
  var MOCK_CONFIGS = [{ id: "c-private", name: "Private evenings", orchestrator: "codie", problems: {},
                        routes: { llm: { target: "service", service_id: "s-ollama", model: "qwen3:14b" }, asr: { target: "cloud" }, tts: { target: "cloud" }, vlm: { target: "cloud" } } }];
  function mockRouting() {
    var routes = ["llm", "vlm", "asr", "tts"].map(function (c) {
      var r = MOCK_ROUTES[c], svc = MOCK_SERVICES.filter(function (x) { return x.id === r.service_id; })[0];
      return { capability: c, target: r.target, model: r.model || null, voice: r.voice || null, service_id: svc ? svc.id : null,
               service_name: svc ? svc.name : null, provider: svc ? svc.provider_id : null, base_url: svc ? svc.base_url : null };
    });
    return { backend: "cloud", architecture: "chained", applied: mockApplied, routes: routes, in_charge: state.mode === "body" ? "app" : "codie",
             uses_code27_cloud: routes.filter(function (r) { return r.target === "company_cloud"; }).map(function (r) { return r.capability; }) };
  }
  var MOCK_CONFIRMS = { tone: ["voice.playback"], roundtrip: ["voice.capture", "voice.playback"], lights: ["lights.switch"],
                        animate: ["animation.preview"], screen: ["screen.power"], expression: ["expression.test"] };
  // Feature Test rows: the check that runs, the capability it shows (first one) and any others it tries out,
  // and the picker it needs. auto: the check verifies itself, so there's no "Did it work?" question.
  var FEATURE_TESTS = [
    { group: "Voice", check: "tone", title: "Speaker", desc: "Plays a short, quiet tone through CODIE's speaker.", caps: ["voice.playback"] },
    { group: "Voice", check: "roundtrip", title: "Microphone", desc: "Records 3 seconds from CODIE's microphone, then plays it back. Start talking right after pressing Run.", caps: ["voice.capture", "voice.playback"] },
    { group: "System", check: "proactive", title: "Proactive control", auto: true, desc: "Turns CODIE's own conversation off, checks it reads back off, then restores it exactly. Open27 checks this by itself.", caps: ["system.proactive_control"] },
    { group: "Screen", check: "screen", title: "Screen power", desc: "Turns CODIE's screen off for 2 seconds, then back on.", caps: ["screen.power"] },
    { group: "Screen", check: "dim", title: "Brightness", desc: "Dims the screen (or brightens it, if it's already low) for 2 seconds, then puts it back.", caps: ["screen.brightness"] },
    { group: "Screen", check: "image", title: "Show an image", desc: "Shows an Open27 test card (green and dark stripes) for 5 seconds.", caps: ["screen.image"] },
    { group: "Character", check: "character", title: "Switch character", picker: "slot", desc: "Switches to the character you choose and waits for it to load. This one doesn't switch back: run it again with the original character to return.", caps: ["character.switch"] },
    { group: "Character", check: "outfit", title: "Outfit", picker: "cloth", desc: "Puts on the outfit you choose for 4 seconds, then the original one again.", caps: ["character.outfit"] },
    { group: "Lights", check: "lights", title: "Light switch", desc: "Switches all of CODIE's lights off for 3 seconds (normal and reactive), then back as they were.", caps: ["lights.switch"] },
    { group: "Lights", check: "light_pattern", title: "Light patterns", picker: "project", desc: "Previews a light pattern for 5 seconds, then goes back to CODIE's own lights. Open27's test pattern is solid green.", caps: ["lights.projects"] },
    { group: "Animation", check: "animate", title: "Play an animation", picker: "animation", desc: "Choose a mood or action, then an animation from CODIE's library, and play it. This also checks that the library can be searched.", caps: ["animation.preview", "animation.find"] },
    { group: "Animation", check: "preference", title: "Animation preferences", auto: true, desc: "Tags one animation, checks the tag reads back, then removes it. Open27 checks this by itself.", caps: ["animation.preferences"] },
    { group: "Face", check: "morph", title: "Blend shape", picker: "morph", desc: "Sets the blend shape you choose fully on for 2 seconds, then resets it.", caps: ["morph.preview"] },
    { group: "Face", check: "expression", title: "Expression", picker: "channel", desc: "Holds the expression you choose for 3 seconds.", caps: ["expression.test"] }
  ];
  // Features CODIE can't do through its API: shown as not applicable with the report's reason.
  var NO_TEST = [
    { group: "Animation", cap: "animation.custom", title: "Custom animations" },
    { group: "Movement", cap: "movement.rotate", title: "Rotate the base" },
    { group: "Movement", cap: "movement.face_tracking", title: "Face tracking" }
  ];

  var backend = LIVE ? {
    service: function () { return api("GET", "/v1/service"); },
    devices: function () { return api("GET", "/v1/devices").then(function (r) { return r.devices; }); },
    discover: function () { return api("POST", "/v1/discover").then(function (r) { return r; }); },
    probe: function (host, port) { return api("POST", "/v1/probe", { host: host, port: port }); },
    startPairing: function (d) { return api("POST", "/v1/pairing", { host: d.host, port: d.port }); },
    confirm: function (id, code) { return api("POST", "/v1/pairing/" + id + "/confirm", { code: code }).then(function (r) { return r.device; }); },
    capabilities: function (id) { return api("GET", "/v1/devices/" + id + "/capabilities").then(function (r) { return r.capabilities; }); },
    setMode: function (mode) { return api("PUT", "/v1/settings", { mode: mode }); },
    check: function (id, name, params) { return api("POST", "/v1/devices/" + id + "/checks/" + name, params ? { params: params } : undefined); },
    checkRuns: function (id) { return api("GET", "/v1/devices/" + id + "/checks").then(function (r) { return r.runs || {}; }); },
    checkOptions: function (id, name, query) {
      var qs = query ? "?" + Object.keys(query).map(function (k) { return encodeURIComponent(k) + "=" + encodeURIComponent(query[k]); }).join("&") : "";
      return api("GET", "/v1/devices/" + id + "/checks/" + name + "/options" + qs);
    },
    unpair: function (id) { return api("DELETE", "/v1/devices/" + id); },
    recordWorks: function (id, caps, works) { return api("POST", "/v1/devices/" + id + "/confirmations", { capabilities: caps, works: works }); },
    provCatalog: function (id) { return api("GET", "/v1/devices/" + id + "/provider/catalog"); },
    provRestore: function (id) { return api("POST", "/v1/devices/" + id + "/provider/restore"); },
    services: function () { return api("GET", "/v1/services"); },
    createService: function (body) { return api("POST", "/v1/services", body); },
    updateService: function (sid, body) { return api("PUT", "/v1/services/" + sid, body); },
    deleteService: function (sid) { return api("DELETE", "/v1/services/" + sid); },
    testService: function (id, sid) { return api("POST", "/v1/devices/" + id + "/services/" + sid + "/test"); },
    routing: function (id) { return api("GET", "/v1/devices/" + id + "/routing"); },
    applyRouting: function (id, body) { return api("POST", "/v1/devices/" + id + "/routing", body); },
    setInCharge: function (id, who) { return api("PUT", "/v1/devices/" + id + "/in-charge", { who: who }); },
    stop: function () { return api("POST", "/v1/shutdown"); },
    restart: function () { return api("POST", "/v1/restart"); },
    reachability: function (body) { return api("POST", "/v1/reachability", body); },
    autostart: function () { return api("GET", "/v1/autostart"); },
    setAutostart: function (on) { return api("PUT", "/v1/autostart", { enabled: on }); },
    setAutoFallback: function (on) { return api("PUT", "/v1/settings", { auto_fallback: on }); },
    configurations: function () { return api("GET", "/v1/configurations"); },
    saveConfiguration: function (body) { return api("POST", "/v1/configurations", body); },
    deleteConfiguration: function (id) { return api("DELETE", "/v1/configurations/" + id); },
    online: function (id) { return api("GET", "/v1/devices/" + id + "/online").then(function (r) { return r.online; }); },
    setSetup: function (id, finished) { return api("PUT", "/v1/devices/" + id + "/setup", { finished: finished }); },
    log: function (id, since) { return api("GET", "/v1/log?device_id=" + encodeURIComponent(id) + "&limit=200&since=" + (since || 0)); },
    setLogInterval: function (n) { return api("PUT", "/v1/settings", { log_interval_s: n }); },
    health: function () { return fetch("/v1/health", { cache: "no-store" }).then(function (r) { return r.json(); }); }
  } : {
    service: function () { return wait(50, { address: "http://127.0.0.1:2727", mode: "body", token_hint: "o27_9f3…b71a" }); },
    devices: function () { return wait(50, []); },
    discover: function () { return wait(600, { devices: [{ host: "192.168.1.42", port: 8081, name: "CODIE", firmware: "261125204", logged_in: true }] }); },
    probe: function (host, port) { return wait(300, { host: host, port: port, logged_in: true }); },
    startPairing: function () { return wait(300, { pairing_id: "mock" }); },
    confirm: function () { return wait(500, { device_id: "mock-device", name: "CODIE", host: "192.168.1.42", port: 8081, firmware: "261125204" }); },
    capabilities: function () { return wait(300, MOCK_CAPS); },
    setMode: function (mode) { return wait(100, { mode: mode }); },
    provCatalog: function () { return wait(150, { this_computer: "192.168.1.20", providers: MOCK_CATALOG }); },
    provRestore: function () {
      mockApplied = false;
      ["llm", "vlm", "asr", "tts"].forEach(function (c) { MOCK_ROUTES[c] = { target: "company_cloud" }; });
      return wait(400, Object.assign({ restored: true }, mockRouting()));
    },
    services: function () { return wait(80, { services: MOCK_SERVICES.slice() }); },
    createService: function (body) {
      var svc = { id: "s-" + Date.now().toString(36), name: body.name, provider_id: body.provider_id, base_url: body.base_url || "",
                  is_app: !!body.is_app, has_key: !!body.api_key };
      MOCK_SERVICES.push(svc);
      return wait(200, svc);
    },
    updateService: function (sid, body) {
      var svc = MOCK_SERVICES.filter(function (x) { return x.id === sid; })[0];
      svc.name = body.name; svc.base_url = body.base_url || ""; svc.is_app = !!body.is_app;
      if (body.api_key) svc.has_key = true;
      return wait(200, svc);
    },
    deleteService: function (sid) { MOCK_SERVICES = MOCK_SERVICES.filter(function (x) { return x.id !== sid; }); return wait(150, { deleted: true }); },
    testService: function (id, sid) {
      var svc = MOCK_SERVICES.filter(function (x) { return x.id === sid; })[0];
      var bad = /localhost|127\.0\.0\.1/.test(svc.base_url || "");
      var models = svc.provider_id === "custom_openai_compatible" ? ["qwen3:14b", "llama3.2:3b"] : svc.provider_id === "xai" ? ["grok-4", "grok-4-vision"] : ["model-a", "model-b"];
      return wait(600, { service: svc, test: bad
        ? { ok: false, models: [], error: "i/o timeout", hint: "CODIE can't use 'localhost': that means the device itself. Use this computer's network address." }
        : { ok: true, models: models, capabilities: {} } });
    },
    routing: function () { return wait(120, mockRouting()); },
    applyRouting: function (id, body) {
      Object.keys(body.routes).forEach(function (c) {
        var r = body.routes[c];
        MOCK_ROUTES[c] = r.target === "cloud" ? { target: "company_cloud" } : { target: "provider", service_id: r.service_id, model: r.model, voice: r.voice };
      });
      mockApplied = true;
      return wait(500, mockRouting());
    },
    setInCharge: function (id, who) { return wait(200, { in_charge: who, mode: who === "app" ? "body" : "provider", proactive_suspended: who === "app" }); },
    check: function (id, name) { return wait(900, { state: "completed", confirms: MOCK_CONFIRMS[name] || [], auto: name === "proactive" || name === "preference" }); },
    checkRuns: function () { return wait(60, { tone: { at: Math.round(Date.now() / 1000) - 86400 * 2, state: "completed" } }); },
    checkOptions: function (id, name, query) {
      var sample = {
        character: { options: [{ value: 1, label: "1: Lilya" }, { value: 4, label: "4: ROSHIE (now)" }], "default": 1 },
        outfit: { options: [{ value: 1, label: "Outfit 1 (now)" }, { value: 2, label: "Outfit 2" }], "default": 2 },
        light_pattern: { options: [{ value: "open27", label: "Open27 test pattern" }], "default": "open27" },
        animate: query && query.context ? { options: [{ value: "12", label: "spin · 2.1 s" }, { value: "40", label: "big twirl · 4.0 s" }], "default": "12" }
          : { options: [{ value: "dance_groove", label: "dance groove (124)" }, { value: "wave", label: "wave (40)" }], "default": "dance_groove" },
        morph: { options: [], applies: false, reason: "This character has no blend shapes" },
        expression: { options: [{ value: "Neutral", label: "Neutral" }], "default": "Neutral" }
      };
      return wait(120, sample[name] || { options: [] });
    },
    recordWorks: function (id, caps, works) {
      if (works) MOCK_CAPS.forEach(function (c) { if (caps.indexOf(c.id) >= 0) { c.status = "verified"; c.confirmed_here = true; } });
      return wait(150, { recorded: caps });
    },
    unpair: function () { return wait(200, { removed: true }); },
    stop: function () { return wait(200, { stopping: true }); },
    reachability: function () { return wait(300, { local: true, network: false, suggest_relay: true, on_this_computer: true }); },
    autostart: function () { return wait(50, { enabled: false }); },
    setAutostart: function (on) { return wait(150, { enabled: on }); },
    setAutoFallback: function (on) { return wait(150, { auto_fallback: on }); },
    configurations: function () { return wait(50, { configurations: MOCK_CONFIGS }); },
    saveConfiguration: function (body) { var c = Object.assign({ id: "c" + Date.now(), problems: {} }, body); MOCK_CONFIGS.push(c); return wait(100, c); },
    deleteConfiguration: function (id) { MOCK_CONFIGS = MOCK_CONFIGS.filter(function (c) { return c.id !== id; }); return wait(100, { deleted: true }); },
    online: function () { return wait(60, true); },
    setSetup: function (id, finished) { return wait(50, { setup_finished: finished }); },
    log: function (id, since) {
      var now = Date.now();
      var sample = [
        { id: 3, at_ms: now - 60000, level: "problem", topic: "provider.error", message: "CODIE reported an AI service error (Ollama on my PC · Language model): NETWORK_ERROR dial tcp: i/o timeout", details: { occurred_at_ms: now - 61000 } },
        { id: 2, at_ms: now - 300000, level: "info", topic: "provider.applied", message: "New routing applied to CODIE", details: {} },
        { id: 1, at_ms: now - 900000, level: "info", topic: "service.started", message: "Open27 started; entries resume from here", details: {} }];
      return wait(80, { entries: sample.filter(function (e) { return e.id > (since || 0); }), interval_s: 30 });
    },
    setLogInterval: function (n) { return wait(80, { log_interval_s: n }); },
    health: function () { return wait(40, { ok: true }); }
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
    return '<div><p class="eyebrow">Step ' + (i + 1) + " of " + STEPS.length + "</p><h1>" + title + '</h1><p class="lede">' + lede + "</p></div>";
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

  // CODIE stopped answering: buttons that need the device are disabled with this reason.
  function offline() { return !!data.deviceId && data.online === false; }
  var OFFLINE_REASON = "CODIE isn't reachable right now";
  function deviceAttrs(extraDisabled) {
    if (offline()) return ' disabled title="' + OFFLINE_REASON + '"';
    return extraDisabled ? " disabled" : "";
  }

  // "Run" button and "Did it work?" question for the per-feature tests.
  function tryButton(check, label) {
    var r = data.results[check];
    return '<button class="btn ghost" type="button" data-check="' + check + '" style="min-height:32px;padding:0 12px"' +
      deviceAttrs(r === "running") + ">" + (r === "running" ? "Running…" : label || "Try it") + "</button>";
  }
  function verdict(check) {
    var r = data.results[check];
    if (!r || r === "running") return "";
    if (r.state !== "completed") return '<span class="result fail">' + esc(r.error ? r.error.message : r.state) + "</span>";
    if (r.auto) return '<span class="result ok">Passed</span>';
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
    brain: function () { return brainView(); },
    check: function () {
      var a = data.auto, items = a.items;
      var requiredFail = items.some(function (i) { return i.required && i.state === "fail"; });
      var otherFail = items.some(function (i) { return !i.required && i.state === "fail"; });
      var done = !a.running && items.length > 0;
      var outcome = !done ? "" : requiredFail
        ? '<div class="notice error"><span><b>Setup can\'t finish yet.</b> Open27 can\'t work with CODIE until the checks marked as needed pass.</span></div>'
        : otherFail
        ? '<div class="notice warn"><span><b>Almost there.</b> CODIE works, but something it depends on didn\'t pass. Fix it in “Who does the thinking”, or finish now and come back to it from Testing &amp; diagnostics.</span></div>'
        : '<div class="notice ok"><span><b>Everything checks out.</b></span></div>';
      var actions = '<div class="row" style="justify-content:space-between">' +
        '<button class="btn ghost" data-act="back" type="button">Back</button><div class="row">' +
        '<button class="btn ghost" type="button" data-act="auto-run"' + (a.running ? " disabled" : "") + ">Run checks again</button>" +
        (done && otherFail && !requiredFail ? '<button class="btn ghost" type="button" data-act="b-goto">Back to Who does the thinking</button>' : "") +
        '<button class="btn primary" type="button" data-act="next"' + (!done || requiredFail || data.busy ? " disabled" : "") + ">" +
        (done && otherFail ? "Finish anyway" : "Finish setup") + "</button></div></div>";
      return header(STEP_INDEX.check, "Check",
        "Open27 checks that everything is in place. Nothing here makes a sound, moves CODIE or records anything. To try each feature yourself, use Testing &amp; diagnostics on the dashboard.") +
        messages() + autoPanel() + outcome + actions;
    }
  };

  /* ----- automatic checks: the Check step and the diagnostics panel ----- */
  function autoPanel(withRerun) {
    var a = data.auto;
    var rows = a.items.map(function (i) {
      var mark = i.state === "pass" ? '<span class="result ok">Passed</span>' : i.state === "fail" ? '<span class="result fail">Failed</span>' :
        '<span class="muted small">Checking…</span>';
      return '<div class="auto-row ' + i.state + '"><div class="svc-main"><div class="row" style="gap:8px"><b>' + esc(i.label) + "</b>" +
        (i.required ? '<span class="tag">Needed</span>' : "") + "</div>" +
        (i.detail ? '<span class="muted small">' + esc(i.detail) + "</span>" : "") +
        (i.state === "fail" && i.hint ? '<span class="small fail-text">' + esc(i.hint) + "</span>" : "") + "</div>" + mark + "</div>";
    }).join("");
    return '<div class="panel"><div class="panel-body stack"><div class="row" style="justify-content:space-between"><h2 style="margin:0">Automatic checks</h2>' +
      (withRerun ? '<button class="btn ghost" type="button" data-act="auto-run"' + (data.auto.running ? " disabled" : "") + ">Run checks again</button>" : "") + "</div>" +
      (rows || '<p class="muted" style="margin:0">Not run yet.</p>') + "</div></div>";
  }

  function runAutoChecks() {
    var id = data.deviceId, a = data.auto;
    if (!id || a.running) return Promise.resolve();
    a.running = true;
    a.items = [
      { id: "codie", label: "CODIE answers", required: true, state: "running" },
      { id: "report", label: "Capability report reads back", required: true, state: "running" },
      { id: "service", label: "Open27 service is healthy", state: "running" },
      { id: "brightness", label: "Screen brightness reads back", state: "running" },
      { id: "library", label: "Animation library reads back", state: "running" }
    ];
    render();
    function item(key) { return a.items.filter(function (i) { return i.id === key; })[0]; }
    function settle(key, ok, detail, hint) {
      var i = item(key); if (!i) return;
      i.state = ok ? "pass" : "fail"; i.detail = detail || ""; i.hint = hint || ""; render();
    }
    var timeout = function (p, ms) { return Promise.race([p, wait(ms).then(function () { throw new Error("No answer within " + Math.round(ms / 1000) + " s"); })]); };
    var NOT_ON = "Is CODIE on, and on the same network as this computer?";

    var codie = timeout(backend.online(id), 10000).then(function (on) {
      data.online = !!on;
      settle("codie", on, on ? "A signed request came back." : "", NOT_ON);
    }, function (err) { data.online = false; settle("codie", false, err.message, NOT_ON); });
    var report = timeout(backend.capabilities(id), 15000).then(function (caps) {
      data.capabilities = caps;
      var ready = caps.filter(function (c) { return c.status === "verified"; }).length;
      settle("report", true, ready + " of " + caps.length + " features ready");
    }, function (err) { settle("report", false, err.message, NOT_ON); });
    var service = timeout(backend.health(), 5000).then(function (h) {
      settle("service", !!(h && h.ok), h && h.ok ? "Running" + (h.version ? " version " + h.version : "") : "", "Restart Open27 from its menu.");
    }, function (err) { settle("service", false, err.message, "Restart Open27 from its menu."); });
    var reads = ["brightness", "library"].map(function (name) {
      return timeout(backend.check(id, name), name === "library" ? 45000 : 15000).then(function (r) {
        var d = r.data || {};
        var detail = name === "brightness" ? (d.level != null ? "Level " + d.level : "") : (d.entries ? d.entries + " animations" : "");
        settle(name, r.state === "completed", r.state === "completed" ? detail : (r.error && r.error.message) || r.state);
      }, function (err) { settle(name, false, err.message); });
    });
    // Each AI service a job is routed to: CODIE's own connection test.
    var services = timeout(backend.routing(id), 10000).then(function (st) {
      data.brain.status = st;
      var seen = {}, jobsBy = {};
      (st.routes || []).forEach(function (r) {
        if (r.target !== "provider" || !r.service_id) return;
        if (!seen[r.service_id]) { seen[r.service_id] = r.service_name || "A service"; jobsBy[r.service_id] = []; }
        jobsBy[r.service_id].push(JOB_BY_ID[r.capability] ? JOB_BY_ID[r.capability].plain : r.capability);
      });
      return Promise.all(Object.keys(seen).map(function (sid) {
        var key = "svc-" + sid;
        a.items.push({ id: key, label: seen[sid] + " answers CODIE", state: "running", detail: "Used for " + jobsBy[sid].join(", ") });
        render();
        return timeout(backend.testService(id, sid), 30000).then(function (r) {
          var t = r.test || {};
          settle(key, !!t.ok, t.ok ? "Used for " + jobsBy[sid].join(", ") + " · " + (t.models || []).length + " models" : t.error || "",
                 t.hint || "Start the service, or choose another one for these jobs in “Who does the thinking”.");
        }, function (err) { settle(key, false, err.message, "Start the service, or choose another one in “Who does the thinking”."); });
      }));
    }, function () {});
    return Promise.all([codie, report, service, services].concat(reads)).then(function () {
      a.running = false; a.at = Date.now(); render();
    });
  }

  /* ----- Testing & diagnostics (from the dashboard): Feature Test rows and diagnostics ----- */
  // Picker choices per check, from the service: { options: [{value, label}], default, applies, reason }.
  data.options = {};
  data.picks = {};

  function capById() {
    var byId = {};
    (data.capabilities || []).forEach(function (c) { byId[c.id] = c; });
    return byId;
  }

  // Why a row doesn't apply right now, or "" when it does.
  function notApplicable(t) {
    var c = capById()[t.caps[0]];
    if (c && c.status === "unsupported") return c.notes || "Not available on this CODIE";
    if (t.check === "proactive" && inCharge() === "app")
      return "Your app orchestrates, so Open27 is already holding CODIE's own conversation off.";
    var o = data.options[t.check];
    if (o && o.applies === false) return o.reason || "Doesn't apply to the current character";
    return "";
  }

  // ok (works), fail (didn't), unknown (not tested), na (doesn't apply).
  function rowStatus(t) {
    if (notApplicable(t)) return "na";
    var r = data.results[t.check];
    if (r && r !== "running") {
      if (r.state !== "completed") return "fail";
      if (r.auto) return "ok";
    }
    if (data.answers[t.check] === true) return "ok";
    if (data.answers[t.check] === false) return "fail";
    var c = capById()[t.caps[0]];
    if (!c) return "unknown";
    if (c.confirmed_here === true) return "ok";
    if (c.confirmed_here === false) return "fail";
    return c.status === "verified" ? "ok" : "unknown";
  }
  var STATUS_LABEL = { ok: "Works", fail: "Didn't work", unknown: "Not tested yet", na: "Doesn't apply" };
  var STATUS_GLYPH = { ok: "", fail: "&#10005;", unknown: "?", na: "&#8211;" };
  function indicator(st) {
    return '<span class="ft-ind ' + st + '" role="img" aria-label="' + STATUS_LABEL[st] + '" title="' + STATUS_LABEL[st] + '">' + STATUS_GLYPH[st] + "</span>";
  }

  function pickerFor(t) {
    if (!t.picker) return "";
    var o = data.options[t.check];
    if (!o) return '<span class="muted small">Loading choices…</span>';
    if (o.applies === false) return "";
    function select(key, opts, current, label) {
      return '<select class="input ft-pick" data-pick="' + key + '" aria-label="' + label + '"' + deviceAttrs() + ">" +
        opts.map(function (x) {
          return '<option value="' + esc(x.value) + '"' + (String(x.value) === String(current) ? " selected" : "") + ">" + esc(x.label) + "</option>";
        }).join("") + "</select>";
    }
    if (t.check === "animate") {
      var list = data.options.animateList;
      return select("animateContext", o.options || [], data.picks.animateContext, "Mood or action") +
        (list ? (list.options.length ? select("animate", list.options, data.picks.animate, "Animation") : '<span class="muted small">None in this group</span>')
              : '<span class="muted small">Loading…</span>');
    }
    if (!(o.options || []).length) return "";
    return select(t.check, o.options, data.picks[t.check], t.title);
  }

  function featureRow(t) {
    var na = notApplicable(t), st = rowStatus(t), r = data.results[t.check];
    var note = r && r !== "running" && r.data ? (r.data.note || (r.data.name ? "Played: " + r.data.name + (r.data.context ? " (" + r.data.context.replace(/_/g, " ") + ")" : "") : "") ||
      (r.data.channel ? "Channel: " + r.data.channel : "") || (r.data.morph != null ? "Blend shape: " + r.data.morph : "")) : "";
    var past = (data.lastRuns || {})[t.check];
    var at = r && r.at ? r.at : past && past.at ? past.at * 1000 : 0;
    var stamp = at ? '<span class="muted small">Last tested ' + esc(when(at)) + "</span>" : "";
    return '<div class="ft-row ' + st + '">' + indicator(st) +
      '<div class="ft-main"><div class="row" style="gap:10px"><b>' + esc(t.title) + "</b>" + stamp + "</div>" +
      '<p class="muted small ft-desc">' + esc(t.desc) + "</p>" +
      (na ? '<p class="small ft-na">' + esc(na) + "</p>" : "") +
      (note ? '<p class="muted mono small ft-note">' + esc(note) + "</p>" : "") + "</div>" +
      '<div class="ft-act">' + (na ? "" : pickerFor(t) + tryButton(t.check, "Run") + verdict(t.check)) + "</div></div>";
  }
  function noTestRow(n) {
    var c = capById()[n.cap];
    return '<div class="ft-row na">' + indicator("na") + '<div class="ft-main"><b>' + esc(n.title) + "</b>" +
      '<p class="muted small ft-desc">' + esc((c && c.notes) || "Not available through CODIE's API") + "</p></div><div class=\"ft-act\"></div></div>";
  }

  function diagView() {
    var groups = [];
    FEATURE_TESTS.forEach(function (t) { if (groups.indexOf(t.group) < 0) groups.push(t.group); });
    NO_TEST.forEach(function (n) { if (groups.indexOf(n.group) < 0) groups.push(n.group); });
    var rows = groups.map(function (g) {
      return '<h3 class="ft-group">' + esc(g) + "</h3>" +
        FEATURE_TESTS.filter(function (t) { return t.group === g; }).map(featureRow).join("") +
        NO_TEST.filter(function (n) { return n.group === g; }).map(noTestRow).join("");
    }).join("");
    var legend = '<div class="row ft-legend">' + ["ok", "fail", "unknown", "na"].map(function (s) {
      return '<span class="row" style="gap:6px">' + indicator(s) + '<span class="muted small">' + STATUS_LABEL[s] + "</span></span>";
    }).join("") + "</div>";
    var errPanel = logPanel();
    return '<div><p class="eyebrow">Testing &amp; diagnostics</p><h1>Test ' + esc((data.device && data.device.name) || "CODIE") + '</h1><p class="lede">' +
      "Run any test as often as you like. Each one puts back what it changed, except switching character. Your answers are remembered for this device.</p></div>" +
      messages() + offlineNotice() +
      '<div class="panel"><div class="panel-body stack"><div class="row" style="justify-content:space-between"><h2 style="margin:0">Feature Test</h2>' + legend + "</div>" +
      rows + "</div></div>" +
      '<h2 style="margin:0">Diagnostics</h2>' + autoPanel(true) + errPanel +
      '<div class="row"><button class="btn primary" type="button" data-act="diag-close">Back to dashboard</button></div>';
  }

  /* ----- activity log (kept by the service) ----- */
  data.log = { entries: [], lastId: 0, problemsOnly: false, interval: 30, loaded: false };
  var logTimer = null;

  // "14:05" today, "Nov 28, 14:05" otherwise.
  function when(ms) {
    var d = new Date(ms);
    return new Date().toDateString() === d.toDateString() ? clock(ms)
      : d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + ", " + clock(ms);
  }
  function logTime(ms) {
    var d = new Date(ms), today = new Date().toDateString() === d.toDateString();
    return (today ? "" : d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + " ") + clock(ms) +
      ":" + ("0" + d.getSeconds()).slice(-2);
  }
  function logRows(entries) {
    return entries.map(function (e) {
      var d = e.details || {};
      var extra = e.topic === "provider.error" && d.occurred_at_ms ? "CODIE's time: " + new Date(d.occurred_at_ms).toLocaleString() : "";
      return '<div class="log-row ' + esc(e.level) + '"><span class="tag mono">' + esc(logTime(e.at_ms)) + "</span>" +
        '<span class="log-msg">' + esc(e.message) + (extra ? '<span class="muted small"> · ' + esc(extra) + "</span>" : "") + "</span></div>";
    }).join("");
  }
  function logPanel() {
    var L = data.log;
    var list = L.problemsOnly ? L.entries.filter(function (e) { return e.level !== "info"; }) : L.entries;
    return '<div class="panel"><div class="panel-body stack">' +
      '<div class="row" style="justify-content:space-between;align-items:flex-start"><div><h2 style="margin:0">Activity log</h2>' +
      '<p class="muted small" style="margin:4px 0 0">What Open27 saw happen, kept on this computer. CODIE\'s AI service errors appear as CODIE reports them.</p></div>' +
      '<div class="row" style="gap:14px"><label class="row check-row"><input type="checkbox" data-act="log-problems"' + (L.problemsOnly ? " checked" : "") + "> Problems only</label>" +
      '<label class="row log-interval">Check for new entries every <input id="log-interval" class="input mono" type="number" min="1" step="1" value="' +
      L.interval + '" aria-label="Seconds between checks"> s</label></div></div>' +
      (!L.loaded ? '<p class="muted small" style="margin:0">Reading…</p>'
        : list.length ? '<div class="log-list">' + logRows(list.slice(0, 200)) + "</div>"
        : '<p class="muted small" style="margin:0">' + (L.problemsOnly ? "No problems recorded." : "Nothing recorded yet.") + "</p>") +
      "</div></div>";
  }
  function pollLog() {
    if (!data.deviceId) return Promise.resolve();
    return backend.log(data.deviceId, data.log.lastId).then(function (r) {
      var fresh = r.entries || [];
      data.log.interval = r.interval_s || data.log.interval;
      if (fresh.length) {
        data.log.entries = fresh.concat(data.log.entries).slice(0, 500);
        data.log.lastId = fresh[0].id;
      }
      var changed = !data.log.loaded || fresh.length;
      data.log.loaded = true;
      var typing = document.activeElement && /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName);
      if (changed && !typing && (state.diag || state.dashboard)) render();
    }, function () {});
  }
  function watchLog() {
    if (logTimer) clearTimeout(logTimer);
    (function tick() {
      pollLog().then(function () { logTimer = setTimeout(tick, Math.max(1, data.log.interval) * 1000); });
    })();
  }
  document.addEventListener("change", function (e) {
    if (e.target.id === "log-interval") {
      var n = Math.round(+e.target.value);
      if (!(n >= 1)) { e.target.value = data.log.interval; return; }
      backend.setLogInterval(n).then(function (r) { data.log.interval = r.log_interval_s || n; watchLog(); render(); },
        function (err) { data.error = err.message; render(); });
    } else if (e.target.dataset && e.target.dataset.act === "log-problems") {
      data.log.problemsOnly = e.target.checked; render();
    }
  });

  function loadOptions(name, query) {
    if (!data.deviceId) return Promise.resolve();
    return backend.checkOptions(data.deviceId, name, query).then(function (o) {
      if (name === "animate" && query && query.context) {
        data.options.animateList = o;
        data.picks.animate = o["default"];
      } else {
        data.options[name] = o;
        if (name === "animate") {
          data.picks.animateContext = o["default"];
          if (o["default"]) loadOptions("animate", { context: o["default"] });
        } else data.picks[name] = o["default"];
      }
      render();
    }, function () {});
  }

  function checkParams(name) {
    var v = data.picks;
    if (name === "character") return { slot: +v.character };
    if (name === "outfit") return { cloth: +v.outfit };
    if (name === "light_pattern") return { project: v.light_pattern };
    if (name === "animate") return v.animate ? { animation_id: v.animate, context: v.animateContext } : null;
    if (name === "morph") return { morph: +v.morph };
    if (name === "expression") return { channel: v.expression };
    return null;
  }

  document.addEventListener("change", function (e) {
    var sel = e.target.closest && e.target.closest("[data-pick]");
    if (!sel) return;
    var key = sel.dataset.pick;
    data.picks[key] = sel.value;
    if (key === "animateContext") { data.options.animateList = null; render(); loadOptions("animate", { context: sel.value }); }
  });

  function openDiag() {
    state.diag = true; data.error = ""; render(); window.scrollTo(0, 0);
    if (!data.deviceId) return;
    refreshCapabilities();
    watchLog();
    backend.checkRuns(data.deviceId).then(function (runs) { data.lastRuns = runs; render(); }, function () {});
    FEATURE_TESTS.forEach(function (t) { if (t.picker) loadOptions(t.check); });
    if (!data.brain.status) backend.routing(data.deviceId).then(function (st) { data.brain.status = st; render(); }, function () {});
    if (!data.auto.items.length) runAutoChecks();
  }

  function offlineNotice() {
    if (!offline()) return "";
    return '<div class="notice error" role="alert"><span><b>' + esc((data.device && data.device.name) || "CODIE") + " isn't reachable.</b> " +
      "Check that it's on and on the same network as this computer. This page notices by itself when it's back.</span></div>";
  }

  /* ----- who does the thinking: saved services, jobs routed to them ----- */
  var JOBS = [
    { id: "llm", name: "Language model", plain: "language model", side: "left", row: 0 },
    { id: "asr", name: "Speech recognition", plain: "speech recognition", side: "left", row: 1 },
    { id: "tts", name: "CODIE's voice", plain: "voice", side: "right", row: 0 },
    { id: "vlm", name: "Vision", plain: "vision", side: "right", row: 1 }
  ];
  var JOB_BY_ID = {};
  JOBS.forEach(function (j) { JOB_BY_ID[j.id] = j; });
  var LOCAL_LABEL = "A server on your network (Ollama, LM Studio, llama.cpp…)";

  // Same rule as open27.provider.is_local_address: private, loopback or link-local address, or a .local/.lan name.
  function isLocalUrl(url) {
    var m = /^[a-z][a-z0-9+.-]*:\/\/(?:[^@\/]*@)?(\[[^\]]+\]|[^\/:?#]+)/i.exec(url || "");
    if (!m) return false;
    var h = m[1].toLowerCase().replace(/^\[|\]$/g, "");
    if (/\.(local|lan|home\.arpa)$/.test(h) || (h.indexOf(".") < 0 && h.indexOf(":") < 0)) return true;
    if (h === "::1" || /^fe[89ab]/.test(h) || /^f[cd]/.test(h)) return true;
    var p = h.split(".").map(Number);
    if (p.length !== 4 || p.some(function (n) { return isNaN(n); })) return false;
    return p[0] === 10 || p[0] === 127 || (p[0] === 172 && p[1] >= 16 && p[1] <= 31) || (p[0] === 192 && p[1] === 168) || (p[0] === 169 && p[1] === 254);
  }

  function catalogEntry(providerId) {
    return (data.brain.catalog || []).filter(function (c) { return c.id === providerId; })[0] || null;
  }
  function serviceById(id) { return data.brain.services.filter(function (s) { return s.id === id; })[0] || null; }
  function serviceWhere(s) {
    var entry = catalogEntry(s.provider_id);
    return isLocalUrl(s.base_url || (entry && entry.default_base_url) || "") ? "local" : "outside";
  }
  function supports(s, job) {
    var entry = catalogEntry(s.provider_id);
    return !!entry && entry.capabilities.indexOf(job) >= 0;
  }
  function providerLabel(id) {
    var entry = catalogEntry(id);
    return entry ? (entry.local_server ? "OpenAI-compatible server" : entry.name) : id;
  }

  // What the device has now, in the same shape as the draft the page edits.
  function routesFromStatus(status) {
    var out = {};
    JOBS.forEach(function (j) {
      var r = status && status.routes ? status.routes.filter(function (x) { return x.capability === j.id; })[0] : null;
      if (r && r.target === "provider" && r.service_id) out[j.id] = { target: "service", service_id: r.service_id, model: r.model || "", voice: r.voice || "" };
      else if (r && r.target === "provider") out[j.id] = { target: "other", label: (r.provider || "another profile") + (r.model ? " · " + r.model : "") };
      else out[j.id] = { target: "cloud" };
    });
    return out;
  }
  function sameRoute(a, b) {
    if (!a || !b || a.target !== b.target) return false;
    if (a.target !== "service") return true;
    return a.service_id === b.service_id && (a.model || "") === (b.model || "") && (a.voice || "") === (b.voice || "");
  }
  function changedJobs() {
    var b = data.brain, now = routesFromStatus(b.status);
    if (!b.draft) return [];
    return JOBS.map(function (j) { return j.id; }).filter(function (id) { return !sameRoute(b.draft[id], now[id]); });
  }
  function jobWhere(route) {
    if (!route || route.target === "cloud") return "code27";
    if (route.target === "other") return "outside";
    var s = serviceById(route.service_id);
    return s ? serviceWhere(s) : "outside";
  }
  function privacyOf(draft) {
    var jobs = {};
    JOBS.forEach(function (j) { jobs[j.id] = jobWhere(draft && draft[j.id]); });
    var values = JOBS.map(function (j) { return jobs[j.id]; });
    var level = values.every(function (v) { return v === "local"; }) ? "private" : values.every(function (v) { return v === "code27"; }) ? "code27" : "partial";
    return { level: level, jobs: jobs };
  }
  function inCharge() { return state.mode === "body" ? "app" : "codie"; }

  function routeLabel(route) {
    if (!route || route.target === "cloud") return "CODE27 cloud";
    if (route.target === "other") return "Set outside Open27 (" + route.label + ")";
    var s = serviceById(route.service_id);
    return (s ? s.name : "A deleted service") + (route.model ? " · " + route.model : "");
  }

  /* diagram (CR11): CODE27 cloud left, service cards between, CODIE centre with a box per job, your app right */
  var DIAGRAM_ROWS = [
    { id: "asr", short: "Hearing" }, { id: "llm", short: "Language" }, { id: "tts", short: "Voice" }, { id: "vlm", short: "Vision" }
  ];
  // What crosses between CODIE and your app for a job your app handles: [to the app, back to CODIE].
  var APP_FLOW = { asr: ["mic audio", "text"], llm: ["text", "reply"], tts: ["reply text", "speech"], vlm: ["camera", "description"] };
  var TAN60 = Math.sqrt(3);

  // A horizontal run, a 60-degree diagonal to the target height, then a horizontal run in.
  function trace60(x1, y1, x2, y2, bendAt) {
    if (Math.abs(y2 - y1) < 0.5) return "M" + x1 + " " + y1 + " H" + x2;
    var dir = x2 > x1 ? 1 : -1, run = Math.abs(y2 - y1) / TAN60;
    var bx = bendAt != null ? bendAt : x1 + dir * 24;
    return "M" + x1 + " " + y1 + " H" + bx + " L" + (bx + dir * run) + " " + y2 + " H" + x2;
  }
  function chamferPath(x, y, w, h, c) {
    return "M" + (x + c) + " " + y + " H" + (x + w - c) + " L" + (x + w) + " " + (y + c) + " V" + (y + h - c) + " L" + (x + w - c) + " " + (y + h) +
      " H" + (x + c) + " L" + x + " " + (y + h - c) + " V" + (y + c) + " Z";
  }
  function liveTrace(d, kind) { // request out and answer back on the same trace
    return '<path class="rm-trace c-' + kind + '" d="' + d + '"/><path class="rm-flow c-' + kind + '" d="' + d + '"/>' +
      '<path class="rm-flow back c-' + kind + '" d="' + d + '"/>';
  }
  function badge(x, y, text, kind) {
    var w = text.length * 8.4 + 24;
    return '<g class="rm-badge ' + kind + '"><rect x="' + (x - w / 2) + '" y="' + (y - 11) + '" width="' + w + '" height="22" rx="11"/>' +
      '<text x="' + x + '" y="' + (y + 4) + '" text-anchor="middle">' + text + "</text></g>";
  }
  function clip(text, n) { text = String(text || ""); return text.length > n ? text.slice(0, n - 1) + "…" : text; }

  function diagramSvg() {
    var b = data.brain, draft = b.draft || {}, changes = changedJobs(), health = (b.status && b.status.health) || {};
    var appOrchestrates = inCharge() === "app";
    var W = 1100, top = 90, rowH = 94, r0 = 238, bottom = r0 + 3 * rowH + 90;
    var cloud = { x: 30, y: 150, w: 170, h: bottom - 190 }, codie = { x: 550, y: top, w: 190, h: bottom - top }, app = { x: 880, y: top, w: 200, h: bottom - top };
    var H = bottom + (appOrchestrates ? 80 : 30);
    var rowY = function (i) { return r0 + i * rowH; };

    // where each job goes: the cloud, a service card, or your app
    var cards = [], cardOf = {}, appNames = [];
    var dest = DIAGRAM_ROWS.map(function (row, i) {
      var r = draft[row.id] || { target: "cloud" };
      if (r.target === "cloud") return { kind: "code27", route: r };
      var s = r.target === "service" ? serviceById(r.service_id) : null;
      if (s && s.is_app) { if (appNames.indexOf(s.name) < 0) appNames.push(s.name); return { kind: "app", route: r, service: s }; }
      var key = r.target === "service" ? r.service_id : "other";
      if (!cardOf[key]) {
        var where = s ? serviceWhere(s) : "outside";
        cardOf[key] = { key: key, rows: [], where: where,
          name: s ? s.name : r.target === "other" ? "Set outside Open27" : "Deleted service",
          sub: s ? (where === "local" ? "on your network" + (s.relay ? " · via Open27" : "") : "outside service · " + providerLabel(s.provider_id)) : (r.label || "") };
        cards.push(cardOf[key]);
      }
      cardOf[key].rows.push(i);
      return { kind: cardOf[key].where === "local" ? "local" : "outside", route: r, card: cardOf[key], service: s };
    });
    var appInPlay = appOrchestrates || dest.some(function (d) { return d.kind === "app"; });

    var svg = '<svg class="route-map" viewBox="0 0 ' + W + " " + H + '" role="group" aria-label="Where CODIE\'s AI jobs run and who orchestrates">';
    svg += '<text class="rm-tag" x="' + (cloud.x + cloud.w / 2) + '" y="' + (cloud.y - 16) + '" text-anchor="middle">Default</text>';
    if (cards.length) svg += '<text class="rm-tag" x="375" y="' + (cloud.y - 16) + '" text-anchor="middle">Services</text>';

    // CODE27 cloud and the always-on core connection (CODIE's top into the cloud's top)
    svg += '<rect class="rm-pad rm-cloud" x="' + cloud.x + '" y="' + cloud.y + '" width="' + cloud.w + '" height="' + cloud.h + '" rx="8"/>' +
      '<text class="rm-title" x="' + (cloud.x + cloud.w / 2) + '" y="' + (cloud.y + cloud.h / 2 - 4) + '" text-anchor="middle">CODE27 cloud</text>' +
      '<text class="rm-sub" x="' + (cloud.x + cloud.w / 2) + '" y="' + (cloud.y + cloud.h / 2 + 14) + '" text-anchor="middle">vendor servers</text>';
    svg += '<path class="rm-core" d="M' + (codie.x + codie.w / 2) + " " + codie.y + " V46 H" + (cloud.x + cloud.w / 2) + " V" + cloud.y + '"/>' +
      '<text class="rm-tag" x="' + ((codie.x + cloud.x + cloud.w) / 2 + 40) + '" y="36" text-anchor="middle">Core · sign-in, updates · always on</text>';

    // service cards, one per service, centred on the rows that use it
    var cardX = 270, cardW = 210, entry = {};
    cards.forEach(function (c) {
      c.h = 54 + c.rows.length * 18;
      c.y = c.rows.reduce(function (a, i) { return a + rowY(i); }, 0) / c.rows.length - c.h / 2;
    });
    cards.sort(function (a, b2) { return a.y - b2.y; });
    for (var k = 1; k < cards.length; k++) if (cards[k].y < cards[k - 1].y + cards[k - 1].h + 12) cards[k].y = cards[k - 1].y + cards[k - 1].h + 12;
    cards.forEach(function (c) {
      var down = c.rows.some(function (i) { var h = health[DIAGRAM_ROWS[i].id]; return h && (h.state === "unreachable" || h.state === "error"); });
      svg += '<path class="rm-pad rm-card ' + c.where + (down ? " down" : "") + '" d="' + chamferPath(cardX, c.y, cardW, c.h, 12) + '"/>' +
        '<text class="rm-title" x="' + (cardX + 16) + '" y="' + (c.y + 24) + '">' + esc(clip(c.name, 22)) + "</text>" +
        '<text class="rm-sub" x="' + (cardX + 16) + '" y="' + (c.y + 40) + '">' + esc(down ? "not answering" : clip(c.sub, 32)) + "</text>";
      c.rows.forEach(function (i, n) {
        var route = dest[i].route;
        svg += '<text class="rm-tag strong" x="' + (cardX + 16) + '" y="' + (c.y + 60 + n * 18) + '">' + DIAGRAM_ROWS[i].short +
          ' <tspan class="rm-model c-' + c.where + '">' + esc(clip(route.model || (route.target === "other" ? "" : "choose a model"), 24)) + "</tspan></text>";
        entry[i] = { x: cardX + cardW, y: c.y + 55 + n * 18 };
      });
    });

    // CODIE
    svg += '<rect class="rm-chip' + (appOrchestrates ? "" : " orch") + '" x="' + codie.x + '" y="' + codie.y + '" width="' + codie.w + '" height="' + codie.h + '" rx="10"/>' +
      '<text class="rm-title" x="' + (codie.x + codie.w / 2) + '" y="' + (codie.y + 32) + '" text-anchor="middle">CODIE</text>' +
      '<text class="rm-sub" x="' + (codie.x + codie.w / 2) + '" y="' + (codie.y + 50) + '" text-anchor="middle">' + (appOrchestrates ? "the body" : "the device") + "</text>";
    if (!appOrchestrates) svg += badge(codie.x + codie.w / 2, codie.y + 78, "ORCHESTRATOR", "codie");

    // your app, only when it's in play
    if (appInPlay) {
      svg += '<rect class="rm-pad rm-app' + (appOrchestrates ? " orch" : "") + '" x="' + app.x + '" y="' + app.y + '" width="' + app.w + '" height="' + app.h + '" rx="10"/>' +
        '<text class="rm-title" x="' + (app.x + app.w / 2) + '" y="' + (app.y + 32) + '" text-anchor="middle">' + esc(clip(appNames.length === 1 ? appNames[0] : "Your app", 20)) + "</text>" +
        '<text class="rm-sub" x="' + (app.x + app.w / 2) + '" y="' + (app.y + 50) + '" text-anchor="middle">your app · through Open27</text>';
      if (appOrchestrates) svg += badge(app.x + app.w / 2, app.y + 78, "ORCHESTRATOR", "app");
    }

    DIAGRAM_ROWS.forEach(function (row, i) {
      var y = rowY(i), d = dest[i], job = JOB_BY_ID[row.id], open = b.menu === row.id, changed = changes.indexOf(row.id) >= 0;
      var bx = codie.x + 18, bw = codie.w - 36, bh = 52;
      var label = esc(job.name + ": " + routeLabel(d.route) + ". Choose where it runs.");
      function jobBox(x, w, kind, sub) {
        return '<g class="rm-job job-chip ' + kind + (open ? " open" : "") + '" data-job="' + row.id + '" tabindex="0" role="button" aria-expanded="' + open + '" aria-label="' + label + '">' +
          '<rect class="c-' + kind + '" x="' + x + '" y="' + (y - bh / 2) + '" width="' + w + '" height="' + bh + '" rx="6"/>' +
          '<circle class="f-' + kind + '" cx="' + (x + 16) + '" cy="' + (y - 6) + '" r="5"/>' +
          '<text class="rm-pin" x="' + (x + 28) + '" y="' + (y - 2) + '">' + row.short.toUpperCase() + (changed ? " •" : "") + "</text>" +
          '<text class="rm-sub small" x="' + (x + 16) + '" y="' + (y + 16) + '">' + esc(clip(sub, 25)) + "</text></g>";
      }
      if (d.kind === "app") {
        var ax = app.x + 18, aw = app.w - 36, flow = APP_FLOW[row.id];
        svg += '<rect class="rm-slot" x="' + bx + '" y="' + (y - bh / 2) + '" width="' + bw + '" height="' + bh + '" rx="6"/>' +
          '<text class="rm-tag" x="' + (bx + bw / 2) + '" y="' + (y - 2) + '" text-anchor="middle">' + row.short + "</text>" +
          '<text class="rm-sub small" x="' + (bx + bw / 2) + '" y="' + (y + 14) + '" text-anchor="middle">moved to your app</text>';
        svg += liveTrace("M" + (bx + bw) + " " + y + " H" + ax, "app") +
          '<text class="rm-tag c-app-text" x="' + ((bx + bw + ax) / 2) + '" y="' + (y - 9) + '" text-anchor="middle">' + flow[0] + " →</text>" +
          '<text class="rm-tag c-app-text" x="' + ((bx + bw + ax) / 2) + '" y="' + (y + 19) + '" text-anchor="middle">← ' + flow[1] + "</text>";
        svg += jobBox(ax, aw, "app", d.route.model ? d.service.name + " · " + d.route.model : "handled by your app");
        svg += '<path class="rm-trace idle" d="M' + (cloud.x + cloud.w) + " " + y + " H" + (cloud.x + cloud.w + 28) + '"/>';
      } else if (d.kind === "code27") {
        svg += liveTrace("M" + bx + " " + y + " H" + (cloud.x + cloud.w), "code27");
        svg += jobBox(bx, bw, "code27", "CODE27 cloud");
      } else {
        var e = entry[i];
        svg += liveTrace(trace60(bx, y, e.x, e.y, bx - 24), d.kind);
        svg += '<path class="rm-trace idle" d="M' + (cloud.x + cloud.w) + " " + y + " H" + (cloud.x + cloud.w + 28) + '"/>';
        svg += jobBox(bx, bw, d.kind, d.card.name + (d.route.model ? " · " + d.route.model : ""));
      }
    });

    // orchestration: from the app's base to CODIE's base, when your app orchestrates
    if (appOrchestrates) {
      var dy = bottom + 40, ax2 = app.x + app.w / 2, cx2 = codie.x + codie.w / 2, k2 = 40 / TAN60;
      svg += '<path class="rm-orch" d="M' + ax2 + " " + bottom + " L" + (ax2 - k2) + " " + dy + " H" + (cx2 + k2) + " L" + cx2 + " " + bottom + '"/>' +
        '<text class="rm-tag c-app-text" x="' + ((ax2 + cx2) / 2) + '" y="' + (dy + 24) + '" text-anchor="middle">Orchestration · speak, listen, move, lights, screen</text>';
    }
    return svg + "</svg>";
  }

  function routeMenu() {
    var b = data.brain, job = JOB_BY_ID[b.menu];
    if (!job) return "";
    var r = b.draft[job.id] || { target: "cloud" };
    var opts = '<label class="route-opt"><input type="radio" name="route-' + job.id + '" data-route="' + job.id + '" value="cloud"' + (r.target === "cloud" ? " checked" : "") +
      '><span><b>CODE27 cloud</b><small>CODIE\'s default</small></span></label>';
    b.services.forEach(function (s) {
      var ok = supports(s, job.id);
      opts += '<label class="route-opt' + (ok ? "" : " disabled") + '"><input type="radio" name="route-' + job.id + '" data-route="' + job.id + '" value="' + esc(s.id) + '"' +
        (r.target === "service" && r.service_id === s.id ? " checked" : "") + (ok ? "" : " disabled") + "><span><b>" + esc(s.name) + "</b><small>" +
        (ok ? esc(providerLabel(s.provider_id)) + " · " + (serviceWhere(s) === "local" ? "on your network" : "outside service") : "This service type can't do " + job.plain) + "</small></span></label>";
    });
    if (r.target === "other") opts += '<p class="muted small" style="margin:0">Now: ' + esc(routeLabel(r)) + ". Pick one of the above to manage it here.</p>";
    var detail = "";
    if (r.target === "service") {
      var models = b.models[r.service_id];
      detail = '<div class="grid-2"><div class="field"><label for="route-model">Model</label>' +
        (models && models.length
          ? '<select id="route-model" class="input" data-route-model="' + job.id + '">' + models.map(function (m) { return "<option" + (m === r.model ? " selected" : "") + ">" + esc(m) + "</option>"; }).join("") +
            (r.model && models.indexOf(r.model) < 0 ? "<option selected>" + esc(r.model) + "</option>" : "") + "</select>"
          : '<input id="route-model" class="input mono" data-route-model="' + job.id + '" value="' + esc(r.model || "") + '" placeholder="Model name">' +
            (data.deviceId ? '<button class="link-btn" type="button" data-act="b-test" data-service="' + esc(r.service_id) + '">List the models CODIE can reach</button>' : "")) + "</div>" +
        (job.id === "tts" ? '<div class="field"><label for="route-voice">Voice</label><input id="route-voice" class="input mono" data-route-voice="tts" value="' + esc(r.voice || "") + '" placeholder="e.g. alloy"></div>' : "") +
        "</div>";
    }
    return '<div class="panel sm route-menu"><div class="panel-body stack">' +
      '<div class="row" style="justify-content:space-between"><h3 style="margin:0">' + esc(job.name) + ": where does it run?</h3>" +
      '<button class="btn ghost" type="button" data-act="b-menu-close" style="min-height:32px;padding:0 12px">Done</button></div>' +
      '<div class="route-opts" role="radiogroup" aria-label="' + esc(job.name) + '">' + opts + "</div>" +
      (b.services.length ? "" : '<p class="muted small" style="margin:0">Add a service above to move this job off CODE27\'s cloud.</p>') + detail + "</div></div>";
  }

  function serviceForm() {
    var f = data.brain.form, cat = data.brain.catalog || [];
    if (!f) return "";
    var entry = catalogEntry(f.provider_id) || cat[0] || {};
    var local = !!entry.local_server, ip = data.brain.thisComputer || "192.168.x.x";
    var editing = !!f.id, saved = editing ? serviceById(f.id) : null;
    if (!cat.length) return '<div class="notice warn"><span>Pair with CODIE first: the service types come from the device.</span></div>';
    return '<div class="svc-form stack"><h3 style="margin:0">' + (editing ? "Edit " + esc(saved ? saved.name : "service") : "New service") + "</h3>" +
      '<div class="grid-2"><div class="field"><label for="bf-type">Type</label><select id="bf-type" class="input" data-bf="provider_id"' + (editing ? " disabled" : "") + ">" +
      cat.map(function (c) { return '<option value="' + esc(c.id) + '"' + (c.id === entry.id ? " selected" : "") + ">" + esc(c.local_server ? LOCAL_LABEL : c.name) + "</option>"; }).join("") + "</select></div>" +
      '<div class="field"><label for="bf-name">Name</label><input id="bf-name" class="input" data-bf="name" value="' + esc(f.name) + '" placeholder="' + esc(local ? "Ollama on my PC" : entry.name || "") + '"></div></div>' +
      (local ? '<div class="field"><label for="bf-url">' + (f.relay ? "Address on this computer" : "Address") + '</label><input id="bf-url" class="input mono" data-bf="base_url" value="' + esc(f.base_url) + '" placeholder="Type an address, or use a button below"></div>' +
        '<div class="row" style="gap:8px"><button class="btn ghost" type="button" data-act="b-ollama" style="min-height:32px;padding:0 12px">Ollama on this computer</button>' +
        '<button class="btn ghost" type="button" data-act="b-lmstudio" style="min-height:32px;padding:0 12px">LM Studio on this computer</button></div>' +
        reachNotice() +
        '<label class="row check-row"><input type="checkbox" data-bf="relay"' + (f.relay ? " checked" : "") + "> Reach it through Open27 (for a server that only listens on this computer)</label>" +
        (f.relay
          ? '<div class="notice"><span>CODIE connects to Open27 at this computer\'s address (<b class="mono">' + esc(ip) + "</b>), and Open27 passes its requests to the server. " +
            "The server's own settings stay as they are, and only CODIE is let through. Open27 must keep running for this to work.</span></div>"
          : '<div class="notice"><span>Use this computer\'s network address (<b class="mono">' + esc(ip) + "</b>), not <span class=\"mono\">localhost</span>: to CODIE, localhost means itself. " +
            "The server must listen on the network, or turn on “Reach it through Open27” above.</span></div>")
        : entry.editable_base_url ? '<div class="field"><label for="bf-url">Address (optional)</label><input id="bf-url" class="input mono" data-bf="base_url" value="' + esc(f.base_url) +
          '" placeholder="' + esc(entry.default_base_url || "") + '"></div><p class="muted small" style="margin:-6px 0 0">Leave empty to use ' + esc(entry.name) + "'s standard address.</p>" : "") +
      '<div class="field"><label for="bf-key">API key ' + (entry.key === "required" ? "" : "(optional)") + '</label><input id="bf-key" class="input mono" type="password" autocomplete="off" spellcheck="false" placeholder="' +
      esc(saved && saved.has_key ? "Saved key is kept unless you type a new one" : entry.key === "required" ? "Required for this service" : "Leave empty for most local servers") + '"></div>' +
      '<label class="row check-row"><input type="checkbox" data-bf="is_app"' + (f.is_app ? " checked" : "") + "> This is my own app (it answers in OpenAI's format)</label>" +
      '<p class="muted small" style="margin:0">Saved on this computer. The key is sent to CODIE only while a job uses this service.</p>' +
      '<div class="row"><button class="btn primary" type="button" data-act="b-save"' + (data.busy ? " disabled" : "") + ">" + (editing ? "Save changes" : "Save service") + "</button>" +
      '<button class="btn ghost" type="button" data-act="b-cancel">Cancel</button></div></div>';
  }

  // Result of checking a server on this computer (after "Ollama on this computer" / "LM Studio on this computer").
  function reachNotice() {
    var r = data.brain.reach;
    if (!r) return "";
    if (r.kind === "checking") return '<p class="muted small" style="margin:0">Checking ' + esc(r.name) + " on this computer…</p>";
    if (r.kind === "direct") return '<div class="notice ok"><span><b>' + esc(r.name) + " answers on the network.</b> CODIE can reach it directly.</span></div>";
    if (r.kind === "none") return '<div class="notice warn"><span><b>Nothing answers on port ' + r.port + " on this computer.</b> Start " + esc(r.name) + " and try again.</span></div>";
    return '<div class="notice warn"><span><b>' + esc(r.name) + " is only listening on this computer</b>, so CODIE can't reach it. " +
      "Open27 can pass CODIE's requests through to it; nothing about " + esc(r.name) + " changes.</span></div>" +
      '<div class="row"><button class="btn primary" type="button" data-act="b-relay-on">Let CODIE reach it through Open27</button></div>' +
      '<p class="muted small" style="margin:0">Or make ' + esc(r.name) + " listen on the network yourself (Ollama: <span class=\"mono\">OLLAMA_HOST=0.0.0.0</span>). " +
      "That opens it to every device on your network and can affect other apps that use it.</p>";
  }

  function clock(ms) { var d = new Date(ms); return (d.getHours() < 10 ? "0" : "") + d.getHours() + ":" + (d.getMinutes() < 10 ? "0" : "") + d.getMinutes(); }

  // Problems with the services CODIE depends on, and things Open27 did by itself.
  function healthPanel(withSetting) {
    var b = data.brain, s = b.status;
    if (!s) return "";
    var health = s.health || {}, items = [];
    JOBS.forEach(function (j) {
      var h = health[j.id];
      if (!h || (h.state !== "unreachable" && h.state !== "error")) return;
      var who = h.service_name || "its service";
      items.push('<div class="notice ' + (h.state === "unreachable" ? "error" : "warn") + '"><span><b>' + esc(j.name) + ": " +
        esc(h.state === "unreachable" ? who + " isn't answering." : who + " had a problem.") + "</b> " +
        (h.state === "unreachable" ? "CODIE can't do this job until it's back." : esc(h.detail || "")) + "</span></div>" +
        '<div class="row"><button class="btn ghost" type="button" data-act="b-fallback" data-job="' + j.id + '"' + (data.busy ? " disabled" : "") +
        ">Switch " + esc(j.plain) + " to CODE27's cloud</button></div>");
    });
    (s.fallbacks || []).slice(-3).forEach(function (f) {
      var j = JOB_BY_ID[f.job];
      items.push('<div class="notice warn"><span><b>' + esc(j ? j.name : f.job) + " moved to CODE27's cloud at " + clock(f.at_ms) + "</b> because " +
        esc(f.service_name || "its service") + " stopped answering (automatic fallback is on).</span></div>");
    });
    if (s.handback && s.handback.reason === "app_timeout") {
      items.push('<div class="notice warn"><span><b>CODIE orchestrates again.</b> Your app stopped checking in at ' + clock(s.handback.at_ms) +
        ", so Open27 handed control back to CODIE.</span></div>");
    }
    var watched = s.routes && s.routes.some(function (r) { return r.target === "provider"; });
    var setting = withSetting && watched ? '<label class="row check-row"><input type="checkbox" data-act="b-auto-fallback"' + (s.auto_fallback ? " checked" : "") +
      (data.busy ? " disabled" : "") + "> If a service stops answering, move its job to CODE27's cloud by itself</label>" +
      '<p class="muted small" style="margin:0">Off by default: the job stops working until the service is back, but nothing is sent to CODE27\'s cloud without you choosing it.</p>' : "";
    if (!items.length && !setting) return "";
    return '<div class="panel sm"><div class="panel-body stack"><h3 style="margin:0">' + (items.length ? "Needs attention" : "If a service stops answering") + "</h3>" +
      items.join("") + setting + "</div></div>";
  }

  function keepRunningPanel() {
    var b = data.brain, s = b.status;
    if (!s || !s.needs_open27) return "";
    return '<div class="panel sm"><div class="panel-body stack"><h3 style="margin:0">Open27 needs to keep running</h3>' +
      '<p class="muted small" style="margin:0">A job uses a server through Open27. If Open27 stops, CODIE can\'t do that job until it starts again.</p>' +
      '<label class="row check-row"><input type="checkbox" data-act="b-autostart"' + (b.autostart ? " checked" : "") + (data.busy ? " disabled" : "") +
      "> Start Open27 when I log in (in the background, no window)</label></div></div>";
  }

  function servicesPanel() {
    var b = data.brain;
    var rows = b.services.map(function (s) {
      var where = serviceWhere(s), t = b.tests[s.id];
      var test = !t ? "" : t.ok ? '<span class="result ok">Reached · ' + t.models.length + " model" + (t.models.length === 1 ? "" : "s") + "</span>"
        : '<span class="result fail">Not reachable</span>';
      return '<div class="svc-row"><div class="svc-main"><div class="row" style="gap:8px"><b>' + esc(s.name) + "</b>" +
        (s.is_app ? '<span class="tag accent">Your app</span>' : "") +
        (s.relay ? '<span class="tag accent">Via Open27</span>' : "") +
        '<span class="tag' + (where === "local" ? " accent" : "") + '">' + (where === "local" ? "On your network" : "Outside service") + "</span>" +
        (s.has_key ? '<span class="tag">Key saved</span>' : "") + "</div>" +
        '<span class="muted small mono">' + esc(providerLabel(s.provider_id) + (s.base_url ? " · " + s.base_url : "") +
          (s.relay && s.relay_address ? " · CODIE uses " + s.relay_address : "")) + "</span>" +
        (t && !t.ok ? '<span class="small fail-text">' + esc(t.hint || t.error || "") + "</span>" : "") + "</div>" +
        '<div class="row svc-actions">' + test +
        (data.deviceId ? '<button class="btn ghost sm-btn" type="button" data-act="b-test" data-service="' + esc(s.id) + '"' + deviceAttrs() + ">Test</button>" : "") +
        '<button class="btn ghost sm-btn" type="button" data-act="b-edit" data-service="' + esc(s.id) + '">Edit</button>' +
        '<button class="btn ghost sm-btn" type="button" data-act="b-delete" data-service="' + esc(s.id) + '">Delete</button></div></div>';
    }).join("");
    return '<div class="panel"><div class="panel-body stack">' +
      '<div class="row" style="justify-content:space-between;align-items:flex-start"><div><h2 style="margin:0">Services</h2>' +
      '<p class="muted small" style="margin:4px 0 0">Model servers, AI services and your own app. Saved on this computer; CODIE only gets the ones a job uses.</p></div>' +
      (b.form ? "" : '<button class="btn primary" type="button" data-act="b-new">New service</button>') + "</div>" +
      (rows || (b.form ? "" : '<p class="muted" style="margin:0">No services yet. Add your model server, a service such as Grok or OpenAI, or your own app.</p>')) +
      serviceForm() + "</div></div>";
  }

  function privacyPanel(pv, pending) {
    function group(where, one, many) {
      var names = JOBS.filter(function (j) { return pv.jobs[j.id] === where; }).map(function (j) { return j.plain; });
      if (!names.length) return "";
      var list = names.length === 1 ? names[0] : names.slice(0, -1).join(", ") + " and " + names[names.length - 1];
      return " " + esc(list.charAt(0).toUpperCase() + list.slice(1)) + " " + (names.length === 1 ? one : many) + ".";
    }
    var text = pv.level === "private" ? "<b>Private.</b> All four jobs run on your network."
      : pv.level === "code27" ? "<b>CODE27 cloud.</b> All four jobs use CODE27's servers."
      : "<b>Partly private.</b>" + group("local", "stays on your network", "stay on your network") +
        group("code27", "goes to CODE27's cloud", "go to CODE27's cloud") + group("outside", "goes to an outside service", "go to outside services");
    return '<div class="panel sm privacy ' + pv.level + '"><div class="panel-body stack">' +
      '<div class="row" style="justify-content:space-between"><h3 style="margin:0">Privacy</h3>' + (pending ? '<span class="tag">Not applied yet</span>' : "") + "</div>" +
      '<p style="margin:0">' + text + "</p>" +
      '<p class="muted small" style="margin:0">Based on where each job is sent. CODIE\'s own background connections (sign-in, updates) haven\'t been measured yet.</p></div></div>';
  }

  function chargePanel() {
    var who = inCharge();
    function opt(key, label) {
      return '<button type="button" class="seg-btn" data-act="b-charge" data-who="' + key + '" aria-pressed="' + (who === key) + '"' + (data.busy ? " disabled" : "") + ">" + label + "</button>";
    }
    var pending = data.brain.draftOrch && data.brain.draftOrch !== who;
    return '<div class="panel sm"><div class="panel-body stack"><h3 style="margin:0">Orchestrator</h3>' +
      '<div class="seg" role="group" aria-label="Orchestrator">' + opt("codie", "CODIE") + opt("app", "Your app") + "</div>" +
      (pending ? '<p class="small" style="margin:0"><span class="tag">Not applied yet</span> Apply will make ' + (data.brain.draftOrch === "app" ? "your app" : "CODIE") + " the orchestrator.</p>" : "") +
      '<p class="muted small" style="margin:0">' + (who === "codie"
        ? "CODIE listens, talks and reacts on its own, and uses the services you've chosen for each job."
        : "Your app decides when CODIE listens, what it says and how it moves. CODIE's own greetings and reactions are off. CODIE can still answer if spoken to directly; route its jobs to your own services to keep that private too.") +
      "</p></div></div>";
  }

  function tokenPanel() {
    var masked = TOKEN ? TOKEN.slice(0, 7) + "…" + TOKEN.slice(-4) : (data.service.token_hint || "o27_…");
    return '<div class="panel"><div class="panel-body stack">' +
      "<h2>Connect your app</h2><p class=\"muted\" style=\"margin:0\">Your app talks to Open27 with this token. Keep it private; anyone with it can control CODIE.</p>" +
      '<div class="field"><label for="token">Host token</label><div class="row" style="flex-wrap:nowrap"><input id="token" class="input mono" readonly value="' + esc(masked) + '"><button class="btn ghost" type="button" data-act="copy">Copy</button></div></div>' +
      '<div class="grid-2"><div class="field"><label>Service address</label><div class="input mono" style="display:flex;align-items:center">' + esc(data.service.address) + "</div></div>" +
      '<div class="field"><label>Reachable from</label><div class="input" style="display:flex;align-items:center">' + (data.service.lan ? "This network (token required)" : "This computer only") + "</div></div></div>" +
      '<div class="field"><label>Try it</label><div class="input mono" style="height:auto;white-space:pre-wrap;font-size:12.5px">curl -H "Authorization: Bearer &lt;token&gt;" ' + esc(data.service.address) + "/v1/devices</div></div>" +
      "</div></div>";
  }

  function brainView() {
    var b = data.brain;
    var lede = "CODIE has four AI jobs. Out of the box all four run in CODE27's cloud. Add the services you want, then click a job to choose where it runs.";
    if (!b.loaded) return header(STEP_INDEX.brain, "Who does the thinking?", lede) + messages() + offlineNotice() + nav("Continue", true);
    var changes = changedJobs(), pv = privacyOf(b.draft), s = b.status || {};
    var answer = b.worked === true ? '<span class="result ok">Confirmed</span>' : b.worked === false ? '<span class="result fail">Noted: didn\'t work</span>' :
      '<span class="row" style="gap:6px;display:inline-flex"><span class="muted">Did it answer?</span>' +
      '<button class="btn ghost" type="button" data-act="b-yes" style="min-height:30px;padding:0 10px">Yes</button>' +
      '<button class="btn ghost" type="button" data-act="b-no" style="min-height:30px;padding:0 10px">No</button></span>';
    var actions = '<div class="row">' +
      '<button class="btn primary" type="button" data-act="b-apply"' + deviceAttrs((!changes.length && !(b.draftOrch && b.draftOrch !== inCharge())) || data.busy || !data.deviceId) + ">Apply to CODIE</button>" +
      '<button class="btn ghost" type="button" data-act="b-test-all"' + deviceAttrs(data.busy || !data.deviceId) + ">Test services</button>" +
      (s.applied ? '<button class="btn ghost" type="button" data-act="b-restore"' + deviceAttrs(data.busy) + ">Put everything back</button>" : "") +
      (changes.length ? '<span class="tag">' + changes.length + " change" + (changes.length > 1 ? "s" : "") + " not applied</span>" : "") + "</div>" +
      (s.applied && !changes.length ? '<p style="margin:0">Say something to CODIE. ' + answer + "</p>" : "") +
      (s.applied ? '<p class="muted small" style="margin:0">Open27 saved CODIE\'s original settings before the first change. “Put everything back” restores them exactly.</p>' : "");
    return header(STEP_INDEX.brain, "Who does the thinking?", lede) + messages() + offlineNotice() + servicesPanel() +
      '<div class="panel diagram-panel"><div class="panel-body"><div class="diagram-scroll">' + diagramSvg() + "</div>" +
      '<div class="legend"><span><i class="lg code27"></i>CODE27 cloud</span><span><i class="lg local"></i>On your network</span><span><i class="lg outside"></i>Outside service</span>' +
      '<span><i class="lg app"></i>Your app</span><span class="muted">Click a job to choose where it runs</span></div></div></div>' +
      routeMenu() +
      '<div class="grid-2">' + chargePanel() + privacyPanel(pv, changes.length > 0) + "</div>" +
      (inCharge() === "app" ? tokenPanel() : "") +
      actions + configPanel() + healthPanel(true) + keepRunningPanel() + nav("Continue");
  }

  // Saved configurations: named routing setups kept by Open27 (service, model and voice per job, plus the orchestrator).
  function configSummary(c) {
    return DIAGRAM_ROWS.map(function (row) {
      var r = c.routes[row.id];
      if (!r) return null;
      var s = r.target === "service" ? serviceById(r.service_id) : null;
      return row.short + ": " + (r.target === "cloud" ? "CODE27" : s ? s.name : "deleted service");
    }).filter(Boolean).join(" · ");
  }
  function configPanel() {
    var b = data.brain, list = b.configs || [];
    var rows = list.map(function (c) {
      var problems = Object.keys(c.problems || {});
      return '<div class="svc-row"><div class="svc-main"><div class="row" style="gap:8px"><b>' + esc(c.name) + "</b>" +
        '<span class="tag' + (c.orchestrator === "app" ? " app-tag" : "") + '">' + (c.orchestrator === "app" ? "Your app orchestrates" : "CODIE orchestrates") + "</span>" +
        (problems.length ? '<span class="tag warn-tag">' + problems.length + " job" + (problems.length > 1 ? "s need" : " needs") + " a new service</span>" : "") + "</div>" +
        '<span class="muted small">' + esc(configSummary(c)) + "</span></div>" +
        '<div class="row svc-actions"><button class="btn ghost sm-btn" type="button" data-act="b-cfg-load" data-cfg="' + esc(c.id) + '">Load</button>' +
        '<button class="btn ghost sm-btn" type="button" data-act="b-cfg-delete" data-cfg="' + esc(c.id) + '">Delete</button></div></div>';
    }).join("");
    return '<div class="panel"><div class="panel-body stack"><div><h2 style="margin:0">Saved configurations</h2>' +
      '<p class="muted small" style="margin:4px 0 0">Keep a setup you like and switch back to it later. Saved on this computer; loading one changes nothing on CODIE until you click Apply.</p></div>' +
      (rows || '<p class="muted" style="margin:0">None yet. Set up the diagram the way you want it, then save it here.</p>') +
      '<div class="row" style="flex-wrap:nowrap"><input id="cfg-name" class="input" placeholder="Name this setup, e.g. Private evenings" aria-label="Configuration name">' +
      '<button class="btn ghost" type="button" data-act="b-cfg-save"' + (data.busy ? " disabled" : "") + ">Save current setup</button></div></div></div>";
  }
  function refreshConfigs() {
    return backend.configurations().then(function (r) { data.brain.configs = r.configurations || []; render(); }, function () {});
  }

  function loadBrain() {
    var b = data.brain;
    var reads = [backend.services(), data.deviceId ? backend.provCatalog(data.deviceId) : Promise.resolve({ providers: [], this_computer: null }),
                 data.deviceId ? backend.routing(data.deviceId) : Promise.resolve(null)];
    return run("Reading CODIE's AI settings", Promise.all(reads)).then(function (r) {
      b.services = r[0].services || []; b.catalog = r[1].providers || []; b.thisComputer = r[1].this_computer;
      b.status = r[2]; b.draft = routesFromStatus(r[2]); b.loaded = true;
      backend.autostart().then(function (a) { b.autostart = !!a.enabled; render(); }, function () {});
      refreshConfigs();
      if (r[2] && r[2].in_charge) state.mode = r[2].in_charge === "app" ? "body" : "provider";
      render();
    });
  }

  function refreshServices() {
    return backend.services().then(function (r) { data.brain.services = r.services || []; render(); });
  }

  function testService(id) {
    var b = data.brain, s = serviceById(id);
    return run("Asking CODIE to reach " + (s ? s.name : "the service"), backend.testService(data.deviceId, id)).then(function (r) {
      b.tests[id] = r.test;
      if (r.test.ok) b.models[id] = r.test.models;
      JOBS.forEach(function (j) { // fill in a model for jobs that picked this service before its models were known
        var route = b.draft[j.id];
        if (route && route.target === "service" && route.service_id === id && !route.model && r.test.ok && r.test.models.length) route.model = r.test.models[0];
      });
      render();
    });
  }

  function brainAction(a, el) {
    var b = data.brain, id = el.dataset.service;
    if (a === "b-new") {
      var first = (b.catalog || []).filter(function (c) { return c.local_server; })[0] || (b.catalog || [])[0];
      b.form = { id: null, provider_id: first ? first.id : "custom_openai_compatible", name: "", base_url: "", is_app: false, relay: false };
      b.reach = null; data.error = ""; render();
    } else if (a === "b-edit") {
      var s = serviceById(id);
      b.form = { id: s.id, provider_id: s.provider_id, name: s.name, base_url: s.base_url || "", is_app: !!s.is_app, relay: !!s.relay };
      b.reach = null; data.error = ""; render();
    } else if (a === "b-cancel") { b.form = null; b.reach = null; data.error = ""; render(); }
    else if (a === "b-ollama" || a === "b-lmstudio") {
      var port = a === "b-ollama" ? 11434 : 1234, label = a === "b-ollama" ? "Ollama" : "LM Studio";
      b.form.base_url = b.form.relay ? "http://127.0.0.1:" + port + "/v1" : "http://" + (b.thisComputer || "192.168.x.x") + ":" + port + "/v1";
      if (!b.form.name) b.form.name = label + " on this computer";
      b.reach = { kind: "checking", name: label, port: port }; render();
      backend.reachability({ base_url: "http://" + (b.thisComputer || "127.0.0.1") + ":" + port + "/v1", device_id: data.deviceId || undefined }).then(function (r) {
        if (!b.form || !b.reach || b.reach.port !== port) return;
        b.reach.kind = r.network ? "direct" : r.suggest_relay ? (b.form.relay ? null : "relay") : "none";
        if (!b.reach.kind) b.reach = null;
        render();
      }, function () { b.reach = null; render(); });
    } else if (a === "b-relay-on") {
      b.form.relay = true;
      b.form.base_url = "http://127.0.0.1:" + (b.reach ? b.reach.port : 11434) + "/v1";
      b.reach = null; render();
    } else if (a === "b-cfg-save") {
      var nameField = $("#cfg-name"), cfgName = nameField ? nameField.value.trim() : "";
      if (!cfgName) { data.error = "Give the setup a name first."; render(); return; }
      var cfgRoutes = {};
      JOBS.forEach(function (j) {
        var r = b.draft[j.id];
        if (!r || r.target === "other") return;
        cfgRoutes[j.id] = r.target === "cloud" ? { target: "cloud" } : { target: "service", service_id: r.service_id, model: r.model || "", voice: r.voice || "" };
      });
      run("Saving “" + cfgName + "”", backend.saveConfiguration({ name: cfgName, routes: cfgRoutes, orchestrator: b.draftOrch || inCharge() })).then(function () {
        data.note = "Saved “" + cfgName + "”."; return refreshConfigs();
      }, function () {});
    } else if (a === "b-cfg-load") {
      var cfg = (b.configs || []).filter(function (c) { return c.id === el.dataset.cfg; })[0];
      if (!cfg) return;
      var skipped = [];
      Object.keys(cfg.routes).forEach(function (jid) {
        var r = cfg.routes[jid];
        if (r.target === "service" && !serviceById(r.service_id)) { skipped.push(JOB_BY_ID[jid].plain); return; }
        b.draft[jid] = r.target === "cloud" ? { target: "cloud" } : { target: "service", service_id: r.service_id, model: r.model || "", voice: r.voice || "" };
      });
      b.draftOrch = cfg.orchestrator !== inCharge() ? cfg.orchestrator : null;
      b.menu = null;
      data.note = "Loaded “" + cfg.name + "”. Nothing changes on CODIE until you click Apply." +
        (skipped.length ? " Its service for " + skipped.join(" and ") + " was deleted; choose a new one." : "");
      render();
    } else if (a === "b-cfg-delete") {
      run("Deleting the configuration", backend.deleteConfiguration(el.dataset.cfg)).then(refreshConfigs, function () {});
    } else if (a === "b-fallback") {
      var job = el.dataset.job, jobRoutes = {};
      jobRoutes[job] = { target: "cloud" };
      run("Moving " + JOB_BY_ID[job].plain + " to CODE27's cloud", backend.applyRouting(data.deviceId, { routes: jobRoutes })).then(function (st) {
        b.status = st; b.draft[job] = { target: "cloud" }; render();
      }, function () {});
    } else if (a === "b-auto-fallback") {
      var auto = !!el.checked;
      run(auto ? "Turning on automatic fallback" : "Turning off automatic fallback", backend.setAutoFallback(auto)).then(function (r) {
        if (b.status) b.status.auto_fallback = !!r.auto_fallback; render();
      }, function () { render(); });
    } else if (a === "b-autostart") {
      var on = !!el.checked;
      run(on ? "Setting Open27 to start when you log in" : "Turning off starting with this computer", backend.setAutostart(on)).then(function (r) {
        b.autostart = !!r.enabled; render();
      }, function () { render(); });
    } else if (a === "b-save") {
      var f = b.form, entry = catalogEntry(f.provider_id) || {}, keyField = $("#bf-key"), key = keyField ? keyField.value.trim() : "";
      var name = f.name.trim() || (entry.local_server ? "" : entry.name || "");
      if (!name) { data.error = "Give the service a name."; render(); return; }
      if (entry.local_server && !f.base_url.trim()) { data.error = "Enter the server's address, or click “Ollama on this computer” to fill it in."; render(); return; }
      var existing = f.id ? serviceById(f.id) : null;
      if (entry.key === "required" && !key && !(existing && existing.has_key)) { data.error = "This service needs an API key."; render(); return; }
      var body = { name: name, base_url: entry.editable_base_url ? f.base_url.trim() : "", is_app: f.is_app, relay: !!(entry.local_server && f.relay) };
      if (key) body.api_key = key;
      if (keyField) keyField.value = "";
      var save = f.id ? backend.updateService(f.id, body) : backend.createService(Object.assign({ provider_id: f.provider_id }, body));
      run(f.id ? "Saving " + name : "Adding " + name, save).then(function (saved) {
        b.form = null; b.reach = null; delete b.tests[saved.id]; delete b.models[saved.id];
        return refreshServices().then(function () { if (data.deviceId) return testService(saved.id); });
      }).catch(function () {});
    } else if (a === "b-delete") {
      var using = JOBS.filter(function (j) { var r = b.draft[j.id]; return r && r.target === "service" && r.service_id === id; });
      if (using.length) { data.error = "Move " + using.map(function (j) { return j.plain; }).join(" and ") + " to another service first."; render(); return; }
      run("Deleting", backend.deleteService(id)).then(function () { delete b.tests[id]; delete b.models[id]; return refreshServices(); }).catch(function () {});
    } else if (a === "b-test") { testService(id).catch(function () {}); }
    else if (a === "b-test-all") {
      var ids = [];
      JOBS.forEach(function (j) { var r = b.draft[j.id]; if (r && r.target === "service" && ids.indexOf(r.service_id) < 0) ids.push(r.service_id); });
      if (!ids.length) ids = b.services.map(function (x) { return x.id; });
      if (!ids.length) { data.note = "Add a service first."; render(); return; }
      ids.reduce(function (p, sid) { return p.then(function () { return testService(sid); }); }, Promise.resolve()).catch(function () {});
    } else if (a === "b-menu-close") { b.menu = null; render(); }
    else if (a === "b-apply") {
      var routes = {}, missing = [];
      changedJobs().forEach(function (jid) {
        var r = b.draft[jid];
        if (r.target === "other") return;
        if (r.target === "service" && !r.model) missing.push(JOB_BY_ID[jid].plain);
        routes[jid] = r.target === "cloud" ? { target: "cloud" } : { target: "service", service_id: r.service_id, model: r.model, voice: r.voice || "" };
      });
      if (missing.length) { data.error = "Choose a model for " + missing.join(" and ") + "."; render(); return; }
      var orch = b.draftOrch && b.draftOrch !== inCharge() ? b.draftOrch : null;
      var step = Object.keys(routes).length ? backend.applyRouting(data.deviceId, { routes: routes }) : backend.routing(data.deviceId);
      run("Applying to CODIE", step.then(function (st) {
        return orch ? backend.setInCharge(data.deviceId, orch).then(function (r) { state.mode = r.mode || (orch === "app" ? "body" : "provider"); return st; }) : st;
      })).then(function (st) {
        b.status = st; b.draft = routesFromStatus(st); b.draftOrch = null; b.menu = null; b.worked = null; render();
      }, function () {});
    } else if (a === "b-restore") {
      run("Putting CODIE's original settings back", backend.provRestore(data.deviceId)).then(function (st) {
        b.status = st; b.draft = routesFromStatus(st); b.menu = null; b.worked = null;
        data.note = "CODIE's original AI settings are back."; render();
      }, function () {});
    } else if (a === "b-charge") {
      var who = el.dataset.who;
      if (who === inCharge()) return;
      var change = data.deviceId ? backend.setInCharge(data.deviceId, who) : backend.setMode(who === "app" ? "body" : "provider");
      run(who === "app" ? "Making your app the orchestrator" : "Making CODIE the orchestrator", change).then(function (r) {
        state.mode = r.mode || (who === "app" ? "body" : "provider"); b.draftOrch = null; render();
      }, function () {});
    } else if (a === "b-yes" || a === "b-no") { b.worked = a === "b-yes"; render(); }
  }

  function brainSummaryText(status) {
    var routes = routesFromStatus(status);
    return JOBS.map(function (j) { return j.name + ": " + routeLabel(routes[j.id]); });
  }

  // Form fields and route choices keep their values across re-renders (the API key field is deliberately not kept).
  function brainField(e) {
    var t = e.target, b = data.brain, ds = t.dataset || {};
    if (ds.bf && b.form) {
      b.form[ds.bf] = t.type === "checkbox" ? t.checked : t.value;
      if (ds.bf === "provider_id" && e.type === "change") { b.form.base_url = ""; b.form.relay = false; b.reach = null; data.error = ""; render(); }
      if (ds.bf === "relay" && e.type === "change") { b.reach = null; render(); }
      return true;
    }
    if (ds.route && e.type === "change") {
      var job = ds.route, prev = b.draft[job] || {};
      if (t.value === "cloud") b.draft[job] = { target: "cloud" };
      else {
        var models = b.models[t.value] || [];
        b.draft[job] = { target: "service", service_id: t.value, model: prev.service_id === t.value ? prev.model : (models[0] || ""), voice: prev.service_id === t.value ? prev.voice : "" };
      }
      render();
      return true;
    }
    if (ds.routeModel) { b.draft[ds.routeModel].model = t.value.trim(); if (e.type === "change") render(); return true; }
    if (ds.routeVoice) { b.draft.tts.voice = t.value.trim(); if (e.type === "change") render(); return true; }
    return false;
  }

  function openJobMenu(job) {
    data.brain.menu = data.brain.menu === job ? null : job; render();
    var menu = $(".route-menu");
    if (menu && menu.scrollIntoView) menu.scrollIntoView({ block: "nearest", behavior: reduceMotionPref() ? "auto" : "smooth" });
  }
  function reduceMotionPref() { return !!(window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches); }

  function dashboard() {
    var caps = data.capabilities || [];
    var verified = caps.filter(function (c) { return c.status === "verified"; }).length;
    var d = data.device || {};
    var ps = data.brain.status;
    var pv = ps ? privacyOf(routesFromStatus(ps)) : null;
    var lede = inCharge() === "app"
      ? "<b>Your app orchestrates.</b> Your application can now use CODIE as its body."
      : "<b>CODIE orchestrates</b>, using the services you chose for each job.";
    if (pv) lede += " " + (pv.level === "private" ? "All four AI jobs run on your network." : pv.level === "code27" ? "All four AI jobs use CODE27's cloud." : "Some AI jobs leave your network.");
    var brainPanel = ps
      ? '<div class="panel sm"><div class="panel-body stack"><div class="row" style="justify-content:space-between"><h3 style="margin:0">Where CODIE\'s AI jobs run</h3>' +
        (pv ? '<span class="tag' + (pv.level === "private" ? " accent" : "") + '">' + (pv.level === "private" ? "Private" : pv.level === "code27" ? "CODE27 cloud" : "Partly private") + "</span>" : "") + "</div>" +
        '<ul class="job-list">' + brainSummaryText(ps).map(function (line) { return "<li>" + esc(line) + "</li>"; }).join("") + "</ul>" +
        '<div class="row"><button class="btn ghost" type="button" data-act="b-goto"' + deviceAttrs() + ">Change</button>" +
        (ps.applied ? '<button class="btn ghost" type="button" data-act="b-restore"' + deviceAttrs() + ">Put everything back</button>" : "") + "</div></div></div>" : "";
    var off = offline();
    return '<div><p class="eyebrow">' + (off ? "Not reachable" : "Ready") + "</p><h1>" + esc(d.name || "CODIE") + (off ? " isn't reachable" : " is connected") +
      '</h1><p class="lede">' + (off ? "Open27 is running, but CODIE stopped answering at " + esc(d.host || "its address") + ". Check that it's on and on the same network as this computer. This page notices by itself when it's back."
        : lede) + "</p></div>" +
      messages() +
      '<div class="row"><button class="btn primary" type="button" data-act="diag-open">Testing &amp; diagnostics</button>' +
      '<span class="muted small">Try each feature, re-run the automatic checks, see CODIE\'s latest errors.</span></div>' +
      healthPanel(false) + brainPanel + keepRunningPanel() +
      '<div class="stats">' +
      '<div class="panel sm"><div class="panel-body stat"><span class="v">' + (off ? "Offline" : data.online === null && d.online === false ? "Offline" : "Online") + '</span><span class="k">' + esc(d.host || "Device") + "</span></div></div>" +
      '<div class="panel sm"><div class="panel-body stat"><span class="v">' + verified + " / " + caps.length + '</span><span class="k">Verified features</span></div></div>' +
      '<div class="panel sm"><div class="panel-body stat"><span class="v">' + (inCharge() === "app" ? "Your app" : "CODIE") + '</span><span class="k">Orchestrator</span></div></div>' +
      '<div class="panel sm"><div class="panel-body stat"><span class="v mono" style="font-size:18px">' + esc(data.service.address.replace(/^https?:\/\//, "")) + '</span><span class="k">Service</span></div></div></div>' +
      '<div class="panel"><div class="panel-body stack"><div class="row" style="justify-content:space-between"><h2>Recent events</h2><span class="tag accent">' + (LIVE ? "Live" : "Sample") + "</span></div>" +
      (data.log.entries.length ? '<div class="log-list">' + logRows(data.log.entries.slice(0, 8)) + "</div>" +
        '<p class="muted small" style="margin:0">The full log is in Testing &amp; diagnostics.</p>'
        : '<p class="muted" style="margin:0">' + (data.log.loaded ? "Nothing recorded yet. Run a test or change where a job runs." : "Reading…") + "</p>") +
      '</div></div><div class="row" style="justify-content:space-between"><div class="row"><button class="btn ghost" type="button" data-act="restart">Run setup again</button>' +
      '<button class="btn ghost" type="button" data-act="unpair">Unpair</button></div>' +
      '<button class="btn ghost" type="button" data-act="stop" title="Stops the Open27 service on this computer">Stop Open27</button></div>';
  }

  function render() {
    renderTrack();
    var pill = $("#device-status");
    var paired = !!data.deviceId;
    var name = (data.device && data.device.name) || "CODIE";
    pill.className = "status-pill" + (offline() ? " warn" : paired ? " online" : data.selected ? " warn" : "");
    $(".txt", pill).textContent = offline() ? name + " offline" : paired ? name + " online" : data.selected ? "Not paired" : "No device";
    var focused = document.activeElement && document.activeElement.closest && document.activeElement.closest("#code") ? Array.prototype.indexOf.call($("#code").children, document.activeElement) : -1;
    var codes = $("#code") ? Array.prototype.map.call($("#code").children, function (i) { return i.value; }) : null;
    view.innerHTML = '<div class="stack">' + (state.diag ? diagView() : state.dashboard ? dashboard() : VIEWS[STEPS[state.step].key]()) + "</div>";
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
  // The same, without the busy notice (Feature Test refreshes it after each answer).
  function refreshCapabilities() {
    if (!data.deviceId) return;
    backend.capabilities(data.deviceId).then(function (caps) { data.capabilities = caps; render(); }, function () {});
  }

  function enter(step) {
    state.step = step; state.dashboard = false; state.diag = false; data.error = ""; render();
    if (STEPS[step].key === "find" && !data.scanned) scan();
    if (STEPS[step].key === "pair" && !data.pairingId && data.selected && !data.selected.paired_device_id) startPairing().catch(function () {});
    if (data.deviceId) watchOnline();
    if (STEPS[step].key === "check") runAutoChecks();
    if (STEPS[step].key === "brain" && !data.brain.loaded) loadBrain().catch(function () {});
  }

  // record: tell the service setup finished for this device (not needed when the service already said so).
  function finishSetup(record) {
    state.done = STEPS.length - 1; state.dashboard = true; state.diag = false;
    if (record && data.deviceId) backend.setSetup(data.deviceId, true).catch(function (err) { data.error = err.message; render(); });
    render();
    watchOnline();
    watchLog();
    openEvents();
    if (data.deviceId && !data.capabilities) loadCapabilities().catch(function () {});
    if (data.deviceId) Promise.all([backend.services(), backend.provCatalog(data.deviceId), backend.routing(data.deviceId)]).then(function (r) {
      data.brain.services = r[0].services || []; data.brain.catalog = r[1].providers || []; data.brain.status = r[2];
      if (!data.brain.draft || !changedJobs().length) data.brain.draft = routesFromStatus(r[2]);
      if (r[2].in_charge) state.mode = r[2].in_charge === "app" ? "body" : "provider";
      render();
    }, function () {});
  }

  var socket = null;
  function eventText(e) {
    if (e.topic === "command.result" && e.data) return e.data.command + ": " + e.data.state;
    if (e.topic === "character_model" && e.data) return "character: slot " + e.data.slot_number + (e.data.loading ? " loading" : " loaded");
    if (e.topic === "chat_turn" && e.data) return "conversation: " + (e.data.state || "update");
    if (e.topic === "provider.applied" || e.topic === "provider.restored") {
      if (e.data && e.data.routes) {
        var pending = data.brain.draft && changedJobs().length;
        data.brain.status = Object.assign({}, data.brain.status || {}, e.data);
        if (!pending) data.brain.draft = routesFromStatus(data.brain.status);
      }
      return e.topic === "provider.applied" ? "AI jobs: new routing applied" : "AI jobs: original settings restored";
    }
    if (e.topic === "in_charge.changed" && e.data) {
      state.mode = e.data.in_charge === "app" ? "body" : "provider";
      return "orchestrator: " + (e.data.in_charge === "app" ? "your app" : "CODIE");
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
      if (e.source === "open27") pollLog();  // the service just logged it; show it without waiting for the cycle
      else if (state.dashboard) render();
    };
    socket.onclose = function () { socket = null; if (state.dashboard) setTimeout(openEvents, 3000); };
  }

  document.addEventListener("click", function (e) {
    var t = e.target;
    var stepBtn = t.closest("[data-step]");
    if (stepBtn) { enter(+stepBtn.dataset.step); return; }
    var pick = t.closest("[data-select]");
    if (pick) { data.selected = data.found[+pick.dataset.select]; data.pairingId = null; render(); return; }
    var jobChip = t.closest("[data-job]");
    if (jobChip) { openJobMenu(jobChip.dataset.job); return; }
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
      backend.check(data.deviceId, name, checkParams(name)).then(function (r) {
        r.at = Date.now(); data.results[name] = r; render();
        // Self-verifying checks record their own answer; a character or outfit change alters the choices.
        if (r.auto) refreshCapabilities();
        if (name === "character" && r.state === "completed") ["character", "outfit", "animate", "morph", "expression"].forEach(function (n) { loadOptions(n); });
      },
        function (err) { data.results[name] = { state: "failed", error: { message: err.message }, at: Date.now() }; render(); });
      return;
    }
    var act = t.closest("[data-act]");
    if (!act) return;
    var a = act.dataset.act;
    if (a === "b-goto") { enter(STEP_INDEX.brain); return; }
    if (a === "diag-open") { openDiag(); return; }
    if (a === "diag-close") { state.diag = false; data.error = ""; render(); window.scrollTo(0, 0); return; }
    if (a === "auto-run") { runAutoChecks(); return; }
    if (a.indexOf("b-") === 0) { brainAction(a, act); return; }
    if (a === "back") enter(Math.max(0, state.step - 1));
    else if (a === "rescan") scan();
    else if (a === "restart-pairing" || a === "repair") startPairing().catch(function () {});
    else if (a === "unpair-card") {
      var target = data.selected && data.selected.paired_device_id;
      if (!target) return;
      run("Unpairing", backend.unpair(target)).then(function () {
        data.selected.paired_device_id = null;
        data.deviceId = null; data.device = null; data.capabilities = null; data.pairingId = null; data.online = null;
        data.results = {}; data.answers = {}; data.auto = { running: false, items: [] }; state.done = -1;
        data.log = { entries: [], lastId: 0, problemsOnly: false, interval: data.log.interval, loaded: false };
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
    } else if (a === "restart") {
      // Run setup again: the service forgets that setup finished, so the next start opens the wizard too.
      if (data.deviceId) backend.setSetup(data.deviceId, false).catch(function () {});
      state.dashboard = false; state.diag = false; enter(0);
    }
    else if (a === "unpair") {
      run("Unpairing", backend.unpair(data.deviceId)).then(function () {
        data.deviceId = null; data.device = null; data.capabilities = null; data.selected = null; data.pairingId = null; data.online = null;
        data.auto = { running: false, items: [] };
        data.log = { entries: [], lastId: 0, problemsOnly: false, interval: data.log.interval, loaded: false };
        state.done = -1; if (socket) socket.close(); enter(0);
      }, function () {});
    } else if (a === "service-restart") {
      restartService();
    } else if (a === "stop") {
      showServiceMenu(false);
      run("Stopping Open27", backend.stop()).then(function () {
        stopHealthWatch();
        $("#update-banner").hidden = true;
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
      if (!$("#code")) { state.done = Math.max(state.done, 1); enter(STEP_INDEX.brain); return; } // already paired
      var code = Array.prototype.map.call($("#code").children, function (i) { return i.value; }).join("");
      if (!/^\d{6}$/.test(code)) { data.error = "Type all six digits shown on CODIE."; render(); return; }
      run("Pairing", backend.confirm(data.pairingId, code)).then(function (device) {
        data.device = device; data.deviceId = device.device_id; data.pairingId = null;
        if (data.selected) data.selected.paired_device_id = device.device_id;
        state.done = Math.max(state.done, 1); data.capabilities = null; data.online = true; enter(STEP_INDEX.brain);
      }, function () {});
    } else if (key === "check") finishSetup(true);
    else { state.done = Math.max(state.done, state.step); enter(state.step + 1); }
  }

  document.addEventListener("change", brainField);

  document.addEventListener("input", function (e) {
    if (brainField(e)) return;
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
    var chip = e.target.closest && e.target.closest("[data-job]");
    if (chip && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openJobMenu(chip.dataset.job); }
    if (e.key === "Escape" && data.brain.menu) { var open = data.brain.menu; data.brain.menu = null; render(); var back = $('[data-job="' + open + '"]'); if (back) back.focus(); }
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

  /* ----- the service itself: restart, stop, update banner ----- */
  var serviceMenu = $("#service-menu"), serviceOpener = $("#service-toggle"), healthTimer = null;
  function showServiceMenu(open) {
    serviceMenu.hidden = !open;
    serviceOpener.setAttribute("aria-expanded", String(open));
    if (open) {
      var s = data.service, info = $("#service-info");
      info.textContent = "Runs in the background on this computer" + (s.build ? " · build " + s.build : "");
      $("#service-restart").hidden = s.can_restart === false;
      $("#service-restart").focus();
    }
  }
  serviceOpener.addEventListener("click", function () { showServiceMenu(serviceMenu.hidden); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !serviceMenu.hidden) { showServiceMenu(false); serviceOpener.focus(); } });
  document.addEventListener("pointerdown", function (e) {
    if (!serviceMenu.hidden && !serviceMenu.contains(e.target) && !serviceOpener.contains(e.target)) showServiceMenu(false);
  });

  function serviceMessage(eyebrow, title, text) {
    view.innerHTML = '<div class="stack"><div><p class="eyebrow">' + esc(eyebrow) + "</p><h1>" + esc(title) + '</h1><p class="lede">' + text + "</p></div></div>";
  }

  function checkHealth() {
    if (!LIVE) return;
    backend.health().then(function (h) {
      if (!h || !h.ok) return;
      data.service.pid = h.pid; data.service.build = h.build;
      $("#update-banner").hidden = !h.update_ready || data.service.can_restart === false;
    }, function () {});
  }
  function stopHealthWatch() {
    if (healthTimer) { clearInterval(healthTimer); healthTimer = null; }
    if (onlineTimer) { clearInterval(onlineTimer); onlineTimer = null; }
  }

  // Ask the service every 15 s whether CODIE answers; the pill, dashboard and device buttons follow it.
  var ONLINE_POLL_MS = 15000, onlineTimer = null;
  function pollOnline() {
    var id = data.deviceId;
    if (!id) return;
    backend.online(id).then(function (on) {
      if (id !== data.deviceId) return;
      var was = data.online;
      data.online = !!on;
      if (was === data.online) return;
      if (data.online && state.dashboard) openEvents();
      var typing = document.activeElement && /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName);
      if (!typing) render();
    }, function () {});  // the service itself not answering is the health check's job
  }
  function watchOnline() {
    if (onlineTimer || !data.deviceId) return;
    pollOnline();
    onlineTimer = setInterval(pollOnline, ONLINE_POLL_MS);
  }

  function restartService() {
    showServiceMenu(false);
    if (!LIVE) { data.note = "Sample page: there's no service to restart."; render(); return; }
    stopHealthWatch();
    if (socket) { socket.onclose = null; socket.close(); socket = null; }
    var oldPid = data.service.pid;
    serviceMessage("Restarting", "Restarting Open27…", "This page reloads by itself when the service is back. CODIE isn't affected.");
    backend.restart().then(function (r) {
      if (r && r.pid) oldPid = r.pid;
      var started = Date.now();
      (function poll() {
        backend.health().then(function (h) {
          if (h && h.ok && h.pid !== oldPid) { location.reload(); return; }
          retry();
        }, retry);
        function retry() {
          if (Date.now() - started > 30000) {
            serviceMessage("Restart", "Open27 didn't come back", "Start it again with the Open27 shortcut, or run <span class=\"mono\">open27 restart</span> in a terminal, then reload this page.");
            return;
          }
          setTimeout(poll, 600);
        }
      })();
    }, function (err) {
      serviceMessage("Restart", "Open27 couldn't restart", esc(err.message) + ". Use the Open27 shortcut or <span class=\"mono\">open27 restart</span>.");
    });
  }

  // Refresh where jobs run and their health every 30 s (the diagram's unapplied choices are kept).
  setInterval(function () {
    var onBrain = !state.dashboard && STEPS[state.step].key === "brain";
    if (!LIVE || !data.deviceId || data.busy || offline() || !(state.dashboard || (onBrain && data.brain.loaded))) return;
    backend.routing(data.deviceId).then(function (st) {
      var typing = document.activeElement && /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName);
      data.brain.status = st;
      if (!data.brain.loaded) data.brain.draft = routesFromStatus(st);
      if (!typing) render();
    }, function () {});
  }, 30000);

  /* ----- start ----- */
  checkHealth();
  if (LIVE) healthTimer = setInterval(checkHealth, 60000);
  Promise.all([backend.service(), backend.devices()]).then(function (r) {
    data.service = Object.assign(data.service, r[0] || {});
    if (data.service.update_ready && data.service.can_restart !== false) $("#update-banner").hidden = false;
    state.mode = data.service.mode || "body";
    var devices = r[1] || [];
    if (devices.length) {
      data.device = devices[0]; data.deviceId = devices[0].device_id;
      data.selected = { host: devices[0].host, port: devices[0].port, name: devices[0].name, firmware: devices[0].firmware,
                        logged_in: true, paired_device_id: devices[0].device_id };
      data.found = [data.selected]; data.scanned = true; state.done = 1;
      if (devices[0].online === false) data.online = false;
      watchOnline();
      if (devices[0].setup_finished) { finishSetup(false); return; }
      enter(STEP_INDEX.brain);
    } else enter(0);
  }, function (err) { data.error = err.message; enter(0); });
})();
