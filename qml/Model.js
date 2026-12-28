/* ram-keeper — pure data shaping.
 *
 * Everything here is pure so the panel never has to think about parsing,
 * ordering, or formatting. QML delegates; this file decides.
 */

// ---------------------------------------------------------------------------
// Units and formatting
// ---------------------------------------------------------------------------

// Only JSON scalar numbers/strings may be converted. Arbitrary objects can
// shadow toString/valueOf and throw, even when the input is syntactically valid.
function numericScalar(value) {
  if (typeof value === "number") return value;
  if (typeof value === "string" && value.trim() !== "") return Number(value);
  return NaN;
}

function plainLabel(value, fallback) {
  return typeof value === "string" && value !== "" ? value : fallback;
}

function safeNonNeg(value) {
  if (value === null || value === undefined || typeof value === "boolean"
      || typeof value === "object") {
    return 0;
  }
  var n = numericScalar(value);
  return (isFinite(n) && n > 0) ? n : 0;
}

function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || typeof bytes === "boolean"
      || Array.isArray(bytes)
      || (typeof bytes === "string" && bytes.trim() === "")) {
    return "0 MB";
  }
  var n = numericScalar(bytes);
  if (!isFinite(n) || n < 0) return "0 MB";
  if (n < 1024) {
    var b = Math.round(n);
    return b < 1024 ? b + " B" : "1 KB";
  }
  var kb = n / 1024;
  if (Math.round(kb) < 1024) return Math.round(kb) + " KB";
  var mb = n / 1048576;
  if (Math.round(mb) < 1024) {
    var mb1 = Number(mb.toFixed(1));
    return (mb1 < 10 ? mb.toFixed(1) : Math.round(mb)) + " MB";
  }
  var gb = mb / 1024;
  var gb1 = Number(gb.toFixed(1));
  if (gb1 >= 100) return Math.round(gb) + " GB";
  var gb2 = Number(gb.toFixed(2));
  return (gb2 < 10 ? gb.toFixed(2) : gb.toFixed(1)) + " GB";
}

function formatRate(bytes) {
  return formatBytes(bytes) + "/s";
}

// ---------------------------------------------------------------------------
// Memory bar segments: what is actually consuming the RAM
// ---------------------------------------------------------------------------

// Order matters — the bar reads left to right like a sentence:
// apps, then cache, then what is genuinely free and available.
// ---[ memory parts ]-------------------------------------------------------
// One normalisation for both the bar and the legend.
//
// The helper already publishes values that are supposed to sum to MemTotal, but
// a snapshot is data from another process: a race between two /proc reads, an
// older helper, or a hand-edited state.json can put `anon_and_kernel + cached`
// above `mem_total`. Painting fractions straight from that produced a bar 200%
// wide (clipped, so it looks full) and a legend claiming more memory than the
// machine has. The total is the authority; the parts are clamped into it.
function memoryParts(snapshot) {
  if (!snapshot || typeof snapshot !== "object"
      || snapshot.state === "unknown"
      || snapshot.memory_reading_valid === false
      || snapshot.memory_breakdown_valid === false) {
    return null;
  }
  var total = numericScalar(snapshot.mem_total);
  if (!isFinite(total) || total <= 0) return null;
  var used = Math.min(total, safeNonNeg(snapshot.mem_used));
  var cached = Math.min(total, safeNonNeg(snapshot.cached));
  var apps = numericScalar(snapshot.anon_and_kernel);
  if (!isFinite(apps) || apps < 0 || snapshot.anon_and_kernel === null
      || typeof snapshot.anon_and_kernel === "boolean") {
    apps = Math.max(0, Math.min(used - cached, used));
  }
  apps = Math.max(0, Math.min(total, apps));
  var cache = Math.max(0, Math.min(total - apps, cached));
  return { total: total, apps: apps, cache: cache, free: total - apps - cache };
}

function memorySegments(snapshot) {
  var parts = memoryParts(snapshot);
  if (!parts) return [];
  return [
    { key: "apps", label: "Apps", bytes: parts.apps, tone: "apps" },
    { key: "cache", label: "Cache", bytes: parts.cache, tone: "cache" },
    { key: "free", label: "Unused", bytes: parts.free, tone: "free" }
  ].filter(function (s) { return s.bytes > 0; });
}

function memoryPercentages(snapshot) {
  var parts = memoryParts(snapshot);
  if (!parts) return [];
  return [
    { key: "apps", label: "Apps", fraction: parts.apps / parts.total, tone: "apps" },
    { key: "cache", label: "Cache", fraction: parts.cache / parts.total, tone: "cache" },
    { key: "free", label: "Unused", fraction: parts.free / parts.total, tone: "free" }
  ].filter(function (s) { return s.fraction > 0.001; });
}

