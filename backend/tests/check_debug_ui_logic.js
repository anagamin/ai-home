"use strict";
// Проверка чистой JS-логики вкладки «Отладка» без DOM и зависимостей:
// синтаксис всех inline-скриптов index.html + дедупликация/вставка сверху.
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
assert.ok(scripts.length >= 2, "ожидались отдельный скрипт логики и основной скрипт");
for (const [index, code] of scripts.entries()) {
  new vm.Script(code, { filename: `index-inline-${index}.js` });
}

const logicScript = scripts.find((code) => code.includes("AIHouseDebugLogic"));
assert.ok(logicScript, "скрипт AIHouseDebugLogic не найден");
const context = {};
vm.runInNewContext(logicScript, context);
const logic = context.AIHouseDebugLogic;
assert.ok(logic && typeof logic.selectNewEntries === "function");

const existing = { "10": true, "9": true };
const fresh = logic.selectNewEntries(existing, [
  { id: 12 },
  { id: 11 },
  { id: 10 },
  { id: 11 },
  null,
  { id: null },
  { id: 9 },
]);
assert.deepStrictEqual(Array.from(fresh, (entry) => entry.id), [12, 11]);

// Дедуп внутри одного ответа и пустой/невалидный вход.
assert.deepStrictEqual(
  Array.from(logic.selectNewEntries({}, [{ id: 1 }, { id: 1 }, { id: 2 }]), (entry) => entry.id),
  [1, 2]
);
assert.deepStrictEqual(Array.from(logic.selectNewEntries(existing, [])), []);
assert.deepStrictEqual(Array.from(logic.selectNewEntries(existing, null)), []);

// Вставка сверху: новые в порядке сервера (id DESC), старые не теряются.
const rendered = [10, 9, 8];
const prepended = Array.from(fresh, (entry) => entry.id).concat(rendered);
assert.deepStrictEqual(prepended, [12, 11, 10, 9, 8]);
assert.strictEqual(new Set(prepended).size, prepended.length);

console.log("debug UI logic: OK");
