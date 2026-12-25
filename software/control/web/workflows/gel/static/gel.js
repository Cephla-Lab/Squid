// Cells on gel: asks Squid for the state of the workflow once a second, and draws it.
"use strict";

const TOKEN = (document.querySelector('meta[name="squid-token"]') || {}).content || "";
const $ = (id) => document.getElementById(id);
const fmt = (v, digits = 1) => (v === null || v === undefined ? "–" : Number(v).toFixed(digits));
const count = (n) => Number(n).toLocaleString("en-US");

// One hue, light to dark (the sequential ramp of the chart palette). On a dark page the low end is the dark one,
// so that "near the coverslip" recedes into the surface either way.
const RAMP = ["#cce3fd", "#b6d5f8", "#9dc8f7", "#84b9f3", "#6aabf1", "#519ced", "#338ced", "#257de0", "#2370cd",
  "#1b64be", "#1757ac", "#0f4a96", "#0e3d7e"];

const view = {
  rows: [],          // every row of the record on show
  recordId: "",
  opened: "",        // the earlier acquisition this page opened (its id); "": the latest one. This page's alone
  wasRunning: false,
  plan: null,        // {version, regions: {name: [[x, y], ...]}, survey: {name: [fov, ...]}, plate, fov_mm}
  plate: null,       // the plan's plate, when what is on show lies on it
  planVersion: "",
  places: new Map(), // "region|x|y" -> {region, x, y, survey, run, between}
  surface: null,     // {regions: {name: [height or null per FOV]}}: the height at every FOV, read off the surface
  surfaceKey: "",    // through the FOVs found; and what it was asked for
  surfaceAt: 0,
  contours: false,   // draw its contour lines
  looks: new Map(),  // "region|fov" -> {region, fov, h, ch, v}: pictures taken of FOVs that were not visited
  grab: true,        // take one when such a FOV is clicked
  selected: null,
  region: "",        // "" = all
  state: null,
  tiles: [],         // what the map drew last: [{place, px, py, size}]
  wells: [],         // and the wells with FOVs: [{name, px, py, r}]
  editing: false,
};