// ---------------------------------------------------------------------------
// Pressure verdict
// ---------------------------------------------------------------------------

function stateLabel(state) {
  switch (state) {
    case "critical": return "Critical";
    case "tight": return "Low";
    case "stalling": return "Stalling";
    case "trending": return "Watching";
    case "ok": return "Healthy";
    default: return "No reading";
  }
}

// "unknown" is the daemon saying it could not read memory. It must never render
// as "Healthy": an unreadable signal that claims all-clear is worse than no
// signal at all, because the user stops looking.
function isUnknown(state) {
  return state !== "ok" && state !== "critical" && state !== "tight"
    && state !== "stalling" && state !== "trending";
}

function stateGlyph(state) {
  switch (state) {
    case "critical": return "󰅚";   // circle-slash
    case "tight": return "󰗚";      // gauge
    case "stalling": return "󰅜";   // history / clock
    case "trending": return "󰔡";   // trending down
    case "unknown": return "󰋗";   // question, not an all-clear
    case "ok": return "󰍛";        // memory
    default: return "󰋗";
  }
}

function isUrgent(state) {
  return state === "critical";
}

function isWarning(state) {
  return state === "tight" || state === "stalling" || state === "trending"
    || isUnknown(state);
}

// ---------------------------------------------------------------------------
// Forecast: where memory is heading
// ---------------------------------------------------------------------------

// The forecast is the part a threshold cannot do. A floor reacts to a number
// crossing a line; this reacts to its direction, which is the only way to act
// before the line is crossed.
function forecastRow(forecast) {
  if (!forecast || typeof forecast !== "object" || Array.isArray(forecast)) return null;
  var rate = numericScalar(forecast.rate_bytes_per_sec);
  if (!isFinite(rate)) rate = 0;
  var horizon = safeNonNeg(forecast.horizon_seconds);
  var conf = safeNonNeg(forecast.confidence);
  var urgency = typeof forecast.urgency === "string" && forecast.urgency ? forecast.urgency : "none";
  var culprit = typeof forecast.culprit === "string" ? forecast.culprit : "";
  var willCross = forecast.will_cross === true;

  var text;
  if (urgency === "none" || !willCross) {
    if (Math.abs(rate) < 4 * 1024 * 1024) {
      text = "Steady — nothing is trending";
    } else {
      text = rate < 0
        ? "Falling " + formatBytes(Math.abs(rate)) + "/s"
        : "Recovering +" + formatBytes(rate) + "/s";
    }
  } else if (urgency === "imminent") {
    text = "Will hit the floor in " + horizonLabel(horizon);
  } else if (urgency === "soon") {
    text = "Heading down — floor in " + horizonLabel(horizon);
  } else {
    text = "Slowly trending down — floor in " + horizonLabel(horizon);
  }

  if (culprit && rate < 0) text += " · " + culprit + " is growing";

  // Only flag as a warning when the forecast actually predicts crossing the
  // threshold. A "Steady" or "Recovering" forecast with will_cross:false must
  // never paint orange/red — the user would see urgency colour on a calm machine.
  var warn = Boolean(willCross && (urgency === "soon" || urgency === "imminent"));

  return {
    urgency: urgency,
    horizonSeconds: horizon,
    rateBytesPerSec: rate,
    confidence: conf,
    culprit: culprit,
    text: text,
    isWarning: warn
  };
}

function forecastForSnapshot(snapshot) {
  if (!snapshot || snapshot.state === "unknown" || snapshot.memory_reading_valid === false) return null;
  return forecastRow(snapshot.forecast);
}

// Humanise a horizon. Seconds matter when they are small — "in 45s" is
// actionable, "in 0.01 minutes" is noise.
function horizonLabel(seconds) {
  var s = numericScalar(seconds);
  if (!isFinite(s) || s <= 0) return "under a minute";
  if (s < 90) return Math.round(s) + "s";
  if (s < 5400) return Math.round(s / 60) + " min";
  return (s / 3600).toFixed(1) + " h";
}

// ---------------------------------------------------------------------------
// Victims: which processes could give memory back right now
// ---------------------------------------------------------------------------

// Only things that can actually give something back: unprotected, above the
// noise floor, and not already empty. Sorted by what we'd recover, so the
// panel leads with the process that matters.
function rowAction(group) {
  if (!group || group.inviolable === true || !plainLabel(group.name, "")) return "";
  if (group.protected === true) return "release";
  return "protect";
}

