// Run with node --test tests/admin_subscription_access.test.cjs.
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const test = require("node:test");

const source = readFileSync(path.join(__dirname, "../src/shop_bot/apps/api/static/admin/assets/app.js"), "utf8");

function render(rows, status = "all") {
  // Replace only the UI entry point. Render the actual tables with local data.
  const sandbox = { sessionStorage: { getItem: () => null }, rows, status };
  vm.runInNewContext(source.replace('document.addEventListener("DOMContentLoaded", init);', `
    state.data.subscriptions = rows;
    state.filters.subscriptions = state.filters.clients = { status };
    globalThis.tables = [renderSubscriptions(), renderClients()];
    globalThis.summary = renderDashboard();
  `), sandbox);
  return sandbox;
}

const active = {
  status: "active", subscription_id: 1, user_id: 1, tariff_name: "30 days",
  expires_at: "2027-01-31T00:00:00Z", access_until: "2027-03-02T00:00:00Z",
};

test("continuous expiry on both tables, including the UTC boundary", () => {
  for (const html of render([active]).tables) {
    assert.match(html, /02\.03\.2027.*00:00 UTC/);
    assert.doesNotMatch(html, /31\.01\.2027/);
    assert.match(html, /Выдать доступ/);
  }
});

test("old response falls back to the current period", () => {
  for (const html of render([{ ...active, access_until: undefined }]).tables) {
    assert.match(html, /31\.01\.2027/);
  }
});

test("a future subscription is visible, excluded from active totals and cannot be provisioned", () => {
  const scheduled = { ...active, access_until: null, expires_at: null,
    access_status: "scheduled", next_starts_at: "2027-02-07T00:00:00Z" };
  const old = { subscription_id: 2, user_id: 1, status: "ended" };
  const { tables, summary } = render([scheduled, old], "scheduled");
  for (const html of tables) {
    assert.match(html, /Запланировано/);
    assert.match(html, /07\.02\.2027/);
    assert.doesNotMatch(html, /Выдать доступ/);
  }
  assert.match(summary, /Активные подписки<\/p>\s*<p class="stat-value">0<\/p>/);
  for (const html of render([scheduled], "active").tables) {
    assert.doesNotMatch(html, /07\.02\.2027/);
  }
});