function css(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
function darkPage() {
  return getComputedStyle(document.documentElement).colorScheme.includes("dark");
}
function rampColor(t) {
  const steps = darkPage() ? [...RAMP].reverse() : RAMP;
  const i = Math.max(0, Math.min(steps.length - 1, Math.round(t * (steps.length - 1))));
  return steps[i];
}

// ---------------------------------------------------------------------------------------------- Squid

async function ask(name) {
  const response = await fetch(`api/${name}`, { cache: "no-store" });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || response.statusText);
  return body;
}
async function command(name, body = {}) {
  const response = await fetch(`api/${name}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Squid-Token": TOKEN },
    body: JSON.stringify(body),
  });
  const answer = await response.json();
  if (!response.ok) throw new Error(answer.error || response.statusText);
  return answer;
}

// Squid opens this page from its acquisition tab, and not a second time while one is open: the page says it
// is there with every poll, and that it is going when it is closed.
const PAGE_ID = Math.random().toString(36).slice(2) + Date.now().toString(36);
window.addEventListener("pagehide", () => {
  fetch("api/closed", {
    method: "POST",
    keepalive: true,
    headers: { "Content-Type": "application/json", "X-Squid-Token": TOKEN },
    body: JSON.stringify({ page: PAGE_ID }),
  }).catch(() => {});
});

let pollTimer = null;
async function poll() {
  clearTimeout(pollTimer);
  try {
    const state = await ask(`state?rows=${view.rows.length}&record=${encodeURIComponent(view.recordId)}&page=${PAGE_ID}&show=${view.opened}`);
    // Squid no longer keeps the acquisition this page opened: it has answered with the latest one.
    if (view.opened && state.shown.id !== view.opened) view.opened = "";
    if (state.shown.id !== view.recordId || state.shown.from === 0) {
      view.rows = [];
      if (state.shown.id !== view.recordId) view.selected = null;
      view.recordId = state.shown.id;
    }
    view.rows.push(...state.rows);
    if (state.plan.version !== view.planVersion) {
      view.plan = await ask("plan");
      view.planVersion = view.plan.version;
    }
    // The surface through the FOVs found, for the tint of the FOVs not yet visited and for the contour lines:
    // asked for again when the record or the plan changed, at most every 3 s while an acquisition adds to it.
    const surfaceKey = [state.shown.id, state.shown.n_rows, state.map.length, state.plan.version, state.params.survey_spacing_mm].join(":");
    if (surfaceKey !== view.surfaceKey && (!state.acquisition.running || Date.now() - view.surfaceAt > 3000)) {
      view.surface = state.shown.n_rows || state.map.length ? await ask(`surface?show=${view.opened}`) : null;
      view.surfaceKey = surfaceKey;
      view.surfaceAt = Date.now();
    }
    view.state = state;
    // An acquisition has started, from here or from Squid: show it, from the next answer on.
    const started = state.acquisition.running && !view.wasRunning && view.opened;
    view.wasRunning = state.acquisition.running;
    if (started) {
      view.opened = "";
      pollTimer = setTimeout(poll, 0);
      return;
    }
    view.looks = new Map(state.look.looks.map((look) => [`${look.region}|${look.fov}`, look]));
    rebuildPlaces();
    render();
  } catch (error) {
    $("status").textContent = `Squid does not answer (${error.message}). Is it still running?`;
    $("status").classList.remove("running");
  }
  const running = view.state && view.state.acquisition.running;
  pollTimer = setTimeout(poll, running ? 1000 : 2500);
}

// ---------------------------------------------------------------------------------------------- the places

function key(region, x, y) {
  return `${region}|${x.toFixed(3)}|${y.toFixed(3)}`;
}
function rebuildPlaces() {
  const places = new Map();
  if (view.plan) {
    for (const [region, points] of Object.entries(view.plan.regions)) {
      const inSurvey = new Set((view.plan.survey || {})[region] || []);
      const between = (view.surface && view.surface.regions[region]) || [];
      points.forEach(([x, y], fov) => {
        places.set(key(region, x, y), {
          region, x, y, fov, survey: null, run: null, planned: inSurvey.has(fov), between: between[fov] ?? null,
        });
      });
    }
    // An earlier acquisition of another sample or other wells is shown by itself, without today's plan.
    const known = view.rows.filter((row) => places.has(key(row.region, row.x, row.y))).length;
    if (view.rows.length && known < 0.9 * view.rows.length) places.clear();
  }
  for (const row of [...view.state.map, ...view.rows]) {
    const k = key(row.region, row.x, row.y);
    let place = places.get(k);
    if (!place) {
      place = { region: row.region, x: row.x, y: row.y, survey: null, run: null };
      places.set(k, place);
    }
    if (row.phase === "survey") place.survey = row;
    else place.run = row; // the latest time point wins
  }
  // A FOV that was visited says its own height, also in an earlier acquisition shown without today's plan, and
  // before the surface is asked for again.
  for (const place of places.values()) {
    const row = place.run || place.survey;
    if (row) place.between = row.outcome === "found" && row.ref_ok ? row.h : null;
    else if (place.between === undefined) place.between = null;
  }
  view.places = places;
  // The plate is drawn when what is on show lies in its wells: not under an acquisition of another plate.
  const plate = view.plan && view.plan.plate;
  let onPlate = 0;
  if (plate) {
    for (const place of places.values()) {
      const well = plate.wells[place.region];
      if (well && Math.hypot(place.x - well[0], place.y - well[1]) <= plate.well_size_mm) onPlate++;
    }
  }
  view.plate = plate && places.size && onPlate >= 0.9 * places.size ? plate : null;
  selectFromAddress();
  if (view.selected) view.selected = places.get(key(view.selected.region, view.selected.x, view.selected.y)) || null;
}
const rowOf = (place) => place.run || place.survey;

// "#A1:412" in the address selects FOV 412 of region A1, and "#A1" enlarges A1, so either can be pointed at
// with a link.
let addressTaken = null;
function selectFromAddress() {
  const hash = decodeURIComponent(location.hash.slice(1));
  if (!hash || hash === addressTaken) return;
  if (!hash.includes(":")) { // "#C4": that well, enlarged
    if ([...view.places.values()].some((place) => place.region === hash)) {
      view.region = hash;
      addressTaken = hash;
    }
    return;
  }
  const cut = hash.lastIndexOf(":");
  const region = hash.slice(0, cut), fov = Number(hash.slice(cut + 1));
  for (const place of view.places.values()) {
    const row = rowOf(place);
    if (place.region === region && (row ? row.fov : place.fov) === fov) { // also a FOV that was not visited
      view.selected = place;
      addressTaken = hash;
      return;
    }
  }
}
window.addEventListener("hashchange", () => { addressTaken = null; if (view.state) { selectFromAddress(); render(); } });

// ---------------------------------------------------------------------------------------------- drawing

function render() {
  renderStatus();
  renderSteps();
  renderMap();
  renderWatch();
  renderFov();
}

function duration(seconds) {
  if (!isFinite(seconds) || seconds < 0) return "";
  if (seconds < 90) return `${Math.round(seconds)} s`;
  const minutes = Math.round(seconds / 60);
  return minutes < 90 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function renderStatus() {
  const { acquisition, plan, health } = view.state;
  const status = $("status");
  status.classList.toggle("running", acquisition.running);
  $("stop").hidden = !acquisition.running;
  if (!acquisition.running) {
    const ended = { survey: "The survey is finished.", image: "The acquisition is finished." }[acquisition.last_finished];
    status.textContent = ended || (acquisition.last_finished ? "The acquisition ended." : "Ready.");
    return;
  }
  const run = view.rows.filter((r) => r.phase === "run");
  const survey = view.rows.filter((r) => r.phase === "survey");
  if (acquisition.mode === "survey" || (run.length === 0 && survey.length > 0)) {
    status.textContent = `Surveying: ${count(survey.length)} of about ${count(plan.n_survey)} FOVs.`;
  } else if (run.length > 0) {
    const total = plan.n_fovs * Math.max(1, (view.state.setup.nt || 1));
    let left = "";
    if (run.length > 5) {
      const perFov = (run[run.length - 1].time - run[0].time) / (run.length - 1);
      left = `, about ${duration(perFov * (total - run.length))} left`;
    }
    const well = Object.keys(plan.regions).length > 1 ? ` ${run[run.length - 1].region}` : "";
    status.textContent = `Imaging${well}: FOV ${count(run.length)} of ${count(total)}${left}.`;
  } else {
    status.textContent = health.n_survey || health.n_run ? "Running." : "Starting.";
  }
}

// The channels the cells can be found in: the first of the acquisition unless one is named, which may be a
// channel that is not imaged.
function fillChannels(select, setup, params) {
  const names = [...new Set([...(setup.channels_available || setup.channels), ...(params.channel ? [params.channel] : [])])];
  // The list of channels above the picker says which one the first is.
  const options = [["", "The first channel"], ...names.map((name) => [name, name])];
  const key = JSON.stringify(options);
  if (select.dataset.key === key) return;
  select.dataset.key = key;
  select.replaceChildren(...options.map(([value, text]) => new Option(text, value)));
}

// What the survey will do, and which setting to change when it leaves wells out or thins them.
function surveyText(plan, params) {
  if (!plan.n_fovs) return "Finds the cells at a few FOVs spread over the sample. Nothing is imaged.";
  if (params.survey_spacing_mm <= 0) return "No survey: every FOV starts from the FOVs imaged before it.";
  const nRegions = Object.keys(plan.regions).length;
  const [fewest, most] = plan.survey_per_region;
  const each = fewest === most ? (most === 1 ? "one" : count(most)) : `${count(fewest)} to ${count(most)}`;
  let where = `at ${count(plan.n_survey)} of the ${count(plan.n_fovs)} FOVs`;
  if (nRegions > 1 && plan.n_survey_regions === nRegions) {
    where += `, ${each} in every ${regionWord(false)}`;
  } else if (nRegions > 1) {
    where += `, ${each} in ${count(plan.n_survey_regions)} of the ${count(nRegions)} ${regionWord(true)}`;
    where += `: ${regionWord(true)} closer together than ${params.survey_spacing_mm} mm share one. Lower the spacing to look into more`;
  }
  const limited = plan.n_survey_limited
    ? ` The limit of ${count(params.survey_max_per_region)} in a ${regionWord(false)} spreads them further apart than ${params.survey_spacing_mm} mm.`
    : "";
  return `Finds the cells ${where}.${limited} The whole search range is searched there, and nothing is imaged.`;
}

function renderSteps() {
  const { setup, params, acquisition, plan, shown } = view.state;
  const searchChannel = params.channel || setup.channels[0];
  const facts = [
    ["Objective", setup.objective || "–"],
    ["Channels", setup.channels.length ? setup.channels.map((c) => (c === searchChannel ? `${c} (finds the cells)` : c)).join(", ") : "none selected"],
    ...(params.channel && !setup.channels.includes(params.channel) ? [["Cells found in", `${params.channel} (not imaged)`]] : []),
    ["FOVs", `${count(plan.n_fovs)} in ${count(Object.keys(plan.regions).length)} ${regionWord(Object.keys(plan.regions).length !== 1)}`],
    ["Z-stack", stackText(setup.stack)],
    ["Laser AF", setup.laser_af ? "on" : "off"],
    ["Save to", setup.save_to || "not chosen"],
  ];
  $("setup").replaceChildren(...facts.flatMap(([name, value]) => {
    const dt = document.createElement("dt"); dt.textContent = name;
    const dd = document.createElement("dd"); dd.textContent = value;
    return [dt, dd];
  }));
  $("setup-owner").textContent = `Squid's ${setup.tab || "acquisition"} tab defines what is imaged and where it is saved. Change it there.`;
  $("heights-text").textContent = setup.laser_af
    ? "Heights are above the plane laser AF puts z on: the top of the coverslip, when its reference was set there."
    : "Heights are above where z is at each FOV: laser AF is off.";
  $("problems").replaceChildren(
    ...setup.problems.map((text) => notice("problem", text)),
    ...setup.notes.map((text) => notice("note", text)),
  );

  $("per-region").textContent = `per ${regionWord(false)}`;
  if (!view.editing) {
    fillChannels($("params").elements.channel, setup, params);
    for (const input of $("params").elements) if (input.name) input.value = params[input.name];
  }
  $("survey-text").textContent = surveyText(plan, params);

  const blocked = acquisition.running || setup.problems.length > 0;
  const haveMap = (shown.n_found || 0) > 0;
  $("survey").disabled = blocked || params.survey_spacing_mm <= 0;
  $("image-map").disabled = blocked || !haveMap;
  $("image-all").disabled = blocked;
  for (const input of $("params").elements) input.disabled = acquisition.running;
  $("image-map").textContent = haveMap ? `Image from the heights on the map (${count(shown.n_found)})` : "Image from the heights on the map";

  const ready = setup.problems.length === 0;
  const hasRun = view.rows.some((r) => r.phase === "run");
  $("step-setup").className = ready ? "done" : "now";
  // Until the setup in Squid is ready there is nothing to do in the steps after it: they are out of sight,
  // so that what is missing is the one thing on show. Not during an acquisition, which is past the setup.
  const setupOnly = !ready && !acquisition.running;
  $("step-survey").hidden = setupOnly;
  $("step-image").hidden = setupOnly;
  $("then").hidden = !setupOnly;
  $("step-setup").parentElement.classList.toggle("setup-only", setupOnly);
  $("step-survey").className = !ready ? "" : haveMap ? "done" : "now";
  $("step-image").className = !ready || !haveMap ? "" : hasRun && !acquisition.running ? "done" : "now";

  $("follow").hidden = !view.opened;
}

// What the regions are called: the wells of a plate, or regions.
function regionWord(plural) {
  const word = view.plate || (view.plan && view.plan.plate) ? "well" : "region";
  return plural ? `${word}s` : word;
}

function stackText(stack) {
  if (!stack || stack.nz <= 1) return "one plane, where the cells are sharpest";
  const planes = `${stack.nz} planes ${fmt(stack.dz_um, stack.dz_um % 1 ? 2 : 0)} µm apart`;
  return stack.from === "center"
    ? `${planes}, centred on the cells (${fmt(stack.low_um)} to +${fmt(stack.high_um)} µm)`
    : `${planes}, from the cells up (0 to +${fmt(stack.high_um)} µm)`;
}
// The z-stack of the acquisition on show: its own once it has written it, else the one set up in Squid.
function stackShown() {
  const { shown, setup } = view.state;
  return shown.stack || (!shown.folder || shown.live ? setup.stack : null);
}

function notice(level, text) {
  const li = document.createElement("li");
  li.className = level;
  li.textContent = text;
  return li;
}

function heightDomain(places) {
  const heights = [];
  for (const place of places) {
    const row = rowOf(place);
    if (row && row.outcome === "found") heights.push(row.h);
  }
  if (!heights.length) return null;
  let low = Math.min(...heights), high = Math.max(...heights);
  if (high - low < 4) { low -= 2; high += 2; } // a flat sample is one colour, not noise stretched over the ramp
  return [Math.floor(low), Math.ceil(high)];
}

// Contour lines of the surface: a step that gives a handful of lines over the heights on show.
function contourStep(domain) {
  const span = domain[1] - domain[0];
  return [1, 2, 5, 10, 20, 50, 100].find((step) => span / step <= 8) || 200;
}

// The lines of equal height, every `step` um, through the heights of the FOVs (place.between: found, or read
// off the surface between the FOVs found). Each region by itself, on the grid its FOVs lie on: every square of
// four neighbouring FOVs is two triangles, and a line crosses a triangle straight.
function drawContours(g, places, PX, PY, step, color) {
  const regions = new Map();
  for (const place of places) {
    if (place.between == null) continue;
    if (!regions.has(place.region)) regions.set(place.region, []);
    regions.get(place.region).push(place);
  }
  const snap = (v) => Math.round(v * 100); // FOVs of one row agree to well within 10 um
  g.save();
  g.strokeStyle = color;
  g.globalAlpha = 0.7;
  g.lineWidth = 1;
  g.beginPath();
  for (const own of regions.values()) {
    const xs = [...new Set(own.map((p) => snap(p.x)))].sort((a, b) => a - b);
    const ys = [...new Set(own.map((p) => snap(p.y)))].sort((a, b) => a - b);
    if (xs.length < 2 || ys.length < 2) continue;
    const column = new Map(xs.map((x, i) => [x, i])), line = new Map(ys.map((y, j) => [y, j]));
    const grid = new Map();
    for (const p of own) grid.set(`${column.get(snap(p.x))},${line.get(snap(p.y))}`, [PX(p.x), PY(p.y), p.between]);
    const cross = (p, q, level) => { // where the line of this height crosses the side from p to q
      const t = (level - p[2]) / (q[2] - p[2]);
      return [p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])];
    };
    const triangle = (corners) => {
      const low = Math.min(corners[0][2], corners[1][2], corners[2][2]);
      const high = Math.max(corners[0][2], corners[1][2], corners[2][2]);
      // Heights come in tenths of a um: a line a hundredth above its height passes through no FOV, so that
      // every triangle is clearly crossed or clearly not, also on a flat stretch at exactly that height.
      for (let n = Math.floor((low - 0.01) / step) + 1; n * step + 0.01 < high; n++) {
        const level = n * step + 0.01;
        const ends = [];
        for (let k = 0; k < 3; k++) {
          const p = corners[k], q = corners[(k + 1) % 3];
          if ((p[2] < level) !== (q[2] < level)) ends.push(cross(p, q, level));
        }
        if (ends.length === 2) { g.moveTo(...ends[0]); g.lineTo(...ends[1]); }
      }
    };
    for (let i = 0; i + 1 < xs.length; i++) {
      for (let j = 0; j + 1 < ys.length; j++) {
        const a = grid.get(`${i},${j}`), b = grid.get(`${i + 1},${j}`), c = grid.get(`${i + 1},${j + 1}`), d = grid.get(`${i},${j + 1}`);
        if (a && b && c) triangle([a, b, c]); // a square with a corner missing still has one triangle
        if (a && c && d) triangle([a, c, d]);
      }
    }
  }
  g.stroke();
  g.restore();
}