function reclaimableGroups(snapshot, limit) {
  if (!snapshot || snapshot.state === "unknown" || snapshot.memory_reading_valid === false
      || !Array.isArray(snapshot.groups)) return [];
  var rows = [];
  for (var i = 0; i < snapshot.groups.length; i++) {
    var g = snapshot.groups[i];
    if (!g || typeof g !== "object") continue;
    if (g.protected || g.inviolable === true) continue;
    // The Python engine owns anonymous eligibility (swap priority, logical
    // headroom and pressure guards). Missing budget means an older or unknown
    // producer: advertise cache only, not pages that cannot safely be asked.
    // Each row is a potential, not the actual/aggregate amount freed this pass.
    var thrashing = g.thrashing === true;
    var budget = typeof snapshot.anon_reclaim_budget_bytes === "number"
      ? safeNonNeg(snapshot.anon_reclaim_budget_bytes) : 0;
    var canSwap = g.swapable !== false && !thrashing && budget > 0;
    var recl = safeNonNeg(g.reclaimable);
    var anon = safeNonNeg(g.anon);
    var give = Math.min(safeNonNeg(g.current), recl + (canSwap ? Math.min(anon, budget) : 0));
    if (give <= 64 * 1024 * 1024) continue;
    var giveLbl = formatBytes(give);
    rows.push({
      key: plainLabel(g.name, ""),
      label: plainLabel(g.label, plainLabel(g.name, "process")),
      bytes: safeNonNeg(g.current),
      anon: anon,
      cache: recl,
      swap: safeNonNeg(g.swap),
      swapable: canSwap,
      give: give,
      giveLabel: giveLbl,
      thrashing: thrashing,
      subLabel: giveLbl + " eligible" + (thrashing ? " · thrashing" : ""),
      protected: g.protected === true,
      inviolable: g.inviolable === true,
      action: rowAction(g),
      kind: plainLabel(g.kind, "")
    });
  }
  // Ordered by what this pass could RECOVER, which is not the same as size: a
  // 2 GB process holding 150 MB of giveable memory matters less than a 500 MB
  // process that can give 500 MB. The section is titled "available to reclaim",
  // so the first row has to be the one that gives the most.
  rows.sort(function (a, b) { return (b.give - a.give) || (b.bytes - a.bytes); });
  return typeof limit === "number" ? rows.slice(0, limit) : rows;
}

function protectedGroups(snapshot, limit) {
  if (!snapshot || !Array.isArray(snapshot.groups)) return [];
  var rows = snapshot.groups
    .filter(function (g) { return g && typeof g === "object" && g.protected === true; })
    .map(function (g) {
      return {
        key: plainLabel(g.name, ""),
        label: plainLabel(g.label, plainLabel(g.name, "protected")),
        bytes: safeNonNeg(g.current),
        anon: safeNonNeg(g.anon),
        cache: safeNonNeg(g.reclaimable),
        swap: safeNonNeg(g.swap),
        protected: true,
        inviolable: g.inviolable === true,
        action: rowAction(g),
        kind: plainLabel(g.kind, "")
      };
    });
  rows.sort(function (a, b) { return b.bytes - a.bytes; });
  return typeof limit === "number" ? rows.slice(0, limit) : rows;
}

// ---------------------------------------------------------------------------
// zram, the healthy shape of swap
// ---------------------------------------------------------------------------

// zram at 90% is NOT a problem: its "full" state is compressed RAM, not a
// disk stall. Only flag the disk swapfile, which is the slow one.
function swapRows(snapshot) {
  if (!snapshot || !snapshot.zram || !Array.isArray(snapshot.zram.devices)) return [];
  return snapshot.zram.devices
    .filter(function (d) { return d && typeof d === "object"; })
    .map(function (d) {
      // Prefer the daemon's own ram_backed flag. An older snapshot without
      // that flag may identify a canonical zram device, but never a swapfile
      // merely containing that substring.
      var isZram = typeof d.ram_backed === "boolean"
        ? d.ram_backed
        : d.type !== "file" && /^\/dev\/zram[0-9]+$/i.test(plainLabel(d.name, ""));
      var size = safeNonNeg(d.size);
      var used = safeNonNeg(d.used);
      var fraction = size > 0 ? Math.min(1, used / size) : 0;
      if (!isFinite(fraction) || fraction < 0) fraction = 0;
      var isConcern = !isZram && fraction > 0.25;
      var rawName = plainLabel(d.name, "swap");
      return {
        key: rawName,
        label: isZram ? "zram (RAM)" : (isConcern ? rawName + " (slow disk)" : rawName),
        shortLabel: isZram ? "zram" : "disk",
        badge: isZram ? "RAM" : (isConcern ? "SLOW DISK" : "disk"),
        bytes: used,
        size: size,
        fraction: fraction,
        // Only disk swap degrades performance; zram swap is nearly free.
        isConcern: isConcern,
        isZram: isZram
      };
    });
}

