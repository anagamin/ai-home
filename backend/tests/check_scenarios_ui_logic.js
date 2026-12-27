"use strict";
// Проверка чистой JS-логики вкладки «Сценарии» без DOM и зависимостей:
// синтаксис всех inline-скриптов index.html + нормализация/валидация actions.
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
assert.ok(scripts.length >= 3, "ожидались скрипты логики отладки, сценариев и основной");
for (const [index, code] of scripts.entries()) {
  new vm.Script(code, { filename: `index-inline-${index}.js` });
}

const logicScript = scripts.find((code) => code.includes("AIHouseScenarioActionsLogic"));
assert.ok(logicScript, "скрипт AIHouseScenarioActionsLogic не найден");
const context = {};
vm.runInNewContext(logicScript, context);
const logic = context.AIHouseScenarioActionsLogic;
assert.ok(logic && typeof logic.selectedActions === "function");
assert.ok(typeof logic.normalizeActions === "function");
assert.ok(typeof logic.resolveScenarioActions === "function");
assert.ok(typeof logic.resolveDisplayActions === "function");
assert.ok(typeof logic.formatChannels === "function");
assert.ok(typeof logic.validateActions === "function");

const toArray = (value) => Array.from(value);

// Нормализация: только допустимые каналы, дедупликация, канонический порядок.
assert.deepStrictEqual(
  toArray(logic.normalizeActions(["voice", "telegram", "voice", "sms", null])),
  ["telegram", "voice"]
);
assert.deepStrictEqual(toArray(logic.normalizeActions(["voice"])), ["voice"]);
assert.deepStrictEqual(toArray(logic.normalizeActions([])), []);
assert.deepStrictEqual(toArray(logic.normalizeActions(null)), []);
assert.deepStrictEqual(toArray(logic.normalizeActions("telegram")), []);

// Выбор чекбоксами: порядок всегда telegram, voice.
assert.deepStrictEqual(toArray(logic.selectedActions(true, false)), ["telegram"]);
assert.deepStrictEqual(toArray(logic.selectedActions(false, true)), ["voice"]);
assert.deepStrictEqual(toArray(logic.selectedActions(true, true)), ["telegram", "voice"]);
assert.deepStrictEqual(toArray(logic.selectedActions(false, false)), []);

// Форма редактирования: actions сценария и fallback для legacy-сценария.
assert.deepStrictEqual(toArray(logic.resolveScenarioActions(null)), ["telegram"]);
assert.deepStrictEqual(
  toArray(logic.resolveScenarioActions({ action: "notify" })),
  ["telegram"]
);
assert.deepStrictEqual(
  toArray(logic.resolveScenarioActions({ action: "notify", actions: [] })),
  ["telegram"]
);
assert.deepStrictEqual(
  toArray(logic.resolveScenarioActions({ action: "notify", actions: ["voice"] })),
  ["voice"]
);
assert.deepStrictEqual(
  toArray(logic.resolveScenarioActions({ action: "notify", actions: ["voice", "telegram"] })),
  ["telegram", "voice"]
);
assert.deepStrictEqual(
  toArray(logic.resolveScenarioActions({ action: "counter" })),
  []
);

// Карточка: пустые/отсутствующие actions не подменяются Telegram (formatChannels → «—»).
assert.deepStrictEqual(toArray(logic.resolveDisplayActions({ actions: [] })), []);
assert.deepStrictEqual(toArray(logic.resolveDisplayActions({})), []);
assert.deepStrictEqual(toArray(logic.resolveDisplayActions([])), []);
assert.deepStrictEqual(toArray(logic.resolveDisplayActions(null)), []);
assert.deepStrictEqual(toArray(logic.resolveDisplayActions({ actions: ["voice"] })), ["voice"]);
assert.deepStrictEqual(
  toArray(logic.resolveDisplayActions({ actions: ["voice", "telegram"] })),
  ["telegram", "voice"]
);
assert.strictEqual(logic.formatChannels(logic.resolveDisplayActions({})), "—");
assert.strictEqual(logic.formatChannels(logic.resolveDisplayActions({ actions: [] })), "—");

assert.strictEqual(logic.formatChannels(["telegram", "voice"]), "Telegram, голосом");
assert.strictEqual(logic.formatChannels(["telegram"]), "Telegram");
assert.strictEqual(logic.formatChannels(["voice"]), "голосом");
assert.strictEqual(logic.formatChannels([]), "—");

// Валидация: пустой выбор и недопустимые значения дают понятные ошибки.
assert.strictEqual(
  logic.validateActions([]),
  "Выберите хотя бы одно действие: Telegram или Голосом"
);
assert.strictEqual(
  logic.validateActions(null),
  "Выберите хотя бы одно действие: Telegram или Голосом"
);
assert.strictEqual(logic.validateActions(["sms"]), "Недопустимое действие: sms");
assert.strictEqual(
  logic.validateActions(["telegram", "telegram"]),
  "Действия не должны повторяться"
);
assert.strictEqual(logic.validateActions(["telegram"]), "");
assert.strictEqual(logic.validateActions(["telegram", "voice"]), "");
assert.strictEqual(logic.validateActions(["voice", "telegram"]), "");

console.log("scenarios UI logic: OK");