function tileSize(places) {
  // The spacing of the FOVs: the nearest other FOV, taken from a few of them.
  const sample = places.slice(0, 400);
  const nearest = [];
  for (let i = 0; i < Math.min(40, sample.length); i++) {
    let best = Infinity;
    for (let j = 0; j < sample.length; j++) {
      if (i === j || sample[i].region !== sample[j].region) continue;
      const d = Math.hypot(sample[i].x - sample[j].x, sample[i].y - sample[j].y);
      if (d > 1e-6 && d < best) best = d;
    }
    if (isFinite(best)) nearest.push(best);
  }
  nearest.sort((a, b) => a - b);
  return nearest.length ? nearest[Math.floor(nearest.length / 2)] : null;
}

function renderMap() {
  const canvas = $("map");
  const wrap = $("map-wrap");
  const ratio = window.devicePixelRatio || 1;
  const width = wrap.clientWidth, height = wrap.clientHeight;
  if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
  }
  const g = canvas.getContext("2d");
  g.setTransform(ratio, 0, 0, ratio, 0, 0);
  g.clearRect(0, 0, width, height);

  const regions = [...new Set([...view.places.values()].map((p) => p.region))];
  const picker = $("region");
  const all = `All ${regionWord(true)}`;
  if (picker.options.length !== regions.length + 1 || picker.options[0].text !== all
      || [...picker.options].slice(1).some((o, i) => o.value !== regions[i])) {
    picker.replaceChildren(new Option(all, ""), ...regions.map((r) => new Option(r, r)));
    if (!regions.includes(view.region)) view.region = "";
  }
  picker.value = view.region;
  $("region-pick").hidden = regions.length < 2;
  $("region-hint").textContent = view.region
    ? `Double-click to see all ${regionWord(true)}`
    : `Double-click a ${regionWord(false)} to enlarge it`;

  const everywhere = [...view.places.values()];
  const places = everywhere.filter((p) => !view.region || p.region === view.region);
  const { shown } = view.state;
  $("shown").textContent = shown.folder ? shown.folder : "No acquisition yet: this is the plan set up in Squid.";
  $("csv").hidden = !shown.folder;
  $("csv").href = `api/csv?show=${view.opened}`;
  $("map-empty").hidden = places.length > 0;
  view.tiles = [];
  view.wells = [];
  if (!places.length) return;

  const plate = view.plate;
  const half = plate ? plate.well_size_mm / 2 : 0;
  // The width of a tile, in mm: the spacing of the FOVs; with one FOV to a well, the FOV itself.
  let spacing = tileSize(everywhere) || (view.plan && view.plan.fov_mm) || (plate ? 0.6 * plate.well_size_mm : 1.0);
  if (plate) spacing = Math.min(spacing, plate.well_size_mm);

  // What the map shows: one region, the whole plate, or everything there is.
  let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
  const hold = (x, y, r) => { x0 = Math.min(x0, x - r); x1 = Math.max(x1, x + r); y0 = Math.min(y0, y - r); y1 = Math.max(y1, y + r); };
  for (const p of places) hold(p.x, p.y, spacing);
  if (plate && view.region && plate.wells[view.region]) hold(...plate.wells[view.region], half * 1.08);
  if (plate && !view.region) for (const [x, y] of Object.values(plate.wells)) hold(x, y, half);
  const labels = plate && !view.region; // row letters down the left, column numbers along the top
  const padLeft = labels ? 24 : 6, padTop = labels ? 22 : 6, padOther = 6;
  const scale = Math.min((width - padLeft - padOther) / (x1 - x0), (height - padTop - padOther) / (y1 - y0));
  const left = padLeft + (width - padLeft - padOther - (x1 - x0) * scale) / 2;
  const top = padTop + (height - padTop - padOther - (y1 - y0) * scale) / 2;
  const PX = (x) => left + (x - x0) * scale, PY = (y) => top + (y - y0) * scale;
  const size = Math.max(3, spacing * scale - (spacing * scale > 8 ? 2 : 1)); // a gap of the surface between tiles

  const domain = heightDomain(everywhere); // of everything: a colour means the same height in every view
  $("ramp-low").textContent = domain ? domain[0] : "";
  $("ramp-high").textContent = domain ? domain[1] : "";
  $("ramp").parentElement.hidden = !domain; // no heights yet: no scale
  drawRamp();

  const line = css("--neutral-mark"), faint = css("--line"), critical = css("--critical"), warning = css("--warning");
  const surface = css("--surface"), text = css("--text"), quiet = css("--text-2");

  if (plate) {
    // Every well of the plate, the ones to image drawn stronger: where on the plate the acquisition is.
    const used = new Set(everywhere.map((p) => p.region));
    const wellSummary = new Map();
    for (const place of everywhere) {
      const row = rowOf(place);
      if (!row) continue;
      if (!wellSummary.has(place.region)) wellSummary.set(place.region, { heights: [], beyond: false });
      const seen = wellSummary.get(place.region);
      if (row.outcome === "found") seen.heights.push(row.h);
      else if (row.outcome !== "no_contrast") seen.beyond = true;
    }
    const r = Math.max(1.5, half * scale);
    for (const [name, [x, y]] of Object.entries(plate.wells)) {
      const cx = PX(x), cy = PY(y);
      if (cx < -r || cy < -r || cx > width + r || cy > height + r) continue;
      g.beginPath();
      if (plate.shape === "circle") g.arc(cx, cy, r, 0, 2 * Math.PI);
      else g.roundRect(cx - r, cy - r, 2 * r, 2 * r, Math.min(3, r / 3));
      // The well as a whole, readable from across the plate: washed with the height of its cells (the middle
      // one of its FOVs), outlined in red when any of its FOVs is beyond the search range.
      const seen = wellSummary.get(name);
      if (seen && seen.heights.length && domain) {
        seen.heights.sort((p, q) => p - q);
        g.globalAlpha = 0.4;
        g.fillStyle = rampColor((seen.heights[Math.floor(seen.heights.length / 2)] - domain[0]) / (domain[1] - domain[0]));
        g.fill();
        g.globalAlpha = 1;
      }
      g.strokeStyle = seen && seen.beyond ? critical : used.has(name) ? line : faint;
      g.lineWidth = seen && seen.beyond ? 2 : 1;
      g.stroke();
      if (used.has(name)) view.wells.push({ name, px: cx, py: cy, r });
    }
    if (labels) {
      g.fillStyle = quiet;
      g.font = "11px system-ui, sans-serif";
      g.textBaseline = "middle";
      const pitch = plate.cols > 1 ? Math.abs(PX(plate.wells.A2[0]) - PX(plate.wells.A1[0])) : 99;
      const every = Math.max(1, Math.ceil(16 / pitch)); // a label needs about 16 px
      const rowName = (name) => name.replace(/[0-9]+$/, "");
      g.textAlign = "center";
      for (let col = 1; col <= plate.cols; col += every) g.fillText(String(col), PX(plate.wells[`A${col}`][0]), top - 10);
      g.textAlign = "right";
      let row = 0;
      for (const [name, [, y]] of Object.entries(plate.wells)) {
        if (!/[A-Z]1$/.test(name)) continue;
        if (row++ % every === 0) g.fillText(rowName(name), left - 8, PY(y));
      }
    }
  } else if (regions.length > 1 && !view.region) {
    // No plate: each region under its name, where there is room for it.
    g.fillStyle = quiet;
    g.font = "11px system-ui, sans-serif";
    g.textAlign = "center";
    g.textBaseline = "alphabetic";
    for (const name of regions) {
      const own = places.filter((p) => p.region === name);
      const xs = own.map((p) => PX(p.x)), ys = own.map((p) => PY(p.y));
      const room = Math.max(...xs) - Math.min(...xs) + size;
      if (g.measureText(name).width <= room + 8) g.fillText(name, (Math.max(...xs) + Math.min(...xs)) / 2, Math.min(...ys) - size / 2 - 4);
    }
  }

  // A FOV not yet visited is tinted with the height of the surface through the FOVs found in its region
  // (place.between); where there is none, and the nearest survey FOV says the cells are beyond the range, red.
  const anchors = places.filter((p) => p.survey && !p.run && p.survey.outcome !== "no_contrast" && p.survey.outcome !== "found");
  const reach = 1.5 * (view.state.params.survey_spacing_mm || 0);
  const nearestAnchor = (place) => {
    let best = null, bestDistance = reach;
    for (const anchor of anchors) {
      if (anchor.region !== place.region) continue;
      const d = Math.hypot(anchor.x - place.x, anchor.y - place.y);
      if (d <= bestDistance) { best = anchor; bestDistance = d; }
    }
    return best;
  };
  const latest = view.state.acquisition.running && view.rows.length ? view.rows[view.rows.length - 1] : null;
  // Where the next survey will look, as the settings are now: on every FOV that is not one of the survey FOVs
  // on show, so that the marks follow the settings also after a survey. Not during an acquisition, which goes
  // by the settings it was started with.
  const showPlan = !view.state.acquisition.running;
  const planDot = (place, px, py, visited) => {
    if (!showPlan || !place.planned || place.survey) return;
    const dot = Math.max(2, Math.round(size / 3));
    if (visited) { // on a colour: a dot with an edge, to stand out on any of them
      g.fillStyle = surface;
      g.fillRect(px - dot / 2 - 1, py - dot / 2 - 1, dot + 2, dot + 2);
    }
    g.fillStyle = visited ? text : quiet;
    g.fillRect(px - dot / 2, py - dot / 2, dot, dot);
  };

  for (const place of places) {
    const px = PX(place.x), py = PY(place.y);
    const a = px - size / 2, b = py - size / 2;
    const row = rowOf(place);
    view.tiles.push({ place, px, py, size });
    if (!row) {
      const known = place.between != null && domain;
      if (known || nearestAnchor(place)) {
        g.globalAlpha = known ? 0.45 : 0.3;
        g.fillStyle = known ? rampColor((place.between - domain[0]) / (domain[1] - domain[0])) : critical;
        g.fillRect(a, b, size, size);
        g.globalAlpha = 1;
      } else {
        g.strokeStyle = line;
        g.lineWidth = 1;
        g.strokeRect(a + 0.5, b + 0.5, size - 1, size - 1);
      }
      planDot(place, px, py, false);
      continue;
    }
    if (row.outcome === "found") {
      const t = (row.h - domain[0]) / (domain[1] - domain[0]);
      g.fillStyle = rampColor(t);
      g.fillRect(a, b, size, size);
      if (size >= 40) { // room for the number itself
        g.fillStyle = (darkPage() ? t > 0.55 : t < 0.45) ? "#0b1f3a" : "#ffffff"; // dark on the light end of the ramp
        g.font = "12px system-ui, sans-serif";
        g.textAlign = "center";
        g.textBaseline = "middle";
        g.fillText(fmt(row.h), px, py + (place.survey ? size / 4 : 0));
      }
    } else if (row.outcome === "no_contrast") {
      g.fillStyle = line;
      g.fillRect(a, b, size, size);
      if (size >= 7) { // a slash: empty, also without colour
        g.strokeStyle = surface;
        g.lineWidth = 1.5;
        g.beginPath(); g.moveTo(a + 2, b + size - 2); g.lineTo(a + size - 2, b + 2); g.stroke();
      }
    } else {
      g.fillStyle = critical;
      g.fillRect(a, b, size, size);
      if (size >= 7) { // an arrow: which way the sample lies
        const up = row.outcome === "above_range";
        g.fillStyle = "#ffffff";
        g.beginPath();
        g.moveTo(px, up ? b + 2 : b + size - 2);
        g.lineTo(a + size - 2, up ? b + size - 2 : b + 2);
        g.lineTo(a + 2, up ? b + size - 2 : b + 2);
        g.fill();
      }
    }
    if (!row.ref_ok && size >= 6) { // a corner: laser AF failed here
      g.fillStyle = warning;
      g.beginPath(); g.moveTo(a, b + size); g.lineTo(a, b + size / 2); g.lineTo(a + size / 2, b + size); g.fill();
    }
    if (place.survey && size >= 8) { // a ring: one of the survey's FOVs
      g.strokeStyle = surface;
      g.lineWidth = 1;
      g.strokeRect(a + 2.5, b + 2.5, size - 5, size - 5);
    } else if (place.survey && !place.run) { // too small for a ring: an outline keeps it apart from the tint
      g.strokeStyle = text;
      g.lineWidth = 1;
      g.strokeRect(a - 0.5, b - 0.5, size + 1, size + 1);
    }
    planDot(place, px, py, true);
  }
  const step = domain ? contourStep(domain) : 0;
  if (view.contours && step) drawContours(g, places, PX, PY, step, text);
  $("contour-step").hidden = !(view.contours && step);
  $("contour-step").textContent = `Contour lines ${step} µm apart`;
  const ring = (place, color, grow) => {
    const tile = view.tiles.find((t) => t.place === place);
    if (!tile) return;
    g.strokeStyle = color;
    g.lineWidth = 2;
    g.strokeRect(tile.px - size / 2 - grow, tile.py - size / 2 - grow, size + 2 * grow, size + 2 * grow);
  };
  if (latest) ring(view.places.get(key(latest.region, latest.x, latest.y)), css("--accent"), 3); // where the microscope is
  if (view.selected) ring(view.selected, text, 1.5);
}

