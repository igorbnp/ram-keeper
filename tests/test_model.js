// Unit-test ram-keeper's Model.js against real helper output and edge cases.
const path = require("path");
// Resolve from this file's own location so the suite runs from a fresh clone.
const PLUGIN = path.join(__dirname, "..");
const M_PATH = path.join(PLUGIN, "qml", "Model.js");

const M = require(M_PATH);

let failures = 0;
function check(name, cond, detail) {
  if (cond) { console.log(`  ok   ${name}`); }
  else { console.log(`  FAIL ${name}${detail ? " — " + detail : ""}`); failures++; }
}

// A fixed snapshot, shaped like real daemon output.
const snap = M.parseSnapshot(JSON.stringify({
  state: "ok", free_percent: 38.3, anon_reclaim_budget_bytes: 1024*1024*1024,
  mem_total: 8026562560, mem_available: 3073976832,
  mem_used: 4952585728, anon_and_kernel: 1665888256, cached: 2347696128,
  zram: {
    devices: [
      { name: "/swap/swapfile", type: "file", size: 8027074560,
        used: 7417856, ram_backed: false },
      { name: "/dev/zram0", type: "partition", size: 8025796608,
        used: 2950127616, ram_backed: true }
    ],
    used: 2957545472, size: 16052871168,
    disk_used: 7417856, ram_used: 2950127616
  },
  psi: { some_avg10: 0, some_avg60: 0.05, some_avg300: 0.31,
         full_avg10: 0, full_avg60: 0.04, full_avg300: 0.3 },
  forecast: { horizon_seconds: 962.9, rate_bytes_per_sec: -2666973,
              will_cross: true, confidence: 0.43, samples: 5,
              trend: "rising", culprit: "", urgency: "eventual" },
  groups: [
    { name: "app-org.chromium.Chromium-733668.scope",
      label: "Chromium 733668", kind: "scope", current: 442421248,
      anon: 211144704, file: 213536768, reclaimable_file: 208338944,
      swap: 473661440, reclaimable: 208338944, protected: false,
      swapable: true, pids: 152 },
    { name: "app-org.mozilla.firefox-88412.scope",
      label: "Firefox 88412", kind: "scope", current: 610000000,
      anon: 90000000, file: 40000000, reclaimable_file: 30000000,
      swap: 0, reclaimable: 30000000, protected: false,
      swapable: true, pids: 64 },
    { name: "wayland-wm@hyprland.desktop.service",
      label: "wayland-wm@hyprland", kind: "service", current: 1221656576,
      anon: 366366720, file: 680165376, reclaimable_file: 410349568,
      swap: 601264128, reclaimable: 410349568, protected: true,
      swapable: true, pids: 1919 }
  ],
  reclaimable_total: 782864384,
  checked_at: 1791253790.008
}));

console.log("== parsing ==");
check("parses real helper output", snap !== null);
check("has mem_total", snap && snap.mem_total > 0);
check("rejects garbage", M.parseSnapshot("not json") === null);
check("rejects empty", M.parseSnapshot("") === null);
check("rejects a non-snapshot object", M.parseSnapshot('{"hello":1}') === null);
const goodReading = {state:"ok", mem_total:8192, mem_available:4096, free_percent:50, checked_at:1791253790};
for (const [label, change] of [
  ["unrecognized state", {state:"garbage"}],
  ["missing state", {state:undefined}],
  ["reading explicitly invalid", {memory_reading_valid:false}],
  ["available missing", {mem_available:undefined}],
  ["available out of range", {mem_available:8193}],
  ["percent out of range", {free_percent:150}],
  ["percent inconsistent with bytes", {free_percent:10}],
  ["percentage array", {free_percent:[50]}]
]) {
  const reading=M.parseSnapshot(JSON.stringify({...goodReading,...change}));
  check("malformed fresh reading is unknown: "+label,
    reading && reading.checked_at===goodReading.checked_at && M.isUnknown(reading.state)
    && M.barLabel(reading)==="--" && !/nothing needed|healthy/i.test(M.watchLine(reading,true)));
}
for (const total of [null, [], [8192], 0, "bad"]) {
  const reading=M.parseSnapshot(JSON.stringify({...goodReading,mem_total:total}));
  check("fresh envelope invalid total hides last healthy read: "+JSON.stringify(total),
    reading && reading.checked_at===goodReading.checked_at && M.isUnknown(reading.state) && M.barLabel(reading)==="--");
}
for (const invalid of ["false", 0, [], {}]) {
  const reading=M.parseSnapshot(JSON.stringify({...goodReading,memory_reading_valid:invalid}));
  check("malformed validity flag cannot report healthy: "+JSON.stringify(invalid),
    reading && M.isUnknown(reading.state));
}
check("malformed breakdown flag disables only the breakdown",
  (()=>{const s=M.parseSnapshot(JSON.stringify({...goodReading,memory_breakdown_valid:"false"}));return s.state==="ok"&&M.memorySegments(s).length===0;})());
const unknownPoison=M.parseSnapshot(JSON.stringify({...goodReading,state:"unknown",memory_reading_valid:false,free_percent:150,anon_reclaim_budget_bytes:1000}));
check("explicit unknown producer cannot leak stale numeric status",
 unknownPoison && unknownPoison.free_percent===null && unknownPoison.mem_available===null && unknownPoison.anon_reclaim_budget_bytes===0);
const badMeta=M.parseSnapshot(JSON.stringify({...goodReading,version:{toString:null,valueOf:null},checked_at:[],interval_idle:{valueOf:null},paused:"false"}));
check("snapshot metadata is not coercible or actionable",
 badMeta && badMeta.version===undefined && badMeta.checked_at===undefined && badMeta.interval_idle===undefined && badMeta.paused===undefined);
const goodMeta=M.parseSnapshot(JSON.stringify({...goodReading,version:"1.2.2",interval_idle:20,paused:false}));
check("valid version, heartbeat, idle and pause metadata preserved",
 goodMeta && goodMeta.version==="1.2.2"&&goodMeta.checked_at===goodReading.checked_at&&goodMeta.interval_idle===20&&goodMeta.paused===false);

check("a normal reading still parses", M.parseSnapshot(JSON.stringify(goodReading)).state==="ok");
check("a rounded tenth-percent reading remains valid", M.parseSnapshot(JSON.stringify({...goodReading,mem_available:4093,free_percent:50.0})).state==="ok");

check("parseJsonLine skips non-JSON lines", M.parseJsonLine("some log noise") === null);

console.log("\n== formatting ==");
check("0 B", M.formatBytes(0) === "0 B", M.formatBytes(0));
check("bytes", M.formatBytes(512) === "512 B", M.formatBytes(512));
check("MB", M.formatBytes(1572864) === "1.5 MB", M.formatBytes(1572864));
check("big MB rounds", M.formatBytes(157 * 1048576) === "157 MB", M.formatBytes(157 * 1048576));
check("GB", M.formatBytes(3.5 * 1073741824) === "3.50 GB", M.formatBytes(3.5 * 1073741824));
check("negative is safe", M.formatBytes(-5) === "0 MB");
check("NaN is safe", M.formatBytes(NaN) === "0 MB");
check("undefined is safe", M.formatBytes(undefined) === "0 MB");

console.log("\n== memory segments ==");
const segs = M.memorySegments(snap);
check("has segments", segs.length > 0);
check("apps present", segs.some(s => s.key === "apps"));
check("apps use the apps colour", segs.find(s => s.key === "apps").tone === "apps",
      segs.find(s => s.key === "apps").tone);
check("free present", segs.some(s => s.key === "free"));
check("cache present when cache is non-zero",
      !snap["cached"] || segs.some(s => s.key === "cache"));
const totalSeg = segs.reduce((a, s) => a + s.bytes, 0);
check("segments sum to MemTotal",
  Math.abs(totalSeg - snap.mem_total) < 4 * 1048576,
  `${totalSeg} vs ${snap.mem_total}`);
const pcts = M.memoryPercentages(snap);
check("percentage bar uses the apps colour",
      pcts.find(s => s.key === "apps").tone === "apps",
      pcts.find(s => s.key === "apps").tone);
const sumPct = pcts.reduce((a, s) => a + s.fraction, 0);
check("percentages sum to ~1", Math.abs(sumPct - 1) < 0.02, String(sumPct));
check("empty snapshot is safe", M.memorySegments({}).length === 0);
check("null snapshot is safe", M.memorySegments(null).length === 0);

console.log("\n== state ==");
check("ok -> Healthy", M.stateLabel("ok") === "Healthy");
check("tight -> Low", M.stateLabel("tight") === "Low");
check("critical -> Critical", M.stateLabel("critical") === "Critical");
check("stalling -> Stalling", M.stateLabel("stalling") === "Stalling");
check("unrecognized state never claims Healthy", M.stateLabel(undefined) === "No reading" && M.isUnknown("garbage"));
check("only critical is urgent", M.isUrgent("critical") && !M.isUrgent("tight") && !M.isUrgent("ok"));
check("tight and stalling warn", M.isWarning("tight") && M.isWarning("stalling") && !M.isWarning("ok"));
check("glyphs differ per state",
  new Set(["ok", "tight", "critical", "stalling"].map(M.stateGlyph)).size === 4);

