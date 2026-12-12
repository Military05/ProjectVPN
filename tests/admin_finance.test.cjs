// Check the shipped finance UI with provider-free records. No browser session is required.
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const test = require("node:test");
const source = readFileSync(path.join(__dirname, "../src/shop_bot/apps/api/static/admin/assets/app.js"), "utf8");

const instant = "2026-12-12T10:15:00Z";
const item = {
  payment_case_id: 14, payment_order_id: 8, payment_attempt_id: 22, status: "assigned",
  provider_payment_id: "sample-id", provider: "yookassa", kind: "settlement_mismatch",
  assignee: "Alice", age_seconds: 2100, due_at: instant, overdue: true, occurrences: 2,
  details: {fields:["amount_minor", "currency"]},
};

function view(input, expression) {
  const box = {sessionStorage: {getItem: () => null}, input};
  const program = source.replace('document.addEventListener("DOMContentLoaded", init);', "")
    .replace(/\}\)\(\);\s*$/, "globalThis.output = (" + expression + ");})();");
  vm.runInNewContext(program, box);
  return box.output;
}

test("the queue shows the exact order, attempt, overdue controls and a server-side filter", () => {
  const html = view([item], '(state.data.finance=input, state.data.reports={overdue:1,active:1}, renderFinance())');
  assert.match(html, /Дежурному по платежам/);
  assert.match(html, /Заказ 8 · попытка 22/);
  assert.match(html, /Просрочено · Открыт 35 мин/);
  assert.match(html, /12\.12\.2026.*10:15 UTC/);
  assert.match(html, /data-action="financeDetail" data-id="14"/);
  assert.match(html, /id="finance-search"/);
  assert.match(html, /data-page-dataset="finance"/);
  assert.doesNotMatch(html, /markPaid/);
});

test("case evidence displays partial refunds and cannot inject provider HTML", () => {
  const detail = {
    case: {...item, assignee:"<b>Alice</b>",provider_payment_id:'<img src="bad">'},
    order:{payment_order_id:8,amount_minor:1000,currency:"RUB"},
    check: {attempts:2, last_reason:"temporary"},
    timeline:[{type:"refund_succeeded",amount_minor:400,currency:"RUB",at:instant},
              {type:"finance_case_action",action:"transfer",operator:"Alice",reason:"<x>text</x>",at:instant}],
  };
  const html = view(detail, "financeTimeline(input)");
  assert.match(html, /Сумма, Валюта/);
  assert.match(html, /Возврат/);
  assert.match(html, /4,00/);
  assert.match(html, /Передача/);
  assert.match(html, /Временная ошибка/);
  assert.match(html, /&lt;x&gt;/);
  assert.doesNotMatch(html, /<img|<b>|<x>/);
});

test("totals in different currencies remain separate and a count mismatch is visible", () => {
  const value = view([{currency:"RUB",amount_minor:400}, {currency:"EUR",amount_minor:600},
                      {currency:"RUB",amount_minor:200}], "revenueByCurrency(input)");
  assert.equal((value.match(/6,00/g) || []).length, 2);
  assert.match(value, /₽/);
  assert.match(value, /€/);
  const html = view({period_start:instant,findings:1,totals:[{
    provider:"yookassa",currency:"RUB",kind:"payment_paid",observed_minor:600,booked_minor:600,
    observed_count:2,booked_count:1,
  }]}, "reportSummary(input)");
  assert.match(html,/Расхождение/);
  assert.match(html,/Подтверждено · 2/);
  assert.match(html,/Учтено · 1/);
});

test("only a paid YooKassa order gets a staff refund registration action", () => {
  const actions = (status,provider) => view({status,provider,payment_order_id:12}, "paymentActions(input)");
  assert.match(actions("paid","yookassa"),/recordRefund/);
  assert.doesNotMatch(actions("paid","yookassa"),/markPaid/);
  assert.doesNotMatch(actions("paid","dummy"),/recordRefund/);
  assert.doesNotMatch(actions("pending","yookassa"),/recordRefund/);
});