function drawRamp() {
  const canvas = $("ramp");
  const g = canvas.getContext("2d");
  for (let i = 0; i < canvas.width; i++) {
    g.fillStyle = rampColor(i / (canvas.width - 1));
    g.fillRect(i, 0, 1, canvas.height);
  }
}

const OUTCOME = {
  found: "Cells found",
  above_range: "Cells at or above the top of the search range",
  below_range: "Cells at or below the bottom of the search range",
  no_contrast: "Nothing to focus on",
};
const METHOD = { check: "three-frame check", window: "search around the prediction", full: "whole range" };

function renderWatch() {
  const { health, plan } = view.state;
  const issues = health.issues.map((issue) => notice(issue.level, issue.message));
  if (!issues.length) {
    issues.push(health.n_survey + health.n_run > 0 ? notice("good", "No issues so far.") : notice("quiet", "Nothing to report yet."));
  }
  $("issues").replaceChildren(...issues);

  const done = health.n_run || health.n_survey;
  const numbers = [];
  if (health.n_survey) numbers.push(["Survey FOVs", count(health.n_survey)]);
  if (health.n_run) numbers.push(["FOVs imaged", `${count(health.n_run)} of ${count(plan.n_fovs)}`]);
  const nRegions = Object.keys(plan.regions).length;
  const reached = Object.keys(health.regions || {}).length;
  if (nRegions > 1 && reached) {
    const word = regionWord(true);
    numbers.push([`${word[0].toUpperCase()}${word.slice(1)} ${health.n_run ? "reached" : "surveyed"}`, `${count(reached)} of ${count(nRegions)}`]);
  }
  if (done) numbers.push(["Cells found", `${Math.round((100 * health.outcomes.found) / done)}%`]);
  if (health.n_run) {
    numbers.push(["By three-frame check", `${Math.round((100 * health.methods.check) / health.n_run)}%`]);
    numbers.push(["Search frames per FOV", fmt(health.frames_per_fov)]);
    numbers.push(["Search time per FOV", `${fmt(health.search_time_per_fov_s)} s`]);
  }
  $("numbers").replaceChildren(...numbers.flatMap(([name, value]) => {
    const dt = document.createElement("dt"); dt.textContent = name;
    const dd = document.createElement("dd"); dd.textContent = value;
    return [dt, dd];
  }));
  $("numbers").hidden = numbers.length === 0;
}