console.log("\n== victims ==");
const victims = M.reclaimableGroups(snap);
check("lists multiple victims", victims.length === 2, String(victims.length));
check("never includes protected", victims.every(v => v.protected === false));
// D-23: sort invariant is descending `give` (recoverable bytes), not `bytes`
// (Firefox above has larger `current` 610 MB than Chromium 442 MB, but smaller `give`).
check("sorted by give desc",
  victims.every((v, i) => i === 0 || victims[i - 1].give >= v.give),
  victims.map(v => `${v.key}:give=${v.give},bytes=${v.bytes}`).join(" | "));
check("respects limit", M.reclaimableGroups(snap, 1).length === 1);
const prot = M.protectedGroups(snap);
check("protected list is all protected", prot.every(p => p.protected === true));
const inviolable = new Set(["wayland-wm@hyprland.desktop", "quickshell", "ram-keeper"]);
const compositorVictims = snap.groups.filter(g => !g.protected && (
  inviolable.has(g.name) || inviolable.has(g.name.replace(/\.service$/, ""))
));
check("protected excludes the compositor from victims",
  compositorVictims.length === 0,
  compositorVictims.map(g => g.name).join(", "));

const actionRows = M.protectedGroups({
  groups: [
    { name: "session-2.scope", label: "session", protected: true, inviolable: true, current: 400 * 1024 * 1024 },
    { name: "ollama.service", label: "ollama", protected: true, inviolable: false, current: 800 * 1024 * 1024 }
  ]
});
check("an inviolable row has no button",
  actionRows.find(r => r.key === "session-2.scope").action === "");
check("a protected row can be released",
  actionRows.find(r => r.key === "ollama.service").action === "release");
const freeRows = M.reclaimableGroups({
  groups: [
    { name: "app-Firefox-1.scope", label: "Firefox", protected: false, inviolable: false,
      current: 900 * 1024 * 1024, anon: 800 * 1024 * 1024, reclaimable: 100 * 1024 * 1024 }
  ]
});
check("a reclaimable row can be protected", freeRows[0] && freeRows[0].action === "protect");
const blocked = {
  state: "critical",
  relief: { acted: false, skipped_anon: "no-zram-room" }
};
const split = {state:"ok", mem_total:8*1024**3, mem_available:3*1024**3, mem_used:6*1024**3,
  anon_and_kernel:4*1024**3, cached:2*1024**3, free_percent:37.5};
check("available headroom and unused physical pages have distinct labels",
  M.barTooltip(split).startsWith("38% memory available")
  && M.memorySegments(split).some(row => row.label === "Unused" && row.bytes === 2*1024**3));
check("a stopped daemon without a pause marker is not labelled paused",
  M.watchLine({state:"ok",paused:false},false) === "Automatic protection is not running");
check("an explicit pause still identifies the user's pause",
  /paused/i.test(M.watchLine({state:"ok",paused:true},false)));
const blockedLine = M.watchLine(blocked, true);
check("a refused anonymous pass does not infer what the kernel swapped",
  /zram/i.test(blockedLine) && /skipped/i.test(blockedLine)
  && !/disk swap|reclaiming now|dropped cache/i.test(blockedLine));
check("a partially successful pass reports only measured bytes",
  M.summaryLine({acted:true, freed:1024*1024, skipped_anon:"no-zram-room"})
    === "freed 1.0 MB · App-memory reclaim skipped: no eligible zram space.");
check("watching a partial pass does not claim that cache was dropped",
  !/dropped cache|disk swap/i.test(M.watchLine({state:"tight",
    relief:{acted:true,skipped_anon:"no-zram-room"}},true)));
const unsupported = "Kernel rejected cache-only reclaim; no unrestricted retry was made";
check("a cache-only refusal survives both full and compact results",
  /not supported/i.test(M.summaryLine({acted:false,actions:[{outcome:"cache-only-unsupported"}]}))
  && /not supported/i.test(M.watchLine({state:"ok",relief:{acted:false,reason:unsupported}},true)));
check("partial and unrelated errors do not claim every cache request was unsupported",
  !/not supported/i.test(M.summaryLine({acted:false,actions:[
    {outcome:"cache-only-unsupported"}, {outcome:"permission-denied"}]})));
const unmeasured = { outcome: "accounting-unavailable-after-write" };
const unread = M.summaryLine({acted:false,actions:[unmeasured]});
const partial = M.summaryLine({acted:true,freed:1048576,actions:[unmeasured,{outcome:"ok"}]});
check("missing post-write counters don't infer zero or a gain",
  /could not be measured/.test(unread) && !/no memory reclaimed|freed|MB|GB/i.test(unread));
check("partial observations report measured bytes and acknowledge the gap",
  /freed 1.0 MB/.test(partial) && /could not be measured/.test(partial));
check("denied requests get an actionable result without suggesting more privilege",
  /permission denied/i.test(M.summaryLine({acted:false,actions:[{outcome:"denied"}]})));
check("unreadable source is not presented as completed work",
  /unavailable/i.test(M.summaryLine({acted:false,reason:"memory reading unavailable; refusing to reclaim"})));
for (const state of ["critical","tight","stalling","trending"]) {
  check("no false all-clear for " + state, !/nothing needed|comfortable/i.test(M.watchLine({state},true)));
}
const heldLine = M.watchLine({
  state: "critical",
  held_by: ["ollama", "hermes"],
  groups: []
}, true);
check("critical without a victim names the protected apps",
  heldLine.indexOf("ollama") >= 0 && heldLine.indexOf("hermes") >= 0
  && heldLine.indexOf("nothing needed") < 0);
const quickshellVictim = snap.groups.filter(g => !g.protected && /quickshell/i.test(g.name));
check("protected excludes quickshell from victims", quickshellVictim.length === 0,
  quickshellVictim.map(g => g.name).join(", "));

console.log("\n== swap ==");
const swap = M.swapRows(snap);
check("has swap rows", swap.length > 0);
const zramRow = swap.find(r => r.isZram);
check("zram identified", !!zramRow);
check("zram is NOT flagged as concern even when mostly full",
  zramRow && !zramRow.isConcern, zramRow && String(zramRow.fraction));
check("disk swap row labelled", swap.some(r => !r.isZram && /swap/i.test(r.label)));

console.log("\n== PSI ==");
const psi = M.psiRow(snap.psi);
check("reads real psi", psi && psi.stallPercent >= 0);
check("zero psi is ok severity", M.psiRow({ some_avg60: 0, full_avg60: 0 }).severity === "ok");
check("25% stall is critical", M.psiRow({ some_avg60: 25, full_avg60: 0 }).severity === "critical");
check("10% stall is warning", M.psiRow({ some_avg60: 10, full_avg60: 0 }).severity === "warning");
check("null psi is explicitly unavailable", M.psiRow(null).severity === "unavailable");
check("missing psi average is unavailable", M.psiRow({}).severity === "unavailable");
check("unavailable psi label", M.psiLabel(M.psiRow(null)) === "Unavailable");
check("label for none", M.psiLabel({ stallPercent: 0, severity: "ok" }) === "None");

console.log("\n== gauges ==");
check("free fraction", Math.abs(M.freeFraction(snap) - snap.free_percent / 100) < 0.001);
check("used complements free",
  Math.abs(M.usedFraction(snap) + M.freeFraction(snap) - 1) < 0.001);
check("clamped above 1", M.freeFraction({ mem_total: 100, free_percent: 150 }) === 1);
check("clamped below 0", M.freeFraction({ mem_total: 100, free_percent: -5 }) === 0);

console.log("\n== forecast ==");
const fc = M.forecastRow(snap.forecast);
check("forecastRow handles a real snapshot", fc !== null);
if (fc) {
  console.log(`  "${fc.text}"  urgency=${fc.urgency} conf=${fc.confidence.toFixed(2)}`);
  check("forecast text is non-empty", typeof fc.text === "string" && fc.text.length > 0);
  check("urgency is a known value",
        ["none", "soon", "imminent", "eventual"].includes(fc.urgency), fc.urgency);
}
check("forecastRow(null) is safe", M.forecastRow(null) === null);
check("forecastRow({}) is safe",
      M.forecastRow({}) && M.forecastRow({}).urgency === "none");

const imminent = M.forecastRow({
  horizon_seconds: 45, rate_bytes_per_sec: -8e6, will_cross: true,
  confidence: 0.9, culprit: "Chromium 123", urgency: "imminent"
});
console.log(`  imminent -> "${imminent.text}"`);
check("imminent is flagged as a warning", imminent.isWarning === true);
check("imminent names the culprit", /Chromium/.test(imminent.text), imminent.text);
check("imminent horizon is in seconds", /45s/.test(imminent.text), imminent.text);

const steady = M.forecastRow({ horizon_seconds: 0, rate_bytes_per_sec: -1e6,
  will_cross: false, confidence: 0.1, urgency: "none" });
console.log(`  steady -> "${steady.text}"`);
check("a quiet machine says so", /Steady/.test(steady.text), steady.text);

console.log("\n== horizon labels ==");
check("45s", M.horizonLabel(45) === "45s", M.horizonLabel(45));
check("5 min", M.horizonLabel(300) === "5 min", M.horizonLabel(300));
check("2.0 h", M.horizonLabel(7200) === "2.0 h", M.horizonLabel(7200));
check("zero is safe", typeof M.horizonLabel(0) === "string");
check("NaN is safe", typeof M.horizonLabel(NaN) === "string");
check("negative is safe", typeof M.horizonLabel(-5) === "string");

console.log("\n== trending is a known state ==");
check("trending -> Watching", M.stateLabel("trending") === "Watching", M.stateLabel("trending"));
check("trending glyph differs from ok", M.stateGlyph("trending") !== M.stateGlyph("ok"));
check("trending is a warning", M.isWarning("trending") === true);

