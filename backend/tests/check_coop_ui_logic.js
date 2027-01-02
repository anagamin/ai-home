"use strict";
// Проверка чистой JS-логики вкладки «Курятник» без DOM и зависимостей:
// синтаксис всех inline-скриптов index.html + функции AIHouseCoopLogic.
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const htmlPath = path.join(__dirname, "..", "src", "ai_house", "static", "index.html");
const html = fs.readFileSync(htmlPath, "utf8");
const scripts = [];
const scriptRe = /<script>([\s\S]*?)<\/script>/g;
let match;
while ((match = scriptRe.exec(html)) !== null) {
  scripts.push(match[1]);
}
assert.ok(scripts.length >= 4, "ожидались скрипты логики отладки, сценариев, чата, курятника и основной");
for (const [index, code] of scripts.entries()) {
  new vm.Script(code, { filename: `index-inline-${index}.js` });
}

const logicScript = scripts.find((code) => code.includes("AIHouseCoopLogic"));
assert.ok(logicScript, "скрипт AIHouseCoopLogic не найден");
const context = {};
vm.runInNewContext(logicScript, context);
const logic = context.AIHouseCoopLogic;
assert.ok(logic && typeof logic === "object");
for (const name of [
  "normalizeOverview",
  "normalizeVisit",
  "formatEggCount",
  "formatConfidence",
  "buildPendingPayload",
  "photoUrl",
  "sortLays",
  "sortVisits",
  "sortDays",
  "formatLocalTime"
]) {
  assert.strictEqual(typeof logic[name], "function", `нет функции ${name}`);
}

// normalizeOverview: невалидный вход → null.
assert.strictEqual(logic.normalizeOverview(null), null);
assert.strictEqual(logic.normalizeOverview({}), null);
assert.strictEqual(logic.normalizeOverview({ state: null }), null);
assert.strictEqual(logic.normalizeOverview([]), null);

// normalizeOverview: нормализация, сортировка, фильтрация мусора.
const overview = logic.normalizeOverview({
  state: {
    initialized: true,
    current_eggs: 4,
    laid_today: 2,
    day: "2027-01-01",
    dirty: false,
    last_count_at: "2027-01-01T10:00:00+00:00",
    last_visit_end_at: "2027-01-01T09:50:00+00:00",
    next_count_at: null
  },
  pending: {
    id: "p1",
    counted_at: "2027-01-01T10:05:00+00:00",
    eggs: 6,
    confidence: 0.42,
    current_before: 4,
    reason: "сомнительно",
    photo_url: "/api/coop/photos/count_x.jpg"
  },
  visits: [
    {
      id: "v-old",
      started_at: "2026-12-31T20:00:00+00:00",
      ended_at: "2026-12-31T20:01:00+00:00",
      photo_url: null
    },
    {
      id: "v-new",
      started_at: "2027-01-01T09:00:00+00:00",
      ended_at: "2027-01-01T09:05:00+00:00",
      photo_url: "/api/coop/photos/visit_v-new.jpg"
    },
    null,
    { id: "", started_at: "2027-01-01T09:00:00+00:00" },
    { id: "v-bad-photo", started_at: "2027-01-01T08:00:00+00:00",
      ended_at: "2027-01-01T08:05:00+00:00", photo_url: 42 }
  ],
  lays: [
    {
      id: "l-old",
      laid_at: "2026-12-31T20:00:00+00:00",
      visit_id: null,
      count_id: "c1",
      delta: 2,
      eggs_after: 2,
      photo_url: null
    },
    {
      id: "l-new",
      laid_at: "2027-01-01T09:00:00+00:00",
      visit_id: "v1",
      count_id: "c2",
      delta: 1,
      eggs_after: 4,
      photo_url: "/api/coop/photos/visit_v1.jpg"
    },
    null
  ],
  days: [
    { day: "2026-12-31", laid_count: 2, final_eggs: 2, updated_at: "2027-01-01T00:00:00+00:00" },
    { day: "2027-01-01", laid_count: 1, final_eggs: 4, updated_at: "2027-01-01T10:00:00+00:00" }
  ],
  house_timezone: "Europe/Moscow"
});
assert.ok(overview);
assert.strictEqual(overview.state.current_eggs, 4);
assert.strictEqual(overview.state.laid_today, 2);
assert.strictEqual(overview.state.initialized, true);
assert.strictEqual(overview.state.dirty, false);
assert.strictEqual(overview.state.last_count_at, "2027-01-01T10:00:00+00:00");
assert.strictEqual(overview.state.next_count_at, null);
assert.strictEqual(overview.pending.id, "p1");
assert.strictEqual(overview.pending.eggs, 6);
assert.strictEqual(overview.pending.confidence, 0.42);
// Обратная совместимость: без поля visits pending.visits — пустой массив.
assert.deepStrictEqual(Array.from(overview.pending.visits), []);
assert.strictEqual(overview.visits.length, 3);
assert.strictEqual(overview.visits[0].id, "v-new");
assert.strictEqual(overview.visits[0].photo_url, "/api/coop/photos/visit_v-new.jpg");
assert.strictEqual(overview.visits[1].id, "v-bad-photo");
assert.strictEqual(overview.visits[1].photo_url, null);
assert.strictEqual(overview.visits[2].id, "v-old");
assert.strictEqual(overview.visits[2].photo_url, null);
assert.strictEqual(overview.lays.length, 2);
assert.strictEqual(overview.lays[0].id, "l-new");
assert.strictEqual(overview.lays[1].id, "l-old");
assert.strictEqual(overview.days.length, 2);
assert.strictEqual(overview.days[0].day, "2027-01-01");
assert.strictEqual(overview.house_timezone, "Europe/Moscow");
const emptyOverview = logic.normalizeOverview({ state: {}, pending: null, lays: [], days: [] });
assert.ok(emptyOverview);
assert.strictEqual(emptyOverview.pending, null);
assert.strictEqual(emptyOverview.state.current_eggs, 0);
assert.strictEqual(emptyOverview.state.laid_today, 0);
assert.deepStrictEqual(Array.from(emptyOverview.visits), []);
assert.deepStrictEqual(
  Array.from(logic.normalizeOverview({ state: {}, visits: "bad" }).visits),
  []
);
assert.deepStrictEqual(
  Array.from(logic.normalizeOverview({ state: {}, visits: [null, 5, {}] }).visits),
  []
);

