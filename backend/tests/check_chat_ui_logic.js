"use strict";
// Проверка чистой JS-логики вкладки «Чат» без DOM и зависимостей:
// синтаксис всех inline-скриптов index.html + payload запроса и статус озвучки.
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
assert.ok(scripts.length >= 4, "ожидались скрипты логики отладки, сценариев, чата и основной");
for (const [index, code] of scripts.entries()) {
  new vm.Script(code, { filename: `index-inline-${index}.js` });
}

const logicScript = scripts.find((code) => code.includes("AIHouseChatLogic"));
assert.ok(logicScript, "скрипт AIHouseChatLogic не найден");
const context = {};
vm.runInNewContext(logicScript, context);
const logic = context.AIHouseChatLogic;
assert.ok(logic && typeof logic.buildChatPayload === "function");
assert.ok(typeof logic.parseVoiceSetting === "function");
assert.ok(typeof logic.voiceSettingValue === "function");
assert.ok(typeof logic.voiceStatusText === "function");
assert.strictEqual(logic.VOICE_STORAGE_KEY, "aihouse_chat_voice");

// Payload: speak — строго boolean, true только при true.
const payloadTrue = logic.buildChatPayload("Привет", "conv-1", true);
assert.strictEqual(payloadTrue.text, "Привет");
assert.strictEqual(payloadTrue.conversation_id, "conv-1");
assert.strictEqual(payloadTrue.speak, true);
const payloadFalse = logic.buildChatPayload("Привет", "conv-1", false);
assert.strictEqual(payloadFalse.text, "Привет");
assert.strictEqual(payloadFalse.conversation_id, "conv-1");
assert.strictEqual(payloadFalse.speak, false);
assert.strictEqual(logic.buildChatPayload("Привет", "conv-1", "true").speak, false);
assert.strictEqual(logic.buildChatPayload("Привет", "conv-1", 1).speak, false);
assert.strictEqual(logic.buildChatPayload("Привет", null, undefined).speak, false);
assert.strictEqual(logic.buildChatPayload("Привет", null, undefined).conversation_id, null);

// localStorage: значение по умолчанию false, true только для строки "true".
assert.strictEqual(logic.parseVoiceSetting("true"), true);
assert.strictEqual(logic.parseVoiceSetting("false"), false);
assert.strictEqual(logic.parseVoiceSetting(null), false);
assert.strictEqual(logic.parseVoiceSetting(undefined), false);
assert.strictEqual(logic.parseVoiceSetting("1"), false);
assert.strictEqual(logic.voiceSettingValue(true), "true");
assert.strictEqual(logic.voiceSettingValue(false), "false");
assert.strictEqual(logic.voiceSettingValue(undefined), "false");

// Статусы озвучки: не показываем «воспроизведено», not_applicable — без сообщения.
assert.strictEqual(
  logic.voiceStatusText({ status: "queued", truncated: false }),
  "Озвучка поставлена в очередь"
);
assert.strictEqual(
  logic.voiceStatusText({ status: "queued" }),
  "Озвучка поставлена в очередь"
);
assert.strictEqual(
  logic.voiceStatusText({ status: "queued", truncated: true }),
  "В очередь поставлена сокращённая озвучка"
);
assert.strictEqual(
  logic.voiceStatusText({ status: "enqueue_failed", truncated: false }),
  "Ответ получен, но озвучку поставить в очередь не удалось"
);
assert.strictEqual(
  logic.voiceStatusText({ status: "disabled" }),
  "Озвучка отключена на сервере"
);
assert.strictEqual(logic.voiceStatusText({ status: "not_applicable" }), "");
assert.strictEqual(logic.voiceStatusText(null), "");
assert.strictEqual(logic.voiceStatusText(undefined), "");
assert.strictEqual(logic.voiceStatusText({ status: "unknown" }), "");
for (const status of ["queued", "enqueue_failed", "disabled", "not_applicable"]) {
  const text = logic.voiceStatusText({ status: status, truncated: true });
  assert.ok(!text.toLowerCase().includes("воспроизведено"));
}

console.log("chat UI logic: OK");