console.log("\n== result summary ==");
check("no-action result reads as nothing to do",
  M.summaryLine({ acted: false }) === "No memory reclaimed");
check("action result reports freed and swapped",
  M.summaryLine({ acted: true, freed: 1073741824, swapped_out: 536870912 })
    === "freed 1.00 GB · 512 MB swapped out",
  M.summaryLine({ acted: true, freed: 1073741824, swapped_out: 536870912 }));
check("null result is safe", M.summaryLine(null) === "");
check("empty action output is not a comfortable result", M.parseResult("") === null);
check("blank action output is not a comfortable result", M.parseResult("   ") === null);

console.log("\n== candidates are ordered by what we would actually recover ==");
const MB = 1024 * 1024;
const limitedGroups=[{name:"anon-heavy.scope",label:"Anon",current:500*MB,anon:500*MB,reclaimable:0,swapable:true,protected:false},
 {name:"mixed.scope",label:"Mixed",current:300*MB,anon:260*MB,reclaimable:100*MB,swapable:true,protected:false}];
check("no eligible zram headroom does not advertise anonymous pages",
 M.reclaimableGroups({anon_reclaim_budget_bytes:0,groups:limitedGroups}).length===1
 && M.reclaimableGroups({anon_reclaim_budget_bytes:0,groups:limitedGroups})[0].give===100*MB);
check("coercible string is not a verified anonymous budget",
 M.reclaimableGroups({anon_reclaim_budget_bytes:"500000000",groups:limitedGroups}).length===1);
check("explicit unknown snapshot suppresses reclaim rows",
 M.reclaimableGroups({state:"unknown",anon_reclaim_budget_bytes:500*MB,groups:limitedGroups}).length===0);
check("legacy snapshot without verified anon budget counts cache only",
 M.reclaimableGroups({groups:limitedGroups}).length===1);
check("eligible pages are bounded by headroom and observed resident bytes",
 M.reclaimableGroups({anon_reclaim_budget_bytes:500*MB,groups:limitedGroups}).find(r=>r.key==="mixed.scope").give===300*MB);
check("eligible pages are not advertised as actual bytes freed",
 /eligible/i.test(M.reclaimableGroups({anon_reclaim_budget_bytes:100*MB,groups:limitedGroups})[0].subLabel)
 && !/can free/i.test(M.reclaimableGroups({anon_reclaim_budget_bytes:100*MB,groups:limitedGroups})[0].subLabel));

const orderSnap = {
  mem_total: 8000 * MB, anon_reclaim_budget_bytes: 1000 * MB, groups: [
    { name: "app-big-idle-1.scope", label: "big-idle", current: 2000 * MB,
      anon: 100 * MB, reclaimable: 50 * MB, protected: false, swapable: true },
    { name: "app-small-hungry-1.scope", label: "small-hungry", current: 500 * MB,
      anon: 400 * MB, reclaimable: 100 * MB, protected: false, swapable: true }
  ]
};
const ordered = M.reclaimableGroups(orderSnap, 8);
check("the hungrier process leads, not the biggest one",
  ordered.length === 2 && ordered[0].key === "app-small-hungry-1.scope",
  ordered.map(function (r) { return r.key + "=" + r.give; }).join(", "));

console.log("\n== D-19: non-array and null-item guards ==");
check("reclaimableGroups({groups: {}})", M.reclaimableGroups({ groups: {} }).length === 0);
check("reclaimableGroups({groups: 'oops'})", M.reclaimableGroups({ groups: "oops" }).length === 0);
check("reclaimableGroups({groups: [null]})", M.reclaimableGroups({ groups: [null] }).length === 0);
check("protectedGroups({groups: {}})", M.protectedGroups({ groups: {} }).length === 0);
check("protectedGroups({groups: [null]})", M.protectedGroups({ groups: [null] }).length === 0);
check("swapRows({zram: {devices: {}}})", M.swapRows({ zram: { devices: {} } }).length === 0);
check("swapRows({zram: {devices: [null]}})", M.swapRows({ zram: { devices: [null] } }).length === 0);

console.log("\n== D-21: numeric sanitization and swap/reclaim contracts ==");
check("swapable=false with 0 cache is excluded from reclaimableGroups",
  M.reclaimableGroups({
    mem_total: 8e9,
    groups: [{ name: "locked.scope", label: "LockedSwap0", current: 900e6,
               anon: 850e6, reclaimable: 0, swapable: false, protected: false }]
  }).length === 0);
const cacheOnlyVictim = M.reclaimableGroups({
  mem_total: 8e9,
  groups: [{ name: "nswap.scope", label: "NoSwap", current: 500 * MB,
             anon: 400 * MB, reclaimable: 100 * MB, swapable: false, protected: false }]
});
check("swapable=false counts only reclaimable cache in give",
  cacheOnlyVictim.length === 1 && cacheOnlyVictim[0].give === 100 * MB,
  String(cacheOnlyVictim[0] && cacheOnlyVictim[0].give));
check("two 10KB numeric strings do not concatenate above 64MB",
  M.reclaimableGroups({
    mem_total: 8e9,
    groups: [{ name: "tiny.scope", label: "Tiny10KB", current: 20000,
               anon: "10000", reclaimable: "10000", swapable: true, protected: false }]
  }).length === 0);
const coercedVictim = M.reclaimableGroups({
  anon_reclaim_budget_bytes: 500 * MB, groups: [{ name: "str.scope", label: "str", current: "500000000",
             anon: "400000000", reclaimable: "100000000", swapable: true, protected: false }]
});
check("numeric strings in groups coerce to numbers",
  coercedVictim.length === 1 && coercedVictim[0].give === 500000000);

const trickySwaps = M.swapRows({
  zram: {
    devices: [
      { name: "/swap/no-zram-disk.swap", size: 8e9, used: 6e9, ram_backed: false },
      { name: "/dev/ZRAM0", size: 8e9, used: 6e9, ram_backed: true },
      { name: "/swap/swapfile", size: 8e9, used: undefined, ram_backed: false }
    ]
  }
});
check("ram_backed=false overrides 'zram' substring in path",
  trickySwaps[0].isZram === false && trickySwaps[0].isConcern === true
  && /slow disk/.test(trickySwaps[0].label),
  JSON.stringify(trickySwaps[0]));
check("ram_backed=true identifies /dev/ZRAM0 as zram without concern",
  trickySwaps[1].isZram === true && trickySwaps[1].isConcern === false);
check("swapRows handles undefined used without NaN fraction",
  trickySwaps[2].fraction === 0 && Number.isFinite(trickySwaps[2].fraction));
check("swapRows fallback without ram_backed is case-insensitive",
  M.swapRows({ zram: { devices: [{ name: "/dev/ZRAM0", size: 1000, used: 500 }] } })[0].isZram === true);

const infPsi = M.psiRow({ some_avg60: 1, full_avg60: Infinity });
check("psiRow ignores Infinity full_avg60",
  infPsi.stallPercent === 1 && M.psiLabel(infPsi) === "1.0%",
  M.psiLabel(infPsi));
check("parseSnapshot rejects negative mem_total", M.parseSnapshot('{"mem_total":-100}') === null);
check("parseSnapshot rejects non-numeric mem_total", M.parseSnapshot('{"mem_total":"bad"}') === null);
check("parseSnapshot rejects JSON array", M.parseSnapshot("[]") === null);
check("parseResult rejects JSON array", M.parseResult("[]") === null);
check("freeFraction with bad free_percent is finite",
  M.freeFraction({ mem_total: 8e9, free_percent: "bad" }) === 1
  && M.usedFraction({ mem_total: 8e9, free_percent: "bad" }) === 0);
const infSegs = M.memorySegments({ mem_total: 8000, mem_used: Infinity, cached: Infinity, anon_and_kernel: -1 });
check("memorySegments handles Infinity mem_used/cached without NaN",
  infSegs.length > 0 && infSegs.every(s => Number.isFinite(s.bytes) && s.bytes >= 0));
const calmImminent = M.forecastRow({ urgency: "imminent", will_cross: false, rate_bytes_per_sec: 0 });
check("will_cross=false never flags Steady as isWarning",
  calmImminent.isWarning === false && /Steady/.test(calmImminent.text));
const negInfFc = M.forecastRow({ urgency: "none", will_cross: false, rate_bytes_per_sec: -Infinity });
check("rate=-Infinity sanitizes to Steady instead of Falling 0 MB/s",
  /Steady/.test(negInfFc.text), negInfFc.text);

console.log("\n== G-26: formatBytes boundaries and Recovering forecast ==");
check("formatBytes(null) is 0 MB", M.formatBytes(null) === "0 MB", M.formatBytes(null));
check("formatBytes('') is 0 MB", M.formatBytes("") === "0 MB", M.formatBytes(""));
check("formatBytes(4096) is 4 KB", M.formatBytes(4096) === "4 KB", M.formatBytes(4096));
check("formatBytes(1023.9 MB) rolls over to 1.00 GB",
  M.formatBytes(1023.9 * 1048576) === "1.00 GB", M.formatBytes(1023.9 * 1048576));
check("formatBytes(9.96 MB) rounds cleanly to 10 MB",
  M.formatBytes(9.96 * 1048576) === "10 MB", M.formatBytes(9.96 * 1048576));