// pending.visits: нормализация, сортировка, фильтрация мусора, независимость от visits.
const pendingWithVisits = logic.normalizeOverview({
  state: {},
  pending: {
    id: "p2",
    counted_at: "2027-01-01T10:05:00+00:00",
    eggs: 5,
    confidence: 0.3,
    current_before: 4,
    reason: "?",
    photo_url: null,
    visits: [
      {
        id: "pv-old",
        started_at: "2027-01-01T09:00:00+00:00",
        ended_at: "2027-01-01T09:01:00+00:00",
        photo_url: "/api/coop/photos/visit_pv-old.jpg"
      },
      null,
      42,
      {},
      { id: "" },
      {
        id: "pv-new",
        started_at: "2027-01-01T09:50:00+00:00",
        ended_at: "2027-01-01T09:55:00+00:00",
        photo_url: "/api/coop/photos/visit_pv-new.jpg"
      },
      {
        id: "pv-bad-photo",
        started_at: "2027-01-01T09:30:00+00:00",
        ended_at: "2027-01-01T09:40:00+00:00",
        photo_url: 7
      }
    ]
  },
  visits: [
    {
      id: "top-new",
      started_at: "2027-01-01T10:00:00+00:00",
      ended_at: "2027-01-01T10:01:00+00:00",
      photo_url: null
    }
  ],
  house_timezone: "Europe/Moscow"
});
assert.ok(pendingWithVisits);
assert.deepStrictEqual(
  Array.from(pendingWithVisits.pending.visits, (item) => item.id),
  ["pv-new", "pv-bad-photo", "pv-old"]
);
assert.strictEqual(
  pendingWithVisits.pending.visits[0].photo_url,
  "/api/coop/photos/visit_pv-new.jpg"
);
assert.strictEqual(pendingWithVisits.pending.visits[1].photo_url, null);
assert.strictEqual(pendingWithVisits.pending.visits[2].photo_url,
  "/api/coop/photos/visit_pv-old.jpg");
assert.deepStrictEqual(
  Array.from(pendingWithVisits.visits, (item) => item.id),
  ["top-new"]
);
for (const bad of ["bad", 42, null, [1, 2], { id: "x" }]) {
  const normalized = logic.normalizeOverview({
    state: {},
    pending: { id: "p3", visits: bad }
  });
  assert.ok(normalized && normalized.pending);
  assert.deepStrictEqual(Array.from(normalized.pending.visits), []);
}

// formatEggCount / formatConfidence.
assert.strictEqual(logic.formatEggCount(0), "0");
assert.strictEqual(logic.formatEggCount(4), "4");
assert.strictEqual(logic.formatEggCount(4.9), "4");
assert.strictEqual(logic.formatEggCount(-1), "—");
assert.strictEqual(logic.formatEggCount(NaN), "—");
assert.strictEqual(logic.formatEggCount(null), "—");
assert.strictEqual(logic.formatEggCount("4"), "—");
assert.strictEqual(logic.formatConfidence(0.7), "70%");
assert.strictEqual(logic.formatConfidence(0), "0%");
assert.strictEqual(logic.formatConfidence(1), "100%");
assert.strictEqual(logic.formatConfidence(1.1), "—");
assert.strictEqual(logic.formatConfidence(-0.1), "—");
assert.strictEqual(logic.formatConfidence(NaN), "—");
assert.strictEqual(logic.formatConfidence(null), "—");