// ---------------------------------------------------------------------------
// PSI: the honest pressure signal
// ---------------------------------------------------------------------------

function psiRow(psi) {
  if (!psi || psi.available === false || typeof psi.some_avg60 !== "number"
      || !isFinite(psi.some_avg60) || psi.some_avg60 < 0) {
    return { stallPercent: 0, severity: "unavailable", available: false };
  }
  var full60 = safeNonNeg(psi.full_avg60);
  var stall = Math.max(psi.some_avg60, full60);
  var severity = "ok";
  if (stall >= 20) severity = "critical";
  else if (stall >= 6) severity = "warning";
  else if (stall >= 1) severity = "notice";
  return { stallPercent: stall, severity: severity, available: true };
}

function psiLabel(row) {
  if (!row || row.severity === "unavailable" || row.available === false) return "Unavailable";
  if (row.severity === "ok") return "None";
  var pct = safeNonNeg(row.stallPercent);
  return pct.toFixed(1) + "%";
}

// ---------------------------------------------------------------------------
// Parsing the helper's JSON
// ---------------------------------------------------------------------------

function parseSnapshot(raw) {
  var data = null;
  try {
    data = JSON.parse(raw || "{}");
  } catch (e) {
    return null;
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) return null;
  // A fresh daemon snapshot with invalid memory metrics is still useful: it
  // tells the panel the sensor is unreadable. Do not reject it and keep an old
  // healthy reading on screen.

  // The daemon emits JSON numbers, not coercible arrays or strings. A fresh
  // structurally valid but inconsistent reading must NOT replace an earlier
  // warning with Healthy; keep its heartbeat/pause metadata, hide measurements.
  var mt = data.mem_total;
  var validTotal = typeof mt === "number" && isFinite(mt) && mt > 0;
  // A recognizable timestamped daemon envelope is different from a JSON
  // fragment. Its unreadable fields must supersede the last good screen.
  var recognizable = (data.state === "unknown" && data.memory_reading_valid === false)
    || (typeof data.state === "string" && typeof data.checked_at === "number"
        && isFinite(data.checked_at) && data.checked_at > 0);
  if (!validTotal && !recognizable) return null;
  // Other consumers (Service / IPC) use these fields for process lifecycle
  // decisions. Never let an object/string-coercion turn them into commands.
  if (typeof data.version !== "string"
      || !/^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)*$/.test(data.version)) delete data.version;
  if (typeof data.checked_at !== "number" || !isFinite(data.checked_at) || data.checked_at < 0) delete data.checked_at;
  if (typeof data.interval_idle !== "number" || !isFinite(data.interval_idle)
      || data.interval_idle <= 0 || data.interval_idle > 3600) delete data.interval_idle;
  if (typeof data.paused !== "boolean") delete data.paused;
  var available = data.mem_available;
  var pct = data.free_percent;
  var invalidFlag = Object.prototype.hasOwnProperty.call(data, "memory_reading_valid")
    && data.memory_reading_valid !== true;
  if (Object.prototype.hasOwnProperty.call(data, "memory_breakdown_valid")
      && typeof data.memory_breakdown_valid !== "boolean") data.memory_breakdown_valid = false;
  if (!validTotal || isUnknown(data.state) || invalidFlag
      || typeof available !== "number" || !isFinite(available)
      || available < 0 || available > mt
      || typeof pct !== "number" || !isFinite(pct) || pct < 0 || pct > 100
      // Python publishes the percentage rounded to one decimal place.
      || Math.abs(pct - 100 * (available / mt)) > 0.051) {
    data.state = "unknown";
    data.memory_reading_valid = false;
    data.memory_breakdown_valid = false;
    data.forecast = null;
    data.mem_available = null;
    data.free_percent = null;
    data.anon_reclaim_budget_bytes = 0;
    if (!validTotal) data.mem_total = null;
  }
  return data;
}

function parseResult(raw) {
  var text = plainLabel(raw, "").trim();
  if (!text) return null;
  var data = null;
  try {
    data = JSON.parse(text);
  } catch (e) {
    return null;
  }
  return (data && typeof data === "object" && !Array.isArray(data)) ? data : null;
}

// The helper emits one JSON object; anything else means a broken run.
function parseJsonLine(line) {
  var text = plainLabel(line, "").trim();
  if (!text || text.charAt(0) !== "{") return null;
  return parseSnapshot(text);
}