check("formatBytes(9.996 GB) rolls over to 10.0 GB",
  M.formatBytes(9.996 * 1073741824) === "10.0 GB", M.formatBytes(9.996 * 1073741824));
const recovering = M.forecastRow({ urgency: "none", will_cross: false, rate_bytes_per_sec: 6 * MB });
check("positive rate renders 'Recovering +6.0 MB/s'",
  recovering.text === "Recovering +6.0 MB/s", recovering.text);

console.log("\n== F2 & F3: snooze, trend arrow, hero/tooltip ETA, session stats, thrashing ==");
const psTimed = M.parsePauseState({ paused: true, paused_remaining_s: 1500 });
check("timed snooze state parses countdown",
  psTimed.paused === true && psTimed.remaining === 1500 && /25 min/.test(psTimed.label),
  psTimed.label);
const psIndef = M.parsePauseState({ paused: true, paused_remaining_s: null });
check("indefinite pause state label",
  psIndef.paused === true && psIndef.label === "Paused indefinitely", psIndef.label);
check("watchLine reflects timed snooze",
  /snoozed.*25 min/i.test(M.watchLine({ paused: true, paused_remaining_s: 1500 }, false)));
check("watchLine reflects psi-full-thrash",
  /thrashing/i.test(M.watchLine({ state: "stalling", relief: { skipped_anon: "psi-full-thrash" } }, true)));
check("summaryLine reflects psi-full-thrash",
  /thrashing/i.test(M.summaryLine({ acted: false, skipped_anon: "psi-full-thrash" })));

check("trendArrow down on confident drop",
  M.trendArrow({ state: "ok", forecast: { rate_bytes_per_sec: -8 * MB, confidence: 0.6 } }) === " ↓");
check("trendArrow suppressed on noisy low-confidence jitter",
  M.trendArrow({ state: "ok", forecast: { rate_bytes_per_sec: -8 * MB, confidence: 0.1, will_cross: false } }) === "");
check("trendArrow up on recovery",
  M.trendArrow({ state: "ok", forecast: { rate_bytes_per_sec: 8 * MB, confidence: 0.5 } }) === " ↑");
check("barLabel combines percent and arrow",
  M.barLabel({ state: "trending", free_percent: 22.4,
               forecast: { rate_bytes_per_sec: -9 * MB, confidence: 0.8, will_cross: true, urgency: "soon" } }) === "22% ↓");
const warnSnap = {
  state: "trending", mem_total: 8 * 1073741824, mem_available: 1.8 * 1073741824, free_percent: 22.5,
  forecast: { horizon_seconds: 45, rate_bytes_per_sec: -9 * MB, will_cross: true,
              confidence: 0.85, culprit: "Chromium", urgency: "imminent" }
};
check("barTooltip surfaces ETA and culprit",
  /floor in 45s/.test(M.barTooltip(warnSnap)) && /Chromium/.test(M.barTooltip(warnSnap)),
  M.barTooltip(warnSnap));
check("heroMeta surfaces ETA and culprit",
  /floor in 45s/.test(M.heroMeta(warnSnap)) && /Chromium/.test(M.heroMeta(warnSnap)),
  M.heroMeta(warnSnap));

check("sessionImpactRow hides when absent or zero",
  M.sessionImpactRow(snap, 1800000000) === null
  && M.sessionImpactRow({ session_stats: { actions: 0, bytes_freed: 0 } }, 1800000000) === null);
const impact = M.sessionImpactRow({
  session_stats: {
    started_at: 1799990000, actions: 6, bytes_freed: 1500 * MB,
    last_relief_ts: 1799999820, last_relief_bytes: 210 * MB, last_relief_label: "Chromium"
  }
}, 1800000000);
const planTime = 1800000000;
const plannedDecision = {
  mode: "observe", reason: "Low available memory", requested_bytes: 512*1048576,
  planned_bytes: 256*1048576, target_count:1, targets: [{label:"Browser",kind:"cache",requested_bytes:256*1048576}],
  blocked_reason: "", checked_at: planTime
};
const planEnvelope = {observe_only:true,acted:false,freed:0,actions:[],decision:plannedDecision};
check("observation requires exact booleans; absent and malformed never imply active",
  M.observationMode({observe_only:true})==="observe" && M.observationMode({observe_only:false})==="active"
  && M.observationMode({})==="unknown" && M.observationMode({observe_only:"false"})==="unknown");
check("preview plan bytes are not measured gains",
  M.previewDecision(planEnvelope).plannedBytes===256*1048576
  && /planned.*no memory changes/.test(M.summaryLine(planEnvelope))
  && !/freed|saved/.test(M.summaryLine(planEnvelope)));
check("active config may explicitly preview without writes",
  M.previewDecision({...planEnvelope,observe_only:false})!==null);
check("decision rejects inconsistent sums, mode, missing and negative fields",
  M.decisionInfo({...plannedDecision,planned_bytes:512*1048576})===null
  && M.decisionInfo({...plannedDecision,mode:"invalid"})===null
  && M.decisionInfo({...plannedDecision,requested_bytes:-1})===null
  && M.decisionInfo({...plannedDecision,targets:null})===null
  && M.snapshotDecision({observe_only:false,decision:plannedDecision})===null);
check("preview must report zero writes and gains; malicious envelopes are rejected",
  M.previewDecision({...planEnvelope,acted:true})===null
  && M.previewDecision({...planEnvelope,freed:1})===null
  && M.previewDecision({...planEnvelope,swapped_out:10})===null
  && M.previewDecision({...planEnvelope,actions:[{}]})===null
  && M.previewDecision({...planEnvelope,observe_only:"true"})===null);
const limitedTargets = Array.from({length:32},(_,i)=>({label:"Target "+i,kind:"cache",requested_bytes:1}));
check("bounded truncated plan accepts count but no fabricated target values",
  M.decisionInfo({...plannedDecision,requested_bytes:40,planned_bytes:40,target_count:40,targets:limitedTargets}).targetCount===40
  && M.decisionInfo({...plannedDecision,requested_bytes:40,planned_bytes:40,target_count:32,targets:limitedTargets})===null
  && M.decisionInfo({...plannedDecision,requested_bytes:32,planned_bytes:32,target_count:40,targets:limitedTargets})===null);
check("observation confirms only installed version and coherent no-write decision",
  M.confirmedObservationMode({version:"1.0.0",checked_at:planTime,observe_only:true,decision:plannedDecision,relief:{acted:false,freed:0}},"1.0.0")==="observe"
  && M.confirmedObservationMode({version:"1.0.0",checked_at:planTime,observe_only:true,decision:plannedDecision,relief:{acted:false,freed:0}},"2.0.0")==="unknown"
  && M.confirmedObservationMode({version:"1.0.0",checked_at:planTime,observe_only:true,decision:{...plannedDecision,mode:"active"},relief:{acted:false,freed:0}},"1.0.0")==="unknown"
  && M.confirmedObservationMode({version:"1.0.0",checked_at:planTime,observe_only:true,decision:plannedDecision,relief:{acted:true,freed:1}},"1.0.0")==="unknown");
check("decision labels are friendly and duplicate block reasons suppressed",
  M.decisionReasonLabel("no pressure (state=ok, free=37.5%)")==="No memory pressure was detected."
  && /configured target 18%/.test(M.decisionReasonLabel("state=ok, free=37.5%, target=18%"))
  && /zram/.test(M.decisionReasonLabel("no-zram-room"))
  && M.decisionInfo({...plannedDecision,reason:"paused",blocked_reason:"paused"}).blockedLabel===""
  && M.decisionReasonLabel("unknown future reason")==="unknown future reason");
check("valid zero plan does not fabricate a target",
  M.decisionInfo({...plannedDecision,requested_bytes:0,planned_bytes:0,target_count:0,targets:[]})!==null);
check("sessionImpactRow formats totals and age without attributing a pass to one app",
  impact !== null && /Saved 1\.46 GB/.test(impact.text) && /6 actions/.test(impact.text)
  && /210 MB reclaimed 3 min ago/.test(impact.text) && !/Chromium/.test(impact.text),
  impact && impact.text);
check("last intervention and session summary remain separate",
  impact.summary.includes("Saved") && impact.lastLabel.includes("reclaimed ")
  && !impact.summary.includes("reclaimed ") && !impact.lastLabel.includes("("));
check("no last intervention is invented without a timestamp",
  M.sessionImpactRow({session_stats: { actions: 1, bytes_freed: 32 }}, 1800000000).lastLabel === "");

const thrashVictim = M.reclaimableGroups({
  anon_reclaim_budget_bytes: 500 * MB, groups: [{ name: "app-heavy.scope", label: "Heavy", current: 600 * MB,
             anon: 300 * MB, reclaimable: 100 * MB, swapable: true, protected: false, thrashing: true }]
});
check("reclaimableGroups surfaces giveLabel and thrashing badge",
  thrashVictim.length === 1 && thrashVictim[0].thrashing === true
  && thrashVictim[0].subLabel === "100 MB eligible · thrashing",
  thrashVictim[0] && thrashVictim[0].subLabel);

console.log("\n== hostile nested JSON must never coerce objects ==");
// A syntactically valid JSON object can shadow its conversion methods. This
// previously threw TypeError on a fresh state.json despite parseSnapshot passing.
const poison = JSON.parse('{"valueOf":null,"toString":null}');
const poisoned = {state:"ok",mem_total:8192,mem_available:4096,free_percent:50,
  checked_at:1,mem_used:poison,anon_and_kernel:poison,cached:poison,
  forecast:{rate_bytes_per_sec:poison,horizon_seconds:poison,confidence:poison},
  zram:{devices:[{name:poison,size:100,used:10}]},
  groups:[{name:poison,label:poison,current:500e6,reclaimable:100e6,anon:0,protected:false}],
  paused:true,paused_until:poison};
