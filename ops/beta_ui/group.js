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
const clockTime = value => new Date(value).toLocaleTimeString("ru-RU", {hour:"2-digit",minute:"2-digit",second:"2-digit"});
let account = 0, busy = false, payment = null, refund = null, timer, retries = 0, canProbe = false;
let interval, nextCheck, trialOrder, attempts = 0, closed = false;
function clearWatch() {
  clearInterval(interval);
  clearTimeout(nextCheck);
}
function showTrial(data, processing, pending) {
  clearWatch();
  const {trial, shorten_order: order} = data;
  $("shorten").hidden = !order || !!processing || !!pending;
  $("shorten").onclick = order ? () => {
    if (window.confirm("Оставить одну минуту у учебной подписки по заказу №" + order +
        "? Другие покупатели сохранят свои сроки."))
      submit("last_minute", {order});
  } : null;
  $("cycle").hidden = !trial;
  if (data.trial_unavailable) notice("Не удалось подтвердить смену срока. Обновите заказы и проверьте состояние профиля.");
  if (!trial) {
    trialOrder = null;
    return;
  }
  if (trialOrder !== trial.order) {
    trialOrder = trial.order;
    attempts = 0;
    closed = false;
  }
  if (!trial.remaining && data.probe) closed = data.probe === "denied";
  const end = Date.now() + trial.remaining * 1000;
  function tick() {
    const left = Math.max(0, Math.ceil((end - Date.now()) / 1000));
    $("clock").textContent = left === 60 ? "01:00" : "00:" + String(left).padStart(2,"0");
    $("remaining").value = left;
    if (left) return;
    clearInterval(interval);
    $("cycle-title").textContent = "Срок закончился";
    $("cycle-info").textContent = closed ? "Xray отклонил новое соединение. Контрольный клиент в сети." :
      attempts >= 5 ? "Нажмите «Проверить подключение», чтобы повторить проверку." :
      "Проверяем, закрылся ли доступ именно у этого покупателя…";
    if (closed) {
      $("status").textContent = "Доступ закрыт";
      $("term").textContent = "Можно оформить новую подписку в боте.";
    } else if (attempts < 5 && !processing && !pending) {
      $("status").textContent = "Срок закончился";
      $("term").textContent = "Ждём подтверждения от узла.";
      nextCheck = setTimeout(() => {
        attempts++;
        submit("watch", {order:trial.order});
      }, attempts === 0 ? 150 : 2200);
    }
  }
  $("cycle-title").textContent = "До конца подписки";
  $("cycle-info").textContent = "Проверьте соединение сейчас или продлите доступ в боте. После отсчёта проверка запустится сама.";
  if (trial.remaining) interval = setInterval(tick, 250);
  tick();
}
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
  if (data.family) {
    document.title = "Family · Учебная бета VPN";
    $("workspace").classList.add("family");
    $("bot-name").textContent = "Family";
    if (/^http:\/\/127\.0\.0\.1:\d{1,5}\/#vpn$/.test(data.panel)) {
      $("open-panel").hidden = false;
      $("panel-info").hidden = false;
      $("open-panel").href = data.panel;
    }
    document.querySelector(".intro h1").textContent = "Family и VPN";
    document.querySelector(".intro p").textContent =
      "Выберите покупателя и откройте VPN в меню Family. Все оплаты и сообщения остаются на этом Mac.";
    const cover = $("family-cover");
    cover.hidden = !bot.cover;
    if (bot.cover) cover.src = "/family/" + encodeURIComponent(bot.cover) + ".jpg";
    $("family-input").hidden = false;
    watchInbox();
    $("duty").hidden = !bot.case;
    if (bot.case) {
      $("ticket").textContent = "Обращение №" + bot.case.id;
      $("reply-staff").onclick = () => submit("reply", {revision:bot.case.revision});
    }
    if (bot.note) notice(bot.note);
  }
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
  const active = profile === "active" && until && Date.parse(until) > Date.now();
  const last = orders[0];
  const pending = last && ["pending","checking","unavailable"].includes(last.state);
  const processing = payment || refund || last?.issuance === "preparing";
  $("status").textContent = processing ? "Обновляем подписку" : pending ? "Ожидаем оплату" :
    active ? "Подписка активна" : last?.state === "refunded" ? "Платёж возвращён" :
    last ? labels[last.issuance || last.state] || "Проверка заказа" : "Нет подписки";
  $("term").textContent = active ? "Доступ до " + date(until) + (data.trial ? " · " + clockTime(until) + " на этом Mac" : "") :
    pending ? "Заказ №" + last.payment_order_id + " · " + money(last) :
    last ? "Выберите заказ, чтобы узнать подробности." :
    data.family ? "Откройте VPN в меню Family и выберите тариф." : "Начните с кнопки «Выбрать тариф» в боте.";
  if (data.unavailable) {
    $("status").textContent = "VPN временно недоступен";
    $("term").textContent = "Поддержка и остальные разделы Family работают.";
  }
  canProbe = data.can_probe && !processing;
  showTrial(data, processing, pending);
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
  for (const p of current) {
    const format = date(p.starts_at) === date(p.expires_at) ? clockTime : date;
    item("periods",format(p.starts_at) + " — " + format(p.expires_at),
      new Date(p.starts_at) > new Date() ? "Будущий" : new Date(p.expires_at) > new Date() ? "Действует" : "Завершён");
  }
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
  clearWatch();
  document.querySelectorAll("button").forEach(button => button.disabled = true);
  notice();
  if (action === "probe" || action === "watch") $("feedback").textContent = "Проверяем соединение…";
  if (action === "last_minute") $("feedback").textContent = "Обновляем срок на учебном узле…";
  try {
    let data = await request(action,context);
    if (Number.isInteger(data.startup)) {
      [...$("boot-stages").children].forEach((step,i) => {
        step.className = i < data.startup ? "done" : i === data.startup ? "current" : "";
      });
      timer = setTimeout(() => submit("read"), 700);
      return;
    }
    $("startup").hidden = true;
    $("workspace").hidden = $("open-summary").hidden = false;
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
    if (action === "last_minute") $("feedback").textContent = "Проверка идёт через локальный Xray.";
    display(data);
  } catch (error) {
    if (!$("startup").hidden) {
      $("boot-title").textContent = "Стенд недоступен";
      $("boot-note").textContent = error.message === "403" ? "Откройте свежую ссылку из окна запуска." :
        "Если окно терминала закрыто, снова откройте ProjectVPN Bot.command. Если запуск идёт, обновите страницу.";
      $("boot-stages").hidden = true;
      $("retry-boot").hidden = false;
      $("retry-boot").onclick = () => location.reload();
      return;
    }
    notice(error.message === "403" ? "Откройте свежую ссылку из окна запуска." :
      "Стенд не ответил. Действие могло выполниться. Обновите заказы перед повтором.");
    $("keyboard").replaceChildren();
    $("settle").hidden = $("refund").hidden = $("shorten").hidden = true;
    canProbe = false;
  } finally {
    busy = false;
    document.querySelectorAll("button").forEach(button => button.disabled = false);
    $("probe").disabled = !canProbe;
  }
}
async function showSummary() {
  const box = $("overview");
  if (!box.open) box.showModal();
  $("refresh-summary").disabled = true;
  $("summary-time").textContent = "Собираем данные…";
  $("summary-counts").replaceChildren();
  $("summary-payments").replaceChildren();
  try {
    const s = await request("summary",{});
    $("summary-time").textContent = "По всей группе на " + clockTime(s.as_of) + " · на этом Mac";
    for (const [label, value, note] of [
      ["Зарегистрированы", s.registered + " из " + s.participants, "Заказов · " + s.orders],
      ["Доступ оплачен", s.covered, "С профилем · " + s.with_profile],
      ["Продления выданы", s.renewals, "Будущих периодов · " + s.upcoming],
      ["Периоды завершены", s.ended, "Ждут решения или выдачи · " + s.unresolved]
    ]) {
      const tile = document.createElement("div");
      for (const [tag, text] of [["span",label],["b",value],["p",note]]) {
        const node = document.createElement(tag);
        node.textContent = text;
        tile.append(node);
      }
      $("summary-counts").append(tile);
    }
    for (const row of s.totals) {
      const amount = n => money({currency:row.currency,amount_minor:n});
      item("summary-payments","Оплаты · " + row.payments,amount(row.paid_minor));
      item("summary-payments","Возвраты · " + row.refunds,amount(row.refunded_minor));
      item("summary-payments","После возвратов",amount(row.paid_minor - row.refunded_minor));
    }
  } catch {
    $("summary-time").textContent = "Сводка недоступна. Обновите её через несколько секунд.";
  } finally {
    $("refresh-summary").disabled = false;
  }
}
$("open-summary").onclick = showSummary;
$("refresh-summary").onclick = showSummary;
$("hide-summary").onclick = () => $("overview").close();
$("buyers").onclick = event => {
  const button = event.target.closest("button");
  if (!button || busy) return;
  const selected = Number(button.dataset.account);
  if (account === selected) return;
  $("message").value = "";
  $("inbox").hidden = true;
  $("duty").hidden = true;
  account = selected;
  trialOrder = payment = refund = null;
  $("feedback").textContent = "Туннель ведёт только на контрольный адрес Mac.";
  submit("read");
};
let inboxTimer, inboxBusy = false;
function watchInbox() {
  clearTimeout(inboxTimer);
  inboxTimer = setTimeout(async () => {
    const selected = account;
    if (busy || document.hidden || inboxBusy) return watchInbox();
    inboxBusy = true;
    try {
      const {notice} = await request("inbox", {});
      if (account !== selected) return;
      $("inbox").hidden = !notice;
      if (notice) {
        $("inbox-body").textContent = notice.body;
        $("open-inbox").textContent = notice.button;
        $("open-inbox").onclick = () => {
          $("inbox").hidden = true;
          submit("notice", {id:notice.id});
        };
      }
    } catch {
      $("inbox").hidden = true;
    } finally {
      inboxBusy = false;
      watchInbox();
    }
  }, 3200);
}
function sendFamilyMessage(photo) {
  const text = $("message").value.trim();
  if (busy || (!text && !photo)) return;
  $("message").value = "";
  submit("message", {text, photo});
}
$("family-input").onsubmit = event => {
  event.preventDefault();
  sendFamilyMessage(false);
};
$("photo").onclick = () => sendFamilyMessage(true);
$("restart").onclick = () => submit("start");
$("probe").onclick = () => submit("probe");
$("update").onclick = () => submit("read");
submit("read");