let fovShown = null;
function renderFov() {
  const place = view.selected;
  const row = place ? rowOf(place) : null;
  const stackNow = view.state ? stackShown() : null;
  const look = place && !row ? lookOf(place) : null;
  const lookState = view.state ? view.state.look : null;
  $("grab-row").hidden = !(lookState && lookState.available);
  const signature = row ? `${view.recordId}:${row.i}:${stackNow ? `${stackNow.nz}/${stackNow.low_um}/${stackNow.high_um}` : ""}`
    : place ? `pending:${key(place.region, place.x, place.y)}:${look ? look.v : ""}:${looking.key || ""}:${looking.errors.get(lookKey(place)) || ""}:${view.grab}:${lookState ? lookState.refusal : ""}:${place.between}`
      : "";
  if (signature === fovShown) return;
  fovShown = signature;
  const box = $("fov");
  if (!place) {
    $("fov-title").textContent = "A FOV";
    box.replaceChildren(Object.assign(document.createElement("p"), { className: "quiet", textContent: "Select a FOV on the map to see what it focused on." }));
    return;
  }
  $("fov-title").textContent = row ? `${place.region}, FOV ${row.fov}` : `${place.region}, not yet visited`;
  if (!row) {
    const say = (text) => Object.assign(document.createElement("p"), { className: "quiet", textContent: text });
    const parts = [];
    if (look) {
      parts.push(pictureButton(place, "A picture of this FOV at the height the map gives here"));
      parts.push(say(`Taken at ${fmt(look.h)} µm above the coverslip plane, the height the map gives here${look.ch ? `, in ${look.ch}` : ""}. Nothing was searched: the FOV is found when it is imaged.`));
    } else if (looking.key === lookKey(place)) {
      parts.push(say("Taking a picture of this FOV: the stage is moving there…"));
    } else if (looking.errors.has(lookKey(place))) {
      parts.push(say(`No picture: ${looking.errors.get(lookKey(place))}`));
    }
    parts.push(say(`At x ${fmt(place.x, 2)} mm, y ${fmt(place.y, 2)} mm${place.between != null ? `; the map gives ${fmt(place.between)} µm here` : ""}.`));
    if (!look && looking.key !== lookKey(place) && lookState && lookState.available && place.fov != null) {
      if (lookState.refusal) parts.push(say(`A picture can be taken here after a survey. ${lookState.refusal}`));
      else if (place.between == null) parts.push(say("No picture here: the survey found no cells near this FOV."));
      else {
        const again = Object.assign(document.createElement("button"), { type: "button", textContent: looking.errors.has(lookKey(place)) ? "Try again" : "Take a picture here" });
        again.addEventListener("click", () => lookAt(place));
        parts.push(again);
      }
    }
    box.replaceChildren(...parts);
    if ($("picture").open) showPicture(place);
    maybeLook();
    return;
  }
  const parts = [];
  if (row.thumb) {
    parts.push(pictureButton(place, "The sharpest frame of this FOV's search"));
  }
  if ($("picture").open) showPicture(place); // the enlarged picture follows the FOV selected
  const facts = document.createElement("dl");
  const add = (name, value) => {
    const dt = document.createElement("dt"); dt.textContent = name;
    const dd = document.createElement("dd"); dd.textContent = value;
    facts.append(dt, dd);
  };
  add("Result", OUTCOME[row.outcome] || row.outcome);
  add(row.phase === "survey" ? "Cells at" : "Imaged at", `${fmt(row.h)} µm above the coverslip plane`);
  if (row.pred !== null) add("Predicted", `${fmt(row.pred)} µm`);
  add("Found by", `${METHOD[row.method] || row.method}, ${row.n} frames in ${fmt(row.s)} s${row.ch ? `, in ${row.ch}` : ""}`);
  if (!row.ref_ok) add("Laser AF", "failed here: the search started from where z was");
  if (place.survey && place.run) add("Survey", `${fmt(place.survey.h)} µm`);
  const stack = row.phase === "run" ? stackShown() : null;
  const band = stack && stack.nz > 1 ? [row.h + stack.low_um, row.h + stack.high_um] : null;
  if (band) add("Z-stack", `${stack.nz} planes, ${fmt(band[0])} to ${fmt(band[1])} µm`);
  parts.push(facts, focusCurve(row, band));
  box.replaceChildren(...parts);
}

// ------------------------------------------------------------------------------------- the picture, enlarged

// The frame a FOV's search focused on, as large as the window: scroll to zoom about the pointer, drag to move.
const picture = { scale: 1, x: 0, y: 0, fit: 1, width: 0, height: 0, src: "" };

function openPicture(place) {
  if (!$("picture").open) {
    $("picture").showModal();
    $("picture-port").focus(); // the keys are the picture's from the start, not the first box of the header
  }
  showPicture(place);
}