// Observation plans are deliberately separate from measured results. Neither a
// missing mode nor a planned byte count proves that a write occurred.
function observationMode(snapshot) {
  if (!snapshot || typeof snapshot !== "object" || Array.isArray(snapshot)) return "unknown";
  if (snapshot.observe_only === true) return "observe";
  if (snapshot.observe_only === false) return "active";
  return "unknown";
}

function decisionReasonLabel(reason) {
  if (typeof reason !== "string") return "";
  if (reason === "no pressure" || /^no pressure \(state=ok, free=\d+(?:\.\d+)?%\)$/.test(reason))
    return "No memory pressure was detected.";
  var pressure = /^state=(ok|critical|tight|stalling|trending), free=(\d+(?:\.\d+)?)%, target=(\d+(?:\.\d+)?)%$/.exec(reason);
  if (pressure && Number(pressure[2]) <= 100 && Number(pressure[3]) <= 100) {
    return "Available RAM " + pressure[2] + "% · configured target " + pressure[3] + "%.";
  }
  switch (reason) {
    case "paused": return "Automatic reclaim is paused.";
    case "paused during planning": return "Reclaim was paused while planning.";
    case "memory reading unavailable; refusing to reclaim": return "Memory reading unavailable. No reclaim request is planned.";
    case "no eligible requests": return "No eligible memory requests were found.";
    case "no reachable pages": return "No reachable pages were found.";
    case "trending within floor margin": return "The forecast is within the threshold margin; waiting.";
    case "no-zram-room": return "App-memory reclaim is blocked: no verified zram space.";
    case "psi-full-thrash": return "App-memory reclaim is blocked: the system is thrashing.";
    case "reclaim busy or lock unavailable": return "Reclaim is busy or its lock is unavailable.";
  }
  return reason;
}

function decisionInfo(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)
      || (value.mode !== "observe" && value.mode !== "active")
      || typeof value.reason !== "string" || !value.reason.trim()
      || typeof value.blocked_reason !== "string"
      || typeof value.checked_at !== "number" || !isFinite(value.checked_at)
      || value.checked_at <= 0) return null;
  var validBytes = function(n) {
    return typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
  };
  if (!validBytes(value.requested_bytes) || !validBytes(value.planned_bytes)
      || value.planned_bytes > value.requested_bytes || !Array.isArray(value.targets)
      || !validBytes(value.target_count) || value.target_count < value.targets.length
      || value.targets.length > 32) return null;
  var total = 0;
  var targets = [];
  for (var i = 0; i < value.targets.length; i++) {
    var t = value.targets[i];
    if (!t || typeof t !== "object" || Array.isArray(t)
        || typeof t.label !== "string" || !t.label.trim()
        || (t.kind !== "cache" && t.kind !== "anon")
        || !validBytes(t.requested_bytes) || t.requested_bytes === 0) return null;
    total += t.requested_bytes;
    if (!Number.isSafeInteger(total) || total > value.planned_bytes) return null;
    targets.push({ label: t.label, kind: t.kind, requestedBytes: t.requested_bytes });
  }
  if (value.target_count === targets.length ? total !== value.planned_bytes
      : (targets.length !== 32 || total >= value.planned_bytes)) return null;
  return {
    mode: value.mode, reason: value.reason, blockedReason: value.blocked_reason,
    reasonLabel: decisionReasonLabel(value.reason),
    blockedLabel: value.blocked_reason === value.reason
      ? "" : decisionReasonLabel(value.blocked_reason),
    requestedBytes: value.requested_bytes, plannedBytes: value.planned_bytes,
    targets: targets, targetCount: value.target_count, checkedAt: value.checked_at
  };
}

function snapshotDecision(snapshot) {
  var d = decisionInfo(snapshot && snapshot.decision);
  return d && d.mode === observationMode(snapshot) ? d : null;
}

// A matching mode flag alone cannot confirm that the running helper is the
// installed one or that an observation frame contains no measured reclaim.
function confirmedObservationMode(snapshot, diskVersion) {
  if (!snapshot || typeof diskVersion !== "string"
      || !/^\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$/.test(diskVersion)
      || snapshot.version !== diskVersion) return "unknown";
  var decision = snapshotDecision(snapshot);
  if (!decision || typeof snapshot.checked_at !== "number" || !isFinite(snapshot.checked_at)
      || snapshot.checked_at <= 0 || decision.checkedAt > snapshot.checked_at + 0.001) return "unknown";
  var mode = observationMode(snapshot);
  if (mode === "observe") {
    var relief = snapshot.relief;
    if (!relief || typeof relief !== "object" || Array.isArray(relief)
        || relief.acted !== false || relief.freed !== 0
        || (relief.swapped_out !== undefined && relief.swapped_out !== 0)
        || (relief.actions !== undefined && (!Array.isArray(relief.actions) || relief.actions.length !== 0))) return "unknown";
  }
  return mode;
}

