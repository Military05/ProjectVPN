// Render the shipped VPN list against synthetic API responses without a user session.
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const test = require("node:test");
const source = readFileSync(path.join(__dirname, "../src/shop_bot/apps/api/static/admin/assets/app.js"), "utf8");

function render(expiry, mode = "repair", profile = "active") {
  const sandbox = { sessionStorage: { getItem: () => null }, expiry, mode, profile };
  vm.runInNewContext(source.replace('document.addEventListener("DOMContentLoaded", init);', [
    'state.data.vpn = [{status:profile, vpn_configuration_id:1, subscription_id:2, server_endpoint_id:3, expiry}];',
    'state.data.expiry = {mode, mismatches:3, queued:2, errors:1, failed:4, oldest_seconds:121, unverified:5, retries:6};',
    'globalThis.html = renderVpn();',
  ].join("\n")), sandbox);
  return sandbox.html;
}

const mismatch = {
  status: "mismatch", error: "expiry_mismatch", can_repair: true,
  paid_until: "2027-03-02T00:00:00Z", server_until: "2027-01-31T00:00:00Z",
  checked_at: "2027-01-21T00:00:00Z",
};

test("VPN terms are shown in UTC with separate action, metrics and last check", () => {
  const html = render(mismatch);
  assert.match(html, /Оплачено до 02\.03\.2027.*00:00 UTC/);
  assert.match(html, /На сервере — 31\.01\.2027.*00:00 UTC/);
  assert.match(html, /Последняя успешная сверка 21\.01\.2027/);
  assert.match(html, /data-action="checkExpiry"/);
  assert.match(html, /data-action="retryExpiry"/);
  assert.match(html, /data-action="revokeVpn"/);
  assert.match(html, /Старейшая задача ждёт 3 мин/);
});

test("report mode and pending or inactive clients cannot request another correction", () => {
  const report = render({ ...mismatch, can_repair: false }, "report");
  assert.match(report, /Только наблюдение/);
  assert.match(report, /Сверить/);
  assert.doesNotMatch(report, /data-action="retryExpiry"/);
  const pending = render({ ...mismatch, status: "pending" });
  assert.match(pending, /уже в очереди/);
  assert.doesNotMatch(pending, /data-action="(check|retry)Expiry"/);
  assert.doesNotMatch(render(undefined, "off", "revoked"), /data-action="(checkExpiry|retryExpiry|revokeVpn)"/);
});

test("unobserved dates and unknown errors never render as a valid expiry or executable markup", () => {
  const html = render({ ...mismatch, server_until: null, checked_at: null, error: "<em>raw error</em>" });
  assert.match(html, /На сервере — нет данных/);
  assert.match(html, /Требуется проверка/);
  assert.doesNotMatch(html, /1970|raw error/);
  assert.match(render({ ...mismatch, error: "expiry_unsupported" }), /Требуется обновить агент/);
});