// The picture there is of a FOV: the sharpest frame of its search, or of a FOV not visited, the one taken on a
// click. {src, title, facts, low, high}, or null. low and high: the camera counts its darkest and brightest
// value stand for; null for a picture of an earlier version, whose values are all there is.
function pictureOf(place) {
  const row = rowOf(place);
  if (row) {
    if (!row.thumb) return null;
    return {
      low: row.lo ?? null,
      high: row.hi ?? null,
      src: `api/thumbnail?name=${encodeURIComponent(row.thumb)}&show=${view.opened}`,
      title: `${place.region}, FOV ${row.fov}`,
      facts: `${OUTCOME[row.outcome] || row.outcome}, ${fmt(row.h)} µm above the coverslip plane${row.ch ? `, ${row.ch}` : ""}`,
    };
  }
  const look = lookOf(place);
  if (!look) return null;
  return {
    low: look.lo ?? null,
    high: look.hi ?? null,
    src: `api/look?region=${encodeURIComponent(look.region)}&fov=${look.fov}&v=${look.v}&show=${view.opened}`,
    title: `${place.region}, FOV ${look.fov}`,
    facts: `Not searched: taken at ${fmt(look.h)} µm, the height the map gives here${look.ch ? `, ${look.ch}` : ""}`,
  };
}

// ---------------------------------------------------------------------- brightness and contrast (the LUT)

// A picture holds the camera's whole range in 256 values (see sample_plane_search.encode_picture): value v
// stands for low + (v / 255)^2 * (high - low) camera counts. What is shown is a range of those counts, black to
// white: by itself the 1st to the 99.8th percentile of each picture, or the range set by hand, which then
// holds for every picture until Auto is pressed, so that FOVs can be compared.
const lut = { counts: null, levels: null }; // the range set by hand, [black, white]; null: by itself
const frames = new Map(); // src -> Promise of {width, height, values (one per pixel), histogram (256)}
const painted = { panel: null, large: null }; // what is on show: {canvas, frame, shown}

function loadFrame(src) {
  if (!frames.has(src)) {
    frames.set(src, new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => {
        const canvas = Object.assign(document.createElement("canvas"), { width: img.naturalWidth, height: img.naturalHeight });
        const g = canvas.getContext("2d", { willReadFrequently: true });
        g.drawImage(img, 0, 0);
        const rgba = g.getImageData(0, 0, canvas.width, canvas.height).data;
        const values = new Uint8Array(canvas.width * canvas.height), histogram = new Uint32Array(256);
        for (let i = 0; i < values.length; i++) { values[i] = rgba[4 * i]; histogram[values[i]]++; }
        resolve({ width: canvas.width, height: canvas.height, values, histogram });
      };
      img.onerror = () => { frames.delete(src); reject(new Error("The picture could not be loaded")); };
      img.src = src;
    }));
    if (frames.size > 12) frames.delete(frames.keys().next().value); // a few stay, for going back and forth
  }
  return frames.get(src);
}

const unitOf = (shown) => (shown.low != null && shown.high != null && shown.high > shown.low ? "counts" : "levels");
// The counts a value of the picture stands for, and the value that stands for some counts.
const toCounts = (shown, v) => (unitOf(shown) === "counts" ? shown.low + (v / 255) ** 2 * (shown.high - shown.low) : v);
const toValue = (shown, c) => (unitOf(shown) === "counts" ? 255 * Math.sqrt(Math.min(1, Math.max(0, (c - shown.low) / (shown.high - shown.low)))) : c);

function autoRange(shown, frame) {
  const total = frame.values.length;
  const at = (fraction) => {
    let seen = 0;
    for (let v = 0; v < 256; v++) { seen += frame.histogram[v]; if (seen >= fraction * total) return v; }
    return 255;
  };
  const black = at(0.01), white = Math.max(at(0.998), black + 1);
  return [toCounts(shown, black), toCounts(shown, white)];
}
const rangeOf = (shown, frame) => lut[unitOf(shown)] || autoRange(shown, frame);

function paint(target) {
  if (!target) return;
  const { canvas, frame, shown } = target;
  const [black, white] = rangeOf(shown, frame);
  const table = new Uint8ClampedArray(256);
  for (let v = 0; v < 256; v++) table[v] = Math.round(255 * (toCounts(shown, v) - black) / Math.max(1e-9, white - black));
  if (canvas.width !== frame.width || canvas.height !== frame.height) { canvas.width = frame.width; canvas.height = frame.height; }
  const g = canvas.getContext("2d");
  const out = g.createImageData(frame.width, frame.height);
  const pixels = new Uint32Array(out.data.buffer); // one pixel a number: alpha, blue, green, red
  for (let i = 0; i < pixels.length; i++) { const d = table[frame.values[i]]; pixels[i] = 0xff000000 | (d << 16) | (d << 8) | d; }
  g.putImageData(out, 0, 0);
}

function renderLut() {
  const target = painted.large;
  $("lut").hidden = !target;
  if (!target) return;
  const { frame, shown } = target, unit = unitOf(shown);
  const [black, white] = rangeOf(shown, frame);
  const round = (c) => (unit === "counts" ? Math.round(c) : Math.round(c * 10) / 10);
  if (document.activeElement !== $("lut-min")) $("lut-min").value = round(black);
  if (document.activeElement !== $("lut-max")) $("lut-max").value = round(white);
  $("lut-unit").textContent = unit === "counts" ? "camera counts" : "of 255";
  $("lut-auto").disabled = !lut[unit];
  // The histogram, on the picture's own scale (which gives the dim end room), with the range on it.
  const canvas = $("lut-histogram"), g = canvas.getContext("2d");
  const width = canvas.width, height = canvas.height;
  g.clearRect(0, 0, width, height);
  let most = 1;
  for (let v = 1; v < 255; v++) most = Math.max(most, frame.histogram[v]);
  g.fillStyle = "#8a8a8a";
  for (let x = 0; x < width; x++) {
    const from = Math.floor(x * 256 / width), to = Math.max(from + 1, Math.floor((x + 1) * 256 / width));
    let n = 0;
    for (let v = from; v < to; v++) n = Math.max(n, frame.histogram[v]);
    const bar = Math.min(height, height * Math.log1p(n) / Math.log1p(most));
    g.fillRect(x, height - bar, 1, bar);
  }
  const xOf = (c) => Math.min(width - 1, Math.max(0, toValue(shown, c) / 255 * (width - 1)));
  g.fillStyle = "rgba(51, 140, 237, 0.22)";
  g.fillRect(xOf(black), 0, Math.max(1, xOf(white) - xOf(black)), height);
  g.fillStyle = "#ffffff";
  for (const c of [black, white]) g.fillRect(Math.round(xOf(c)) - 1, 0, 2, height);
}

function repaint() {
  paint(painted.panel);
  paint(painted.large);
  renderLut();
}

// Sets one end of the range by hand (which: 0 black, 1 white), in the unit of the picture enlarged.
function setRange(which, value) {
  const target = painted.large;
  if (!target || !isFinite(value)) return;
  const unit = unitOf(target.shown);
  const range = [...rangeOf(target.shown, target.frame)];
  const [lowest, highest] = unit === "counts" ? [target.shown.low, target.shown.high] : [0, 255];
  const least = (highest - lowest) / 2000; // black and white never meet
  range[which] = Math.min(highest, Math.max(lowest, value));
  if (range[1] - range[0] < least) range[1 - which] = which ? range[1] - least : range[0] + least;
  lut[unit] = range;
  repaint();
}

function pictureButton(place, alt) {
  const shown = pictureOf(place);
  const canvas = Object.assign(document.createElement("canvas"), { width: 4, height: 3 });
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", alt);
  painted.panel = null;
  loadFrame(shown.src).then((frame) => {
    if (!canvas.isConnected) return; // another FOV is on show by now
    painted.panel = { canvas, frame, shown };
    paint(painted.panel);
  }).catch(() => {});
  const open = Object.assign(document.createElement("button"), { type: "button", className: "picture-open", title: "Enlarge this picture" });
  open.append(canvas, Object.assign(document.createElement("span"), { textContent: "Click the picture to zoom in and set its brightness" }));
  open.addEventListener("click", () => openPicture(place));
  return open;
}

// ------------------------------------------------------------------- a picture of a FOV that was not visited

