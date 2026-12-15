"use strict";
const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("beta");
if (location.hash) {
  sessionStorage.setItem("beta", token);
  history.replaceState(null, "", "/");
}
const date = value => new Date(value).toLocaleDateString("ru-RU", {day:"numeric",month:"short",year:"numeric"});
const money = (minor, currency) => new Intl.NumberFormat("ru-RU", {style:"currency",currency,
  minimumFractionDigits:0,maximumFractionDigits:2}).format(minor / 100);
const labels = {
  pending:"Ожидает подтверждения", unavailable:"Ожидает подтверждения", checking:"В обработке",
  paid:"Оплачен", cancelled:"Отменён", refunded:"Возвращён", disputed:"На проверке",
  preparing:"Создаём профиль", ready:"Профиль готов", scheduled:"Период добавлен",
  ended:"Период завершён", paid_waiting:"Ожидает места", refund_requested:"Запрошен возврат",
  plan_review:"Проверка условий"
};
let intent, busy = false, timer, waitingFor = null, attempts = 0;
function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}
async function request(data) {
  const options = {headers:{Authorization:"Bearer " + token},signal:AbortSignal.timeout(12000)};
  if (data) {
    options.headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(data);
  }
  const reply = await fetch(data ? "/action" : "/state", options);
  if (!reply.ok) throw new Error(String(reply.status));
  return reply.json();
}
function row(parent, title, caption, status) {
  const line = document.createElement("div");
  line.className = "record";
  const left = document.createElement("div"), heading = document.createElement("b");
  const detail = document.createElement("small"), right = document.createElement("span");
  heading.textContent = title;
  detail.textContent = caption;
  right.textContent = status;
  left.append(heading, detail);
  line.append(left, right);
  $(parent).append(line);
}
function display({plan, profile, orders, periods, subscription, ticket}) {
  const latest = orders[0];
  $("support").hidden = !ticket;
  if (latest && ticket) {
    const titles = {none:"Вопрос по заказу", opened:"Передан дежурному", answered:"Ответ дежурного", closed:"Обращение закрыто"};
    $("reply").textContent = titles[ticket.status] + " №" + latest.payment_order_id +
      (ticket.reply ? " · " + ticket.reply : ticket.status === "opened" ? ". Нажмите «Обновить», чтобы увидеть ответ." : "");
    $("ask").hidden = ticket.status !== "none";
    $("ask").onclick = () => refresh({action:"support", order:latest.payment_order_id});
  }
  const pending = orders.find(item => ["pending","unavailable"].includes(item.state));
  const active = profile === "active" && subscription;
  const paid = periods.filter(p => p.is_paid);
  if (waitingFor && orders.some(item => item.payment_order_id === waitingFor && item.state === "paid")) waitingFor = null;
  const working = waitingFor || latest?.issuance === "preparing" || latest?.state === "checking";
  $("status").textContent = working ? "Обновляем подписку" : pending ? "Заказ №" + pending.payment_order_id :
    active ? "Подписка активна" : "Подписка не оформлена";
  $("subtitle").textContent = working ? "Оплату и выдачу можно отследить в заказах." :
    pending ? "Подтвердите тестовую оплату, чтобы начислить период." :
    active ? "Доступ до " + date(subscription.access_until || subscription.expires_at) + " · Учебный профиль" :
    "Создайте первый заказ и проверьте, как выдаётся профиль.";
  $("plan").textContent = pending ? "Заказ №" + pending.payment_order_id : plan.name;
  $("price").textContent = pending ? money(pending.amount_minor, pending.currency) : money(plan.amount,plan.currency);
  $("detail").textContent = pending ? "Сумма условная. Карта не нужна." :
    plan.renewal ? "Продление сохранит уже оплаченные дни и текущий профиль." :
    "Один учебный профиль на " + plan.days + " дней.";
  const canBuy = plan.server_id && (!latest || !["paid_waiting","refund_requested","plan_review"].includes(latest.issuance));
  intent = null;
  if (!working && pending) {
    intent = {action:"confirm",order:pending.payment_order_id};
  } else if (!working && canBuy) {
    intent = {action:"buy",tag:plan.tag};
  }
  $("action").textContent = working ? "Обработка…" : pending ? "Подтвердить без списания" :
    !canBuy ? (plan.paused ? "Продажи приостановлены" : "Выдача приостановлена") :
    plan.renewal ? "Продлить на " + plan.days + " дней" : "Создать тестовый заказ";
  $("orders").replaceChildren();
  if (!orders.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "Здесь появятся номер заказа, дата и результат выдачи.";
    $("orders").append(empty);
  }
  for (const item of orders) {
    row("orders", "№" + item.payment_order_id + " · " + money(item.amount_minor,item.currency), date(item.created_at),
        labels[item.issuance || item.state] || "Проверка статуса");
  }
  $("periodCard").hidden = !paid.length;
  $("periods").replaceChildren();
  for (const period of paid) {
    row("periods", date(period.starts_at) + " — " + date(period.expires_at),
        "Заказ №" + period.payment_order_id, new Date(period.starts_at) > new Date() ? "Будущий" :
        new Date(period.expires_at) > new Date() ? "Действует" : "Завершён");
  }
  if (working) {
    if (++attempts <= 18) timer = setTimeout(() => refresh(), 1200);
    else {
      waitingFor = null;
      notice("Выдача задерживается. Обновите статус заказа через минуту.");
    }
  } else attempts = 0;
}
async function refresh(action) {
  if (busy) return;
  busy = true;
  clearTimeout(timer);
  $("refresh").disabled = $("action").disabled = true;
  notice();
  try {
    if (action) {
      if (action.action === "buy") {
        action.key = sessionStorage.getItem("intent") || crypto.randomUUID();
        sessionStorage.setItem("intent", action.key);
      }
      const result = await request(action);
      if (result.changed) notice("Условия изменились. Проверьте предложение ещё раз.");
      if (result.accepted) waitingFor = action.order;
      sessionStorage.removeItem("intent");
    }
    const data = await request();
    display(data);
  } catch (error) {
    intent = null;
    if (error.message === "403") notice("Откройте свежую ссылку из окна запуска беты.");
    else if (error.message === "409") notice("Статус изменился. Обновите заказы перед повтором.");
    else notice("Нет ответа от локальной беты. Проверьте окно запуска и обновите заказы.");
    $("status").textContent = "Нужна проверка";
    $("subtitle").textContent = "Последнее действие могло выполниться.";
  } finally {
    $("action").disabled = !intent;
    $("refresh").disabled = busy = false;
  }
}
$("refresh").onclick = () => { attempts = 0; refresh(); };
$("action").onclick = () => { if (intent) refresh(intent); };
refresh();
