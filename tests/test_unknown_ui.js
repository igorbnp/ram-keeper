// The `unknown` state must never render as "Healthy" — an unreadable signal
// claiming all-clear is worse than no signal.
const fs = require("fs");
const path = require("path");
// Resolve from this file's own location so the suite runs from a fresh clone.
const PLUGIN = path.join(__dirname, "..");
const M_PATH = path.join(PLUGIN, "qml", "Model.js");
const PANEL_PATH = path.join(PLUGIN, "qml", "Panel.qml");

const M = require(M_PATH);
let fail = 0;
const check = (n, ok, d) => { if (!ok) { fail++; console.log(`  FAIL ${n} — ${d||""}`); }
                             else console.log(`  ok   ${n}`); };

check("unknown is NOT 'Healthy'", M.stateLabel("unknown") !== "Healthy",
      `got "${M.stateLabel("unknown")}"`);
check("unknown reads as a problem", /no reading/i.test(M.stateLabel("unknown")),
      M.stateLabel("unknown"));
check("isUnknown('unknown')", M.isUnknown("unknown") === true);
check("isUnknown('ok') is false", M.isUnknown("ok") === false);
check("unknown counts as a warning", M.isWarning("unknown") === true);
check("unknown glyph differs from ok", M.stateGlyph("unknown") !== M.stateGlyph("ok"));
check("unknown glyph differs from critical",
      M.stateGlyph("unknown") !== M.stateGlyph("critical"));

// With an unknown snapshot the numbers are zero, so every section must be empty
// rather than showing a misleading empty bar.
const unknownSnap = { mem_total: 0, mem_available: 0, free_percent: 0,
                      cached: 0, groups: [], zram: { devices: [] }, psi: {} };
check("no memory bars for unknown", M.memoryPercentages(unknownSnap).length === 0);
check("no legend for unknown", M.memorySegments(unknownSnap).length === 0);
check("no swap rows for unknown", M.swapRows(unknownSnap).length === 0);
check("no victims for unknown", M.reclaimableGroups(unknownSnap).length === 0);

const missingReading = { state: "unknown", memory_reading_valid: false, mem_total: null,
                         mem_available: null, free_percent: null, groups: [], psi: {} };
check("parse keeps a fresh unknown-reading snapshot", M.parseSnapshot(JSON.stringify(missingReading)) !== null);
check("unavailable PSI is not reported as zero", M.psiLabel(M.psiRow({available: false})) === "Unavailable");
check("unknown reading has no free percentage", M.freePercentLabel(missingReading) === "--%");
const staleForecast = { urgency: "imminent", will_cross: true, horizon_seconds: 60,
                        rate_bytes_per_sec: -1000000, confidence: 1, samples: 5 };
check("unknown snapshot suppresses stale forecast",
      typeof M.forecastForSnapshot === "function"
        && M.forecastForSnapshot({ state: "unknown", memory_reading_valid: false,
                                   forecast: staleForecast }) === null);
check("valid snapshot retains its forecast",
      typeof M.forecastForSnapshot === "function"
        && M.forecastForSnapshot({ state: "ok", memory_reading_valid: true,
                                   forecast: staleForecast }).urgency === "imminent");

// D-20: watchLine, barLabel, barTooltip, heroMeta, and trendArrow must never
// report healthy/watching or show stale trends when the sensor is unreadable.
const unknownWatch = M.watchLine(missingReading, true);
check("unknown watchLine does not claim nothing is needed",
      unknownWatch.indexOf("nothing needed") < 0
        && unknownWatch.indexOf("Watching automatically") < 0
        && /unavailable/i.test(unknownWatch),
      unknownWatch);
check("unknown barLabel is '--'", M.barLabel(missingReading) === "--", M.barLabel(missingReading));
check("unknown barTooltip says unavailable",
      /unavailable/i.test(M.barTooltip(missingReading)), M.barTooltip(missingReading));
check("unknown heroMeta explains unreadable memory",
      /could not read memory/i.test(M.heroMeta(missingReading)), M.heroMeta(missingReading));
check("unknown trendArrow is empty even with stale forecast",
      M.trendArrow({ state: "unknown", memory_reading_valid: false, forecast: staleForecast }) === "");

// D-20: Panel.qml must hide swap legend, noise-floor notice, and NEVER RECLAIMED
// header when state === "unknown" even if zram.devices / groups are populated.
const panelSrc = fs.readFileSync(PANEL_PATH, "utf8");
function blockAround(needle) {
  const idx = panelSrc.indexOf(needle);
  if (idx < 0) return "";
  const start = panelSrc.lastIndexOf("{", idx);
  return panelSrc.slice(start, idx + needle.length + 120);
}
check("Panel swap legend guarded against unknown state",
      /!Model\.isUnknown\(root\.state\)/.test(blockAround("Swap on zram stays in RAM")));
check("Panel noise-floor notice guarded against unknown state",
      /!Model\.isUnknown\(root\.state\)/.test(blockAround("Nothing above the noise floor")));
check("Panel NEVER RECLAIMED header guarded against unknown state",
      /!Model\.isUnknown\(root\.state\)/.test(blockAround('text: "NEVER RECLAIMED"')));

const missingBreakdown = { state: "ok", memory_reading_valid: true,
                           memory_breakdown_valid: false, mem_total: 1000,
                           mem_available: 300, mem_used: 700,
                           cached: null, anon_and_kernel: null, groups: [] };
check("no bar for unavailable memory breakdown", M.memoryPercentages(missingBreakdown).length === 0);
check("no legend for unavailable memory breakdown", M.memorySegments(missingBreakdown).length === 0);

const staleUnknownNumbers = { state: "unknown", memory_reading_valid: false,
                              mem_total: 8e9, mem_used: 4e9, cached: 2e9 };
check("no bar when state is unknown even with stale non-zero mem_total",
      M.memoryPercentages(staleUnknownNumbers).length === 0);
check("no legend when state is unknown even with stale non-zero mem_total",
      M.memorySegments(staleUnknownNumbers).length === 0);

// A healthy snapshot must still work (regression guard: the guard above must
// not have broken the normal case).
const healthy = { anon_reclaim_budget_bytes: 512 * 1024 * 1024, mem_total: 8026562560, mem_available: 3000000000,
                  mem_used: 5000000000, anon_and_kernel: 1200000000,
                  cached: 3800000000, free_percent: 37,
                  groups: [{ name: "app-x.scope", label: "x", current: 500*1048576,
                             anon: 400*1048576, reclaimable: 50*1048576,
                             swap: 0, swapable: true, protected: false }],
                  zram: { devices: [{ name: "/dev/zram0", used: 1e9, size: 7e9, ram_backed: true }] },
                  psi: { some_avg60: 0, full_avg60: 0 }, forecast: {} };
check("healthy still shows bars", M.memoryPercentages(healthy).length === 3,
      String(M.memoryPercentages(healthy).length));
check("healthy still shows victims", M.reclaimableGroups(healthy).length === 1);

console.log(fail === 0 ? "\nALL PASS" : `\n${fail} FAILURES`);
process.exit(fail ? 1 : 0);