// After a survey, a click on a FOV that was not visited takes one frame of it at the height the map gives there
// (the stage goes there). One at a time: while one is taken, the FOV selected meanwhile waits for its turn.
const looking = { key: null, errors: new Map() };
const lookKey = (place) => `${place.region}|${place.fov}`;
const lookOf = (place) => (place.fov == null ? null : view.looks.get(lookKey(place)) || null);

async function lookAt(place) {
  if (looking.key) return;
  const k = lookKey(place);
  looking.key = k;
  looking.errors.delete(k);
  renderFov();
  try {
    view.looks.set(k, await command("look", { region: place.region, fov: place.fov, show: view.opened }));
  } catch (error) {
    looking.errors.set(k, error.message);
  }
  looking.key = null;
  renderFov(); // which looks at the FOV selected now, when that is another one
}

function maybeLook() {
  if (view.selected && !looking.key && wouldLook(view.selected)) lookAt(view.selected);
}

// Whether a click (or an arrow key) on this FOV takes a picture of it: it was not visited, has none yet, and
// pictures are taken now.
function wouldLook(place) {
  const state = view.state && view.state.look;
  return Boolean(view.grab && state && state.available && !state.refusal && !rowOf(place) && place.fov != null
    && place.between != null && !lookOf(place) && !looking.errors.has(lookKey(place)));
}

function showPicture(place) {
  const shown = pictureOf(place);
  if (!shown) { // a FOV without a picture: the one before stays, under what is going on
    if (looking.key === lookKey(place) || wouldLook(place)) {
      $("picture-title").textContent = `${place.region}, FOV ${place.fov}`;
      $("picture-facts").textContent = "Taking a picture of this FOV: the stage is moving there…";
    }
    return;
  }
  $("picture-title").textContent = shown.title;
  $("picture-facts").textContent = shown.facts;
  const src = shown.src;
  if (src === picture.src) return;
  picture.src = src;
  const zoomed = picture.width && picture.scale > picture.fit * 1.01; // going through FOVs zoomed in: stay there
  loadFrame(src).then((frame) => {
    if (picture.src !== src) return; // another FOV was asked for meanwhile
    const same = frame.width === picture.width && frame.height === picture.height;
    picture.width = frame.width;
    picture.height = frame.height;
    painted.large = { canvas: $("picture-img"), frame, shown };
    repaint();
    if (zoomed && same) placePicture(); else fitPicture();
  }).catch(() => { $("picture-facts").textContent = "The picture could not be loaded."; });
}

function fitPicture() {
  const port = $("picture-port").getBoundingClientRect();
  if (!picture.width || !port.width) return;
  picture.fit = Math.min(port.width / picture.width, port.height / picture.height);
  picture.scale = picture.fit;
  placePicture();
}

function placePicture() {
  const port = $("picture-port").getBoundingClientRect();
  // Smaller than the window: in its middle. Larger: never dragged off it.
  const hold = (at, size, room) => (size <= room ? (room - size) / 2 : Math.min(0, Math.max(room - size, at)));
  picture.x = hold(picture.x, picture.width * picture.scale, port.width);
  picture.y = hold(picture.y, picture.height * picture.scale, port.height);
  const img = $("picture-img");
  img.style.transform = `translate(${picture.x}px, ${picture.y}px) scale(${picture.scale})`;
  img.style.imageRendering = picture.scale > 1.5 ? "pixelated" : "auto"; // its own pixels, not a blur of them
}

function zoomPicture(factor, px, py) { // about the point (px, py) of the window
  const scale = Math.min(Math.max(picture.fit, 8), Math.max(picture.fit, picture.scale * factor));
  picture.x = px - (px - picture.x) * (scale / picture.scale);
  picture.y = py - (py - picture.y) * (scale / picture.scale);
  picture.scale = scale;
  placePicture();
}

// The FOV next to the one selected, in the direction of an arrow key: the nearest one that way that has a
// picture or gets one now.
function selectNeighbour(dx, dy) {
  if (!view.selected) return;
  let best = null, bestCost = Infinity;
  for (const place of view.places.values()) {
    if (place === view.selected || place.region !== view.selected.region) continue;
    if (!pictureOf(place) && !wouldLook(place)) continue; // one with a picture, or one that gets one now
    const along = (place.x - view.selected.x) * dx + (place.y - view.selected.y) * dy;
    const across = Math.abs((place.x - view.selected.x) * dy) + Math.abs((place.y - view.selected.y) * dx);
    if (along <= 1e-6 || across > along) continue;
    const cost = along + 3 * across;
    if (cost < bestCost) { best = place; bestCost = cost; }
  }
  if (best) { view.selected = best; render(); }
}

{
  const port = $("picture-port");
  const within = (event) => { const box = port.getBoundingClientRect(); return [event.clientX - box.left, event.clientY - box.top]; };
  port.addEventListener("wheel", (event) => {
    event.preventDefault();
    zoomPicture(Math.exp(-event.deltaY * 0.0015), ...within(event));
  }, { passive: false });
  let drag = null;
  port.addEventListener("pointerdown", (event) => {
    drag = { x: event.clientX - picture.x, y: event.clientY - picture.y };
    port.setPointerCapture(event.pointerId);
    port.classList.add("dragging");
  });
  port.addEventListener("pointermove", (event) => {
    if (!drag) return;
    picture.x = event.clientX - drag.x;
    picture.y = event.clientY - drag.y;
    placePicture();
  });
  const drop = () => { drag = null; port.classList.remove("dragging"); };
  port.addEventListener("pointerup", drop);
  port.addEventListener("pointercancel", drop);
  port.addEventListener("dblclick", fitPicture);
  $("picture-fit").addEventListener("click", fitPicture);
  $("picture-close").addEventListener("click", () => $("picture").close());
  $("picture").addEventListener("close", () => { painted.large = null; picture.src = ""; });

  // The range: typed, dragged on the histogram (the nearer of its two lines follows), or left to Auto.
  $("lut-min").addEventListener("change", (event) => setRange(0, Number(event.target.value)));
  $("lut-max").addEventListener("change", (event) => setRange(1, Number(event.target.value)));
  $("lut-auto").addEventListener("click", () => {
    if (painted.large) lut[unitOf(painted.large.shown)] = null;
    repaint();
  });
  const histogram = $("lut-histogram");
  let line = null;
  const countsAt = (event) => {
    const box = histogram.getBoundingClientRect();
    const v = 255 * Math.min(1, Math.max(0, (event.clientX - box.left) / box.width));
    return toCounts(painted.large.shown, v);
  };
  histogram.addEventListener("pointerdown", (event) => {
    if (!painted.large) return;
    const c = countsAt(event), [black, white] = rangeOf(painted.large.shown, painted.large.frame);
    const v = (counts) => toValue(painted.large.shown, counts);
    line = Math.abs(v(c) - v(black)) <= Math.abs(v(c) - v(white)) ? 0 : 1;
    histogram.setPointerCapture(event.pointerId);
    setRange(line, c);
  });
  histogram.addEventListener("pointermove", (event) => { if (line !== null && painted.large) setRange(line, countsAt(event)); });
  histogram.addEventListener("pointerup", () => { line = null; });
  histogram.addEventListener("pointercancel", () => { line = null; });

  $("picture").addEventListener("keydown", (event) => {
    if (event.target instanceof HTMLInputElement) return; // typing a number
    const box = port.getBoundingClientRect();
    const step = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
    if (step) { event.preventDefault(); selectNeighbour(...step); }
    else if (event.key === "+" || event.key === "=") zoomPicture(1.25, box.width / 2, box.height / 2);
    else if (event.key === "-") zoomPicture(0.8, box.width / 2, box.height / 2);
    else if (event.key === "0") fitPicture();
  });
  window.addEventListener("resize", () => { if ($("picture").open) fitPicture(); });
}