function previewDecision(result) {
  if (!result || observationMode(result) === "unknown" || result.acted !== false
      || result.freed !== 0 || !Array.isArray(result.actions) || result.actions.length !== 0
      || (result.swapped_out !== undefined && result.swapped_out !== 0)) return null;
  var d = decisionInfo(result.decision);
  return d && d.mode === "observe" ? d : null;
}

function planSummary(decision) {
  if (!decision) return "";
  return decision.plannedBytes > 0
    ? formatBytes(decision.plannedBytes) + " planned · no memory changes"
    : "No request planned · no memory changes";
}

// Manual commands include action outcomes; the periodic snapshot only carries
// the reason. Neither signal identifies which device the kernel actually used.
function reclaimNotice(result) {
  if (!result) return "";
  var actions = Array.isArray(result.actions) ? result.actions : [];
  if (actions.some(function (a) { return a && a.outcome === "accounting-unavailable-after-write"; })) {
    return "The result of a reclaim request could not be measured.";
  }
  if (actions.length && actions.every(function (a) { return a && a.outcome === "denied"; })) {
    return "Reclaim skipped: permission denied.";
  }
  if (result.reason === "memory reading unavailable; refusing to reclaim") return "Memory reading unavailable.";
  if (result.skipped_anon === "no-zram-room") return "App-memory reclaim skipped: no eligible zram space.";
  if (result.skipped_anon === "psi-full-thrash") return "App-memory reclaim skipped: the system is thrashing.";
  var unsupported = actions.length > 0
    && actions.every(function (a) { return a && a.outcome === "cache-only-unsupported"; });
  if (!result.acted && (unsupported || result.reason === "Kernel rejected cache-only reclaim; no unrestricted retry was made")) {
    return "Cache-only reclaim is not supported by this kernel.";
  }
  return "";
}

function summaryLine(result) {
  if (!result || typeof result !== "object" || Array.isArray(result)) return "";
  var preview = previewDecision(result);
  if (preview) return planSummary(preview);
  if (result.mode === "observe" || result.observe_only === true) return "Observation result unavailable";
  var note = reclaimNotice(result);
  if (!result.acted) return note || "No memory reclaimed";
  var parts = [];
  var freed = safeNonNeg(result.freed);
  var swapped = safeNonNeg(result.swapped_out);
  if (freed > 0) parts.push("freed " + formatBytes(freed));
  if (swapped > 0) parts.push(formatBytes(swapped) + " swapped out");
  if (note) parts.push(note);
  if (parts.length === 0) parts.push("no change");
  return parts.join(" · ");
}

// ---------------------------------------------------------------------------
// F2 — Pause/snooze state helpers
// ---------------------------------------------------------------------------

function parsePauseState(snapshot, nowSeconds) {
  if (!snapshot || typeof snapshot !== "object") {
    return { paused: false, label: "", remaining: 0 };
  }
  if (snapshot.paused !== true) {
    return { paused: false, label: "", remaining: 0 };
  }
  var untilRaw = snapshot.paused_until;
  var hasUntil = untilRaw !== null && untilRaw !== undefined
    && typeof untilRaw !== "boolean" && typeof untilRaw !== "object"
    && isFinite(numericScalar(untilRaw)) && numericScalar(untilRaw) > 0;
  var untilSec = hasUntil ? numericScalar(untilRaw) : 0;
  var nowSec = (nowSeconds !== undefined && nowSeconds !== null
    && typeof nowSeconds !== "boolean" && typeof nowSeconds !== "object"
    && isFinite(numericScalar(nowSeconds)) && numericScalar(nowSeconds) > 0)
    ? numericScalar(nowSeconds) : 0;

  var remaining = 0;
  if (hasUntil && nowSec > 0) {
    remaining = Math.max(0, Math.round(untilSec - nowSec));
  } else {
    remaining = Math.round(safeNonNeg(snapshot.paused_remaining_s));
    if (remaining === 0 && hasUntil) {
      var refNow = safeNonNeg(snapshot.checked_at);
      if (refNow > 0 && untilSec > refNow) {
        remaining = Math.max(0, Math.round(untilSec - refNow));
      }
    }
  }

  var label = remaining > 0
    ? ("Snoozed · resumes in " + horizonLabel(remaining))
    : (hasUntil ? "Snoozed · resuming soon" : "Paused indefinitely");
  return { paused: true, label: label, remaining: remaining };
}

