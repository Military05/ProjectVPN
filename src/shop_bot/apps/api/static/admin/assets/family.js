// The same ProjectVPN navigation, cards and reports, using the restricted Family session.
const API = "/api/vpn/soter";
const SESSION = { mode: "same-origin", credentials: "same-origin", cache: "no-store", redirect: "error" };
const IDLE = 30 * 60 * 1000;
const REFRESH = 60 * 1000;

function bytes(value) {
  if (value == null) return "—";
  const units = ["Б", "КиБ", "МиБ", "ГиБ", "ТиБ", "ПиБ", "ЭиБ"];
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit++;
  }
  return value.toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + " " + units[unit];
}

function link(key, label, primary = false) {
  return `<a class="btn btn-${primary ? "primary" : "secondary"}" href="#/${key}">${label}</a>`;
}

function panel(title, body) {
  return `<section class="card"><div class="card-header"><h2 class="card-title">${title}</h2></div>
    <div class="card-body stack-sm">${body}</div></section>`;
}

function pages(ui, data) {
  const { pageHeader, statCard, kpiRow, alertBox, emptyState, renderTable, titleCell, renderPilotSummary,
    formatTermDate, formatMoney, escapeHtml } = ui;
  const { network: net, summary, capacity, notifications, buyers } = data;
  const measured = net.updated == null ? "Нет данных" : formatTermDate(net.updated * 1000);
  const status = net.online == null ? "Нет свежих данных" : net.online ? "Работает" : "Недоступен";
  const tone = net.online == null ? "warning" : net.online ? "success" : "danger";
  const name = slot => "Family NL " + String(slot).padStart(2, "0");
  const participant = slot => "Участник " + String(slot).padStart(2, "0");
  const heading = (title, description, actions) => pageHeader({ title, description, actions });
  const orders = buyers.flatMap(buyer => buyer.orders.map(o => ({ ...o, slot: buyer.slot })));
  const access = () => panel("Закрытая группа", [
    kpiRow("Назначено профилей", net.profiles, "info"),
    kpiRow("Регистрация в ProjectVPN", `${net.registered} из ${net.participants}`),
    kpiRow("Продажи", "Закрыты"),
    kpiRow("Платные подписки", summary.covered),
  ].join(""));
  const node = () => panel("Нидерланды", [
    kpiRow("Вход VPN", status, tone),
    kpiRow("Получено", bytes(net.received)),
    kpiRow("Отправлено", bytes(net.sent)),
    kpiRow("Сводка узла", measured),
  ].join(""));
  const control = () => panel("Яндекс", [
    kpiRow("Панель Family", "Доступна", "success"),
    kpiRow("API ProjectVPN", "Доступен", "success"),
    kpiRow("Сводка группы", formatTermDate(net.as_of)),
    kpiRow("Рассылки ProjectVPN", "Выключены"),
  ].join(""));
  const inventory = () => panel("Коммерческие места", [
    kpiRow("Свободно в пулах", capacity.free),
    kpiRow("В резерве", capacity.held),
    kpiRow("Ожидают выдачи", capacity.waiting),
  ].join(""));
  const traffic = () => `<div class="grid-4" aria-label="Сеть Family">
    ${statCard("Профили VPN", net.profiles, "В закрытой группе")}
    ${statCard("Вход в Нидерландах", status, measured)}
    ${statCard("Получено", bytes(net.received), "С начала учёта")}
    ${statCard("Отправлено", bytes(net.sent), "С начала учёта")}
  </div>`;
  const profiles = () => renderTable({
    route: "family", rows: buyers, columns: [
      { label: "Клиент", render: row => titleCell(participant(row.slot), "Администратор") },
      { label: "Профиль", render: row => titleCell(name(row.slot), "Нидерланды") },
      { label: "Доступ", render: () => titleCell("Без оплаты", "Назначен владельцу") },
      { label: "Заказы", render: row => String(row.orders.length) },
    ],
  });
  const grid = (left, right) => `<div class="grid-2">${left}${right}</div>`;
  const hint = () => alertBox("info", "Личные данные", "Ключ, QR-код и трафик отдельного профиля видны только владельцу в Telegram.");
  const warning = () => net.online ? "" : alertBox(tone, status, net.online === null
    ? "От узла нет свежей сводки. Текущее состояние подключения неизвестно."
    : "Узел сообщил, что вход VPN недоступен. Проверьте раздел «Узлы».");
  const sections = {
    dashboard: () =>
      heading("Единая панель управления", "Закрытая группа Family. Продажи выключены.",
        link("clients", "Клиенты", true) + link("servers", "Серверы") + link("vpn", "Профили")) +
      warning() + traffic() + grid(access(), control()) +
      `<details class="card card-body"><summary>Платежи, возвраты и сроки</summary>${renderPilotSummary()}</details>`,
    clients: () =>
      heading("Участники Family", "Номера участников соответствуют профилям в закрытой группе.", link("subscriptions", "Подписки")) +
      profiles() + hint(),
    servers: () =>
      heading("Серверы Family", "Яндекс обслуживает панель и API. VPN-подключения проходят через Нидерланды.", link("nodes", "К узлу")) +
      grid(control(), node()),
    nodes: () =>
      heading("Узел Family NL", "Трафик всех профилей группы с момента включения счётчиков. Личные подключения вне Family сюда не входят.", link("vpn", "Профили")) +
      warning() + grid(node(), access()),
    capacity: () =>
      heading("Места и выдача", "Бесплатные профили назначены отдельно от коммерческих мест.", link("plans", "Тарифы")) +
      grid(access(), inventory()) + profiles(),
    plans: () =>
      heading("Условия доступа", "В закрытой группе доступен только бесплатный профиль. Продажи и продления отключены.", link("subscriptions", "Подписки")) +
      panel("Family NL", kpiRow("Профиль на участника", "Один") + kpiRow("Стоимость", "Бесплатно") +
        kpiRow("Назначено", net.profiles) + kpiRow("Автосписание", "Нет")),
    payments: () =>
      heading("Заказы ProjectVPN", "Здесь учитываются только заказы участников группы. Счета других услуг ведутся в Family.", link("finance", "Сверка")) +
      renderTable({ route: "family", rows: orders,
        empty: emptyState("Заказов пока нет", "Бесплатные профили выдаются без платежа."),
        columns: [
          { label: "Заказ", render: row => titleCell("№ " + row.id, formatTermDate(row.created)) },
          { label: "Клиент", render: row => escapeHtml(participant(row.slot)) },
          { label: "Состояние", render: row => titleCell(row.state, row.issuance) },
          { label: "Сумма", render: row => escapeHtml(formatMoney(row.amount_minor, row.currency)) },
          { label: "Возврат", render: row => escapeHtml(formatMoney(row.refunded_minor, row.currency)) },
        ] }),
    finance: () =>
      heading("Сверка платежей", "Показаны только подтверждённые операции ProjectVPN.", link("payments", "Заказы")) +
      renderPilotSummary(),
    subscriptions: () =>
      heading("Подписки и доступ", "Бесплатные профили не создают оплаченный период и не требуют продления.", link("plans", "Условия")) +
      profiles() + renderPilotSummary(),
    vpn: () =>
      heading("Конфигурации Family NL", "Каждому участнику назначен отдельный профиль.", link("help", "Как подключиться", true)) +
      profiles() + hint(),
    tasks: () =>
      heading("Очередь выдачи", "В закрытом режиме узел использует заранее выданные профили. Задания коммерческого агента здесь недоступны.", link("capacity", "Места")) +
      grid(inventory(), panel("Уведомления ProjectVPN", kpiRow("Рассылка", "Выключена") +
        kpiRow("Ожидают отправки", notifications.pending) + kpiRow("Статус требует проверки", notifications.uncertain))),
    system: () =>
      heading("Состояние системы", "Панель читает данные ProjectVPN через защищённый вход Family.", link("servers", "Серверы")) +
      grid(control(), node()) + warning(),
    help: () =>
      heading("Как подключиться", "Каждый участник получает свой профиль в личном чате с ботом Family.") +
      grid(panel("На этом устройстве", "<p>Откройте «VPN» → «Как подключиться» и выберите платформу. Нажмите «Получить ключ», скопируйте его и импортируйте в Happ или Hiddify.</p>"),
        panel("С другого экрана", "<p>В личном кабинете VPN нажмите «Показать QR-код». Отсканируйте его приложением на своём устройстве. После импорта удалите сообщение с кодом.</p>")) +
      panel("Проверка и поддержка", "<p>Включите профиль Family NL и откройте страницу в браузере. Через минуту обновите кабинет бота и проверьте трафик. При сбое выберите «Поддержка VPN», укажите устройство и этап. Не пересылайте ключ или QR-код.</p>"),
  };
  return `<div class="stack-lg">${sections[ui.state.route]()}</div>`;
}