const hostileCalls={formatBytes:poison,memoryParts:poisoned,memorySegments:poisoned,
  memoryPercentages:poisoned,forecastRow:poisoned.forecast,forecastForSnapshot:poisoned,
  horizonLabel:poison,reclaimableGroups:poisoned,swapRows:poisoned,parsePauseState:poisoned,
  watchLine:poisoned,trendArrow:poisoned,barLabel:poisoned,barTooltip:poisoned,
  heroMeta:poisoned,parseResult:poison,parseJsonLine:poison};
for (const [fn,input] of Object.entries(hostileCalls)) {
  let threw=false;
  try { M[fn](input,true); } catch (_) { threw=true; }
  check("nested hostile object cannot throw in "+fn,!threw);
}
check("malformed cgroup identity cannot create an actionable row",
  M.reclaimableGroups(poisoned).every(row=>row.action===""));
check("legacy disk swap with zram in filename is not RAM",
  M.swapRows({zram:{devices:[{name:"/swap/zram-backup.swap",type:"file",size:1000,used:500}]}})[0].isZram===false);

console.log("\n== hostile snapshots must never throw ==");
let seed = 1234567;
function rand() { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648; }
const weird = [null, undefined, "", "x", 0, -1, 1e308, NaN, Infinity, [], {}, true,
               [{ name: null }], { groups: null }, { groups: {} }, { groups: [null, {}] },
               { zram: { devices: {} } }, { zram: { devices: [null, { size: 0 }] } },
               { mem_total: 0, groups: [] }, { mem_total: "large" },
               { mem_total: 8000, anon_and_kernel: -5, cached: 1e9 },
               { mem_total: 8000, mem_used: Infinity, cached: Infinity, anon_and_kernel: -1 },
               { mem_total: 8000, anon_and_kernel: "NaN", cached: null, free_percent: "bad" }];
let thrown = null;
try {
  for (let i = 0; i < 500; i++) {
    const s = (i < weird.length) ? weird[i] : {
      mem_total: rand() * 1e10,
      mem_used: rand() * 1e10,
      anon_and_kernel: rand() * 1e10 - 5e9,
      cached: rand() * 1e10,
      free_percent: rand() * 200 - 50,
      memory_breakdown_valid: rand() > 0.5,
      memory_reading_valid: rand() > 0.5,
      paused: rand() > 0.7,
      paused_remaining_s: rand() > 0.5 ? rand() * 3600 : null,
      state: ["ok", "tight", "critical", "trending", "unknown", "bogus"][Math.floor(rand() * 6)],
      forecast: { urgency: ["none", "eventual", "soon", "imminent"][Math.floor(rand() * 4)],
                  horizon_seconds: rand() * 1e5, rate_bytes_per_sec: rand() * 1e7 - 5e6,
                  confidence: rand(), will_cross: rand() > 0.5, culprit: rand() > 0.7 ? "X" : "" },
      psi: { some_avg60: rand() * 100, full_avg60: rand() > 0.9 ? Infinity : rand() * 100, available: rand() > 0.2 },
      zram: { devices: [{ name: "zram0", size: rand() * 1e10, used: rand() * 1e10, ram_backed: rand() > 0.5 }] },
      session_stats: rand() > 0.5 ? { actions: rand() * 20, bytes_freed: rand() * 1e9,
                                      last_relief_ts: 1000, last_relief_bytes: rand() * 1e8,
                                      last_relief_label: "App" } : null,
      groups: [{ name: "g" + i, label: null, current: rand() * 1e10,
                 anon: rand() * 1e10, reclaimable: rand() * 1e10,
                 protected: rand() > 0.5, swapable: rand() > 0.5, thrashing: rand() > 0.8 }]
    };
    M.memorySegments(s); M.memoryPercentages(s); M.reclaimableGroups(s, 8);
    M.protectedGroups(s, 4); M.swapRows(s); M.psiRow(s && s.psi);
    M.psiLabel(M.psiRow(s && s.psi)); M.forecastRow(s && s.forecast);
    M.forecastForSnapshot(s); M.freePercentLabel(s); M.freeFraction(s);
    M.watchLine(s, rand() > 0.5); M.usedFraction(s);
    M.stateLabel(s && s.state); M.stateGlyph(s && s.state);
    M.parseJsonLine(JSON.stringify(s || {})); M.formatBytes(s && s.mem_total);
    M.parsePauseState(s); M.trendArrow(s); M.barLabel(s);
    M.barTooltip(s); M.heroMeta(s); M.sessionImpactRow(s, 2000);

    const segs = M.memorySegments(s);
    if (!Array.isArray(segs)) throw new Error("memorySegments did not return an array");
    segs.forEach(function (seg) {
      if (!isFinite(seg.bytes) || seg.bytes < 0) throw new Error("segment " + seg.key + " invalid: " + seg.bytes);
    });
    const pcts = M.memoryPercentages(s);
    pcts.forEach(function (seg) {
      if (!isFinite(seg.fraction) || seg.fraction < 0 || seg.fraction > 1.001) {
        throw new Error("fraction out of range: " + seg.key + "=" + seg.fraction);
      }
    });
    const ff = M.freeFraction(s);
    const uf = M.usedFraction(s);
    if (!isFinite(ff) || !isFinite(uf)) throw new Error("non-finite gauge fraction");
    for (const str of [M.formatBytes(s && s.mem_total), M.barLabel(s), M.barTooltip(s),
                       M.heroMeta(s), M.watchLine(s, true), M.psiLabel(M.psiRow(s && s.psi))]) {
      if (typeof str !== "string" || /NaN|undefined|Infinity/.test(str)) {
        throw new Error("bad string output: " + str);
      }
    }
  }
} catch (e) { thrown = e; }
check("500 hostile snapshots produce no exception or NaN/Infinity text",
  thrown === null, thrown && thrown.message);

console.log("\n== percentages never overflow the bar ===");
const over = M.memoryPercentages({ mem_total: 1000, mem_used: 2000,
  anon_and_kernel: 1500, cached: 500, memory_breakdown_valid: true });
const sum = over.reduce(function (a, s) { return a + s.fraction; }, 0);
check("clamped total <= 1", sum <= 1.001, "sum=" + sum);