function watchLine(snapshot, daemonUp, nowSeconds) {
  var ps = parsePauseState(snapshot, nowSeconds);
  if (ps.paused) {
    if (ps.remaining > 0) {
      return "Automatic protection snoozed · resumes in " + horizonLabel(ps.remaining);
    }
    if (ps.label === "Snoozed · resuming soon") {
      return "Automatic protection snoozed · resuming soon";
    }
    return "Automatic protection is paused";
  }
  if (!daemonUp) return "Automatic protection is not running";
  if (!snapshot || isUnknown(snapshot.state) || snapshot.memory_reading_valid === false) {
    return "Memory reading unavailable";
  }
  var held = snapshot && Array.isArray(snapshot.held_by)
    ? snapshot.held_by.filter(function (h) { return typeof h === "string" && h.length > 0; })
    : [];
  if (held.length) {
    return "Memory is critically low. Protected apps are holding it: " + held.join(", ");
  }
  var note = reclaimNotice(snapshot && snapshot.relief);
  if (note) return note;
  switch (snapshot && snapshot.state) {
    case "critical": return "Available memory is critically low.";
    case "tight": return "Available memory is low.";
    case "stalling": return "Memory pressure is delaying work.";
    case "trending": return "Available memory is falling.";
  }
  return "Watching automatically · nothing needed from you";
}

// ---------------------------------------------------------------------------
// Free-memory gauge target
// ---------------------------------------------------------------------------

function freePercentLabel(snapshot) {
  if (!snapshot || snapshot.state === "unknown" || snapshot.memory_reading_valid === false) return "--%";
  if (snapshot.free_percent === null || typeof snapshot.free_percent === "boolean") return "--%";
  var percent = numericScalar(snapshot.free_percent);
  if (!isFinite(percent) || percent < 0 || percent > 100
      || typeof snapshot.free_percent === "object") return "--%";
  return Math.round(percent) + "%";
}

function freeFraction(snapshot) {
  if (!snapshot || safeNonNeg(snapshot.mem_total) <= 0) return 1;
  if (snapshot.free_percent === null || typeof snapshot.free_percent === "boolean") return 1;
  var pct = numericScalar(snapshot.free_percent);
  if (!isFinite(pct)) return 1;
  return Math.max(0, Math.min(1, pct / 100));
}

function usedFraction(snapshot) {
  return 1 - freeFraction(snapshot);
}

// ---------------------------------------------------------------------------
// F3 — Trend arrow, rich tooltip/hero, and session impact
// ---------------------------------------------------------------------------

// A subtle directional arrow for the bar label: "38% ↓" when memory is falling
// fast enough to notice, "38% ↑" when it is recovering, nothing when steady.
function trendArrow(snapshot) {
  if (!snapshot || snapshot.state === "unknown" || snapshot.memory_reading_valid === false) return "";
  var fc = snapshot.forecast;
  if (!fc || typeof fc !== "object") return "";
  var rate = numericScalar(fc.rate_bytes_per_sec);
  if (!isFinite(rate)) return "";
  if (fc.will_cross === true && (fc.urgency === "imminent" || fc.urgency === "soon") && rate < 0) {
    return " ↓";
  }
  if (Math.abs(rate) < 4 * 1024 * 1024) return "";
  if (fc.confidence !== undefined && fc.confidence !== null) {
    var conf = numericScalar(fc.confidence);
    if (!isFinite(conf) || conf < 0.35) return "";
  }
  return rate < 0 ? " ↓" : " ↑";
}

// Enhanced bar label: percentage + trend arrow (when relevant).
function barLabel(snapshot) {
  if (!snapshot || isUnknown(snapshot.state) || snapshot.memory_reading_valid === false) return "--";
  var pct = freePercentLabel(snapshot);
  if (pct === "--%") return "--";
  return pct + trendArrow(snapshot);
}

// Rich tooltip with ETA and culprit when available.
function barTooltip(snapshot, nowSeconds) {
  if (!snapshot || typeof snapshot !== "object") return "Measuring memory…";
  if (isUnknown(snapshot.state) || snapshot.memory_reading_valid === false) {
    return "Memory reading unavailable";
  }
  var pct = freePercentLabel(snapshot);
  var label = stateLabel(snapshot.state);
  var tip = pct + " memory available — " + label;
  var ps = parsePauseState(snapshot, nowSeconds);
  if (ps.paused) return tip + " · " + ps.label;
  var fc = forecastForSnapshot(snapshot);
  if (fc && fc.isWarning && fc.horizonSeconds > 0) {
    tip += " · floor in " + horizonLabel(fc.horizonSeconds);
    if (fc.culprit) tip += " (" + fc.culprit + ")";
  }
  return tip;
}

