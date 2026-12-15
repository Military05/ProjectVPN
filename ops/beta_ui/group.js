"use strict";
const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("testGroup");
if (location.hash) {
  sessionStorage.setItem("testGroup", token);
  history.replaceState(null, "", "/");
}
const labels = {
  pending:"Ожидает оплаты", unavailable:"Проверяем", checking:"В обработке", paid:"Оплачен",
  cancelled:"Отменён", refunded:"Возвращён", disputed:"Проверка", preparing:"Идёт выдача",
  ready:"Профиль готов", scheduled:"Период добавлен", ended:"Завершён",
  paid_waiting:"Ожидает места", refund_requested:"Запрос возврата", plan_review:"Проверка условий"
};
const probeResult = {
  connected:"Подключение работает. Xray доставил ответ через этот профиль.",
  denied:"Доступ закрыт. Контрольный клиент подключается.",
  unavailable:"Узел пока не ответил. Повторите проверку.",
  absent:"Этому покупателю ещё не выдавался профиль."
};
const money = row => (row.amount_minor / 100).toLocaleString("ru-RU", {
  currency:row.currency,style:"currency",minimumFractionDigits:0,maximumFractionDigits:2
});
const date = value => new Date(value).toLocaleDateString("ru-RU", {day:"numeric",month:"short",year:"numeric"});
let account = 0, busy = false, payment = null, refund = null, timer, retries = 0, canProbe = false;
function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}
function item(parent, title, caption, onclick) {
  const block = document.createElement(onclick ? "button" : "div");
  block.className = "item";
  const name = document.createElement("b"), status = document.createElement("span");
  name.textContent = title;
  status.textContent = caption;
  block.append(name,status);
  if (onclick) block.onclick = onclick;
  $(parent).append(block);
}
function display(data) {
  const {bot,orders,profile,periods,until} = data;
  for (const button of $("buyers").children)
    button.setAttribute("aria-pressed", String(Number(button.dataset.account) === account));
  $("customer").textContent = "Покупатель 0" + (account + 1);
  $("reply").textContent = bot.text;
  $("keyboard").replaceChildren();
  for (const row of bot.rows) {
    const holder = document.createElement("div");
    holder.className = "choices";
    for (const choice of row) {
      const button = document.createElement("button");
      button.textContent = choice.title;
      if (choice.charge) button.className = "pay";
      button.onclick = () => {
        if (choice.charge && !window.confirm("Подтвердить учебную оплату? Деньги не списываются.")) return;
        submit("press",{button:choice.id});
      };
      holder.append(button);
    }
    $("keyboard").append(holder);
  }
  const active = profile === "active" && until;
  const last = orders[0];
  const pending = last && ["pending","checking","unavailable"].includes(last.state);
  const processing = payment || refund || last?.issuance === "preparing";
  $("status").textContent = processing ? "Обновляем подписку" : pending ? "Ожидаем оплату" :
    active ? "Подписка активна" : last?.state === "refunded" ? "Платёж возвращён" :
    last ? labels[last.issuance || last.state] || "Проверка заказа" : "Нет подписки";
  $("term").textContent = active ? "Доступ до " + date(until) :
    pending ? "Заказ №" + last.payment_order_id + " · " + money(last) :
    last ? "Выберите заказ, чтобы узнать подробности." : "Начните с кнопки «Выбрать тариф» в боте.";
  canProbe = data.can_probe && !processing;
  if (data.probe) $("feedback").textContent = probeResult[data.probe] || probeResult.unavailable;
  if (processing) $("feedback").textContent = "Ожидаем подтверждения на узле…";
  $("orders").replaceChildren();
  for (const row of orders) {
    item("orders","№" + row.payment_order_id + " · " + money(row),labels[row.issuance || row.state] || "Проверка",
      () => submit("order",{order:row.payment_order_id}));
  }
  if (!orders.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "Здесь появится первый заказ.";
    $("orders").append(empty);
  }
  const unpaid = orders.find(item => ["pending","unavailable"].includes(item.state));
  $("settle").hidden = !unpaid || !!processing || !!document.querySelector("#keyboard .pay");
  if (unpaid) {
    $("settle").textContent = "Подтвердить учебный платёж №" + unpaid.payment_order_id;
    $("settle").onclick = () => {
      if (window.confirm("Подтвердить " + money(unpaid) + " без списания по заказу №" + unpaid.payment_order_id + "?"))
        submit("pay",{order:unpaid.payment_order_id});
    };
  }
  const paid = orders.find(item => item.state === "paid");
  $("refund").hidden = !paid || !!processing || !!pending;
  if (paid) {
    $("refund").textContent = "Вернуть тестовый платёж №" + paid.payment_order_id;
    $("refund").onclick = () => {
      if (window.confirm("Вернуть " + money(paid) + " по заказу №" + paid.payment_order_id + " на стенде?"))
        submit("refund",{order:paid.payment_order_id});
    };
  }
  const current = periods.filter(p => p.is_paid);
  $("terms").hidden = !current.length;
  $("periods").replaceChildren();
  for (const p of current) item("periods",date(p.starts_at) + " — " + date(p.expires_at),
    new Date(p.starts_at) > new Date() ? "Будущий" : new Date(p.expires_at) > new Date() ? "Действует" : "Завершён");
}
async function request(action, context) {
  const response = await fetch("/action", {
    method:"POST", headers:{"Content-Type":"application/json",Authorization:"Bearer " + token},
    body:JSON.stringify({account,action,...context}), signal:AbortSignal.timeout(16000)
  });
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
}
async function submit(action, context = {}) {
  if (busy) return;
  busy = true;
  clearTimeout(timer);
  document.querySelectorAll("button").forEach(button => button.disabled = true);
  notice();
  if (action === "probe") $("feedback").textContent = "Проверяем соединение…";
  try {
    let data = await request(action,context);
    if (data.stale) {
      data = await request("read",{});
      notice("Это меню уже изменилось. Нажмите кнопку в обновлённом сообщении.");
    }
    if (data.accepted) { payment = data.accepted; retries = 0; }
    if (data.refunding) { refund = data.refunding; retries = 0; }
    const observed = data.orders.find(item => item.payment_order_id === (payment || refund));
    if ((payment && observed?.state === "paid" && observed.issuance !== "preparing") ||
        (refund && observed?.state === "refunded")) {
      const order = payment || refund;
      const returned = refund;
      payment = refund = null;
      data = await request("order",{order});
      $("feedback").textContent = returned && !data.until ?
        "Проверьте отзыв профиля. Узлу может потребоваться несколько секунд." :
        "Проверьте подключение через выданный профиль.";
    }
    if (payment || refund) {
      if (++retries < 24) timer = setTimeout(() => submit("read"),1100);
      else {
        notice("Обработка задерживается. Откройте заказ через минуту.");
        payment = refund = null;
      }
    }
    display(data);
  } catch (error) {
    notice(error.message === "403" ? "Откройте свежую ссылку из окна запуска." :
      "Стенд не ответил. Действие могло выполниться. Обновите заказы перед повтором.");
    $("keyboard").replaceChildren();
    $("settle").hidden = $("refund").hidden = true;
    canProbe = false;
  } finally {
    busy = false;
    document.querySelectorAll("button").forEach(button => button.disabled = false);
    $("probe").disabled = !canProbe;
  }
}
$("buyers").onclick = event => {
  const button = event.target.closest("button");
  if (!button || busy) return;
  const selected = Number(button.dataset.account);
  if (account === selected) return;
  account = selected;
  payment = refund = null;
  $("feedback").textContent = "Туннель ведёт только на контрольный адрес Mac.";
  submit("read");
};
$("restart").onclick = () => submit("start");
$("probe").onclick = () => submit("probe");
$("update").onclick = () => submit("read");
submit("read");