console.log("\n== Service.qml behavioral harness (B-06, B-07, D-22, F2, F3) ==");
{
  const fs = require("fs");
  const vm = require("vm");
  const svcSrc = fs.readFileSync(path.join(PLUGIN, "qml", "Service.qml"), "utf8");

  function extractFn(src, sigStart) {
    const start = src.indexOf(sigStart);
    if (start < 0) throw new Error("missing in Service.qml: " + sigStart);
    const braceStart = src.indexOf("{", start);
    let depth = 0;
    for (let i = braceStart; i < src.length; i++) {
      if (src[i] === "{") depth++;
      else if (src[i] === "}") {
        depth--;
        if (depth === 0) {
          return src.slice(start, i + 1)
            .replace(/^(function\s+\w+\()([^)]*)\)\s*:\s*\w+/, (_, prefix, args) => prefix + args.replace(/:\s*\w+/g, "") + ")");
        }
      }
    }
    throw new Error("unclosed function: " + sigStart);
  }

  function extractProcessOnExited(src, procId) {
    const idx = src.indexOf("id: " + procId);
    if (idx < 0) throw new Error("missing Process id: " + procId);
    const exIdx = src.indexOf("onExited:", idx);
    const fnIdx = src.indexOf("function", exIdx);
    const braceStart = src.indexOf("{", fnIdx);
    let depth = 0;
    for (let i = braceStart; i < src.length; i++) {
      if (src[i] === "{") depth++;
      else if (src[i] === "}") {
        depth--;
        if (depth === 0) return "(" + src.slice(fnIdx, i + 1) + ")";
      }
    }
    throw new Error("unclosed onExited for " + procId);
  }

  function makeServiceHarness() {
    const makeProc = () => ({ running: false, command: [], spawns: 0, onExited: null });
    const makeTimer = () => ({ restarted: 0, stopped: 0, restart() { this.restarted++; }, stop() { this.stopped++; } });
    const ctx = {
      Model: M,
      Date, Math, Number, String, JSON, Boolean, parseInt, isFinite, NaN,
      manifestReader: makeProc(),
      stateReader: makeProc(),
      protectProc: makeProc(),
      actionProc: makeProc(),
      daemonCtlProc: makeProc(),
      pauseRead: makeProc(),
      versionRestart: makeProc(),
      actionDoneTimer: makeTimer(),
      actionFinalizeTimer: makeTimer(),
      observationConfirmTimer: makeTimer(),
      daemonCheckTimer: makeTimer(),
      postStartRefreshTimer: makeTimer(),
      protectRefreshTimer: makeTimer(),
      startDaemonTimer: makeTimer(),
      root: {
        manifestPath: "/plugin/manifest.json",
        diskVersion: "",
        helperPath: "/plugin/helper/ram_keeper.py",
        pythonBin: "python3",
        unitName: "ram-keeper.service",
        stateDir: "/tmp/rk-state",
        statePath: "/tmp/rk-state/state.json",
        pauseFlagPath: "/tmp/rk-state/paused-by-user",
        snapshot: {},
        loaded: false,
        lastError: "",
        busy: false,
        activeAction: "",
        lastResult: "",
        observationMode: "unknown",
        observationHeartbeat: 0,
        observationSeenStamp: 0,
        observationPending: false,
        observationExpected: false,
        observationCommandConfirmed: false,
        observationFloor: 0,
        pendingActionResult: null,
        actionOutputDone: false,
        actionExitCode: null,
        previewDecision: null,
        daemonUp: false,
        pausedByUser: false,
        pauseKnown: true,
        startupPauseGuard: 0,
        maxObservedHeartbeat: 0,
        versionRestarted: false,
        lastHeartbeat: 0,
        pollTicks: 1,
        daemonCtlBusy: false,
        ctlStep: "",
        ctlPauseArg: "indefinite",
        queuedCtl: null,
        startFailed: false,
        failedMinHeartbeat: 0,
        stoppedAt: 0,
        lastCtlAt: 0,
        stateReadStartedAt: 0,
        refreshPending: false,
        snoozed: false,
        snoozeRemaining: 0,
        pendingProtectKey: "",
        listVerb: "release"
      }
    };
    for (const k of ["manifestReader", "stateReader", "actionProc", "protectProc", "daemonCtlProc", "pauseRead", "versionRestart"]) {
      let running = false;
      Object.defineProperty(ctx[k], "running", {
        get() { return running; },
        set(v) { running = Boolean(v); if (running) this.spawns++; }
      });
    }
    vm.createContext(ctx);
    const fnNames = [
      "function refresh()", "function applySnapshot(", "function _applyObservationSnapshot(",
      "function _expireObservation()", "function _startAction(", "function _finishAction(",
      "function _collectAction(", "function _recordActionExit(", "function _maybeFinishAction()",
      "function setObservationMode(", "function preview(", "function relieve()", "function sweep()",
      "function considerVersionRestart()",
      "function refreshManifest()", "function applyManifest(", "function protect(",
      "function unprotect(", "function _parseMinutesArg(", "function _requestCtl(",
      "function _beginCtl(", "function _controlFailed(", "function snoozeDaemon(", "function pauseDaemon()",
      "function resumeDaemon()", "function startDaemon()", "function stopDaemon()",
      "function daemonActive()", "function noteHeartbeat()", "function status()"
    ];
    for (const sig of fnNames) {
      const code = extractFn(svcSrc, sig);
      const name = sig.match(/function\s+(\w+)/)[1];
      vm.runInContext(code + `; root.${name} = ${name};`, ctx);
    }
    ctx.stateReader.onExited = vm.runInContext(extractProcessOnExited(svcSrc, "stateReader"), ctx);
    ctx.daemonCtlProc.onExited = vm.runInContext(extractProcessOnExited(svcSrc, "daemonCtlProc"), ctx);
    ctx.versionRestart.onExited = vm.runInContext(extractProcessOnExited(svcSrc, "versionRestart"), ctx);
    ctx.protectProc.onExited = vm.runInContext(extractProcessOnExited(svcSrc, "protectProc"), ctx);
    ctx.pauseRead.onExited = vm.runInContext(extractProcessOnExited(svcSrc, "pauseRead"), ctx);
    return ctx;
  }

  // Mode acknowledgement is distinct from a fresh daemon reading. Execute
  // the actual Service methods extracted above, with synthetic processes only.
  const obs = makeServiceHarness();
  const osvc = obs.root;
  const nowObs = Date.now()/1000;
  const modeFrame=(stamp,observe,overrides={})=>({checked_at:stamp,version:"1.0.0",observe_only:observe,
    decision:{...plannedDecision,mode:observe?"observe":"active",checked_at:stamp},relief:{acted:false,freed:0},...overrides});
  osvc.daemonUp = true;
  osvc.diskVersion = "1.0.0";
  osvc._applyObservationSnapshot(modeFrame(nowObs-2,false),nowObs);
  check("fresh explicit active mode accepted", osvc.observationMode==="active");
  osvc.setObservationMode(true);
  check("mode command uses explicit on argv and mode stays unconfirmed",
    obs.actionProc.command.slice(-2).join(" ")==="--observe-only on"
    && osvc.observationPending && osvc.observationMode==="unknown");
  const commandCount=obs.actionProc.spawns;
  osvc.relieve(); osvc.setObservationMode(false);
  check("pending mode gates reclaim and second toggle", obs.actionProc.spawns===commandCount);
  osvc._applyObservationSnapshot(modeFrame(nowObs-1,true),nowObs);
  check("matching early frame cannot confirm pending CLI",osvc.observationPending);
  obs.actionProc.running=false;
  osvc._recordActionExit(0);
  check("process exit alone cannot confirm mode",osvc.busy && osvc.observationPending);
  osvc._collectAction('{"observe_only":true}');
  check("durable config receipt still waits for daemon",osvc.observationPending
    && osvc.observationCommandConfirmed && osvc.observationMode==="unknown");
  const floor=osvc.observationFloor;
  osvc._applyObservationSnapshot(modeFrame(floor-0.1,true),floor+1);
  check("late older matching frame cannot confirm",osvc.observationPending);
  osvc._applyObservationSnapshot(modeFrame(floor+0.1,false),floor+1);
  check("fresh mismatched frame cannot confirm",osvc.observationPending);
  osvc._applyObservationSnapshot(modeFrame(floor+0.2,true),floor+1);
  check("new matching frame confirms observation",!osvc.observationPending && osvc.observationMode==="observe");
  osvc._applyObservationSnapshot(modeFrame(floor+0.15,false),floor+1);
  check("stale active frame cannot roll back observed mode",osvc.observationMode==="observe");
  osvc.relieve();
  check("observe relieve dispatches only read-only plan",obs.actionProc.command.slice(-2).join(" ")==="--plan --relieve");
  obs.actionProc.running=false;
  osvc._collectAction(JSON.stringify(planEnvelope));
  osvc._recordActionExit(0);
  check("preview successful result has planned bytes and no gain",
    osvc.previewDecision && osvc.previewDecision.plannedBytes===256*1048576
    && /planned/.test(osvc.lastResult) && !/freed/.test(osvc.lastResult));
  osvc.sweep();
  check("observe sweep dispatches read-only cache plan",obs.actionProc.command.slice(-2).join(" ")==="--plan --sweep-cache");
  obs.actionProc.running=false;
  osvc._collectAction(JSON.stringify({...planEnvelope,freed:1}));
  osvc._recordActionExit(0);
  check("invalid preview rejected",osvc.previewDecision===null && /valid reclaim preview/.test(osvc.lastError));
  osvc.setObservationMode(false);
  check("explicit durable off argv",obs.actionProc.command.slice(-2).join(" ")==="--observe-only off");
  obs.actionProc.running=false; osvc._collectAction('{"observe_only":true}'); osvc._recordActionExit(0);
  check("wrong mode acknowledgement fails closed",osvc.observationMode==="unknown" && !osvc.observationPending);
  osvc.relieve();
  check("unknown mode cannot dispatch actual reclaim",obs.actionProc.command.slice(-2).join(" ")==="--plan --relieve");
  function awaitingMode() {
    const h=makeServiceHarness(), r=h.root, t=Date.now()/1000;
    r.daemonUp=true; r.diskVersion="1.0.0";
    r._applyObservationSnapshot(modeFrame(t-2,false),t);
    r.setObservationMode(true);
    return {h,r,t};
  }
  function ackMode(h,r) {
    h.actionProc.running=false;
    r._collectAction('{"observe_only":true}'); r._recordActionExit(0);
  }
  const beforeToggle=makeServiceHarness(), bt=beforeToggle.root, tb=Date.now()/1000;
  bt.daemonUp=true; bt.diskVersion="1.0.0";
  bt._applyObservationSnapshot(modeFrame(tb-1,false),tb);
  bt._applyObservationSnapshot(modeFrame(tb+2,true),tb);
  bt.setObservationMode(true);
  check("future frame seen before mode request makes the current mode unconfirmed",
    bt.observationMode==="unknown" && beforeToggle.actionProc.spawns===0);
  bt._applyObservationSnapshot(modeFrame(tb+2,true),tb+3);
  check("same future frame cannot become authoritative after wall clock catches up",bt.observationMode==="unknown");
  let q=awaitingMode(), future=q.t+2;
  q.r._applyObservationSnapshot(modeFrame(future,true),q.t);
  ackMode(q.h,q.r);
  q.r._applyObservationSnapshot(modeFrame(future,true),future+1);
  check("future frame seen before ACK cannot confirm when its timestamp is replayed",q.r.observationPending && q.r.observationMode==="unknown");
  q.r._applyObservationSnapshot(modeFrame(future+2,true),future+3);
  check("strictly newer valid frame can confirm after future frame",q.r.observationMode==="observe" && !q.r.observationPending);
  q=awaitingMode(); ackMode(q.h,q.r); future=q.r.observationFloor+2;
  q.r._applyObservationSnapshot(modeFrame(future,true),future-1);
  q.r._applyObservationSnapshot(modeFrame(future,true),future+1);
  check("future frame seen after ACK cannot confirm on replay",q.r.observationPending && q.r.observationMode==="unknown");
  q=awaitingMode();ackMode(q.h,q.r);
  let t=q.r.observationFloor+1;
  q.r._applyObservationSnapshot(modeFrame(t,true,{version:"0.9.0"}),t+1);
  check("older daemon version cannot confirm observation",q.r.observationPending && q.r.observationMode==="unknown");
  t+=1;
  q.r._applyObservationSnapshot(modeFrame(t,true,{decision:{...plannedDecision,mode:"active"}}),t+1);
  check("contradictory flag/decision cannot confirm observation",q.r.observationPending && q.r.observationMode==="unknown");
  t+=1;
  q.r._applyObservationSnapshot(modeFrame(t,true,{relief:{acted:true,freed:1}}),t+1);
  check("contradictory actual reclaim cannot confirm observation",q.r.observationPending && q.r.observationMode==="unknown");
  t+=1;
  q.r._applyObservationSnapshot(modeFrame(t,true,{decision:{...plannedDecision,mode:"observe",checked_at:q.r.observationFloor-1}}),t+1);
  check("new heartbeat with stale decision cannot confirm observation",q.r.observationPending && q.r.observationMode==="unknown");
  t+=1;
  q.r._applyObservationSnapshot(modeFrame(t,true,{decision:{...plannedDecision,mode:"observe",checked_at:t+2}}),t+1);
  check("new heartbeat with future decision cannot confirm observation",q.r.observationPending && q.r.observationMode==="unknown");
  t+=1;
  q.r._applyObservationSnapshot(modeFrame(t,true),t+1);
  check("new coherent installed-version zero-write snapshot confirms",q.r.observationMode==="observe" && !q.r.observationPending);
  // D-22: IpcHandler.status() before load never omits fields or reports 57-year age
  const h1 = makeServiceHarness();
  const stUnloaded = JSON.parse(h1.root.status());
  check("status() before first snapshot has state='unknown', free=null, ageSeconds=null",
    stUnloaded.loaded === false && stUnloaded.state === "unknown"
    && stUnloaded.free === null && stUnloaded.ageSeconds === null,
    JSON.stringify(stUnloaded));

  // D-22: refresh() while stateReader is running queues refreshPending
  h1.stateReader.running = true;
  h1.root.refresh();
  check("refresh() while stateReader running sets refreshPending",
    h1.root.refreshPending === true && h1.stateReader.spawns === 1);
  h1.stateReader.running = false;
  h1.stateReader.onExited(0);
  check("stateReader.onExited drains refreshPending with an immediate re-read",
    h1.root.refreshPending === false && h1.stateReader.spawns === 2 && h1.stateReader.running === true);
  h1.stateReader.running = false;

  // D-22: daemonActive() rejects future timestamps and honours interval_idle
  const nowSec = Date.now() / 1000;
  h1.root.lastHeartbeat = nowSec + 3600;
  h1.root.daemonActive();
  check("daemonActive() rejects checked_at far in the future", h1.root.daemonUp === false);
  h1.root.snapshot = { mem_total: 8e9, interval_idle: 120 };
  h1.root.lastHeartbeat = nowSec - 250;
  h1.root.daemonActive();
  check("daemonActive() honours interval_idle * 3 > 180s", h1.root.daemonUp === true);

  // B-06a & B-06b: rapid stopDaemon() -> startDaemon() serializes without race
  const h2 = makeServiceHarness();
  h2.root.stopDaemon();
  check("stopDaemon() starts pause-cli step",
    h2.daemonCtlProc.spawns === 1 && h2.root.ctlStep === "pause-cli" && h2.root.pausedByUser === true);
  h2.root.startDaemon();
  check("rapid startDaemon() queues resume without spawning concurrent process",
    h2.daemonCtlProc.spawns === 1 && h2.root.queuedCtl !== null && h2.root.pausedByUser === false);
  h2.daemonCtlProc.running = false;
  h2.daemonCtlProc.onExited(0); // finishes pause-cli, immediately dequeues resume-cli
  check("finishing pause-cli immediately dequeues resume-cli",
    h2.daemonCtlProc.spawns === 2 && h2.root.ctlStep === "resume-cli" && h2.root.queuedCtl === null);
  h2.daemonCtlProc.running = false;
  h2.daemonCtlProc.onExited(0); // finishes resume-cli -> starts systemctl start
  h2.daemonCtlProc.running = false;
  h2.daemonCtlProc.onExited(0); // finishes resume-start -> triggers immediate refresh()
  check("resume-start triggers immediate stateReader refresh",
    h2.root.daemonCtlBusy === false && h2.stateReader.spawns === 1 && h2.root.lastError === "");

  // B-06c: failed systemctl start within 180s does NOT lie daemonUp=true on stale state.json
  const h3 = makeServiceHarness();
  const staleNow = Date.now() / 1000;
  h3.root.stopDaemon();
  h3.daemonCtlProc.running = false;
  h3.daemonCtlProc.onExited(0);
  h3.stateReader.running = false;
  h3.root.startDaemon();
  h3.daemonCtlProc.running = false;
  h3.daemonCtlProc.onExited(0); // resume-cli ok -> resume-start
  h3.daemonCtlProc.running = false;
  h3.daemonCtlProc.onExited(1); // systemctl start FAILED!
  h3.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40, checked_at: staleNow - 10 }));
  check("failed start keeps daemonUp=false despite stale <180s state.json (B-06c)",
    h3.root.startFailed === true && h3.root.daemonUp === false
    && /Could not start/.test(h3.root.lastError));

  // B-07: versionRestart clears lastError on success and refreshManifest caches diskVersion
  const h4 = makeServiceHarness();
  h4.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
  h4.root.refreshManifest();
  h4.root.refreshManifest();
  check("refreshManifest() caches diskVersion instead of polling every 5s (B-07)",
    h4.manifestReader.spawns === 0 && h4.root.diskVersion === "1.2.0");
  h4.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 45,
                                         checked_at: Date.now() / 1000, version: "1.1.0" }));
  check("version mismatch triggers one restart", h4.versionRestart.spawns === 1 && h4.root.lastError !== "");
  h4.versionRestart.running = false;
  h4.versionRestart.onExited(0);
  check("successful versionRestart clears lastError (B-07)", h4.root.lastError === "");

  // F2: timed snooze expiry in state.json automatically unpauses UI
  const h5 = makeServiceHarness();
  const tNow = Date.now() / 1000;
  h5.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                         checked_at: tNow - 60, paused: true, paused_remaining_s: 60 }));
  check("daemon-published snooze marks UI paused", h5.root.pausedByUser === true && h5.root.daemonUp === false);
  h5.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                         checked_at: tNow, paused: false, paused_remaining_s: null }));
  check("expired daemon snooze automatically restores daemonUp=true (F2)",
    h5.root.pausedByUser === false && h5.root.snoozed === false && h5.root.daemonUp === true);

  // Adversarial Round-1 regressions (Attacks A, B, C1, C2, D + live snooze + object coercion)
  const hA = makeServiceHarness();
  hA.root.startDaemon();
  hA.daemonCtlProc.running = false; hA.daemonCtlProc.onExited(0);
  hA.daemonCtlProc.running = false; hA.daemonCtlProc.onExited(1); // systemctl start failed with stoppedAt===0
  hA.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40, checked_at: tNow - 30 }));
  check("Attack A: failed start with stoppedAt===0 rejects 30s-old snapshot",
    hA.root.startFailed === true && hA.root.daemonUp === false);
  const realDateNow = Date.now;
  try {
    const recoveredSec = (hA.root.failedMinHeartbeat || tNow) + 2;
    Date.now = () => recoveredSec * 1000;
    hA.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40, checked_at: recoveredSec }));
    check("external start with fresh checked_at > failedMinHeartbeat clears startFailed",
      hA.root.startFailed === false && hA.root.daemonUp === true);
  } finally {
    Date.now = realDateNow;
  }

  const hB = makeServiceHarness();
  hB.root.stopDaemon();
  const afterStop = hB.root.stoppedAt + 0.05;
  hB.daemonCtlProc.running = false; hB.daemonCtlProc.onExited(0);
  hB.root.startDaemon();
  hB.daemonCtlProc.running = false; hB.daemonCtlProc.onExited(0);
  hB.daemonCtlProc.running = false; hB.daemonCtlProc.onExited(1);
  hB.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40, checked_at: afterStop }));
  check("Attack B: failed start rejects snapshot stamped before start failure",
    hB.root.startFailed === true && hB.root.daemonUp === false);

  const hFb = makeServiceHarness();
  hFb.root.snoozeDaemon(30);
  hFb.daemonCtlProc.running = false; hFb.daemonCtlProc.onExited(2); // pre-v1.2 helper without --pause
  check("pre-v1.2 timed pause refuses indefinite fallback",
    !hFb.root.daemonCtlBusy && hFb.daemonCtlProc.spawns === 1
    && /Could not pause/.test(hFb.root.lastError));
  const hLegacyPause = makeServiceHarness();
  hLegacyPause.root.pauseDaemon();
  hLegacyPause.daemonCtlProc.running = false; hLegacyPause.daemonCtlProc.onExited(2);
  check("pre-v1.2 explicitly indefinite pause retains compatibility fallback",
    hLegacyPause.root.ctlStep === "pause-fallback-flag");

  const hC = makeServiceHarness();
  const t0 = tNow - 20;
  hC.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                         checked_at: t0, paused: true, paused_remaining_s: 1500 }));
  hC.root.resumeDaemon();
  hC.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                         checked_at: t0, paused: true, paused_remaining_s: 1500 }));
  check("Attack C1: in-flight pre-resume snapshot does not resurrect snoozed",
    hC.root.snoozed === false && hC.root.pausedByUser === false);
  hC.daemonCtlProc.running = false; hC.daemonCtlProc.onExited(0);
  hC.daemonCtlProc.running = false; hC.daemonCtlProc.onExited(0);
  hC.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                         checked_at: t0, paused: false, paused_remaining_s: null }));
  check("Attack C2: post-resume snapshot with preserved checked_at restores daemonUp=true",
    hC.root.snoozed === false && hC.root.daemonUp === true);

  const hD = makeServiceHarness();
  hD.root.pauseKnown = false;
  hD.pauseRead.running = true;
  hD.root.pauseDaemon();
  hD.pauseRead.running = false; hD.pauseRead.onExited(1);
  check("Attack D: late pauseRead exit does not overwrite active pause or start timer",
    hD.root.pausedByUser === true && hD.root.snoozed === true && hD.startDaemonTimer.restarted === 0);

  // Lifecycle boundary: don't mutate a modern install on an ordinary CLI error.
  const hModern = makeServiceHarness();
  hModern.root.snoozeDaemon(30);
  hModern.daemonCtlProc.running = false; hModern.daemonCtlProc.onExited(1);
  check("failed modern timed snooze cannot silently stop the daemon indefinitely",
    !hModern.root.daemonCtlBusy && hModern.daemonCtlProc.spawns === 1
    && /Could not pause/.test(hModern.root.lastError));
  const hResumeErr = makeServiceHarness();
  hResumeErr.root.resumeDaemon();
  hResumeErr.daemonCtlProc.running = false; hResumeErr.daemonCtlProc.onExited(1);
  check("failed modern resume never removes the pause marker as a fallback",
    !hResumeErr.root.daemonCtlBusy && hResumeErr.daemonCtlProc.spawns === 1
    && /Could not resume/.test(hResumeErr.root.lastError));

  // A stale older-version snapshot may arrive before the startup pause probe.
  const hStartup = makeServiceHarness();
  hStartup.root.pauseKnown = false;
  hStartup.pauseRead.running = true;
  hStartup.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
  hStartup.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 45,
                                              checked_at: Date.now() / 1000, version: "1.1.0" }));
  check("version update waits until startup pause probe completes",
    hStartup.versionRestart.spawns === 0);
  hStartup.pauseRead.running = false; hStartup.pauseRead.onExited(0);
  check("a detected user pause prevents automatic version restart",
    hStartup.root.pausedByUser && hStartup.versionRestart.spawns === 0);

  // The marker wins over a stale report which is repeatedly read at startup.
  const hStaleMarker = makeServiceHarness();
  hStaleMarker.root.pauseKnown = false;
  hStaleMarker.pauseRead.running = true;
  hStaleMarker.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
  const oldPausedFalse = JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                          checked_at: Date.now() / 1000, version: "1.1.0", paused: false });
  hStaleMarker.root.applySnapshot(oldPausedFalse);
  hStaleMarker.pauseRead.running = false; hStaleMarker.pauseRead.onExited(0);
  hStaleMarker.root.applySnapshot(oldPausedFalse);
  check("old unpaused snapshot cannot override a newly read startup pause marker",
    hStaleMarker.root.pausedByUser && hStaleMarker.versionRestart.spawns === 0);
  const hMarkerFirst = makeServiceHarness();
  hMarkerFirst.root.pauseKnown = false;
  hMarkerFirst.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
  hMarkerFirst.pauseRead.onExited(0);
  hMarkerFirst.root.applySnapshot(oldPausedFalse);
  check("marker-first startup also ignores stale unpaused snapshot",
    hMarkerFirst.root.pausedByUser && hMarkerFirst.versionRestart.spawns === 0);
  const savedDateNow = Date.now;
  try {
    const freshNow = Date.now() / 1000 + 2;
    Date.now = () => freshNow * 1000;
    hStaleMarker.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                                    checked_at: freshNow, version: "1.1.0", paused: false }));
    check("new authoritative heartbeat after a startup marker clears expired pause",
      !hStaleMarker.root.pausedByUser && hStaleMarker.versionRestart.spawns === 1);
  } finally { Date.now = savedDateNow; }

  // Waiting for a future timestamp to become current is not fresh evidence:
  // the same frame must not clear a marker after a clock step or skew.
  const replayDateNow = Date.now;
  try {
    const t = Date.now() / 1000;
    Date.now = () => t * 1000;
    const futureFrame = JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                         checked_at: t + 2, version: "1.1.0", paused: false });
    const hBeforeMarker = makeServiceHarness();
    hBeforeMarker.root.pauseKnown = false;
    hBeforeMarker.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
    hBeforeMarker.root.applySnapshot(futureFrame);
    hBeforeMarker.pauseRead.onExited(0);
    Date.now = () => (t + 2) * 1000;
    hBeforeMarker.root.applySnapshot(futureFrame);
    check("same future frame observed before marker never becomes fresh by waiting",
      hBeforeMarker.root.pausedByUser && hBeforeMarker.versionRestart.spawns === 0);
    Date.now = () => t * 1000;
    const hAfterMarker = makeServiceHarness();
    hAfterMarker.root.pauseKnown = false;
    hAfterMarker.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
    hAfterMarker.pauseRead.onExited(0);
    hAfterMarker.root.applySnapshot(futureFrame);
    Date.now = () => (t + 2) * 1000;
    hAfterMarker.root.applySnapshot(futureFrame);
    check("same future frame observed after marker also cannot authorize restart",
      hAfterMarker.root.pausedByUser && hAfterMarker.versionRestart.spawns === 0);
    Date.now = () => (t + 3) * 1000;
    hAfterMarker.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 40,
                                                    checked_at: t + 3, version: "1.1.0", paused: false }));
    check("a distinct newer heartbeat still clears marker after earlier future replay",
      !hAfterMarker.root.pausedByUser && hAfterMarker.versionRestart.spawns === 1);
  } finally { Date.now = replayDateNow; }

  const hCtlRace = makeServiceHarness();
  hCtlRace.root.resumeDaemon();
  hCtlRace.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
  hCtlRace.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 45,
                                              checked_at: Date.now() / 1000, version: "1.1.0" }));
  check("version update cannot start a second systemctl operation during resume",
    hCtlRace.versionRestart.spawns === 0 && hCtlRace.root.daemonCtlBusy);

  const hVersionFirst = makeServiceHarness();
  hVersionFirst.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
  hVersionFirst.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 45,
                                                   checked_at: Date.now() / 1000, version: "1.1.0" }));
  hVersionFirst.root.pauseDaemon();
  check("pause during version restart queues instead of racing systemctl",
    hVersionFirst.versionRestart.running && hVersionFirst.root.queuedCtl !== null
    && hVersionFirst.daemonCtlProc.spawns === 0);
  hVersionFirst.versionRestart.running = false; hVersionFirst.versionRestart.onExited(0);
  check("version restart drains queued user pause before proceeding",
    hVersionFirst.root.queuedCtl === null && hVersionFirst.root.ctlStep === "pause-cli"
    && hVersionFirst.daemonCtlProc.spawns === 1);

  const hMalformedVersion = makeServiceHarness();
  hMalformedVersion.root.applyManifest(JSON.stringify({ version: { x: null } }));
  check("malformed manifest cannot be coerced to a version", hMalformedVersion.root.diskVersion === "");
  hMalformedVersion.root.applyManifest(JSON.stringify({ version: "1.2.0" }));
  hMalformedVersion.root.applySnapshot(JSON.stringify({ state: "ok", mem_total: 8e9, free_percent: 45,
                                                       checked_at: Date.now() / 1000, version: { x: null } }));
  check("malformed snapshot version never restarts a daemon", hMalformedVersion.versionRestart.spawns === 0);

  const psSubSec = M.parsePauseState({ paused: true, paused_until: 1700000000.4,
                                       paused_remaining_s: 0, checked_at: 1700000000.1 });
  check("sub-second expiring snooze says 'Snoozed · resuming soon' instead of indefinite",
    psSubSec.paused === true && psSubSec.label === "Snoozed · resuming soon", psSubSec.label);
  const psLive = M.parsePauseState({ paused: true, paused_until: 1700000035,
                                     paused_remaining_s: 60, checked_at: 1699999975 }, 1700000000);
  check("parsePauseState computes live countdown from paused_until and nowSeconds",
    psLive.remaining === 35 && psLive.label === "Snoozed · resumes in 35s", psLive.label);
  check("array/object values in numeric fields coerce to 0, not single-element number",
    M.reclaimableGroups({ groups: [{ name: "arr.scope", anon: [500 * MB], reclaimable: [200 * MB], protected: false }] }).length === 0);

  // G1: sessionImpactRow tolerates slight liveNow lag behind last_relief_ts
  const lagImpact = M.sessionImpactRow({
    session_stats: {
      actions: 1,
      bytes_freed: 411 * MB,
      last_relief_ts: 1003,
      last_relief_bytes: 411 * MB,
      last_relief_label: "firefox"
    }
  }, 1000);
  check("sessionImpactRow keeps 'reclaimed 1s ago' when liveNow lags last_relief_ts by 3s (G1)",
    lagImpact && /411 MB reclaimed 1s ago/.test(lagImpact.text) && !/firefox/.test(lagImpact.text),
    lagImpact ? lagImpact.text : "null");
}

console.log(failures === 0 ? "\nALL PASS" : `\n${failures} FAILURES`);
process.exit(failures === 0 ? 0 : 1);