// PanelHero subtitle with available/total plus live ETA or snooze countdown.
function heroMeta(snapshot, nowSeconds) {
  if (!snapshot || typeof snapshot !== "object") return "";
  if (snapshot.state === "unknown" || snapshot.memory_reading_valid === false) {
    return "The daemon could not read memory";
  }
  var base = formatBytes(snapshot.mem_available) + " available of "
    + formatBytes(snapshot.mem_total);
  var ps = parsePauseState(snapshot, nowSeconds);
  if (ps.paused) return base + " · " + ps.label;
  var fc = forecastForSnapshot(snapshot);
  if (fc && fc.isWarning && fc.horizonSeconds > 0) {
    base += " · floor in " + horizonLabel(fc.horizonSeconds);
    if (fc.culprit) base += " · " + fc.culprit;
  }
  return base;
}

// Session impact summary: "Saved 1.00 GB · 5 actions · 512 MB freed 5 min ago"
function sessionImpactRow(snapshot, nowSeconds) {
  if (!snapshot || typeof snapshot !== "object" || !snapshot.session_stats
      || typeof snapshot.session_stats !== "object") {
    return null;
  }
  var ss = snapshot.session_stats;
  var freed = safeNonNeg(ss.bytes_freed);
  var actions = Math.round(safeNonNeg(ss.actions));
  if (actions === 0 && freed === 0) return null;

  var parts = [];
  if (freed > 0) parts.push("Saved " + formatBytes(freed));
  if (actions > 0) parts.push(actions + (actions === 1 ? " action" : " actions"));

  var lastLabel = "";
  var lastTs = safeNonNeg(ss.last_relief_ts);
  var nowSec = numericScalar(nowSeconds);
  if (lastTs > 0 && isFinite(nowSec) && nowSec >= lastTs - 15) {
    var ago = Math.max(0, nowSec - lastTs);
    var agoStr = ago < 90 ? Math.max(1, Math.round(ago)) + "s ago"
      : ago < 5400 ? Math.round(ago / 60) + " min ago"
      : (ago / 3600).toFixed(1) + " h ago";
    var lastBytes = safeNonNeg(ss.last_relief_bytes);
    // A pass may contain more than one target. Its aggregate bytes are not
    // the bytes freed by the first (or stale historical) app label.
    if (lastBytes > 0) {
      lastLabel = formatBytes(lastBytes) + " reclaimed " + agoStr;
    } else {
      lastLabel = "last relief " + agoStr;
    }
  }

  return {
    text: parts.join(" · ") + (lastLabel ? " · " + lastLabel : ""),
    summary: parts.join(" · "),
    lastLabel: lastLabel,
    bytesSaved: freed,
    actions: actions
  };
}

// The shell loads this file as a plain QML import; the CommonJS export below
// exists so the exact same logic can be unit-tested under node.
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    formatBytes: formatBytes,
    formatRate: formatRate,
    memoryParts: memoryParts,
    memorySegments: memorySegments,
    memoryPercentages: memoryPercentages,
    stateLabel: stateLabel,
    stateGlyph: stateGlyph,
    isUnknown: isUnknown,
    isUrgent: isUrgent,
    isWarning: isWarning,
    forecastRow: forecastRow,
    forecastForSnapshot: forecastForSnapshot,
    horizonLabel: horizonLabel,
    rowAction: rowAction,
    reclaimableGroups: reclaimableGroups,
    protectedGroups: protectedGroups,
    swapRows: swapRows,
    psiRow: psiRow,
    psiLabel: psiLabel,
    parseSnapshot: parseSnapshot,
    parseResult: parseResult,
    parseJsonLine: parseJsonLine,
    observationMode: observationMode,
    decisionInfo: decisionInfo,
    decisionReasonLabel: decisionReasonLabel,
    confirmedObservationMode: confirmedObservationMode,
    snapshotDecision: snapshotDecision,
    previewDecision: previewDecision,
    planSummary: planSummary,
    summaryLine: summaryLine,
    parsePauseState: parsePauseState,
    watchLine: watchLine,
    freePercentLabel: freePercentLabel,
    freeFraction: freeFraction,
    usedFraction: usedFraction,
    trendArrow: trendArrow,
    barLabel: barLabel,
    barTooltip: barTooltip,
    heroMeta: heroMeta,
    sessionImpactRow: sessionImpactRow
  };
}