export function start(ui) {
  const { $, state, renderNav, getRouteFromHash, openMobileMenu, closeMobileMenu } = ui;
  const main = $("#main-content");
  const refresh = $("#refresh-button");
  const logout = $("#logout-button");
  const sidebar = $("#sidebar");
  const menu = $("#mobile-menu-button");
  let snapshot = null;
  let activity = Date.now();
  let stopped = false;
  let busy = false;
  let generation = 0;
  let timer;
  $(".brand-mark", sidebar).textContent = "S";
  $(".sidebar-brand strong").textContent = "Soter";
  $(".sidebar-brand span").textContent = "ProjectVPN";
  $(".sidebar-card", sidebar).innerHTML = '<a class="btn btn-secondary btn-block" href="/#vpn">← Вернуться в Family</a>';
  ui.showApp();

  function render() {
    state.route = getRouteFromHash();
    renderNav();
    const meta = ui.routeInfo();
    $("#page-title").textContent = meta.title;
    $("#page-kicker").textContent = meta.kicker;
    document.title = meta.title + " · Soter";
    if (snapshot) {
      const wasOpen = Boolean($("details[open]", main));
      main.innerHTML = pages(ui, snapshot);
      const details = $("details", main);
      if (details) details.open = wasOpen;
    }
    else main.innerHTML = busy ? ui.renderSkeletonPage() : ui.alertBox("warning", "Не удалось получить данные",
      "Обновите страницу или вернитесь в Family. Состояние узла и платежей неизвестно.");
  }

  function clear() {
    generation++;
    snapshot = null;
    state.data = {};
    main.replaceChildren();
  }

  async function update() {
    if (stopped || busy || document.hidden) return;
    busy = true;
    const request = ++generation;
    refresh.disabled = true;
    if (!snapshot) render();
    try {
      const result = await fetch(API, { ...SESSION, signal: AbortSignal.timeout(10000) });
      if (request !== generation) return;
      if (result.status === 401) return location.replace("/#soter");
      if (result.status === 403 || result.status === 404) return location.replace("/");
      if (!result.ok) throw Error();
      const data = await result.json();
      if (request !== generation) return;
      snapshot = data;
      state.data = { runtime: { closed_beta: true }, groupSummary: data.summary };
    } catch {
      if (request !== generation) return;
      snapshot = null;
      state.data = {};
    } finally {
      if (request === generation) {
        busy = false;
        refresh.disabled = false;
        render();
      }
    }
  }

  async function leave() {
    if (stopped) return;
    stopped = true;
    clearInterval(timer);
    clear();
    try {
      const session = await fetch("/api/session", { ...SESSION, signal: AbortSignal.timeout(6000) });
      if (session.status === 401) return location.replace("/");
      if (!session.ok) throw Error();
      const { csrf } = await session.json();
      const result = await fetch("/api/logout", { ...SESSION, method: "POST", body: "{}",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        signal: AbortSignal.timeout(6000) });
      if (!result.ok && result.status !== 401) throw Error();
      location.replace("/");
    } catch {
      stopped = false;
      refresh.disabled = true;
      main.innerHTML = ui.alertBox("warning", "Выход не подтверждён", "Проверьте связь и снова нажмите «Выйти».");
    }
  }

  function active() {
    if (Date.now() - activity >= IDLE) void leave();
    else activity = Date.now();
  }

  window.addEventListener("hashchange", () => {
    closeMobileMenu();
    if (stopped) return;
    render();
    main.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  });
  window.addEventListener("pagehide", clear);
  window.addEventListener("pageshow", e => { if (e.persisted) location.reload(); });
  for (const event of ["keydown", "pointerdown", "wheel"]) {
    window.addEventListener(event, active, { passive: true });
  }
  menu.addEventListener("click", openMobileMenu);
  $("#mobile-backdrop").addEventListener("click", closeMobileMenu);
  sidebar.addEventListener("click", e => { if (e.target.closest("a")) closeMobileMenu(); });
  document.addEventListener("keydown", e => { if (e.key === "Escape") closeMobileMenu(); });
  main.addEventListener("click", e => {
    const button = e.target.closest('[data-action="setPage"]');
    if (!button) return;
    state.pagination.family = Number(button.dataset.page);
    render();
  });
  document.addEventListener("visibilitychange", () => {
    if (Date.now() - activity >= IDLE) void leave();
    else if (!document.hidden) void update();
  });
  refresh.addEventListener("click", update);
  logout.addEventListener("click", leave);
  timer = setInterval(() => {
    if (Date.now() - activity >= IDLE) void leave();
    else void update();
  }, REFRESH);
  void update();
}