function focusCurve(row, band) {
  const NS = "http://www.w3.org/2000/svg";
  const el = (name, attrs = {}, text) => {
    const node = document.createElementNS(NS, name);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const W = 300, H = 170, L = 12, R = 12, T = 18, B = 30;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Sharpness of the frames of this FOV's search against their height" });
  const points = row.hs.map((h, i) => ({ h, m: row.ms[i] })).sort((p, q) => p.h - q.h);
  if (points.length < 2) return svg;
  let h0 = points[0].h, h1 = points[points.length - 1].h;
  if (band) { h0 = Math.min(h0, band[0]); h1 = Math.max(h1, band[1]); } // the stack may reach past the search
  const m1 = Math.max(...points.map((p) => p.m));
  const X = (h) => L + ((h - h0) / Math.max(1e-9, h1 - h0)) * (W - L - R);
  const Y = (m) => H - B - (m / m1) * (H - T - B);
  svg.append(el("line", { class: "axis", x1: L, x2: W - R, y1: H - B, y2: H - B }));
  if (band) { // what the z-stack covers
    svg.append(el("rect", { class: "stack", x: X(band[0]), y: T, width: Math.max(1, X(band[1]) - X(band[0])), height: H - T - B }));
  }
  if (row.pred !== null && row.pred >= h0 && row.pred <= h1) {
    svg.append(el("line", { class: "predicted", x1: X(row.pred), x2: X(row.pred), y1: T, y2: H - B }));
  }
  if (row.h >= h0 && row.h <= h1) {
    svg.append(el("line", { class: "chosen", x1: X(row.h), x2: X(row.h), y1: T, y2: H - B }));
    const anchor = X(row.h) > W / 2 ? "end" : "start";
    svg.append(el("text", { class: "strong", x: X(row.h) + (anchor === "end" ? -5 : 5), y: T - 5, "text-anchor": anchor }, `${fmt(row.h)} µm`));
  }
  svg.append(el("polyline", { class: "curve", points: points.map((p) => `${X(p.h).toFixed(1)},${Y(p.m).toFixed(1)}`).join(" ") }));
  for (const p of points) {
    const dot = el("circle", { class: "frame", cx: X(p.h), cy: Y(p.m), r: 4 });
    const hit = el("circle", { cx: X(p.h), cy: Y(p.m), r: 10, fill: "transparent" }); // easier to point at
    for (const node of [dot, hit]) {
      node.addEventListener("mousemove", (event) => showTip(event, `${fmt(p.h)} µm\nsharpness ${Math.round((100 * p.m) / m1)}% of the peak`));
      node.addEventListener("mouseleave", hideTip);
    }
    svg.append(dot, hit);
  }
  svg.append(el("text", { x: L, y: H - B + 14 }, `${fmt(h0, 0)}`));
  svg.append(el("text", { x: W - R, y: H - B + 14, "text-anchor": "end" }, `${fmt(h1, 0)} µm`));
  svg.append(el("text", { x: W / 2, y: H - 4, "text-anchor": "middle" },
    band ? "Sharpness of each search frame. Shaded: the z-stack" : "Sharpness of each search frame, by height"));
  return svg;
}

// ---------------------------------------------------------------------------------------------- pointing

function showTip(event, text) {
  const tip = $("tip");
  tip.textContent = text;
  tip.hidden = false;
  const x = Math.min(event.clientX + 14, window.innerWidth - tip.offsetWidth - 8);
  const y = Math.min(event.clientY + 14, window.innerHeight - tip.offsetHeight - 8);
  tip.style.left = `${x}px`;
  tip.style.top = `${y}px`;
}
function hideTip() {
  $("tip").hidden = true;
}
function tileAt(event) {
  const box = $("map").getBoundingClientRect();
  const x = event.clientX - box.left, y = event.clientY - box.top;
  let best = null, bestDistance = Infinity;
  for (const tile of view.tiles) {
    const reach = Math.max(tile.size / 2, 5); // small tiles are still easy to hit
    const dx = Math.abs(x - tile.px), dy = Math.abs(y - tile.py);
    if (dx <= reach && dy <= reach && dx + dy < bestDistance) { best = tile; bestDistance = dx + dy; }
  }
  return best;
}
$("map").addEventListener("mousemove", (event) => {
  const tile = tileAt(event);
  if (!tile) return hideTip();
  const row = rowOf(tile.place);
  const lines = [`${tile.place.region}${row ? `, FOV ${row.fov}` : ""}`];
  if (!row) lines.push("Not yet visited");
  else {
    lines.push(row.outcome === "found" ? `${fmt(row.h)} µm above the coverslip plane` : OUTCOME[row.outcome]);
    lines.push(row.phase === "survey" ? "Survey" : `${METHOD[row.method] || row.method}, ${row.n} frames`);
    if (!row.ref_ok) lines.push("Laser AF failed here");
  }
  showTip(event, lines.join("\n"));
});
$("map").addEventListener("mouseleave", hideTip);
$("map").addEventListener("click", (event) => {
  const tile = tileAt(event);
  view.selected = tile ? tile.place : null;
  const picked = tile ? rowOf(tile.place) : null;
  addressTaken = picked ? `${tile.place.region}:${picked.fov}` : "";
  history.replaceState(null, "", picked ? `#${encodeURIComponent(addressTaken)}` : location.pathname);
  renderMap();
  renderFov();
});
$("map").addEventListener("dblclick", (event) => {
  if (view.region) view.region = "";
  else {
    const box = $("map").getBoundingClientRect();
    const x = event.clientX - box.left, y = event.clientY - box.top;
    const tile = tileAt(event);
    const well = view.wells.find((w) => Math.hypot(x - w.px, y - w.py) <= w.r);
    view.region = tile ? tile.place.region : well ? well.name : "";
  }
  hideTip();
  renderMap();
});
try { view.contours = localStorage.getItem("gel-contours") === "1"; } catch (error) { /* no storage: off */ }
if (location.hash === "#contours") view.contours = true; // a link to the map with its lines
$("contours").checked = view.contours;
try { view.grab = localStorage.getItem("gel-grab") !== "0"; } catch (error) { /* no storage: on */ }
$("grab").checked = view.grab;
$("grab").addEventListener("change", (event) => {
  view.grab = event.target.checked;
  try { localStorage.setItem("gel-grab", view.grab ? "1" : "0"); } catch (error) { /* not remembered */ }
  renderFov();
});
$("contours").addEventListener("change", (event) => {
  view.contours = event.target.checked;
  try { localStorage.setItem("gel-contours", view.contours ? "1" : "0"); } catch (error) { /* not remembered */ }
  if (view.state) renderMap();
});
$("region").addEventListener("change", (event) => {
  view.region = event.target.value;
  renderMap();
});
window.addEventListener("resize", () => view.state && renderMap());
window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => view.state && render());

// ---------------------------------------------------------------------------------------------- commands

function fail(id, error) {
  const box = $(id);
  box.textContent = error ? error.message : "";
  box.hidden = !error;
}
async function act(name, body) {
  fail("action-error", null);
  let answer = null;
  try {
    answer = await command(name, body);
  } catch (error) {
    fail("action-error", error);
  }
  return answer;
}
// A start says which acquisition tab this page read its setup from, and a start from the map which survey it
// has on show: Squid starts that tab's acquisition from that survey, or nothing. The window may have gone on
// since this page last asked.
async function start(name, body = {}) {
  const answer = await act(name, { ...body, tab: view.state.setup.tab });
  if (answer) view.opened = "";  // the acquisition just started is the one to show
  poll();
}
$("survey").addEventListener("click", () => start("survey"));
$("image-map").addEventListener("click", () => start("image", { map: view.state.shown.id }));
$("image-all").addEventListener("click", () => start("image"));
// Stop names the acquisition this page shows running: one that started after it ended is not stopped.
$("stop").addEventListener("click", async () => {
  await act("abort", { run: view.state.acquisition.run });
  poll();
});
$("follow").addEventListener("click", () => {
  view.opened = "";
  poll();
});
$("open").addEventListener("submit", async (event) => {
  event.preventDefault();
  const answer = await act("open", { folder: event.target.elements.folder.value });
  if (answer) view.opened = answer.id;
  poll();
});

$("params").addEventListener("focusin", () => { view.editing = true; });
$("params").addEventListener("focusout", () => { view.editing = false; });
$("params").addEventListener("submit", (event) => event.preventDefault());
$("params").addEventListener("change", async (event) => {
  const input = event.target;
  const named = input.name === "channel";  // a name, and empty for the first channel; the others are numbers
  if (!input.name || (input.value === "" && !named)) return;
  try {
    await command("params", { [input.name]: named ? input.value : Number(input.value) });
    fail("params-error", null);
  } catch (error) {
    fail("params-error", error);
  }
  view.editing = false;
  poll();
});

poll();