// buildPendingPayload: строгий boolean.
assert.strictEqual(JSON.stringify(logic.buildPendingPayload(true)), '{"accept":true}');
assert.strictEqual(JSON.stringify(logic.buildPendingPayload(false)), '{"accept":false}');
assert.strictEqual(JSON.stringify(logic.buildPendingPayload("true")), '{"accept":false}');
assert.strictEqual(JSON.stringify(logic.buildPendingPayload(1)), '{"accept":false}');

// photoUrl: только канонические visit_/count_<uuid>.jpg, без траверсала.
const validPhoto = "visit_11111111-1111-4111-8111-111111111111.jpg";
assert.strictEqual(logic.photoUrl(validPhoto), "/api/coop/photos/" + validPhoto);
assert.strictEqual(logic.photoUrl("count_11111111-1111-4111-8111-111111111111.jpg"),
  "/api/coop/photos/count_11111111-1111-4111-8111-111111111111.jpg");
for (const bad of [
  "",
  null,
  "../visit_11111111-1111-4111-8111-111111111111.jpg",
  "visit_11111111-1111-4111-8111-111111111111.png",
  "other_11111111-1111-4111-8111-111111111111.jpg",
  "visit_11111111-1111-4111-8111-111111111111.jpg/../x"
]) {
  assert.strictEqual(logic.photoUrl(bad), "");
}

// normalizeVisit / sortVisits: новые первыми по ended_at, вход не мутируется.
assert.strictEqual(logic.normalizeVisit(null), null);
assert.strictEqual(logic.normalizeVisit({}), null);
assert.strictEqual(logic.normalizeVisit({ id: "" }), null);
const normalizedVisit = logic.normalizeVisit({
  id: "v1",
  started_at: "2027-01-01T09:00:00+00:00",
  ended_at: "2027-01-01T09:05:00+00:00",
  photo_url: null
});
assert.ok(normalizedVisit);
assert.strictEqual(normalizedVisit.id, "v1");
assert.strictEqual(normalizedVisit.started_at, "2027-01-01T09:00:00+00:00");
assert.strictEqual(normalizedVisit.ended_at, "2027-01-01T09:05:00+00:00");
assert.strictEqual(normalizedVisit.photo_url, null);
const visitsInput = [
  {
    id: "v-old",
    started_at: "2027-01-01T08:00:00+00:00",
    ended_at: "2027-01-01T08:05:00+00:00",
    photo_url: null
  },
  {
    id: "v-new",
    started_at: "2027-01-02T08:00:00+00:00",
    ended_at: "2027-01-02T08:05:00+00:00",
    photo_url: "/api/coop/photos/visit_x.jpg"
  },
  {
    id: "v-mid",
    started_at: "2027-01-01T12:00:00+00:00",
    ended_at: "2027-01-01T12:05:00+00:00",
    photo_url: null
  },
  null
];
const visitsSorted = logic.sortVisits(visitsInput);
assert.deepStrictEqual(
  Array.from(visitsSorted, (item) => item.id),
  ["v-new", "v-mid", "v-old"]
);
assert.deepStrictEqual(visitsInput.map((item) => item && item.id), ["v-old", "v-new", "v-mid", null]);
assert.deepStrictEqual(Array.from(logic.sortVisits(null)), []);
assert.deepStrictEqual(Array.from(logic.sortVisits("x")), []);

// sortLays / sortDays: новые первыми, вход не мутируется.
const laysInput = [
  { id: "a", laid_at: "2027-01-01T08:00:00+00:00" },
  { id: "b", laid_at: "2027-01-02T08:00:00+00:00" },
  { id: "c", laid_at: "2027-01-01T12:00:00+00:00" }
];
const laysSorted = logic.sortLays(laysInput);
assert.deepStrictEqual(Array.from(laysSorted, (item) => item.id), ["b", "c", "a"]);
assert.deepStrictEqual(laysInput.map((item) => item.id), ["a", "b", "c"]);
assert.deepStrictEqual(Array.from(logic.sortLays(null)), []);
const daysSorted = logic.sortDays([
  { day: "2026-12-31" },
  { day: "2027-01-02" },
  { day: "2027-01-01" }
]);
assert.deepStrictEqual(
  Array.from(daysSorted, (item) => item.day),
  ["2027-01-02", "2027-01-01", "2026-12-31"]
);
assert.deepStrictEqual(Array.from(logic.sortDays("x")), []);

// formatLocalTime: дд.мм.гггг чч:мм:сс в часовом поясе дома.
assert.strictEqual(
  logic.formatLocalTime("2026-12-31T21:30:05+00:00", "Europe/Moscow"),
  "01.01.2027 00:30:05"
);
assert.strictEqual(
  logic.formatLocalTime("2027-01-01T10:00:00+00:00", "UTC"),
  "01.01.2027 10:00:00"
);
assert.strictEqual(logic.formatLocalTime("", "UTC"), "");
assert.strictEqual(logic.formatLocalTime("not-a-date", "UTC"), "");
assert.strictEqual(logic.formatLocalTime(null, "UTC"), "");

console.log("coop UI logic: OK");
