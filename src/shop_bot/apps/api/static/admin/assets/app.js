(() => {
  "use strict";

  const $ = (selector, scope = document) => scope.querySelector(selector);
  const $$ = (selector, scope = document) => Array.from(scope.querySelectorAll(selector));

  class ApiProblem extends Error {
    constructor(message, status = 0, detail = null) {
      super(message);
      this.name = "ApiProblem";
      this.status = status;
      this.detail = detail;
    }
  }

  const familySession = document.documentElement.hasAttribute("data-family-session");
  const STORAGE_KEY = "shopbot-admin-token";
  const SERVER_PAGE_SIZE = 50;
  const SERVER_PAGINATED_DATASETS = new Set([
    "subscriptions",
    "vpn",
    "payments",
    "finance",
    "nodes",
    "tasks",
  ]);
  const DATASETS = [
    ["tariffs", "/admin/tariffs"],
    ["servers", "/admin/servers"],
    ["endpoints", "/admin/server-endpoints"],
    ["subscriptions", "/admin/subscriptions"],
    ["vpn", "/admin/vpn-configurations"],
    ["expiry", "/admin/vpn-expiry/metrics"],
    ["payments", "/admin/payment-orders"],
    ["finance", "/admin/payment-cases"],
    ["reports", "/admin/payment-reports"],
    ["capacity", "/admin/capacity"],
    ["runtime", "/admin/runtime"],
    ["requests", "/admin/pilot/requests"],
    ["groupSummary", "/admin/pilot/summary"],
    ["messages", "/admin/notifications"],
    ["opsAlerts", "/admin/operations/alerts"],
    ["nodes", "/admin/nodes"],
    ["tasks", "/admin/nodes/tasks"],
    ["live", "/health/live", { public: true }],
    ["ready", "/health/ready", { public: true }],
  ];

  const NAV_ITEMS = [
    { key: "dashboard", label: "Dashboard", icon: "⌁", title: "Dashboard", kicker: "Обзор" },
    { key: "clients", label: "Клиенты", icon: "👥", title: "Клиенты", kicker: "Пользователи" },
    { key: "servers", label: "Серверы", icon: "▦", title: "Серверы", kicker: "Инфраструктура" },
    { key: "nodes", label: "Узлы", icon: "◆", title: "Узлы", kicker: "Multinode" },
    { key: "capacity", label: "Места", icon: "◫", title: "Места и выдача", kicker: "Продажи" },
    { key: "plans", label: "Тарифы", icon: "₽", title: "Тарифы", kicker: "Продажи" },
    { key: "payments", label: "Платежи", icon: "↗", title: "Платежи", kicker: "Финансы" },
    { key: "finance", label: "Сверка", icon: "≋", title: "Сверка платежей", kicker: "Финансы" },
    { key: "subscriptions", label: "Подписки", icon: "◴", title: "Подписки", kicker: "Доступ" },
    { key: "vpn", label: "VPN-конфиги", icon: "⌘", title: "VPN-конфиги", kicker: "Доступы" },
    { key: "tasks", label: "Задачи", icon: "↻", title: "Задачи узлов", kicker: "Очередь" },
    { key: "system", label: "Система", icon: "⚙", title: "Система", kicker: "Настройки" },
    { key: "help", label: "Справка", icon: "?", title: "Справка", kicker: "Документация" },
  ];

  const state = {
    token: familySession ? "" : sessionStorage.getItem(STORAGE_KEY) || "",
    route: "dashboard",
    loading: false,
    data: {},
    errors: {},
    search: {},
    filters: {},
    pagination: {},
    serverPagination: {},
    lastLoadedAt: null,
    financeOperator: "",
  };

  const PAGE_RENDERERS = {
    dashboard: renderDashboard,
    clients: renderClients,
    servers: renderServers,
    nodes: renderNodes,
    plans: renderPlans,
    payments: renderPayments,
    finance: renderFinance,
    capacity: renderCapacity,
    subscriptions: renderSubscriptions,
    vpn: renderVpn,
    tasks: renderTasks,
    system: renderSystem,
    help: renderHelp,
  };

  document.addEventListener("DOMContentLoaded", init);

  function init() {
    if (familySession) {
      // Only the session adapter handles events in private mode. No token or mutation handlers.
      import("/admin-ui/assets/family.js").then(({ start }) => start({
        $, state, renderNav, getRouteFromHash, openMobileMenu, closeMobileMenu,
        showApp, renderSkeletonPage, renderTable, pageHeader, statCard, kpiRow, titleCell,
        alertBox, emptyState, renderPilotSummary, formatTermDate, formatMoney, escapeHtml,
        routeInfo: () => NAV_ITEMS.find(item => item.key === state.route) || NAV_ITEMS[0],
      })).catch(() => {
        $("#app-shell").classList.add("is-hidden");
        $("#login-view").classList.remove("is-hidden");
        $("#login-view").textContent = "Не удалось открыть Soter. Обновите страницу для повторного входа.";
      });
      return;
    }
    renderNav();
    bindGlobalEvents();
    window.setInterval(checkDutyAlerts, 60000);
    state.route = getRouteFromHash();
    window.addEventListener("hashchange", () => {
      state.route = getRouteFromHash();
      closeMobileMenu();
      renderRoute();
    });

    if (state.token) {
      showApp();
      loadAllData().then(renderRoute);
    } else {
      showLogin();
    }
  }

  function bindGlobalEvents() {
    $("#login-form").addEventListener("submit", handleLogin);
    $("#logout-button").addEventListener("click", logout);
    $("#refresh-button").addEventListener("click", () => refreshData(true));
    $("#mobile-menu-button").addEventListener("click", openMobileMenu);
    $("#mobile-backdrop").addEventListener("click", closeMobileMenu);

    $("#main-content").addEventListener("click", handleMainClick);
    $("#main-content").addEventListener("input", handleMainInput);
    $("#main-content").addEventListener("change", handleMainChange);
    $("#main-content").addEventListener("submit", searchFinance);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && $("#modal-root").innerHTML.trim()) {
        closeDialog();
      }
    });
  }

  async function handleLogin(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const input = $("#admin-token");
    const token = input.value.trim();
    if (!token) {
      showToast("danger", "Введите токен", "Admin API token обязателен для доступа к панели.");
      input.focus();
      return;
    }

    const submit = form.querySelector("button[type='submit']");
    setButtonPending(submit, true, "Проверяем...");
    state.token = token;
    try {
      await apiRequest("/admin/tariffs");
      sessionStorage.setItem(STORAGE_KEY, token);
      showApp();
      showToast("success", "Доступ открыт", "Токен принят. Загружаю данные панели.");
      await loadAllData();
      renderRoute();
    } catch (error) {
      state.token = "";
      sessionStorage.removeItem(STORAGE_KEY);
      showToast("danger", "Не удалось войти", humanizeError(error));
      input.focus();
    } finally {
      setButtonPending(submit, false);
    }
  }

  function showLogin() {
    $("#login-view").classList.remove("is-hidden");
    $("#app-shell").classList.add("is-hidden");
    setTimeout(() => $("#admin-token")?.focus(), 0);
  }

  function showApp() {
    $("#login-view").classList.add("is-hidden");
    $("#app-shell").classList.remove("is-hidden");
  }

  function logout() {
    state.token = "";
    state.data = {};
    state.financeOperator = "";
    state.search = {};
    state.filters = {};
    closeDialog();
    state.errors = {};
    state.serverPagination = {};
    sessionStorage.removeItem(STORAGE_KEY);
    closeMobileMenu();
    showLogin();
    showToast("info", "Вы вышли", "Токен удалён из текущей сессии браузера.");
  }

  async function refreshData(showMessage = false) {
    const button = $("#refresh-button");
    setButtonPending(button, true, "Обновляем...");
    try {
      await loadAllData();
      renderRoute();
      if (showMessage) {
        showToast("success", "Данные обновлены", "Панель получила актуальные данные из API.");
      }
    } catch (error) {
      showToast("danger", "Ошибка обновления", humanizeError(error));
    } finally {
      setButtonPending(button, false);
    }
  }

  async function loadAllData() {
    if (!state.token) {
      return;
    }
    state.loading = true;
    renderRoute();

    const results = await Promise.all(
      DATASETS.map(async (dataset) => {
        try {
          return await fetchDataset(dataset);
        } catch (error) {
          return { key: dataset[0], error };
        }
      }),
    );

    const nextErrors = {};
    for (const result of results) {
      if (result.error) {
        nextErrors[result.key] = result.error;
        if (!Array.isArray(state.data[result.key])) {
          state.data[result.key] = result.key === "live" || result.key === "ready" ? null : [];
        }
      } else {
        state.data[result.key] = result.data;
        if (result.page) {
          state.serverPagination[result.key] = result.page;
        }
      }
    }
    state.errors = nextErrors;
    state.lastLoadedAt = new Date();
    state.loading = false;

    if (Object.values(nextErrors).some((error) => error.status === 401)) {
      logout();
      showToast("danger", "Сессия не авторизована", "Проверьте ADMIN_API_TOKEN и войдите снова.");
    }
  }

  async function fetchDataset([key, path, options]) {
    const requestedPage = SERVER_PAGINATED_DATASETS.has(key) ? getServerPage(key) : null;
    const requestPath = requestedPage
      ? `${path}?limit=${SERVER_PAGE_SIZE}&offset=${requestedPage.offset}`
      : path;
    const filter = key === "finance"
      ? `&q=${encodeURIComponent(state.search.finance || "")}&state=${encodeURIComponent(getFilter("finance", "status", "active"))}`
      : "";
    const result = await apiRequest(requestPath + filter, {}, { ...(options || {}), requestedPage });
    if (requestedPage) {
      return { key, data: result.data, page: result.page };
    }
    return { key, data: result };
  }

  async function apiRequest(path, options = {}, endpointOptions = {}) {
    const headers = new Headers(options.headers || {});
    const hasBody = Boolean(options.body);
    if (hasBody && !(options.body instanceof FormData)) {
      headers.set("Content-Type", "application/json");
    }
    if (!endpointOptions.public && state.token) {
      headers.set("X-Admin-Token", state.token);
    }

    let response;
    try {
      response = await fetch(path, { ...options, headers });
    } catch (error) {
      throw new ApiProblem("Network error", 0, error);
    }

    const contentType = response.headers.get("content-type") || "";
    const raw = await response.text();
    let payload = raw;
    if (raw && contentType.includes("application/json")) {
      try {
        payload = JSON.parse(raw);
      } catch {
        payload = raw;
      }
    }

    if (!response.ok) {
      const detail = payload && typeof payload === "object" ? payload.detail : payload;
      throw new ApiProblem(String(detail || response.statusText), response.status, detail);
    }
    const data = payload || null;
    if (endpointOptions.requestedPage) {
      const requestedPage = endpointOptions.requestedPage;
      return {
        data,
        page: {
          limit: pageHeaderNumber(response, "X-Page-Limit", requestedPage.limit),
          offset: pageHeaderNumber(response, "X-Page-Offset", requestedPage.offset),
          hasMore: (response.headers.get("X-Has-More") || "").toLowerCase() === "true",
          itemCount: Array.isArray(data) ? data.length : 0,
        },
      };
    }
    return data;
  }

  function pageHeaderNumber(response, name, fallback) {
    const raw = response.headers.get(name);
    if (raw === null) return fallback;
    const value = Number(raw);
    return Number.isInteger(value) && value >= 0 ? value : fallback;
  }

  function renderNav() {
    const nav = $("#sidebar-nav");
    nav.innerHTML = NAV_ITEMS.map((item) => {
      const active = item.key === state.route ? " is-active" : "";
      return `
        <a class="nav-item${active}" href="#/${item.key}" aria-current="${active ? "page" : "false"}">
          <span class="nav-icon" aria-hidden="true">${item.icon}</span>
          <span>${escapeHtml(item.label)}</span>
          ${item.key === "finance" && state.data.reports?.overdue
            ? `<span class="badge badge-danger" aria-label="Просрочено">${Number(state.data.reports.overdue)}</span>` : ""}
        </a>
      `;
    }).join("");
  }

  function renderRoute() {
    if (!state.token) {
      return;
    }
    renderNav();
    const page = NAV_ITEMS.find((item) => item.key === state.route) || NAV_ITEMS[0];
    $("#page-title").textContent = page.title;
    $("#page-kicker").textContent = page.kicker;

    const main = $("#main-content");
    if (state.loading && !hasLoadedCoreData()) {
      main.innerHTML = renderSkeletonPage();
      return;
    }

    const renderer = PAGE_RENDERERS[state.route] || renderDashboard;
    main.innerHTML = renderer();
    main.focus({ preventScroll: true });
  }

  function hasLoadedCoreData() {
    return ["tariffs", "servers", "payments", "subscriptions"].some((key) => key in state.data);
  }

  function getRouteFromHash() {
    const route = window.location.hash.replace(/^#\/?/, "").trim() || "dashboard";
    return NAV_ITEMS.some((item) => item.key === route) ? route : "dashboard";
  }

  function openMobileMenu() {
    $("#sidebar").classList.add("is-open");
    $("#mobile-backdrop").hidden = false;
  }

  function closeMobileMenu() {
    $("#sidebar").classList.remove("is-open");
    $("#mobile-backdrop").hidden = true;
  }

  function handleMainClick(event) {
    const button = event.target.closest("[data-action]");
    if (!button) {
      return;
    }
    const action = button.dataset.action;
    const id = button.dataset.id;
    const secondaryId = button.dataset.secondaryId;

    const actions = {
      createTariff: openTariffDialog,
      createServer: openServerDialog,
      createEndpoint: openEndpointDialog,
      createNode: openNodeDialog,
      reconcile: () => confirmServerAction({
        title: "Запустить сверку подписок?",
        message: "Система проверит истёкшие подписки и поставит нужные задачи в очередь.",
        confirmLabel: "Запустить сверку",
        run: () => apiRequest("/admin/reconcile", { method: "POST" }),
        success: "Сверка подписок запущена.",
      }),
      markPaid: () => markPaymentPaid(Number(id)),
      financeDetail: () => openFinanceCase(Number(id)),
      pilotAction: () => openPilotAction(),
      takeAlert: () => takeAlert(id, Number(secondaryId)),
      capacitySales: () => openCapacityAction(Number(id)),
      compensate: () => openCapacityAction(null),
      recordRefund: () => openRefundForm(Number(id)),
      orderOperations: () => openOrderOperations(Number(id)),
      findOrder: openOrderSearch,
      provision: () => provisionSubscription(Number(id)),
      checkExpiry: () => openExpiryDialog(Number(id), "check"),
      retryExpiry: () => openExpiryDialog(Number(id), "retry"),
      revokeVpn: () => revokeVpnConfiguration(Number(id)),
      syncNode: () => syncNode(Number(id)),
      dispatchTask: () => dispatchTask(Number(id)),
      retryLoad: () => refreshData(true),
      copyText: () => copyToClipboard(button.dataset.copy || ""),
      setTab: () => {
        setFilter(state.route, "tab", id);
        renderRoute();
      },
      clientProvision: () => provisionSubscription(Number(secondaryId)),
      setPage: () => {
        state.pagination[button.dataset.routePage] = Number(button.dataset.page || 1);
        renderRoute();
      },
      changeServerPage: () => changeServerPage(
        button.dataset.pageDataset,
        button.dataset.pageDirection,
        button,
      ),
    };

    if (actions[action]) {
      actions[action]();
    }
  }

  function handleMainInput(event) {
    const input = event.target.closest("[data-search]");
    if (!input) {
      return;
    }
    state.search[input.dataset.search] = input.value;
    state.pagination[input.dataset.search] = 1;
    renderRoute();
  }

  function handleMainChange(event) {
    const control = event.target.closest("[data-filter]");
    if (!control) {
      return;
    }
    const [route, key] = control.dataset.filter.split(":");
    setFilter(route, key, control.value);
    renderRoute();
  }

  function setFilter(route, key, value) {
    state.filters[route] = { ...(state.filters[route] || {}), [key]: value };
    state.pagination[route] = 1;
  }

  function getFilter(route, key, fallback = "all") {
    return state.filters[route]?.[key] || fallback;
  }

  function data(key) {
    const value = state.data[key];
    return Array.isArray(value) ? value : [];
  }

  function getServerPage(key) {
    return state.serverPagination[key] || {
      limit: SERVER_PAGE_SIZE,
      offset: 0,
      hasMore: false,
      itemCount: 0,
    };
  }

  async function changeServerPage(key, direction, button) {
    if (!SERVER_PAGINATED_DATASETS.has(key)) return;
    const dataset = DATASETS.find(([datasetKey]) => datasetKey === key);
    if (!dataset) return;

    const currentPage = getServerPage(key);
    if (direction === "next" && !currentPage.hasMore) return;
    const nextOffset = direction === "next"
      ? currentPage.offset + SERVER_PAGE_SIZE
      : Math.max(currentPage.offset - SERVER_PAGE_SIZE, 0);
    if (nextOffset === currentPage.offset) return;

    state.serverPagination[key] = { ...currentPage, offset: nextOffset };
    setButtonPending(button, true, "Загружаем...");
    try {
      const result = await fetchDataset(dataset);
      state.data[key] = result.data;
      state.serverPagination[key] = result.page;
      const nextErrors = { ...state.errors };
      delete nextErrors[key];
      state.errors = nextErrors;
      state.lastLoadedAt = new Date();
      renderRoute();
    } catch (error) {
      state.serverPagination[key] = currentPage;
      state.errors = { ...state.errors, [key]: error };
      showToast("danger", "Страница не загрузилась", humanizeError(error));
    } finally {
      if (document.body.contains(button)) setButtonPending(button, false);
    }
  }

  function takeAlert(name, started) {
    const item = state.data.opsAlerts?.alerts?.find(row => row.name === name && row.started === started);
    if (!item || item.status !== "firing" || item.acknowledgement) return;
    openDialog({
      title: "Принять тревогу", subtitle: item.title,
      body: `<form id="take-alert" class="stack">${operatorField()}<p>${escapeHtml(item.action)}</p></form>`,
      footer: `<button type="button" class="btn btn-ghost" data-dialog-close>Отмена</button>
               <button type="submit" class="btn btn-primary" form="take-alert">Взять в работу</button>`,
      onMount: (root) => {
        const form = $("#take-alert", root);
        form.addEventListener("submit", async event => {
          event.preventDefault();
          const body = { ...getFormPayload(form), started };
          await submitDialogForm(form, async () => {
            await apiRequest(`/admin/operations/alerts/${encodeURIComponent(name)}/acknowledge`,
              { method: "POST", body: JSON.stringify(body) });
            state.financeOperator = body.operator;
            await refreshAfterMutation("Тревога принята", item.title);
          });
        });
      },
    });
  }

  function renderDutyIncidents() {
    const data = state.data.opsAlerts;
    if (state.errors.opsAlerts) return alertBox("warning", "Оповещения недоступны", "Проверьте связь с журналом дежурного.");
    if (!data?.enabled || !data.alerts?.length) return "";
    return `<section class="stack-sm" aria-label="События дежурного"><h2 class="card-title">События дежурного</h2>${
      data.alerts.map((item) => {
        const active = item.status === "firing";
        const when = new Date((active ? item.started : item.ended) * 1000).toLocaleString("ru-RU");
        const chart = data.grafana ? `<a class="btn btn-secondary btn-sm" target="_blank" rel="noopener noreferrer"
          href="${escapeAttr(data.grafana)}/d/${encodeURIComponent(item.dashboard)}">Открыть графики</a>` : "";
        return `<div class="card stack-sm">${alertBox(active ? "warning" : "info",
          `${active ? "Тревога" : "Восстановлено"} · ${item.title}`,
          `${when} · ${active ? item.action : "Показатели вернулись в норму."}`)}
          <div class="actions">${chart}
            ${item.acknowledgement ? `<span class="muted">Дежурный · ${escapeHtml(item.acknowledgement.operator)}</span>` :
            active ? `<button type="button" class="btn btn-primary btn-sm" data-action="takeAlert"
              data-id="${escapeAttr(item.name)}" data-secondary-id="${Number(item.started)}">Взять в работу</button>` : ""}
          </div></div>`;
      }).join("")
    }</section>`;
  }

  function renderDashboard() {
    const tariffs = data("tariffs");
    const servers = data("servers");
    const endpoints = data("endpoints");
    const subscriptions = data("subscriptions");
    const vpn = data("vpn");
    const payments = data("payments");
    const nodes = data("nodes");
    const tasks = data("tasks");
    const paidPayments = payments.filter(isPaidOrder);
    const revenue = revenueByCurrency(paidPayments);
    const activeSubscriptions = subscriptions.filter((item) => subscriptionStatus(item) === "active");
    const activeVpn = vpn.filter((item) => item.status === "active");
    const onlineNodes = nodes.filter((node) => getNodeStatus(node) === "online");
    const pendingTasks = tasks.filter((task) => ["pending", "retrying"].includes(String(task.status)));

    const warnings = [];
    if (state.data.runtime?.new_sales_paused) warnings.push("Новые продажи приостановлены. Продления и обработка принятых заказов продолжаются.");
    if (state.data.reports?.overdue) warnings.push(`В разделе «Сверка» дежурного ждут просроченные случаи — ${state.data.reports.overdue}.`);
    if (!tariffs.length) warnings.push("Создайте первый тариф, чтобы бот мог продавать подписки.");
    if (!servers.length) warnings.push("Добавьте сервер с публичным VLESS host.");
    if (!endpoints.length) warnings.push("Добавьте endpoint, чтобы выдавать рабочие конфигурации.");
    if (nodes.length && onlineNodes.length === 0) warnings.push("На загруженной странице нет online-узлов.");
    if (state.errors.ready) warnings.push("Readiness-проверка API не прошла: БД или Redis могут быть недоступны.");

    return `
      ${pageHeader({
        title: "Единая панель управления",
        description: "Ключевые метрики, быстрые действия и состояние multinode-инфраструктуры.",
        actions: `
          <button class="btn btn-primary" type="button" data-action="createTariff">Создать тариф</button>
          <button class="btn btn-secondary" type="button" data-action="createServer">Добавить сервер</button>
          <button class="btn btn-secondary" type="button" data-action="createNode">Добавить узел</button>
        `,
      })}
      ${renderErrorSummary()}
      ${renderPilotControl(true)}
      ${renderPilotSummary()}
      ${renderDutyIncidents()}
      ${warnings.length ? alertBox("warning", "Что требует внимания", warnings.join(" ")) : ""}
      <section class="grid-4" aria-label="Ключевые метрики">
        ${statCard("Активные подписки", activeSubscriptions.length, "На загруженной странице")}
        ${statCard("VPN-конфиги", activeVpn.length, "Активные на загруженной странице")}
        ${statCard("Оплачено", revenue, `${paidPayments.length} на загруженной странице`)}
        ${statCard("Узлы онлайн", `${onlineNodes.length}/${nodes.length || 0}`, `${pendingTasks.length} задач на загруженной странице`)}
      </section>
      <section class="grid-2 mt-5">
        <div class="card">
          <div class="card-header">
            <div>
              <h2 class="card-title">Быстрые действия</h2>
              <p class="card-subtitle">Главные операции вынесены наверх, редкие действия спрятаны глубже.</p>
            </div>
          </div>
          <div class="card-body">
            <div class="grid-2">
              <button class="btn btn-primary" type="button" data-action="createEndpoint">Добавить endpoint</button>
              <button class="btn btn-secondary" type="button" data-action="reconcile">Сверить подписки</button>
              <a class="btn btn-secondary" href="#/payments">Проверить платежи</a>
              <a class="btn btn-secondary" href="#/tasks">Открыть очередь</a>
            </div>
          </div>
        </div>
        <div class="card">
          <div class="card-header">
            <div>
              <h2 class="card-title">Состояние системы</h2>
              <p class="card-subtitle">Health checks и свежесть данных.</p>
            </div>
            ${state.data.ready && !state.errors.ready ? badge("ready", "success") : badge("attention", "warning")}
          </div>
          <div class="card-body kpi-list">
            ${kpiRow("API live", state.errors.live ? "Недоступно" : "OK", state.errors.live ? "danger" : "success")}
            ${kpiRow("API ready", state.errors.ready ? "Проверьте БД/Redis" : "OK", state.errors.ready ? "warning" : "success")}
            ${kpiRow("Серверы", `${servers.filter((server) => server.is_enabled).length}/${servers.length} включены`, "info")}
            ${kpiRow("Обновлено", state.lastLoadedAt ? formatDateTime(state.lastLoadedAt) : "ещё нет", "neutral")}
          </div>
        </div>
      </section>
      <section class="grid-2 mt-5">
        ${recentPaymentsCard(payments)}
        ${nodeOverviewCard(nodes, tasks)}
      </section>
    `;
  }

  function recentPaymentsCard(payments) {
    const items = payments.slice(0, 6);
    return `
      <div class="card">
        <div class="card-header">
          <div>
            <h2 class="card-title">Платежи на текущей странице</h2>
            <p class="card-subtitle">Первые шесть записей загруженной страницы.</p>
          </div>
          <a class="btn btn-ghost btn-sm" href="#/payments">Открыть платежи</a>
        </div>
        <div class="card-body">
          ${items.length ? `<div class="timeline">${items.map((order) => `
            <div class="timeline-item">
              <span class="status-dot status-${statusTone(order.status)}" aria-hidden="true"></span>
              <div class="timeline-content">
                <strong>${formatMoney(order.amount_minor, order.currency)} · заказ #${escapeHtml(order.payment_order_id)}</strong>
                <span>${humanStatus(order.status)} · пользователь #${escapeHtml(order.user_id)} · ${formatDateTime(order.created_at)}</span>
              </div>
            </div>
          `).join("")}</div>` : emptyState("На загруженной странице платежей нет", "Откройте список платежей и перейдите на другую страницу.", "↗")}
        </div>
      </div>
    `;
  }

  function nodeOverviewCard(nodes, tasks) {
    const items = nodes.slice(0, 6);
    return `
      <div class="card">
        <div class="card-header">
          <div>
            <h2 class="card-title">Узлы и очередь</h2>
            <p class="card-subtitle">Сводка по загруженным страницам multinode-контура.</p>
          </div>
          <a class="btn btn-ghost btn-sm" href="#/nodes">Открыть узлы</a>
        </div>
        <div class="card-body">
          ${items.length ? `<div class="timeline">${items.map((node) => `
            <div class="timeline-item">
              <span class="status-dot status-${statusTone(getNodeStatus(node))}" aria-hidden="true"></span>
              <div class="timeline-content">
                <strong>${escapeHtml(node.display_name || node.node_key)} ${badge(getNodeStatus(node))}</strong>
                <span>${escapeHtml(node.api_base_url || "API URL не задан")} · задач на странице: ${tasks.filter((task) => Number(task.node_id) === Number(node.node_id)).length}</span>
              </div>
            </div>
          `).join("")}</div>` : emptyState("На загруженной странице узлы не найдены", "Откройте список узлов или добавьте новый node-agent.", "◆", `<button class="btn btn-primary" type="button" data-action="createNode">Добавить узел</button>`)}
        </div>
      </div>
    `;
  }

  function renderClients() {
    const rows = buildClientRows();
    const filtered = applySearchAndStatus("clients", rows, (row) => [
      row.user_id,
      row.last_tariff,
      row.status,
    ].join(" "));
    return `
      ${pageHeader({
        title: "Клиенты",
        description: "Сводка собрана только из текущих загруженных страниц подписок, заказов и VPN-конфигураций.",
        actions: `<a class="btn btn-secondary" href="#/subscriptions">Открыть подписки</a>`,
      })}
      ${filterBar("clients", { placeholder: "Поиск по user ID, тарифу или статусу", statusOptions: statusOptions(["all", "active", "scheduled", "expired", "ended", "cancelled", "paused"]) })}
      ${renderTable({
        route: "clients",
        rows: filtered,
        empty: emptyState("На загруженных страницах клиенты не найдены", "Перейдите по страницам исходных списков, чтобы просмотреть другие записи.", "👥"),
        columns: [
          { label: "Клиент", render: (row) => titleCell(`Пользователь #${row.user_id}`, `${row.orders} заказов · ${row.configs} VPN-конфигов`) },
          { label: "Статус", render: (row) => badge(row.status) },
          { label: "Тариф", render: (row) => titleCell(row.last_tariff || "Тариф не найден", `${row.subscriptions} подписок`) },
          { label: "Срок доступа", render: subscriptionTerm },
          { label: "Последняя активность", render: (row) => formatDateTime(row.last_activity) },
          { label: "Действия", render: (row) => row.active_subscription_id ? `<button class="btn btn-secondary btn-sm" type="button" data-action="clientProvision" data-secondary-id="${row.active_subscription_id}">Выдать доступ</button>` : `<span class="muted">Нет активной подписки</span>` },
        ],
      })}
    `;
  }

  function buildClientRows() {
    const map = new Map();
    const ensure = (userId) => {
      const key = String(userId || "unknown");
      if (!map.has(key)) {
        map.set(key, {
          user_id: key,
          status: "unknown",
          last_tariff: "",
          subscriptions: 0,
          active_subscription_id: null,
          orders: 0,
          configs: 0,
          last_activity: null,
        });
      }
      return map.get(key);
    };

    data("subscriptions").forEach((subscription) => {
      const row = ensure(subscription.user_id);
      row.subscriptions += 1;
      row.last_activity = latestDate(row.last_activity, subscription.created_at, subscription.ended_at);
      // The newest row comes first. Older ended rows must not mask a paid schedule.
      if (row.subscriptions === 1 || subscription.status === "active") {
        row.status = subscriptionStatus(subscription);
        row.last_tariff = subscription.tariff_name || row.last_tariff;
        row.active_subscription_id = row.status === "active" ? subscription.subscription_id : null;
        row.access_until = subscription.access_until;
        row.expires_at = subscription.expires_at;
        row.next_starts_at = subscription.next_starts_at;
      }
    });

    data("payments").forEach((order) => {
      const row = ensure(order.user_id);
      row.orders += 1;
      row.last_activity = latestDate(row.last_activity, order.created_at, order.updated_at, order.paid_at);
    });

    const subscriptionToUser = new Map(data("subscriptions").map((item) => [String(item.subscription_id), item.user_id]));
    data("vpn").forEach((config) => {
      const userId = subscriptionToUser.get(String(config.subscription_id));
      if (!userId) return;
      const row = ensure(userId);
      row.configs += 1;
      row.last_activity = latestDate(row.last_activity, config.created_at, config.revoked_at);
    });

    return Array.from(map.values()).sort((a, b) => compareDateDesc(a.last_activity, b.last_activity));
  }

  function renderPlans() {
    const rows = applySearchAndStatus("plans", data("tariffs"), (row) => [
      row.tariff_name,
      row.description,
      row.currency,
      row.period_days,
      row.is_enabled ? "enabled active" : "disabled",
    ].join(" "));
    return `
      ${pageHeader({
        title: "Тарифы",
        description: "Понятные тарифы — главная точка монетизации. Форма создания держит базовые поля сверху, дополнительные ниже.",
        actions: `<button class="btn btn-primary" type="button" data-action="createTariff">Создать тариф</button>`,
      })}
      ${filterBar("plans", { placeholder: "Поиск по названию, цене, валюте", statusOptions: statusOptions(["all", "enabled", "disabled"]) })}
      ${renderTable({
        route: "plans",
        rows,
        empty: emptyState("Пока нет тарифов", "Создайте первый тариф, чтобы пользователи могли оформить подписку.", "₽", `<button class="btn btn-primary" type="button" data-action="createTariff">Создать тариф</button>`),
        columns: [
          { label: "Тариф", render: (row) => titleCell(row.tariff_name, row.description || "Описание не задано") },
          { label: "Стоимость", render: (row) => titleCell(formatMoney(row.price_minor, row.currency), `${row.period_days} дн.`) },
          { label: "Статус", render: (row) => badge(row.is_enabled ? "enabled" : "disabled") },
          { label: "ID", render: (row) => `#${escapeHtml(row.tariff_id)}` },
          { label: "Действия", render: () => `<span class="muted">Редактирование API пока не поддерживает</span>` },
        ],
      })}
    `;
  }

  function renderServers() {
    const tab = getFilter("servers", "tab", "servers");
    const serverRows = applySearchAndStatus("servers", data("servers"), (row) => [
      row.server_name,
      row.host,
      row.is_enabled ? "enabled" : "disabled",
    ].join(" "));
    const endpointRows = applySearchAndStatus("servers", data("endpoints"), (row) => [
      row.protocol,
      row.port,
      row.security,
      row.sni,
      row.is_enabled ? "enabled" : "disabled",
      row.node_id,
      row.local_inbound_id,
    ].join(" "));

    return `
      ${pageHeader({
        title: "Серверы и endpoints",
        description: "Сервер — публичный VLESS host. Endpoint описывает протокол, порт и привязку к node-agent.",
        actions: `
          <button class="btn btn-primary" type="button" data-action="createServer">Добавить сервер</button>
          <button class="btn btn-secondary" type="button" data-action="createEndpoint">Добавить endpoint</button>
        `,
      })}
      ${tabs("servers", tab, [
        ["servers", "Серверы"],
        ["endpoints", "Endpoints"],
      ])}
      ${filterBar("servers", { placeholder: "Поиск по host, protocol, node", statusOptions: statusOptions(["all", "enabled", "disabled"]) })}
      ${tab === "servers" ? renderTable({
        route: "servers",
        rows: serverRows,
        empty: emptyState("Серверы ещё не добавлены", "Добавьте публичный VLESS host, чтобы endpoint мог выдавать рабочие ссылки.", "▦", `<button class="btn btn-primary" type="button" data-action="createServer">Добавить сервер</button>`),
        columns: [
          { label: "Сервер", render: (row) => titleCell(row.server_name, row.host) },
          { label: "Статус", render: (row) => badge(row.is_enabled ? "enabled" : "disabled") },
          { label: "Endpoints", render: (row) => data("endpoints").filter((endpoint) => Number(endpoint.server_id) === Number(row.server_id)).length },
          { label: "Создан", render: (row) => formatDateTime(row.created_at) },
          { label: "ID", render: (row) => `#${escapeHtml(row.server_id)}` },
        ],
      }) : renderTable({
        route: "servers",
        rows: endpointRows,
        empty: emptyState("Endpoints ещё не добавлены", "Создайте endpoint: протокол, порт, security и optional привязку к node-agent.", "⌘", `<button class="btn btn-primary" type="button" data-action="createEndpoint">Добавить endpoint</button>`),
        columns: [
          { label: "Endpoint", render: (row) => titleCell(`${row.protocol || "vless"}:${row.port}`, `server #${row.server_id} · endpoint #${row.server_endpoint_id}`) },
          { label: "Security", render: (row) => titleCell(row.security || "standard", row.sni || "SNI не задан") },
          { label: "Node", render: (row) => row.node_id ? titleCell(`node #${row.node_id}`, row.local_inbound_id || "inbound не задан") : `<span class="muted">legacy panel</span>` },
          { label: "Статус", render: (row) => badge(row.is_enabled ? "enabled" : "disabled") },
          { label: "Детали", render: (row) => smallDetails([row.transport_type, row.flow, row.encryption].filter(Boolean).join(" · ") || "детали не заданы") },
        ],
      })}
    `;
  }

  function renderNodes() {
    const rows = applySearchAndStatus("nodes", data("nodes"), (row) => [
      row.display_name,
      row.node_key,
      row.api_base_url,
      getNodeStatus(row),
      row.is_enabled ? "enabled" : "disabled",
    ].join(" "));
    return `
      ${pageHeader({
        title: "Узлы",
        description: "Node-agent управляет локальным 3x-ui runtime и снижает связанность центрального API с серверами.",
        actions: `<button class="btn btn-primary" type="button" data-action="createNode">Добавить узел</button>`,
      })}
      ${filterBar("nodes", { placeholder: "Поиск по имени, ключу, URL", statusOptions: statusOptions(["all", "online", "offline", "unknown", "enabled", "disabled"]) })}
      ${renderTable({
        route: "nodes",
        rows,
        empty: emptyState("На текущей странице узлы не найдены", "Измените фильтр, перейдите назад или добавьте новый node-agent.", "◆", `<button class="btn btn-primary" type="button" data-action="createNode">Добавить узел</button>`),
        columns: [
          { label: "Узел", render: (row) => titleCell(row.display_name || row.node_key, row.api_base_url) },
          { label: "Состояние", render: (row) => `${badge(getNodeStatus(row))}<span class="cell-subtitle">${escapeHtml(row.agent_version || "version unknown")}</span>` },
          { label: "Вес", render: (row) => row.selection_weight ?? 100 },
          { label: "Последний сигнал", render: (row) => formatDateTime(row.last_seen_at) },
          { label: "Действия", render: (row) => `<button class="btn btn-secondary btn-sm" type="button" data-action="syncNode" data-id="${row.node_id}">Синхронизировать</button>` },
        ],
      })}
    `;
  }

  function revenueByCurrency(payments) {
    const totals = new Map();
    for (const row of payments) {
      const currency = row.currency || "RUB";
      totals.set(currency, (totals.get(currency) || 0) + Number(row.amount_minor || 0));
    }
    return Array.from(totals, ([currency, minor]) => formatMoney(minor, currency)).join(" · ") || "—";
  }

  function openOrderSearch() {
    openDialog({
      title: "Найти заказ",
      subtitle: "Введите номер из сообщения клиента. Поиск работает по всей базе.",
      body: `<form id="ops-search" class="stack">${field("order", "Номер заказа", "number", { required: true, min: 1, step: 1 })}</form>`,
      footer: `<button type="button" class="btn btn-ghost" data-dialog-close>Отмена</button>
        <button type="submit" class="btn btn-primary" form="ops-search">Найти</button>`,
      onMount: (root) => {
        const form = $("#ops-search", root);
        form.addEventListener("submit", (event) => {
          event.preventDefault();
          const id = Number(getFormPayload(form).order);
          if (!Number.isSafeInteger(id) || id < 1) return showFormErrors(form, { order: "Укажите номер заказа." });
          openOrderOperations(id);
        });
      },
    });
  }

  function supportOrderSummary(order) {
    const labels = {
      checking: "Идёт проверка", unavailable: "Нет подтверждения", disputed: "Требуется разбор",
      refunded: "Возвращено", preparing: "Готовим доступ", ready: "Доступ выдан", ended: "Срок закончился",
      paid_waiting: "Ожидает места", plan_review: "Уточнение условий перехода", pending: "Ожидает оплаты",
    };
    const label = (code) => escapeHtml(Object.hasOwn(labels, code) ? labels[code] : financeLabel(code));
    const details = [
      ["Создан", formatDateTime(order.created_at)],
      ["Возвращено", order.refunded_minor ? escapeHtml(formatMoney(order.refunded_minor, order.currency)) : null],
      ["Выдача", order.issuance ? label(order.issuance) : null],
      ["Начало периода", order.starts_at ? formatDateTime(order.starts_at) : null],
      ["В ожидании с", order.waiting_since ? formatDateTime(order.waiting_since) : null],
      ["Последняя проверка", order.last_checked_at ? formatDateTime(order.last_checked_at) : null],
    ].filter(([, value]) => value);
    return `<article class="card stack-sm">
      <div class="card-header"><strong>${escapeHtml(formatMoney(order.amount_minor, order.currency))}</strong>
        <span class="badge badge-info">${label(order.state)}</span></div>
      ${details.map(([title, value]) => `<p>${title} · ${value}</p>`).join("")}
      <p class="muted">Перед ответом проверьте, кому принадлежит заказ. Не запрашивайте ключ VPN или данные карты.</p>
    </article>`;
  }

  function pilotSupportForm(ticket) {
    if (!ticket || ticket.status === "none") return "";
    if (Number.isSafeInteger(ticket.family_ticket_id)) {
      return `<article class="card"><strong>Family · обращение №${ticket.family_ticket_id}</strong>
        <p>${ticket.status === "closed" ? "Диалог закрыт." : "Ответьте в теме поддержки VPN в Family."}</p></article>`;
    }
    const summary = ticket.reply ? alertBox("info", "Последний ответ", ticket.reply) : "";
    if (ticket.status === "closed") return `<article class="card"><strong>Обращение закрыто</strong>${summary}</article>`;
    const actions = [
      ["review", "Платёж проверяется, повторять оплату не нужно"],
      ["profile", "Открыть «Мой VPN» и обновить профиль"],
      ["refund", "Проверить сумму возврата в истории заказов"],
      ["contact", "Связаться с сотрудником по номеру заказа"],
    ];
    return `<form id="pilot-support" class="card stack-sm">
      <strong>Обращение по заказу</strong>${summary}
      ${operatorField()}${selectField("answer", "Ответ в карточке покупателя", actions)}
      <p class="muted">Ответ появится при следующем открытии заказа. Оплата и доступ не изменятся.</p>
      <div class="actions"><button type="submit" class="btn btn-primary" value="answer">Ответить</button>
        ${ticket.status === "answered" ? '<button type="submit" value="close" class="btn btn-secondary">Закрыть обращение</button>' : ""}
      </div></form>`;
  }

  function bindPilotSupport(root, id, ticket) {
    const form = $("#pilot-support", root);
    if (!form) return;
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const action = event.submitter?.value || "answer";
      const fields = getFormPayload(form);
      const body = { action, revision: ticket.revision, operator: fields.operator };
      if (action === "answer") body.answer = fields.answer;
      await submitDialogForm(form, async () => {
        await apiRequest(`/admin/payment-orders/${id}/support`, { method:"POST", body:JSON.stringify(body) });
        state.financeOperator = body.operator;
        await refreshAfterMutation(action === "answer" ? "Ответ сохранён" : "Обращение закрыто", `Заказ №${id}`);
      });
    });
  }

  function pilotRequests() {
    if (!state.data.runtime?.closed_beta) return "";
    if (state.errors.requests) return alertBox("warning", "Не удалось получить обращения", "Обновите список заказов.");
    const requests = data("requests");
    if (!requests.length) return "";
    return `<article class="card stack-sm"><h2 class="card-title">Вопросы по заказам · ${requests.length}</h2>
      <div class="actions">${requests.map(row => `<button type="button" class="btn btn-secondary btn-sm"
        data-action="orderOperations" data-id="${Number(row.order_id)}">№${Number(row.order_id)} · ${row.status === "answered" ? "Ответили" : "Ждёт ответа"}</button>`).join("")}</div></article>`;
  }

  let orderLookup = 0;
  async function openOrderOperations(id) {
    const token = state.token;
    if (!token || !Number.isSafeInteger(id) || id < 1) return;
    const lookup = ++orderLookup;
    try {
      const [order, result] = await Promise.all([
        apiRequest(`/admin/payment-orders/${id}`),
        apiRequest(`/admin/payment-orders/${id}/operations`).catch(() => ({ available: false, records: [] })),
      ]);
      if (state.token !== token || lookup !== orderLookup) return;
      const names = {
        checkout: "Создание счёта", payment: "Оплата", refund: "Возврат", webhook: "Входящее событие",
        issued: "Доступ выдан", renewal: "Продление", duplicate: "Повтор", delivery_waiting: "Ожидание выдачи",
        transition: "Смена тарифа", provision: "Создание профиля", revoke: "Отключение профиля",
        process_payment_event: "Обработка оплаты", provision_subscription: "Назначение узла",
        dispatch_panel_provision_task: "Выдача в панели", dispatch_node_task: "Задание агента",
        reservation_rejected: "Нет свободного места", retry: "Повторная попытка", payment_rejected: "Расхождение",
        ok: "Выполнено", waiting: "В очереди", rejected: "Отказ", skipped: "Пропущено", error: "Ошибка",
      };
      const rows = result.records.map((row) => {
        const ids = [["event_id","Событие"],["period_id","Период"],["subscription_id","Подписка"],
          ["configuration_id","Профиль"],["node_task_id","Узел, задание"],["panel_task_id","Панель, задание"],
          ["expiry_task_id","Срок, задание"]].filter(([key]) => row[key]).map(([key,label]) => `${label} №${row[key]}`);
        const title = names[row.effect] || names[row.operation] || row.operation;
        const trace = row.trace_id ? `<p class="muted">Trace ID · <code>${escapeHtml(row.trace_id)}</code></p>` : "";
        return `<article class="card stack-sm">
          <div class="card-header"><strong>${escapeHtml(title)}</strong>
            <span class="badge badge-${row.result === "error" ? "danger" : row.result === "ok" ? "success" : "warning"}">${escapeHtml(names[row.result] || row.result)}</span>
          </div>
          <p>${escapeHtml(new Date(row.at * 1000).toLocaleString("ru-RU"))} · ${Number(row.elapsed_ms)} мс · ${escapeHtml(row.component)} · ${escapeHtml(row.revision)}</p>
          <p class="muted">${escapeHtml(ids.join(" · "))}</p>${trace}
        </article>`;
      });
      const missing = result.available ? "За выбранный срок событий нет." : "Журнал операций выключен или временно недоступен.";
      openDialog({
        title: `Заказ №${id}`,
        subtitle: "Статус для клиента и путь заказа",
        body: `<div class="stack">${supportOrderSummary(order)}${pilotSupportForm(order.ticket)}${rows.length
          ? `<h3>Последние события за ${Number(result.retention_days)} дн.</h3>${rows.join("")}`
          : alertBox("info", "Путь заказа", missing)}</div>`,
        onMount: root => bindPilotSupport(root, id, order.ticket),
        footer: `<button type="button" class="btn btn-primary" data-dialog-close>Закрыть</button>`,
      });
    } catch (error) {
      if (state.token !== token || lookup !== orderLookup) return;
      if (error.status === 404) showToast("warning", "Заказ не найден", "Сверьте номер с клиентом.");
      else showToast("danger", "Не удалось получить заказ", humanizeError(error));
    }
  }

  function paymentActions(row) {
    const id = Number(row.payment_order_id);
    if (!isPaidOrder(row)) {
      return `<button class="btn btn-secondary btn-sm" type="button" data-action="markPaid" data-id="${id}">Отметить оплаченным</button>`;
    }
    return row.provider === "yookassa"
      ? `<button class="btn btn-secondary btn-sm" type="button" data-action="recordRefund" data-id="${id}">Учесть заявку на возврат</button>`
      : `<span class="muted">Оплачен</span>`;
  }

  async function checkDutyAlerts() {
    const token = state.token;
    if (!token || state.loading || document.hidden) return;
    try {
      const runtime = await apiRequest("/admin/runtime").catch(() => null);
      if (state.token !== token) return;
      if (runtime?.pilot && runtime.pilot.revision !== state.data.runtime?.pilot?.revision) {
        state.data.runtime = runtime;
        const paused = runtime.pilot.paused;
        showToast(paused ? "warning" : "info", paused ? "Пауза новых покупок" : "Сверка подтверждена",
          pilotReasons[runtime.pilot.cause] || "Обновлены настройки продаж.");
        if (["dashboard", "capacity"].includes(state.route) && !$("#modal-root").innerHTML.trim()) renderRoute();
      }
      if (runtime?.closed_beta) {
        if (state.route === "dashboard") {
          const summary = await apiRequest("/admin/pilot/summary").catch(() => null);
          if (state.token !== token) return;
          if (summary) {
            state.data.groupSummary = summary;
            delete state.errors.groupSummary;
          } else {
            state.errors.groupSummary = new Error("Сводка группы недоступна");
          }
          if (state.route === "dashboard" && !$("#modal-root").innerHTML.trim()) renderRoute();
        }
        const queue = await apiRequest("/admin/pilot/requests").catch(() => null);
        if (state.token !== token) return;
        if (Array.isArray(queue)) {
          const previous = data("requests");
          const fresh = queue.find(item => item.status === "opened" && !previous.some(old => old.order_id === item.order_id));
          state.data.requests = queue;
          delete state.errors.requests;
          if (fresh) showToast("info", "Вопрос по заказу", `Откройте заказ №${fresh.order_id} в разделе «Платежи».`);
          if (state.route === "payments" && !$("#modal-root").innerHTML.trim() && JSON.stringify(previous) !== JSON.stringify(queue)) {
            renderRoute();
          }
        }
      }
      const summary = await apiRequest("/admin/payment-reports");
      const alerts = await apiRequest("/admin/operations/alerts").catch(() => null);
      if (state.token === token && alerts?.enabled) {
        const old = state.data.opsAlerts?.alerts || [];
        const changed = alerts.alerts.filter((a) => !old.some((o) => o.name === a.name && o.updated === a.updated));
        state.data.opsAlerts = alerts;
        delete state.errors.opsAlerts;
        if (changed.length) {
          const incident = changed[0];
          const open = incident.status === "firing";
          const taken = open && incident.acknowledgement;
          showToast(open && !taken ? "warning" : "info",
            taken ? "Тревога принята" : open ? "Новая тревога" : "Восстановлено", incident.title);
          if (state.route === "dashboard" && !$("#modal-root").innerHTML.trim()) renderRoute();
        }
      } else if (state.token === token && !alerts) {
        state.errors.opsAlerts = { status: 503 };
      }
      if (state.token !== token) return;
      const previous = state.data.reports || {};
      state.data.reports = summary;
      if (summary.alerted && summary.last_alert !== previous.last_alert) {
        showToast("warning", "Дежурному по платежам", `Просрочено случаев — ${summary.overdue}. Откройте раздел «Сверка».`);
      }
      renderNav();
      if (state.route === "finance" && !$("#modal-root").innerHTML.trim() && !document.activeElement?.closest("#finance-search")) {
        const updated = await fetchDataset(DATASETS.find(([key]) => key === "finance"));
        if (state.token !== token || state.route !== "finance" || document.activeElement?.closest("#finance-search")) return;
        state.data.finance = updated.data;
        state.serverPagination.finance = updated.page;
        renderRoute();
      }
    } catch (error) {
      if (error.status === 401 && state.token === token) logout();
    }
  }

  async function searchFinance(event) {
    if (event.target.id !== "finance-search") return;
    event.preventDefault();
    const form = event.target;
    const values = getFormPayload(form);
    const button = form.querySelector("button");
    state.search.finance = values.query || "";
    setFilter("finance", "status", values.mode);
    delete state.serverPagination.finance;
    setButtonPending(button, true, "Ищем…");
    try {
      const result = await fetchDataset(DATASETS.find(([key]) => key === "finance"));
      state.data.finance = result.data;
      state.serverPagination.finance = result.page;
      delete state.errors.finance;
      renderRoute();
    } catch (error) {
      showToast("danger", "Поиск не выполнен", humanizeError(error));
    } finally {
      if (button.isConnected) setButtonPending(button, false);
    }
  }

  function financeLabel(value) {
    const labels = {
      delivery_delay: "Задержка выдачи", delivery_refund: "Клиент запросил возврат",
      delivery_conflict: "Изменились условия выдачи", plan_review: "Требуется подтверждение перехода",
      access_ready: "Доступ выдан", refund_requested: "Возврат запрошен", full_refund: "Полный возврат",
      assigned_for_review: "Разбор обращения", repeat_provider_check: "Повторная сверка",
      statement_unavailable: "Не получена выписка", statement_received: "Выписка получена",
      payment_verified: "Оплата проверена", refund_verified: "Возврат подтверждён", wrong_operation: "Чужая операция",
      wrong_amount: "Сумма или валюта не совпадает", invoice_uncertain: "Счёт не подтверждён",
      open: "Новый", assigned: "В работе", closed: "Закрыт", duty: "Дежурный",
      unknown_attempt: "Не найдена попытка", settlement_mismatch: "Расхождение при оплате",
      event_conflict: "Конфликт данных", early_refund: "Возврат до оплаты", refund_excess: "Превышена сумма возврата",
      refund_wrong_attempt: "Возврат другой оплаты", unmapped_refund: "Не найден период",
      refund_request_mismatch: "Несовпадение заявки", extra_payment: "Повторная оплата", stale_payment: "Поздняя оплата",
      legacy_operation: "Архивная операция", check_required: "Проверка оплаты",
      refund_scan: "Сбой поиска возвратов", refund_request: "Заявка на возврат", missing_period: "Нет оплаченного периода",
      period_without_basis: "Период без основания", unbalanced_day: "Расхождение за сутки",
      order_created: "Заказ создан", order_paid: "Оплата подтверждена", attempt: "Попытка оплаты",
      invoice_created: "Счёт создан", payment_paid: "Поступление", refund_succeeded: "Возврат",
      period: "Период подписки", access_confirmed: "Выдан доступ", lookup: "Сверка", observation: "Ответ провайдера",
      reported: "Открыт случай", take: "Взято в работу", transfer: "Передача", retry: "Запрошена сверка",
      close: "Решение", alert: "Уведомление дежурному", pending: "Ожидается", paid: "Оплачено",
      cancelled: "Отмена", temporary: "Временная ошибка", not_found: "Операция не найдена",
      unavailable: "Сервис недоступен", scheduled: "Запланировано", waiting: "Ожидание", confirmed: "Подтверждено",
      amount_minor: "Сумма", currency: "Валюта", payment_order_id: "Заказ", provider: "Провайдер",
      provider_payment_id: "Платёж", payment_attempt_id: "Попытка", provider_refund_id: "Возврат",
      event_type: "Тип операции", payment_status: "Статус платежа", subscription_period_id: "Оплаченный период",
    };
    return Object.hasOwn(labels, value) ? labels[value] : String(value || "—");
  }

  function reportSummary(report) {
    const dates = escapeHtml(String(report.period_start).slice(0, 10));
    const entries = (report.totals || []).map((r) => {
      const matched = r.observed_count === r.booked_count && r.observed_minor === r.booked_minor
        && (r.statement_count == null || (r.statement_count === r.booked_count && r.statement_minor === r.booked_minor));
      return `<div class="finance-report">
        <strong>${escapeHtml(r.provider)} · ${escapeHtml(financeLabel(r.kind))} · ${escapeHtml(r.currency)}</strong>
        <span>Подтверждено · ${Number(r.observed_count)} на ${escapeHtml(formatMoney(r.observed_minor, r.currency))}
          ${r.statement_count == null ? "" : smallDetails(`Выписка · ${r.statement_count} на ${formatMoney(r.statement_minor, r.currency)}`)}
        </span>
        <span>Учтено · ${Number(r.booked_count)} на ${escapeHtml(formatMoney(r.booked_minor, r.currency))}</span>
        <span class="badge badge-${matched ? "success" : "danger"}">${matched ? "Совпадает" : "Расхождение"}</span>
      </div>`;
    }).join("");
    return `<details class="card finance-report-card"><summary>${dates} UTC · ${report.statement_checked ? "С выпиской ЮKassa" : "По полученным событиям"} · Отклонений — ${Number(report.findings)}</summary>
      ${entries || "<p class='muted'>Поступлений и возвратов за сутки нет.</p>"}</details>`;
  }

  const pilotReasons = {
    duplicate: "Повторная операция", mismatch: "Расхождение сумм",
    revocation: "Ошибочный отзыв доступа", recovery: "Восстановление недоступно",
    other: "Другой инцидент",
  };

  function pilotStep(pilot) {
    return pilot.action === "stop" ? "acknowledge" : pilot.paused ? "resume" : "stop";
  }

  function renderPilotControl(onlyActive) {
    const runtime = state.data.runtime;
    const pilot = runtime?.pilot;
    if (!pilot || (onlyActive && !pilot.paused)) return "";
    const action = pilotStep(pilot);
    const label = { stop: "Остановить новые покупки", acknowledge: "Принять инцидент", resume: "Подтвердить сверку" }[action];
    const reason = pilotReasons[pilot.cause] || "";
    const summary = pilot.paused
      ? `${reason}. Сообщил сотрудник ${pilot.reported_by}. ${action === "resume" ? "Инцидент в работе. До возобновления нужна сверка." : "Нужна реакция дежурного."}`
      : `Участников закрытой беты: ${runtime.closed_beta ? runtime.participants : "список отключён"}. Принятые заказы сохраняются при паузе.`;
    return `<article class="card stack-sm">
      ${alertBox(pilot.paused ? "warning" : "info", pilot.paused ? "Новые покупки остановлены" : "Управление продажами", summary)}
      <div class="actions"><button type="button" class="btn btn-secondary" data-action="pilotAction"
        ${action === "resume" && runtime.deployment_pause ? "disabled" : ""}>${label}</button></div></article>`;
  }

  function openPilotAction() {
    const current = state.data.runtime?.pilot;
    if (!current) return;
    const action = pilotStep(current);
    const title = { stop: "Пауза новых покупок", acknowledge: "Принять инцидент в работу", resume: "Возобновить покупки после сверки" }[action];
    const subtitle = {
      stop: "Остановятся новые покупки во всех локациях. Продления текущего профиля и исполнение принятых заказов сохранятся.",
      acknowledge: "Проверьте принятые заказы. Остановите проблемный обработчик отдельно и зафиксируйте действие в журнале.",
      resume: "Устраните причину и повторите затронутые сценарии. Возобновление действует в пределах текущей группы и квот.",
    }[action];
    openDialog({
      title, subtitle,
      body: `<form id="pilot-form" class="stack">${operatorField()}
        ${action === "stop" ? selectField("cause", "Причина", Object.entries(pilotReasons), { required: true }) :
          field("reference", action === "resume" ? "Номер протокола повторной проверки" : "Номер записи о принятых мерах",
            "text", { required: true, maxlength: "120", help: "Без ключей, паролей и данных покупателей" })}</form>`,
      footer: `<button type="button" class="btn btn-ghost" data-dialog-close>Отмена</button>
        <button type="submit" class="btn btn-primary" form="pilot-form">${action === "resume" ? "Сверено, возобновить" : "Подтвердить"}</button>`,
      onMount: (root) => {
        const form = $("#pilot-form", root);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const body = { ...getFormPayload(form), action, revision: current.revision };
          if (action !== "stop" && body.reference.length < 3) {
            showFormErrors(form, { reference: "Укажите номер записи из журнала." });
            return;
          }
          await submitDialogForm(form, async () => {
            await apiRequest("/admin/pilot", { method: "POST", body: JSON.stringify(body) });
            state.financeOperator = body.operator;
            await refreshAfterMutation("Решение сохранено", title);
          });
        });
      },
    });
  }

  function renderPilotSummary() {
    if (!state.data.runtime?.closed_beta) return "";
    const s = state.data.groupSummary;
    if (state.errors.groupSummary || !s?.enabled)
      return alertBox("warning", "Не удалось загрузить закрытую группу", "Обновите данные для сверки.");
    const amounts = s.totals.map(row => {
      const paid = formatMoney(row.paid_minor, row.currency);
      const returned = formatMoney(row.refunded_minor, row.currency);
      const net = formatMoney(row.paid_minor - row.refunded_minor, row.currency);
      return `Оплаты (${row.payments}) · ${paid}  /  Возвраты (${row.refunds}) · ${returned}  /  После возвратов · ${net}`;
    });
    const attention = s.unresolved || s.covered !== s.with_profile;
    return `<section class="stack-sm" aria-label="Закрытая группа">
      <h2 class="card-title">Закрытая группа · ${Number(s.participants)} чел.</h2>
      <p class="muted">Вся история участников текущего списка. Срез на ${escapeHtml(formatTermDate(s.as_of))}.</p>
      <div class="grid-4">
        ${statCard("Зарегистрировались", s.registered, `Заказов · ${s.orders}`)}
        ${statCard("Доступ оплачен", s.covered, `С активным профилем · ${s.with_profile}`)}
        ${statCard("Продления выданы", s.renewals, `Будущих периодов · ${s.upcoming}`)}
        ${statCard("Периоды завершены", s.ended, `Ждут выдачи или решения · ${s.unresolved}`)}
      </div>
      ${amounts.length ? amounts.map(amount => alertBox("info", "Операции магазина", amount)).join("") :
        `<p class="muted">Подтверждённых операций магазина пока нет.</p>`}
      ${attention ? alertBox("warning", "Проверьте выдачу", "Сверьте оплаченные заказы с профилями в разделе «Места».") : ""}
    </section>`;
  }

  function renderCapacity() {
    const snapshot = state.data.capacity;
    if (state.errors.capacity || !snapshot?.pools) {
      return alertBox("warning", "Не удалось получить сведения о местах", "Обновите данные перед изменением продаж.");
    }
    const names = {
      open: "Открыто", full: "Мест нет", maintenance: "Технические работы", stale: "Данные устарели",
      offline: "Узел недоступен", unverified: "Нет данных о квоте", stabilizing: "Контрольный интервал",
      queue: "Сначала очередь", paid_waiting: "Ожидает места", issuing: "Выдаётся", refund_requested: "Запрошен возврат",
    };
    const total = (column) => snapshot.pools.reduce((sum, item) => sum + Number(item[column] || 0), 0);
    const age = (seconds) => seconds == null ? "—" : (seconds < 60 ? "меньше минуты"
      : seconds < 3600 ? `${Math.floor(seconds / 60)} мин` : `${Math.floor(seconds / 3600)} ч ${Math.floor(seconds / 60) % 60} мин`);
    const common = [
      { label: "Продажи", render: (row) => titleCell(names[row.state] || "Нет данных", row.reason || "") },
      { label: "Свободно", render: (row) => Number(row.free) },
      { label: "Брони", render: (row) => Number(row.held) },
      { label: "Оплатили и ждут", render: (row) => titleCell(row.waiting, row.oldest == null ? "" : `Дольше всех · ${age(row.oldest)}`) },
    ];
    return `<div class="stack-lg">
      ${renderPilotControl(false)}
      ${state.data.runtime?.deployment_pause ? alertBox("warning", "Общая пауза продаж", "Новые заказы отключены настройкой NEW_SALES_PAUSED. Продления доступны.") : ""}
      ${!snapshot.enabled ? alertBox("warning", "Контроль мест выключен", "Отображается расчёт доступности. Пауза продаж станет доступна после включения бронирования.") : ""}
      <section class="grid-3">
        ${statCard("Свободно на узлах", total("free"), "Без повторного счёта общих адресов")}
        ${statCard("Забронировано", total("held"), "Только действующие брони")}
        ${statCard("Ожидают выдачи", total("waiting"), snapshot.orders.length ? `Старейший заказ · ${age(snapshot.orders[0].age)}` : "Очередь пуста")}
      </section>
      <section class="stack-sm">
        <h2 class="card-title">Узлы</h2>
        <p class="muted">Пауза закрывает новые продажи. Продления и оплаченные заказы продолжают обрабатываться.</p>
        ${renderTable({ route: "capacity", rows: snapshot.pools,
          empty: emptyState("Нет узлов", "Добавьте адрес сервера."), columns: [
            { label: "Узел", render: (row) => titleCell(row.name, row.checked_at ? formatTermDate(row.checked_at) : "Нет проверки") },
            { label: "Занято / всего", render: (row) => `${Number(row.occupied)} / ${row.capacity == null ? "—" : Number(row.capacity)}` },
            ...common,
            { label: "", render: (row) => `<button type="button" class="btn btn-secondary btn-sm" data-action="capacitySales" data-id="${Number(row.pool_id)}" ${snapshot.enabled ? "" : "disabled"}>${row.enabled ? "Приостановить" : "Возобновить"}</button>` },
          ] })}
      </section>
      <section class="stack-sm">
        <h2 class="card-title">Локации</h2>
        <p class="muted">У локаций одного узла общие свободные места. Суммарная ёмкость показана выше.</p>
        ${renderTable({ route: "locationSeats", rows: snapshot.locations, empty: emptyState("Локаций пока нет", ""), columns: [
          { label: "Локация", render: (row) => titleCell(row.name, row.pool) }, ...common,
        ] })}
      </section>
      <section class="stack-sm">
        <h2 class="card-title">Оплаченные заказы</h2>
        <p class="muted">Первые 100 заказов по времени оплаты. После 5 минут задержки случай попадёт к дежурному в раздел «Сверка». Через 30 минут клиенту доступен выбор.</p>
        ${renderTable({ route: "deliveryQueue", rows: snapshot.orders, empty: emptyState("Нет ожидающих заказов", "Все оплаченные заказы обработаны.", "✓"), columns: [
          { label: "Заказ", render: (row) => titleCell(`№${row.id}`, row.server_id ? `Локация №${row.server_id}` : "Любая локация") },
          { label: "Время ожидания", render: (row) => age(row.age) },
          { label: "Выдача", render: (row) => titleCell(names[row.status], row.alerted ? "Дежурный уведомлён" : "") },
          { label: "Выбор клиента", render: (row) => row.choice === "refund" ? "Возврат" : row.choice === "wait" ? "Ожидание" : row.offered ? "Выбор предложен" : "—" },
          { label: "", render: (row) => row.choice === "refund" ? `<button type="button" class="btn btn-secondary btn-sm" data-action="recordRefund" data-id="${Number(row.id)}">Зарегистрировать возврат</button>` : "" },
        ] })}
        <div><button type="button" class="btn btn-secondary" data-action="compensate">Компенсация по старому заказу</button></div>
      </section>
    </div>`;
  }

  function openCapacityAction(poolId) {
    const incident = poolId === null;
    const pool = state.data.capacity.pools.find((row) => row.pool_id === poolId);
    if (!incident && !pool) return;
    const enable = !pool?.enabled;
    const title = incident ? "Компенсация за задержку выдачи" : enable ? "Возобновить продажи" : "Приостановить продажи";
    const subtitle = incident ? "Только для старой покупки с действующим сроком. Введите местное время до подтверждённой выдачи."
      : `${pool.name} · ${enable ? `После свежей проверки и контрольного интервала ${state.data.capacity.reopen_seconds} с` : "Текущие клиенты сохранят доступ"}`;
    openDialog({
      title, subtitle,
      body: `<form id="capacity-action" class="stack">
        ${operatorField()}
        ${incident ? field("payment_order_id", "Номер заказа", "number", { required: true, min: 1, step: 1 })
          + field("incident_id", "ID инцидента (UUID)", "text", { required: true, value: financeRequestId() })
          + field("lost_from", "Начало подтверждённой задержки", "datetime-local", { required: true, step: 1 })
          + field("lost_until", "Конец задержки", "datetime-local", { required: true, step: 1 }) : ""}
        ${field("reason", "Основание", "text", { required: true, maxlength: "500" })}
      </form>`,
      footer: `<button class="btn btn-ghost" type="button" data-dialog-close>Отмена</button>
        <button class="btn btn-primary" type="submit" form="capacity-action">${incident ? "Проверить и продлить" : title}</button>`,
      onMount: (root) => {
        const form = $("#capacity-action", root);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const body = getFormPayload(form);
          const errors = {};
          if (body.reason.length < 3) errors.reason = "Укажите основание.";
          if (incident) {
            body.payment_order_id = Number(body.payment_order_id);
            const start = new Date(body.lost_from), end = new Date(body.lost_until);
            if (!(start < end && end <= new Date())) errors.lost_until = "Укажите уже завершившийся интервал.";
            if (!Number.isSafeInteger(body.payment_order_id) || body.payment_order_id < 1) errors.payment_order_id = "Введите номер заказа.";
            if (!errors.lost_until) { body.lost_from = start.toISOString(); body.lost_until = end.toISOString(); }
          } else body.enabled = enable;
          if (showFormErrors(form, errors)) return;
          const path = incident ? "/admin/capacity/compensations" : `/admin/capacity/${poolId}/sales`;
          await submitDialogForm(form, async () => {
            const result = await apiRequest(path, { method: "POST", body: JSON.stringify(body) });
            state.financeOperator = body.operator;
            await refreshAfterMutation(result.duplicate ? "Уже учтено" : "Изменение сохранено",
              incident ? `Доступ до ${formatTermDate(result.extended_until)}` : subtitle);
          });
        });
      },
    });
  }

  function renderFinance() {
    const summary = state.data.reports || {};
    const mode = getFilter("finance", "status", "active");
    const filters = [["active","Все незакрытые"],["open","Новые"],["assigned","В работе"],["closed","Закрытые"],["all","Вся история"]];
    return `<div class="stack-lg finance-page">
      <section class="grid-3" aria-label="Очередь финансовых расхождений">
        ${statCard("Открыто", summary.active ?? "—", "По всем заказам")}
        ${statCard("Просрочено", summary.overdue ?? "—", "Требуют решения дежурного")}
        ${statCard("Уведомлено", summary.alerted ?? "—", "По незакрытым случаям")}
      </section>
      ${state.errors.finance || state.errors.reports ? alertBox("warning", "Данные неполные", "Обновите очередь после восстановления связи.") : ""}
      ${summary.overdue ? alertBox("warning", "Дежурному по платежам", "Сначала проверьте просроченные случаи. Они расположены в начале очереди.") : ""}
      <section aria-label="Финансовые случаи">
        <form id="finance-search" class="filter-bar">
          <div class="filter-controls">
            <label class="field field-fluid"><span class="field-label">Номер заказа, попытки, внешний ID или сотрудник</span>
              <input type="search" class="input" name="query" maxlength="150" value="${escapeAttr(state.search.finance || "")}" placeholder="По всем страницам" /></label>
            <label class="field"><span class="field-label">Состояние</span>
              <select class="select" name="mode">${filters.map(([key,label]) => `<option value="${key}" ${key === mode ? "selected" : ""}>${label}</option>`).join("")}</select></label>
          </div>
          <button type="submit" class="btn btn-primary">Найти</button>
        </form>
        ${renderTable({
          route: "finance", rows: data("finance"),
          empty: emptyState("Нет случаев по выбранным условиям", "Проверьте фильтр или выберите всю историю.", "✓"),
          columns: [
            { label: "Случай", render: (row) => titleCell(`№${row.payment_case_id} · ${financeLabel(row.kind)}`,
                `Заказ ${row.payment_order_id || "—"} · попытка ${row.payment_attempt_id || "—"}`) },
            { label: "Состояние", render: (row) => titleCell(financeLabel(row.status), financeLabel(row.assignee)) },
            { label: "Срок решения", render: (row) => titleCell(formatTermDate(row.due_at),
                `${row.overdue ? "Просрочено · " : ""}${row.status === "closed" ? "Закрыт за" : "Открыт"} ${Math.floor(row.age_seconds / 60)} мин`) },
            { label: "Операция", render: (row) => titleCell(row.provider, row.provider_refund_id || row.provider_payment_id) },
            { label: "", render: (row) => `<button type="button" class="btn btn-secondary btn-sm" data-action="financeDetail" data-id="${Number(row.payment_case_id)}">Открыть</button>` },
          ],
        })}
      </section>
      <section class="stack-sm"><h2 class="card-title">Сверка за сутки</h2>
      <p class="muted">Сравниваем полученные подтверждения провайдера с проводками по каждой валюте.</p>
      ${summary.reports?.map(reportSummary).join("") || `<p class="muted">${summary.enabled ? "Ещё нет закрытых суток." : "Ежедневные отчёты выключены."}</p>`}
      </section>
    </div>`;
  }

  function financeTimeline(detail) {
    const item = detail.case;
    const differences = (item.details?.fields || []).map(financeLabel).join(", ");
    const rows = detail.timeline.map((step) => {
      const amount = step.amount_minor != null ? formatMoney(step.amount_minor, step.currency) : "";
      const notes = [step.operator, step.assignee, step.event_type, step.provider_payment_id,
        step.reason && financeLabel(step.reason), amount,
        step.starts_at && `${formatTermDate(step.starts_at)} — ${formatTermDate(step.expires_at)}`,
        step.configuration_id && `VPN №${step.configuration_id}`].filter(Boolean).join(" · ");
      return `<li><time>${formatTermDate(step.at)}</time><div>${titleCell(financeLabel(step.action || step.type), notes)}</div></li>`;
    }).join("");
    const check = detail.check;
    const summary = detail.order
      ? `Заказ №${detail.order.payment_order_id} · ${formatMoney(detail.order.amount_minor, detail.order.currency)}`
      : "Заказ пока не сопоставлен";
    const context = item.details || {};
    const extra = [
      item.provider_payment_id && `Платёж ${item.provider_payment_id}`,
      item.provider_refund_id && `Возврат ${item.provider_refund_id}`,
      context.reported_order && `Передан заказ №${context.reported_order}`,
      context.amount_minor != null && `Сумма операции ${formatMoney(context.amount_minor, context.currency || detail.order?.currency)}`,
      context.reason && financeLabel(context.reason),
      context.period && `Сутки ${context.period} UTC`,
      context.reference && `Запись №${context.reference}`,
      context.observed_count != null && `Подтверждено ${context.observed_count} на ${formatMoney(context.observed_minor, context.currency)}`,
      context.statement_count != null && `Выписка · ${context.statement_count} на ${formatMoney(context.statement_minor, context.currency)}`,
      context.booked_count != null && `Учтено ${context.booked_count} на ${formatMoney(context.booked_minor, context.currency)}`,
      item.resolution,
    ].filter(Boolean);
    return `<div class="stack-sm finance-detail">
      ${titleCell(summary, `Ответственный · ${financeLabel(item.assignee)} · срок ${formatTermDate(item.due_at)}`)}
      ${extra.map(smallDetails).join("")}
      ${check ? smallDetails(`Сверок — ${check.attempts} · ${financeLabel(check.last_reason)}`) : ""}
      ${differences ? alertBox("warning", "Проверить поля", differences) : ""}
      <ol class="finance-timeline">${rows}</ol></div>`;
  }

  const operatorField = () => field("operator", "Сотрудник", "text", {
    required: true, maxlength: "80", value: state.financeOperator, placeholder: "Имя ответственного",
  });

  async function openFinanceCase(id) {
    let detail;
    try {
      detail = await apiRequest(`/admin/payment-cases/${id}`);
    } catch (error) {
      showToast("danger", "Случай не загрузился", humanizeError(error));
      return;
    }
    const item = detail.case;
    const requestId = financeRequestId();
    const request = detail.requests.find((r) => r.request_id === item.details.request_id && r.status === "waiting");
    const choices = [];
    if (item.status === "open") choices.push(["take", "Взять в работу"]);
    if (item.status === "assigned") {
      if (request) choices.push(["refund", "Проверить эту заявку на возврат"]);
      else if (item.kind === "unknown_attempt" || (state.data.reports?.checks_enabled && detail.check)) {
        choices.push(["retry", "Повторить сверку"]);
      }
      choices.push(["transfer", "Передать сотруднику"], ["close", "Закрыть с основанием"]);
    }
    const formHtml = choices.length ? `<form id="finance-action" class="stack">
        <div class="grid-2">${operatorField()}${selectField("action", "Действие", choices)}</div>
        <div data-when="transfer">${field("assignee", "Новый ответственный", "text", { maxlength: "80" })}</div>
        <div data-when="close transfer">${field("reason", "Основание решения", "text", { maxlength: "500",
          help: "Запишите результат проверки. Закрытие случая не меняет оплату или доступ." })}</div>
        ${request ? `<div data-when="refund">${field("provider_refund_id", "ID возврата в ЮKassa", "text", {
          maxlength: "128", value: request.provider_refund_id, help: "Проверяется только исходная заявка.",
        })}</div>` : ""}
      </form>` : "";
    openDialog({
      title: `№${id} · ${financeLabel(item.kind)}`,
      subtitle: `${financeLabel(item.status)} · Наблюдений — ${item.occurrences}`,
      body: `<div class="stack-lg">${financeTimeline(detail)}${formHtml}</div>`,
      footer: `<button type="button" class="btn btn-ghost" data-dialog-close>Назад</button>
        ${formHtml ? '<button class="btn btn-primary" type="submit" form="finance-action">Выполнить</button>' : ""}`,
      onMount: (root) => {
        const form = $("#finance-action", root);
        if (!form) return;
        const action = form.elements.namedItem("action");
        const reveal = () => $$("[data-when]", form).forEach((el) => {
          el.hidden = !el.dataset.when.split(" ").includes(action.value);
        });
        reveal();
        action.addEventListener("change", reveal);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const fields = getFormPayload(form);
          const errors = {};
          if (!fields.operator) errors.operator = "Укажите имя.";
          if (fields.action === "transfer" && !fields.assignee) errors.assignee = "Выберите ответственного.";
          if (["transfer", "close"].includes(fields.action) && fields.reason.length < 3) errors.reason = "Укажите основание.";
          if (fields.action === "refund" && !fields.provider_refund_id) errors.provider_refund_id = "Укажите ID возврата.";
          if (showFormErrors(form, errors)) return;
          await submitDialogForm(form, async () => {
            const refund = fields.action === "refund";
            const url = refund ? `/admin/refund-requests/${request.request_id}/check` : `/admin/payment-cases/${id}/actions`;
            const body = refund ? { operator: fields.operator, provider_refund_id: fields.provider_refund_id }
              : { request_id: requestId, action: fields.action, operator: fields.operator };
            if (fields.action === "transfer") body.assignee = fields.assignee;
            if (["transfer", "close"].includes(fields.action)) body.reason = fields.reason;
            const result = await apiRequest(url, { method: "POST", body: JSON.stringify(body) });
            state.financeOperator = fields.operator;
            await refreshAfterMutation(`Случай №${id}`, refund ? financeLabel(result.last_issue || result.status)
              : (fields.action === "retry" ? "Сверка запрошена." : "Решение сохранено."));
          });
        });
      },
    });
  }

  function financeRequestId() {
    return crypto.randomUUID?.() || "10000000-1000-4000-8000-100000000000".replace(/[018]/g, (digit) =>
      (Number(digit) ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (Number(digit) / 4)))).toString(16));
  }

  function openRefundForm(id) {
    const requestId = financeRequestId();
    openDialog({
      title: `Заявка на возврат · заказ №${id}`,
      subtitle: "Только регистрация для сверки. Команда на перевод денег не отправляется.",
      body: `<form id="refund-form" class="stack">
        ${operatorField()}
        ${field("amount_minor", "Сумма в минимальных единицах", "number", { required: true, min: 1, step: 1, help: "Для рублей укажите копейки." })}
        ${field("provider_refund_id", "Внешний ID возврата, если известен", "text", { maxlength: "128" })}
        ${field("reason", "Основание", "text", { required: true, maxlength: "300" })}
      </form>`,
      footer: `<button class="btn btn-ghost" type="button" data-dialog-close>Отмена</button>
        <button class="btn btn-primary" type="submit" form="refund-form">Зарегистрировать</button>`,
      onMount: (root) => {
        const form = $("#refund-form", root);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const body = getFormPayload(form);
          body.amount_minor = Number(body.amount_minor);
          const errors = {};
          if (!Number.isSafeInteger(body.amount_minor) || body.amount_minor < 1) errors.amount_minor = "Введите целое число.";
          if (body.reason.length < 3) errors.reason = "Укажите основание.";
          if (showFormErrors(form, errors)) return;
          if (!body.provider_refund_id) delete body.provider_refund_id;
          body.request_id = requestId;
          await submitDialogForm(form, async () => {
            await apiRequest(`/admin/payment-orders/${id}/refund-requests`, { method: "POST", body: JSON.stringify(body) });
            state.financeOperator = body.operator;
            await refreshAfterMutation("Заявка сохранена", "Проверить ответ можно в разделе «Сверка».");
          });
        });
      },
    });
  }

  function renderPayments() {
    const rows = applySearchAndStatus("payments", data("payments"), (row) => [
      row.payment_order_id,
      row.user_id,
      row.provider,
      row.status,
      row.currency,
      row.amount_minor,
    ].join(" "));
    return `
      ${pageHeader({
        title: "Платежи",
        description: "Заказы сгруппированы по статусу. Ручная отметка оплаты отделена подтверждением.",
        actions: `<button class="btn btn-primary" type="button" data-action="findOrder">Найти заказ</button>
          <button class="btn btn-secondary" type="button" data-action="reconcile">Сверить подписки</button>`,
      })}
      ${pilotRequests()}
      ${filterBar("payments", { placeholder: "Поиск по заказу, пользователю, провайдеру", statusOptions: statusOptions(["all", "created", "pending", "paid", "failed", "cancelled"]) })}
      ${renderTable({
        route: "payments",
        rows,
        empty: emptyState("На текущей странице платежи не найдены", "Измените фильтр или перейдите на соседнюю страницу.", "↗"),
        columns: [
          { label: "Заказ", render: (row) => titleCell(`#${row.payment_order_id}`, `user #${row.user_id}`) },
          { label: "Провайдер", render: (row) => badge(row.provider || "unknown", "info") },
          { label: "Сумма", render: (row) => titleCell(formatMoney(row.amount_minor, row.currency), `${row.requested_period_days || "?"} дн.`) },
          { label: "Статус", render: (row) => badge(row.status) },
          { label: "Создан", render: (row) => formatDateTime(row.created_at) },
          { label: "Действия", render: (row) => `<div class="stack-sm">
            <button type="button" class="btn btn-secondary btn-sm" data-action="orderOperations" data-id="${Number(row.payment_order_id)}">Путь заказа</button>
            ${paymentActions(row)}
          </div>` },
        ],
      })}
    `;
  }

  function subscriptionStatus(row) {
    return row.access_status || row.status;
  }

  function subscriptionTerm(row) {
    const next = row.next_starts_at;
    const until = row.access_until || row.expires_at;
    if (subscriptionStatus(row) === "scheduled" && next) {
      return titleCell("Начало " + formatTermDate(next));
    }
    if (!until) return "—";
    return titleCell("До " + formatTermDate(until), next ? "Затем с " + formatTermDate(next) : "");
  }

  function formatTermDate(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "—";
    return date.toLocaleString("ru-RU", {
      timeZone: "UTC", day: "2-digit", month: "2-digit", year: "numeric",
      hour: "2-digit", minute: "2-digit",
    }) + " UTC";
  }

  function renderSubscriptions() {
    const subscriptions = data("subscriptions").map((row) => ({ ...row, status: subscriptionStatus(row) }));
    const rows = applySearchAndStatus("subscriptions", subscriptions, (row) => [
      row.subscription_id,
      row.user_id,
      row.tariff_name,
      row.status,
    ].join(" "));
    return `
      ${pageHeader({
        title: "Подписки",
        description: "Сначала видно пользователя, тариф и статус. Выдача VPN-доступа — явное действие с подтверждением.",
        actions: `<button class="btn btn-secondary" type="button" data-action="reconcile">Сверить истёкшие</button>`,
      })}
      ${filterBar("subscriptions", { placeholder: "Поиск по user ID, тарифу, подписке", statusOptions: statusOptions(["all", "active", "scheduled", "expired", "ended", "cancelled", "paused"]) })}
      ${renderTable({
        route: "subscriptions",
        rows,
        empty: emptyState("На текущей странице подписки не найдены", "Измените фильтр или перейдите на соседнюю страницу.", "◴"),
        columns: [
          { label: "Подписка", render: (row) => titleCell(`#${row.subscription_id}`, `user #${row.user_id}`) },
          { label: "Тариф", render: (row) => titleCell(row.tariff_name || `tariff #${row.tariff_id}`, `tariff ID ${row.tariff_id}`) },
          { label: "Статус", render: (row) => badge(row.status) },
          { label: "Создана", render: (row) => formatDateTime(row.created_at) },
          { label: "Срок доступа", render: subscriptionTerm },
          { label: "Завершена", render: (row) => formatDateTime(row.ended_at) },
          { label: "Действия", render: (row) => row.status === "active" ? `<button class="btn btn-secondary btn-sm" type="button" data-action="provision" data-id="${row.subscription_id}">Выдать доступ</button>` : `<span class="muted">Недоступно</span>` },
        ],
      })}
    `;
  }

  function expiryMetrics() {
    const metrics = state.data.expiry;
    if (!metrics?.mode || metrics.mode === "off") return "";
    const minutes = Math.ceil(Number(metrics.oldest_seconds || 0) / 60);
    return `<section class="grid-4 expiry-metrics" aria-label="Сверка сроков VPN">
      ${statCard("Расхождения", metrics.mismatches, metrics.mode === "report" ? "Только наблюдение" : "Исправление на выбранных узлах")}
      ${statCard("Без подтверждения", metrics.unverified, `Ошибок проверки — ${metrics.errors}`)}
      ${statCard("В очереди", metrics.queued, metrics.queued ? `Старейшая задача ждёт ${minutes} мин` : "Нет ожидающих задач")}
      ${statCard("Повторные попытки", metrics.retries, `Всего неудачных задач — ${metrics.failed}`)}
    </section>`;
  }

  function expiryMessage(status) {
    const messages = {
      confirmed: "Сроки совпадают",
      queued: "Сроки различаются. Задача на исправление создана.",
      pending: "Обновление уже в очереди",
      recheck: "Требуется сверка",
      unknown: "Срок не проверен",
      mismatch: "Сроки различаются",
      expiry_mismatch: "Сроки различаются",
      disabled: "Для этой точки действие выключено",
      stale: "Данные изменились во время сверки. Обновите страницу.",
      inactive: "Профиль больше не активен",
      missing: "Профиль не найден",
      no_access: "Нет оплаченного периода",
      cleanup_required: "Отсутствие подтверждено. Запущена проверка отзыва.",
      expiry_unavailable: "Нет ответа от сервера",
      expiry_unsupported: "Требуется обновить агент или панель",
      expiry_unknown: "Сервер не вернул точный срок",
      expiry_wrong_endpoint: "Точка выдачи не совпадает",
      expiry_client_missing: "Клиент не найден на сервере",
      expiry_client_ambiguous: "Найдено несколько клиентов",
      expiry_client_disabled: "Клиент отключён на сервере",
      expiry_client_changed: "Параметры клиента изменились",
      expiry_stale: "Сервер отклонил устаревшее задание",
      expiry_unverified: "Сервер не подтвердил запись",
      expiry_busy: "Сервер занят",
      read_limit: "Лимит чтений исчерпан. Повторите через минуту.",
      repair_limit: "Лимит исправлений исчерпан. Повторите позже.",
    };
    return Object.hasOwn(messages, status) ? messages[status] : "Требуется проверка";
  }

  function expiryCell(item) {
    if (!item) return smallDetails("Сверка выключена");
    const paid = item.paid_until ? formatTermDate(item.paid_until) : "—";
    const seen = item.server_until ? formatTermDate(item.server_until) : "нет данных";
    const hint = item.checked_at ? `Последняя успешная сверка ${formatTermDate(item.checked_at)}` : "Успешных проверок пока нет";
    return `<div class="expiry-term" title="${escapeAttr(hint)}">
      ${titleCell(item.paid_until ? `Оплачено до ${paid}` : "Оплаченный срок неизвестен", `На сервере — ${seen}`)}
    </div>`;
  }

  function expiryStatus(row) {
    const item = row.expiry;
    if (!item) return badge(row.status);
    const status = item.status === "pending" ? "pending" : item.error || item.status;
    const tone = status === "confirmed" ? "success" : status === "pending" ? "info" : "warning";
    return `${badge(row.status)}<span class="expiry-note expiry-${tone}">${escapeHtml(expiryMessage(status))}</span>`;
  }

  function vpnActions(row) {
    if (!["active", "provisioning"].includes(row.status)) return smallDetails("Нет действий");
    const id = Number(row.vpn_configuration_id);
    const item = row.expiry;
    const pending = item?.status === "pending";
    const canRetry = item?.can_repair && !pending && (item.error || ["mismatch", "recheck"].includes(item.status));
    return `<div class="cell-actions">
      ${item && !pending ? `<button type="button" class="btn btn-secondary btn-sm" data-action="checkExpiry" data-id="${id}">Сверить</button>` : ""}
      ${canRetry ? `<button type="button" class="btn btn-primary btn-sm" data-action="retryExpiry" data-id="${id}">Повторить</button>` : ""}
      <button class="btn btn-danger btn-sm" type="button" data-action="revokeVpn" data-id="${id}">Отозвать</button>
    </div>`;
  }

  function renderVpn() {
    const rows = applySearchAndStatus("vpn", data("vpn"), (row) => [
      row.vpn_configuration_id,
      row.subscription_id,
      row.display_name,
      row.client_uuid,
      row.status,
      row.remote_client_ref,
    ].join(" "));
    return `
      <div class="page-header expiry-header">
        <div>
          <h2 class="card-title">Сроки доступа</h2>
          <p class="muted">Сравните оплаченный срок с последними данными сервера.</p>
        </div>
        <a class="btn btn-secondary" href="#/subscriptions">К подпискам</a>
      </div>
      ${expiryMetrics()}
      ${filterBar("vpn", { placeholder: "Поиск по UUID, подписке, имени", statusOptions: statusOptions(["all", "active", "provisioning", "revoked", "expired", "disabled"]) })}
      ${renderTable({
        route: "vpn",
        rows,
        empty: emptyState("На текущей странице VPN-конфиги не найдены", "Измените фильтр или перейдите на соседнюю страницу.", "⌘"),
        columns: [
          { label: "Профиль", render: (row) => titleCell(row.display_name || `VPN #${row.vpn_configuration_id}`, `Подписка #${row.subscription_id} · Точка #${row.server_endpoint_id}`) },
          { label: "UUID", render: (row) => copyableText(row.client_uuid) + (row.created_at ? smallDetails("Создан " + formatTermDate(row.created_at)) : "") },
          { label: "Статус", render: expiryStatus },
          { label: "Срок доступа", render: (row) => expiryCell(row.expiry) },
          { label: "Действия", render: vpnActions },
        ],
      })}
    `;
  }

  function renderTasks() {
    const rows = applySearchAndStatus("tasks", data("tasks"), (row) => [
      row.node_task_id,
      row.node_id,
      row.operation,
      row.status,
      row.last_error,
      row.idempotency_key,
    ].join(" "));
    return `
      ${pageHeader({
        title: "Очередь задач узлов",
        description: "Задачи provisioning/revoke показаны отдельно: администратор видит попытки, ошибки и retry.",
        actions: `<button class="btn btn-secondary" type="button" data-action="reconcile">Сверить подписки</button>`,
      })}
      ${filterBar("tasks", { placeholder: "Поиск по задаче, операции, ошибке", statusOptions: statusOptions(["all", "pending", "running", "completed", "failed", "retrying"]) })}
      ${renderTable({
        route: "tasks",
        rows,
        empty: emptyState("На текущей странице задачи не найдены", "Измените фильтр или перейдите на соседнюю страницу.", "↻"),
        columns: [
          { label: "Задача", render: (row) => titleCell(`#${row.node_task_id}`, `${row.operation || "operation"} · node #${row.node_id}`) },
          { label: "Статус", render: (row) => badge(row.status) },
          { label: "Попытки", render: (row) => `${row.attempts || 0}/${row.max_attempts || 0}` },
          { label: "Следующая попытка", render: (row) => formatDateTime(row.next_retry_at) },
          { label: "Ошибка", render: (row) => smallDetails(row.last_error || "нет") },
          { label: "Действия", render: (row) => ["pending", "failed", "retrying"].includes(String(row.status)) ? `<button class="btn btn-secondary btn-sm" type="button" data-action="dispatchTask" data-id="${row.node_task_id}">Отправить</button>` : `<span class="muted">Нет действий</span>` },
        ],
      })}
    `;
  }

  function renderSystem() {
    const runtime = state.data.runtime || {};
    const delivery = state.data.messages?.counts || {};
    const envItems = [
      ["NEW_SALES_PAUSED", "Общая приостановка новых покупок без отключения действующих профилей"],
      ["ADMIN_API_TOKEN", "Доступ к этой панели и admin API"],
      ["INTERNAL_API_KEY", "Безопасная связь Telegram-бота с backend"],
      ["BOT_TOKEN", "Telegram bot token"],
      ["CUSTOMER_MESSAGES_ENABLED", "Доставка сообщений об оплате и доступе"],
      ["CUSTOMER_MESSAGES_PER_SECOND", "Лимит отправки всеми обработчиками за секунду"],
      ["PAYMENT_DEFAULT_PROVIDER", "dummy, yookassa, cryptobot, heleket или ton"],
      ["DEMO_NODE_AUTO_REGISTER", "Автоматическая регистрация demo node-agent"],
      ["NODE_REQUEST_TIMEOUT_SECONDS", "Timeout запросов к node-agent"],
    ];

    return `
      ${pageHeader({
        title: "Система и настройки",
        description: "Версия приложения, готовность зависимостей и состояние продаж.",
        actions: `<a class="btn btn-secondary" href="/docs" target="_blank" rel="noreferrer">Открыть API docs</a>`,
      })}
      <section class="grid-3">
        ${statCard("Версия", runtime.version || "—", runtime.environment || "Окружение не определено")}
        ${statCard("Новые покупки", runtime.new_sales_paused == null ? "—" : runtime.new_sales_paused ? "Пауза" : "Разрешены",
          runtime.capacity_enabled ? "С проверкой доступности" : "Без бронирования")}
        ${statCard("Остановка", runtime.grace_seconds ? `${runtime.grace_seconds} с` : "—", "На завершение текущих операций")}
      </section>
      <section class="grid-2">
        <div class="card">
          <div class="card-header">
            <div>
              <h2 class="card-title">Готовность сервисов</h2>
              <p class="card-subtitle">Состояние backend-зависимостей.</p>
            </div>
          </div>
          <div class="card-body kpi-list">
            ${kpiRow("/health/live", state.errors.live ? humanizeError(state.errors.live) : "OK", state.errors.live ? "danger" : "success")}
            ${kpiRow("/health/ready", state.errors.ready ? humanizeError(state.errors.ready) : "OK", state.errors.ready ? "warning" : "success")}
            ${kpiRow("Уведомления", runtime.customer_messages_enabled ? "Включены" : "Выключены", "neutral")}
            ${kpiRow("Ожидают отправки", state.errors.messages ? "—" : Number(delivery.pending || 0), "neutral")}
            ${kpiRow("Без подтверждения", state.errors.messages ? "—" : Number(delivery.uncertain || 0), delivery.uncertain ? "warning" : "neutral")}
            ${kpiRow("Последнее обновление", state.lastLoadedAt ? formatDateTime(state.lastLoadedAt) : "нет данных", "neutral")}
          </div>
        </div>
        <div class="card">
          <div class="card-header">
            <div>
              <h2 class="card-title">Карта env-настроек</h2>
              <p class="card-subtitle">Панель не переименовывает переменные и не меняет контракт .env.</p>
            </div>
          </div>
          <div class="card-body settings-list">
            ${envItems.map(([key, description]) => `
              <div class="settings-row">
                <div><strong><code>${key}</code></strong><span>${description}</span></div>
                ${badge("env", "neutral")}
              </div>
            `).join("")}
          </div>
        </div>
      </section>
      <section class="card mt-5">
        <div class="card-header">
          <div>
            <h2 class="card-title">Доступные admin API</h2>
            <p class="card-subtitle">Публичные контракты не изменены. Интерфейс использует их как есть.</p>
          </div>
        </div>
        <div class="card-body pill-row">
          ${DATASETS.filter(([, path]) => path.startsWith("/admin")).map(([, path]) => `<code>${escapeHtml(path)}</code>`).join("")}
        </div>
      </section>
    `;
  }

  function renderHelp() {
    return `
      ${pageHeader({
        title: "Справка администратора",
        description: "Короткие подсказки прямо в интерфейсе снижают необходимость помнить технические детали.",
        actions: `<a class="btn btn-primary" href="/docs" target="_blank" rel="noreferrer">Swagger /docs</a>`,
      })}
      <section class="grid-3">
        ${infoCard("Быстрый старт", "Создайте тариф, сервер и endpoint. Затем проверьте платежи и очередь задач.", "1")}
        ${infoCard("Multinode", "Добавьте node-agent, затем привяжите endpoint к node_id и local_inbound_id.", "2")}
        ${infoCard("Ошибки", "При сетевых ошибках используйте Обновить. При failed task откройте очередь и отправьте задачу повторно.", "3")}
      </section>
      <section class="card mt-5">
        <div class="card-header">
          <div>
            <h2 class="card-title">UX-логика панели</h2>
            <p class="card-subtitle">Что сделано для ежедневной работы администратора.</p>
          </div>
        </div>
        <div class="card-body settings-list">
          ${settingsRow("Одна главная CTA на странице", "Редкие действия вынесены в контекстные кнопки и подтверждения.")}
          ${settingsRow("Понятные статусы", "Все статусы отображаются бейджами с единой цветовой семантикой.")}
          ${settingsRow("Восстановление после ошибок", "Есть retry, человекочитаемые ошибки и сохранение введённых данных в форме до отправки.")}
          ${settingsRow("Адаптивность", "Sidebar превращается в мобильный drawer, таблицы получают контролируемый горизонтальный скролл.")}
        </div>
      </section>
    `;
  }

  function openTariffDialog() {
    openDialog({
      title: "Создать тариф",
      subtitle: "Базовые поля сверху. Описание и активность — ниже, чтобы не перегружать форму.",
      body: `
        <form id="tariff-form" class="stack" novalidate>
          ${field("tariff_name", "Название тарифа", "text", { placeholder: "1 месяц", required: true, help: "Показывается администратору и используется ботом." })}
          <div class="grid-2">
            ${field("price", "Цена", "number", { placeholder: "199", min: "0.01", step: "0.01", required: true, help: "В рублях или выбранной валюте." })}
            ${field("period_days", "Период, дней", "number", { placeholder: "30", min: "1", step: "1", required: true })}
          </div>
          <div class="grid-2">
            ${field("currency", "Валюта", "text", { value: "RUB", required: true, maxlength: "8" })}
            ${switchField("is_enabled", "Тариф включён", true, "Отключённый тариф останется в системе, но не должен продаваться.")}
          </div>
          ${textareaField("description", "Описание", { placeholder: "Доступ на 30 дней. Подходит для личного использования.", help: "Коротко объясните ценность тарифа." })}
        </form>
      `,
      footer: `
        <button class="btn btn-ghost" type="button" data-dialog-close>Отмена</button>
        <button class="btn btn-primary" type="submit" form="tariff-form">Создать тариф</button>
      `,
      onMount: (root) => {
        const form = $("#tariff-form", root);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const payload = getFormPayload(form);
          const errors = {};
          if (!payload.tariff_name) errors.tariff_name = "Укажите название тарифа.";
          if (!isPositiveNumber(payload.price)) errors.price = "Цена должна быть больше нуля.";
          if (!isPositiveInteger(payload.period_days)) errors.period_days = "Период должен быть целым числом больше нуля.";
          if (!payload.currency) errors.currency = "Укажите валюту.";
          if (showFormErrors(form, errors)) return;

          await submitDialogForm(form, async () => {
            await apiRequest("/admin/tariffs", {
              method: "POST",
              body: JSON.stringify({
                tariff_name: payload.tariff_name,
                price_minor: Math.round(Number(payload.price) * 100),
                currency: payload.currency.toUpperCase(),
                period_days: Number(payload.period_days),
                description: payload.description || null,
                is_enabled: Boolean(payload.is_enabled),
              }),
            });
            await refreshAfterMutation("Тариф создан", "Новый тариф доступен в списке.");
          });
        });
      },
    });
  }

  function openServerDialog() {
    openDialog({
      title: "Добавить сервер",
      subtitle: "Сервер хранит публичный host для VLESS-ссылок. API endpoint node-agent задаётся отдельно в разделе Узлы.",
      body: `
        <form id="server-form" class="stack" novalidate>
          ${field("server_name", "Название сервера", "text", { placeholder: "Germany 01", required: true })}
          ${field("host", "Публичный VLESS host", "text", { placeholder: "de1.example.com", required: true, help: "Не URL панели, а host, который попадёт в конфигурацию клиента." })}
          ${switchField("is_enabled", "Сервер включён", true, "Выключенный сервер не должен использоваться для новых конфигураций.")}
        </form>
      `,
      footer: `
        <button class="btn btn-ghost" type="button" data-dialog-close>Отмена</button>
        <button class="btn btn-primary" type="submit" form="server-form">Добавить сервер</button>
      `,
      onMount: (root) => {
        const form = $("#server-form", root);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const payload = getFormPayload(form);
          const errors = {};
          if (!payload.server_name) errors.server_name = "Укажите понятное название.";
          if (!payload.host) errors.host = "Укажите host для VLESS-конфигов.";
          if (showFormErrors(form, errors)) return;

          await submitDialogForm(form, async () => {
            await apiRequest("/admin/servers", {
              method: "POST",
              body: JSON.stringify({
                server_name: payload.server_name,
                host: payload.host,
                is_enabled: Boolean(payload.is_enabled),
              }),
            });
            await refreshAfterMutation("Сервер добавлен", "Теперь можно создать endpoint для этого сервера.");
          });
        });
      },
    });
  }

  function openEndpointDialog() {
    const servers = data("servers");
    const nodes = data("nodes");
    if (!servers.length) {
      showToast("warning", "Сначала добавьте сервер", "Endpoint должен быть привязан к существующему серверу.");
      return;
    }

    openDialog({
      title: "Добавить endpoint",
      subtitle: "Основные параметры видны сразу. Reality/transport детали спрятаны в расширенных настройках.",
      body: `
        <form id="endpoint-form" class="stack" novalidate>
          <div class="grid-2">
            ${selectField("server_id", "Сервер", servers.map((server) => [server.server_id, `${server.server_name} · ${server.host}`]), { required: true })}
            ${selectField("node_id", "Узел", [["", "Legacy panel / без node-agent"], ...nodes.map((node) => [node.node_id, `${node.display_name || node.node_key} · ${getNodeStatus(node)}`])], { help: "Опционально. Если задано, provisioning пойдёт через node-agent." })}
          </div>
          <div class="grid-3">
            ${field("protocol", "Protocol", "text", { value: "vless", required: true })}
            ${field("port", "Port", "number", { value: "443", min: "1", max: "65535", step: "1", required: true })}
            ${field("security", "Security", "text", { value: "reality", placeholder: "reality" })}
          </div>
          ${switchField("is_enabled", "Endpoint включён", true, "Отключите endpoint, если временно не хотите выдавать через него доступ.")}
          <details class="accordion">
            <summary>Расширенные параметры VLESS</summary>
            <div class="accordion-body">
              <div class="grid-2">
                ${field("local_inbound_id", "Local inbound ID", "text", { placeholder: "main-vless" })}
                ${field("sni", "SNI", "text", { placeholder: "example.com" })}
              </div>
              <div class="grid-2">
                ${field("fingerprint", "Fingerprint", "text", { placeholder: "chrome" })}
                ${field("public_key", "Public key", "text", { placeholder: "Reality public key" })}
              </div>
              <div class="grid-2">
                ${field("short_id", "Short ID", "text", { placeholder: "12345678" })}
                ${field("transport_type", "Transport", "text", { placeholder: "tcp" })}
              </div>
              <div class="grid-2">
                ${field("flow", "Flow", "text", { placeholder: "xtls-rprx-vision" })}
                ${field("encryption", "Encryption", "text", { placeholder: "none" })}
              </div>
            </div>
          </details>
        </form>
      `,
      footer: `
        <button class="btn btn-ghost" type="button" data-dialog-close>Отмена</button>
        <button class="btn btn-primary" type="submit" form="endpoint-form">Добавить endpoint</button>
      `,
      onMount: (root) => {
        const form = $("#endpoint-form", root);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const payload = getFormPayload(form);
          const errors = {};
          if (!payload.server_id) errors.server_id = "Выберите сервер.";
          if (!payload.protocol) errors.protocol = "Укажите protocol.";
          if (!isPort(payload.port)) errors.port = "Port должен быть числом от 1 до 65535.";
          if (showFormErrors(form, errors)) return;

          await submitDialogForm(form, async () => {
            await apiRequest("/admin/server-endpoints", {
              method: "POST",
              body: JSON.stringify({
                server_id: Number(payload.server_id),
                protocol: payload.protocol,
                port: Number(payload.port),
                node_id: payload.node_id ? Number(payload.node_id) : null,
                local_inbound_id: payload.local_inbound_id || null,
                security: payload.security || null,
                sni: payload.sni || null,
                fingerprint: payload.fingerprint || null,
                public_key: payload.public_key || null,
                short_id: payload.short_id || null,
                transport_type: payload.transport_type || null,
                flow: payload.flow || null,
                encryption: payload.encryption || null,
                is_enabled: Boolean(payload.is_enabled),
              }),
            });
            await refreshAfterMutation("Endpoint добавлен", "Новый endpoint доступен для provisioning.");
          });
        });
      },
    });
  }

  function openNodeDialog() {
    openDialog({
      title: "Добавить узел",
      subtitle: "Узел регистрирует node-agent и создаёт credential. Shared secret можно задать вручную или дать API сгенерировать его.",
      body: `
        <form id="node-form" class="stack" novalidate>
          <div class="grid-2">
            ${field("display_name", "Название", "text", { placeholder: "Germany node", required: true })}
            ${field("node_key", "Node key", "text", { placeholder: "de-node-01", required: true })}
          </div>
          ${field("api_base_url", "Node-agent API URL", "url", { placeholder: "https://node.example.com", required: true, help: "URL node-agent, не публичный VLESS host." })}
          <div class="grid-2">
            ${field("key_id", "Key ID", "text", { value: "default", required: true })}
            ${field("selection_weight", "Вес выбора", "number", { value: "100", min: "1", step: "1" })}
          </div>
          ${switchField("is_enabled", "Узел включён", true, "Выключенный узел не должен получать новые задачи.")}
          <details class="accordion">
            <summary>Расширенные параметры безопасности</summary>
            <div class="accordion-body">
              ${field("shared_secret", "Shared secret", "text", { placeholder: "Оставьте пустым для автогенерации", help: "Сохраните значение сразу после создания, если задаёте его вручную." })}
            </div>
          </details>
        </form>
      `,
      footer: `
        <button class="btn btn-ghost" type="button" data-dialog-close>Отмена</button>
        <button class="btn btn-primary" type="submit" form="node-form">Добавить узел</button>
      `,
      onMount: (root) => {
        const form = $("#node-form", root);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const payload = getFormPayload(form);
          const errors = {};
          if (!payload.display_name) errors.display_name = "Укажите название.";
          if (!payload.node_key) errors.node_key = "Укажите node key.";
          if (!isValidUrl(payload.api_base_url)) errors.api_base_url = "Введите корректный URL node-agent.";
          if (!payload.key_id) errors.key_id = "Укажите key ID.";
          if (!isPositiveInteger(payload.selection_weight)) errors.selection_weight = "Вес должен быть целым числом больше нуля.";
          if (showFormErrors(form, errors)) return;

          await submitDialogForm(form, async () => {
            const response = await apiRequest("/admin/nodes", {
              method: "POST",
              body: JSON.stringify({
                display_name: payload.display_name,
                node_key: payload.node_key,
                api_base_url: payload.api_base_url,
                key_id: payload.key_id,
                shared_secret: payload.shared_secret || null,
                selection_weight: Number(payload.selection_weight),
                is_enabled: Boolean(payload.is_enabled),
              }),
            });
            closeDialog();
            await loadAllData();
            renderRoute();
            showNodeSecretDialog(response);
          }, { closeOnSuccess: false });
        });
      },
    });
  }

  function showNodeSecretDialog(response) {
    const credential = response?.credential || {};
    const secret = credential.shared_secret || "";
    openDialog({
      title: "Узел создан",
      subtitle: "Сохраните shared secret сейчас. Позже он может быть недоступен в интерфейсе.",
      body: `
        ${alertBox("info", "Credential готов", "Укажите key_id и shared_secret в настройках node-agent.")}
        <div class="settings-list mt-4">
          ${settingsRow("Node ID", `#${escapeHtml(response?.node?.node_id || "")}`)}
          ${settingsRow("Key ID", escapeHtml(credential.key_id || "default"))}
          ${settingsRow("Shared secret", secret ? `<code>${escapeHtml(secret)}</code>` : "secret не вернулся из API")}
        </div>
      `,
      footer: `
        ${secret ? `<button class="btn btn-secondary" type="button" data-action="copyText" data-copy="${escapeAttr(secret)}">Скопировать secret</button>` : ""}
        <button class="btn btn-primary" type="button" data-dialog-close>Готово</button>
      `,
    });
  }

  function markPaymentPaid(paymentOrderId) {
    confirmServerAction({
      title: `Отметить заказ #${paymentOrderId} оплаченным?`,
      message: "Это создаст payment event и поставит обработку в очередь. Используйте только если платёж действительно получен.",
      confirmLabel: "Отметить оплаченным",
      run: () => apiRequest(`/admin/payment-orders/${paymentOrderId}/mark-paid`, { method: "POST" }),
      success: "Платёж поставлен в обработку.",
    });
  }

  function provisionSubscription(subscriptionId) {
    confirmServerAction({
      title: `Выдать доступ по подписке #${subscriptionId}?`,
      message: "Система поставит provisioning в очередь. Если endpoint привязан к node-agent, задача появится в очереди узла.",
      confirmLabel: "Выдать доступ",
      run: () => apiRequest(`/admin/subscriptions/${subscriptionId}/provision`, { method: "POST" }),
      success: "Provisioning поставлен в очередь.",
    });
  }

  function openExpiryDialog(id, action) {
    const retry = action === "retry";
    openDialog({
      title: `${retry ? "Повторить обновление" : "Сверить срок"} · VPN #${id}`,
      subtitle: retry
        ? "Сначала проверим данные. При расхождении поставим обновление в очередь. Повторное подтверждение отсутствия клиента запустит восстановление."
        : "Проверим срок на сервере и сохраним результат. Параметры клиента останутся прежними.",
      body: `<form id="expiry-form" class="stack" novalidate>
        ${field("reason", "Причина", "text", {
          placeholder: "Например, обращение клиента после продления",
          required: true, maxlength: "300", help: "Причина попадёт в журнал. Не указывайте ключи и пароли.",
        })}
      </form>`,
      footer: `<button class="btn btn-ghost" type="button" data-dialog-close>Отмена</button>
        <button class="btn btn-primary" type="submit" form="expiry-form">${retry ? "Повторить" : "Сверить"}</button>`,
      onMount: (root) => {
        const form = $("#expiry-form", root);
        form.addEventListener("submit", async (event) => {
          event.preventDefault();
          const reason = form.elements.reason.value.trim();
          if (showFormErrors(form, reason.length < 3 ? { reason: "Укажите причину от 3 до 300 символов." } : {})) return;
          await submitDialogForm(form, async () => {
            const result = await apiRequest(`/admin/vpn-configurations/${id}/expiry/${action}`, {
              method: "POST", body: JSON.stringify({ reason }),
            });
            closeDialog();
            await loadAllData();
            renderRoute();
            const ok = ["confirmed", "queued", "pending"].includes(result.status);
            showToast(ok ? "success" : "warning", `VPN #${id}`, expiryMessage(result.status));
          });
        });
      },
    });
  }

  function revokeVpnConfiguration(vpnConfigurationId) {
    confirmServerAction({
      title: `Отозвать VPN-конфиг #${vpnConfigurationId}?`,
      message: "Это опасное действие: клиент может потерять доступ. Проверьте подписку и причину отзыва.",
      confirmLabel: "Отозвать конфиг",
      variant: "danger",
      run: () => apiRequest(`/admin/vpn-configurations/${vpnConfigurationId}/revoke`, { method: "POST" }),
      success: "Отзыв VPN-конфига поставлен в очередь.",
    });
  }

  function syncNode(nodeId) {
    confirmServerAction({
      title: `Синхронизировать узел #${nodeId}?`,
      message: "API запросит статус node-agent и обновит состояние узла.",
      confirmLabel: "Синхронизировать",
      run: () => apiRequest(`/admin/nodes/${nodeId}/sync`, { method: "POST" }),
      success: "Синхронизация узла выполнена.",
    });
  }

  function dispatchTask(nodeTaskId) {
    confirmServerAction({
      title: `Отправить задачу #${nodeTaskId}?`,
      message: "Задача будет принудительно отправлена в worker queue для dispatch на node-agent.",
      confirmLabel: "Отправить задачу",
      run: () => apiRequest(`/admin/nodes/tasks/${nodeTaskId}/dispatch`, { method: "POST" }),
      success: "Задача отправлена в очередь.",
    });
  }

  function confirmServerAction({ title, message, confirmLabel, run, success, variant = "primary" }) {
    openDialog({
      title,
      subtitle: "Подтвердите действие, чтобы избежать случайных операций.",
      body: alertBox(variant === "danger" ? "danger" : "warning", "Подтверждение", message),
      footer: `
        <button class="btn btn-ghost" type="button" data-dialog-close>Отмена</button>
        <button id="confirm-action" class="btn ${variant === "danger" ? "btn-danger" : "btn-primary"}" type="button">${escapeHtml(confirmLabel)}</button>
      `,
      onMount: (root) => {
        $("#confirm-action", root).addEventListener("click", async (event) => {
          const button = event.currentTarget;
          setButtonPending(button, true, "Выполняем...");
          try {
            await run();
            closeDialog();
            await loadAllData();
            renderRoute();
            showToast("success", "Готово", success);
          } catch (error) {
            showToast("danger", "Действие не выполнено", humanizeError(error));
            setButtonPending(button, false);
          }
        });
      },
    });
  }

  async function submitDialogForm(form, onSubmit, options = {}) {
    const submit = form.closest(".dialog").querySelector("button[type='submit']");
    setButtonPending(submit, true, "Сохраняем...");
    try {
      await onSubmit();
      if (options.closeOnSuccess !== false) {
        closeDialog();
      }
    } catch (error) {
      showToast("danger", "Не удалось сохранить", humanizeError(error));
      setButtonPending(submit, false);
    }
  }

  async function refreshAfterMutation(title, message) {
    closeDialog();
    await loadAllData();
    renderRoute();
    showToast("success", title, message);
  }

  function openDialog({ title, subtitle = "", body = "", footer = "", onMount = null }) {
    const root = $("#modal-root");
    root.innerHTML = `
      <section class="dialog" role="dialog" aria-modal="true" aria-labelledby="dialog-title" aria-describedby="dialog-subtitle">
        <header class="dialog-header">
          <div>
            <h2 id="dialog-title" class="dialog-title">${escapeHtml(title)}</h2>
            <p id="dialog-subtitle" class="dialog-subtitle">${escapeHtml(subtitle)}</p>
          </div>
          <button class="icon-button" type="button" data-dialog-close aria-label="Закрыть окно">×</button>
        </header>
        <div class="dialog-body">${body}</div>
        <footer class="dialog-footer">${footer}</footer>
      </section>
    `;
    document.body.classList.add("modal-open");
    $$('[data-dialog-close]', root).forEach((button) => button.addEventListener("click", closeDialog));
    if (onMount) onMount(root);
    setTimeout(() => root.querySelector("button, input, select, textarea")?.focus(), 0);
  }

  function closeDialog() {
    $("#modal-root").innerHTML = "";
    document.body.classList.remove("modal-open");
  }

  function renderTable({ route, rows, columns, empty }) {
    const serverPaginated = SERVER_PAGINATED_DATASETS.has(route);
    if (!rows.length) {
      return `
        <div class="card">
          ${empty}
          ${serverPaginated ? renderServerPagination(route) : ""}
        </div>
      `;
    }
    const clientPage = serverPaginated ? null : paginate(route, rows);
    const pageRows = clientPage ? clientPage.pageRows : rows;
    return `
      <div class="card table-card${route === "vpn" ? " vpn-table" : ""}">
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>${columns.map((column) => `<th scope="col">${escapeHtml(column.label)}</th>`).join("")}</tr>
            </thead>
            <tbody>
              ${pageRows.map((row) => `
                <tr>${columns.map((column) => `<td>${column.render(row)}</td>`).join("")}</tr>
              `).join("")}
            </tbody>
          </table>
        </div>
        ${serverPaginated
          ? renderServerPagination(route)
          : clientPage.totalPages > 1
            ? renderPagination(route, clientPage.page, clientPage.totalPages)
            : ""}
      </div>
    `;
  }

  function paginate(route, rows, perPage = 10) {
    const totalPages = Math.max(1, Math.ceil(rows.length / perPage));
    const page = Math.min(Math.max(Number(state.pagination[route] || 1), 1), totalPages);
    const start = (page - 1) * perPage;
    return { pageRows: rows.slice(start, start + perPage), totalPages, page };
  }

  function renderPagination(route, page, totalPages) {
    return `
      <div class="pagination" aria-label="Пагинация">
        <button class="btn btn-secondary btn-sm" type="button" ${page === 1 ? "disabled" : ""} data-action="setPage" data-route-page="${route}" data-page="${page - 1}">Назад</button>
        <span class="muted">${page} из ${totalPages}</span>
        <button class="btn btn-secondary btn-sm" type="button" ${page === totalPages ? "disabled" : ""} data-action="setPage" data-route-page="${route}" data-page="${page + 1}">Вперёд</button>
      </div>
    `;
  }

  function renderServerPagination(route) {
    const page = getServerPage(route);
    const pageNumber = Math.floor(page.offset / SERVER_PAGE_SIZE) + 1;
    const range = page.itemCount
      ? `Загружены записи ${page.offset + 1}–${page.offset + page.itemCount}`
      : "На текущей странице записей нет";
    return `
      <div class="pagination" aria-label="Серверная пагинация">
        <span class="pagination-copy muted">Страница ${pageNumber}. ${range} (это не полный список).</span>
        <div class="pagination-actions">
          <button class="btn btn-secondary btn-sm" type="button" ${page.offset === 0 ? "disabled" : ""} data-action="changeServerPage" data-page-dataset="${route}" data-page-direction="previous">Назад</button>
          <button class="btn btn-secondary btn-sm" type="button" ${page.hasMore ? "" : "disabled"} data-action="changeServerPage" data-page-dataset="${route}" data-page-direction="next">Вперёд</button>
        </div>
      </div>
    `;
  }

  function filterBar(route, { placeholder, statusOptions: options }) {
    const searchValue = state.search[route] || "";
    const status = getFilter(route, "status", "all");
    return `
      <div class="filter-bar" role="search">
        <div class="filter-controls">
          <label class="field field-fluid">
            <span class="field-label">Поиск</span>
            <input class="input" type="search" data-search="${route}" value="${escapeAttr(searchValue)}" placeholder="${escapeAttr(placeholder)}" />
            ${SERVER_PAGINATED_DATASETS.has(route) ? `<span class="field-help">Поиск применяется только к текущей странице из ${SERVER_PAGE_SIZE} записей.</span>` : ""}
          </label>
          <label class="field">
            <span class="field-label">Статус</span>
            <select class="select" data-filter="${route}:status">
              ${options.map(([value, label]) => `<option value="${escapeAttr(value)}" ${status === value ? "selected" : ""}>${escapeHtml(label)}</option>`).join("")}
            </select>
          </label>
        </div>
      </div>
    `;
  }

  function statusOptions(keys) {
    const labels = {
      all: "Все статусы",
      active: "Активные",
      scheduled: "Запланированные",
      expired: "Истёкшие",
      enabled: "Включены",
      disabled: "Выключены",
      ended: "Завершены",
      cancelled: "Отменены",
      paused: "На паузе",
      created: "Созданы",
      pending: "Ожидают",
      paid: "Оплачены",
      failed: "Ошибки",
      offline: "Offline",
      online: "Online",
      unknown: "Unknown",
      provisioning: "Provisioning",
      revoked: "Отозваны",
      expired: "Истекли",
      running: "В работе",
      completed: "Завершены",
      retrying: "Retrying",
    };
    return keys.map((key) => [key, labels[key] || key]);
  }

  function applySearchAndStatus(route, rows, toText) {
    const query = String(state.search[route] || "").trim().toLowerCase();
    const status = getFilter(route, "status", "all");
    return rows.filter((row) => {
      const text = toText(row).toLowerCase();
      const matchesQuery = !query || text.includes(query);
      const matchesStatus = status === "all" || text.includes(status) || row.status === status ||
        (status === "enabled" && row.is_enabled === true) ||
        (status === "disabled" && row.is_enabled === false) ||
        (status === "online" && getNodeStatus(row) === "online") ||
        (status === "offline" && getNodeStatus(row) === "offline") ||
        (status === "unknown" && getNodeStatus(row) === "unknown");
      return matchesQuery && matchesStatus;
    });
  }

  function tabs(route, active, items) {
    return `
      <div class="tabs" role="tablist">
        ${items.map(([key, label]) => `
          <button class="tab-button" role="tab" aria-selected="${active === key}" type="button" data-action="setTab" data-id="${key}">${escapeHtml(label)}</button>
        `).join("")}
      </div>
    `;
  }

  function pageHeader({ title, description, actions = "" }) {
    return `
      <header class="page-header">
        <div>
          <p class="eyebrow">${familySession ? "Soter · ProjectVPN" : "VLESS ShopBot"}</p>
          <h2 class="page-title">${escapeHtml(title)}</h2>
          <p class="muted">${escapeHtml(description)}</p>
        </div>
        <div class="page-header-actions">${actions}</div>
      </header>
    `;
  }

  function statCard(label, value, note) {
    return `
      <article class="stat-card">
        <p class="stat-label">${escapeHtml(label)}</p>
        <p class="stat-value">${escapeHtml(value)}</p>
        <p class="stat-note">${escapeHtml(note)}</p>
      </article>
    `;
  }

  function infoCard(title, text, marker) {
    return `
      <article class="card">
        <div class="card-body stack-sm">
          <div class="empty-icon" aria-hidden="true">${escapeHtml(marker)}</div>
          <h3 class="card-title">${escapeHtml(title)}</h3>
          <p class="muted">${escapeHtml(text)}</p>
        </div>
      </article>
    `;
  }

  function titleCell(title, subtitle = "") {
    return `<span class="cell-title">${escapeHtml(title ?? "—")}</span>${subtitle ? `<span class="cell-subtitle">${escapeHtml(subtitle)}</span>` : ""}`;
  }

  function smallDetails(value) {
    return `<span class="cell-subtitle">${escapeHtml(value || "—")}</span>`;
  }

  function copyableText(value) {
    if (!value) return `<span class="muted">—</span>`;
    return `
      <span class="cell-subtitle">${escapeHtml(String(value).slice(0, 18))}...</span>
      <button class="btn btn-ghost btn-sm" type="button" data-action="copyText" data-copy="${escapeAttr(value)}">Копировать</button>
    `;
  }

  function kpiRow(label, value, tone = "neutral") {
    return `
      <div class="kpi-row">
        <span>${escapeHtml(label)}</span>
        <strong>${badge(value, tone)}</strong>
      </div>
    `;
  }

  function settingsRow(label, value) {
    return `
      <div class="settings-row">
        <div><strong>${escapeHtml(label)}</strong><span>${value}</span></div>
      </div>
    `;
  }

  function badge(value, tone = null) {
    const normalized = String(value ?? "unknown").toLowerCase();
    const badgeTone = tone || statusTone(normalized);
    return `<span class="badge badge-${badgeTone}">${escapeHtml(humanStatus(familySession ? String(value ?? "—") : normalized))}</span>`;
  }

  function alertBox(type, title, message) {
    return `
      <div class="alert alert-${type}" role="status">
        <span class="status-dot status-${type === "danger" ? "danger" : type === "warning" ? "warning" : "info"}" aria-hidden="true"></span>
        <div><strong>${escapeHtml(title)}</strong><p>${escapeHtml(message)}</p></div>
      </div>
    `;
  }

  function emptyState(title, message, icon = "∅", action = "") {
    return `
      <div class="empty-state">
        <div class="empty-icon" aria-hidden="true">${escapeHtml(icon)}</div>
        <h3>${escapeHtml(title)}</h3>
        <p>${escapeHtml(message)}</p>
        ${action}
      </div>
    `;
  }

  function errorState(title, message) {
    return `
      <div class="card">
        <div class="error-state">
          <div class="error-icon" aria-hidden="true">!</div>
          <h3>${escapeHtml(title)}</h3>
          <p>${escapeHtml(message)}</p>
          <button class="btn btn-primary" type="button" data-action="retryLoad">Повторить</button>
        </div>
      </div>
    `;
  }

  function renderSkeletonPage() {
    return `
      <div class="skeleton-grid">
        <div class="skeleton-line skeleton-w-sm"></div>
        <div class="grid-4">
          <div class="skeleton-card"></div><div class="skeleton-card"></div><div class="skeleton-card"></div><div class="skeleton-card"></div>
        </div>
        <div class="skeleton-card skeleton-h-table"></div>
      </div>
    `;
  }

  function renderErrorSummary() {
    const keys = Object.keys(state.errors).filter((key) => key !== "ready" && key !== "live");
    if (!keys.length) return "";
    const message = keys.map((key) => `${key}: ${humanizeError(state.errors[key])}`).join(" ");
    return errorState("Часть данных не загрузилась", message);
  }

  function field(name, label, type = "text", options = {}) {
    return `
      <label class="field" data-field="${escapeAttr(name)}">
        <span class="field-label">${escapeHtml(label)}</span>
        <input
          class="input"
          id="${escapeAttr(name)}"
          name="${escapeAttr(name)}"
          type="${escapeAttr(type)}"
          value="${escapeAttr(options.value || "")}"
          placeholder="${escapeAttr(options.placeholder || "")}"
          ${options.required ? "required" : ""}
          ${options.min ? `min="${escapeAttr(options.min)}"` : ""}
          ${options.max ? `max="${escapeAttr(options.max)}"` : ""}
          ${options.step ? `step="${escapeAttr(options.step)}"` : ""}
          ${options.maxlength ? `maxlength="${escapeAttr(options.maxlength)}"` : ""}
        />
        ${options.help ? `<span class="field-help">${escapeHtml(options.help)}</span>` : ""}
        <span class="form-error" data-error-for="${escapeAttr(name)}"></span>
      </label>
    `;
  }

  function textareaField(name, label, options = {}) {
    return `
      <label class="field" data-field="${escapeAttr(name)}">
        <span class="field-label">${escapeHtml(label)}</span>
        <textarea class="textarea" id="${escapeAttr(name)}" name="${escapeAttr(name)}" placeholder="${escapeAttr(options.placeholder || "")}">${escapeHtml(options.value || "")}</textarea>
        ${options.help ? `<span class="field-help">${escapeHtml(options.help)}</span>` : ""}
        <span class="form-error" data-error-for="${escapeAttr(name)}"></span>
      </label>
    `;
  }

  function selectField(name, label, optionsList, options = {}) {
    return `
      <label class="field" data-field="${escapeAttr(name)}">
        <span class="field-label">${escapeHtml(label)}</span>
        <select class="select" id="${escapeAttr(name)}" name="${escapeAttr(name)}" ${options.required ? "required" : ""}>
          ${optionsList.map(([value, optionLabel]) => `<option value="${escapeAttr(value)}">${escapeHtml(optionLabel)}</option>`).join("")}
        </select>
        ${options.help ? `<span class="field-help">${escapeHtml(options.help)}</span>` : ""}
        <span class="form-error" data-error-for="${escapeAttr(name)}"></span>
      </label>
    `;
  }

  function switchField(name, label, checked = false, help = "") {
    return `
      <label class="switch-row" data-field="${escapeAttr(name)}">
        <span><strong>${escapeHtml(label)}</strong>${help ? `<span class="cell-subtitle">${escapeHtml(help)}</span>` : ""}</span>
        <input type="checkbox" name="${escapeAttr(name)}" ${checked ? "checked" : ""} />
      </label>
    `;
  }

  function getFormPayload(form) {
    const payload = {};
    const formData = new FormData(form);
    for (const [key, value] of formData.entries()) {
      payload[key] = String(value).trim();
    }
    $$('input[type="checkbox"]', form).forEach((input) => {
      payload[input.name] = input.checked;
    });
    return payload;
  }

  function showFormErrors(form, errors) {
    $$(".field, .switch-row", form).forEach((fieldNode) => fieldNode.classList.remove("has-error"));
    $$(".form-error", form).forEach((errorNode) => {
      errorNode.textContent = "";
    });
    const names = Object.keys(errors);
    names.forEach((name) => {
      const fieldNode = form.querySelector(`[data-field="${CSS.escape(name)}"]`);
      const errorNode = form.querySelector(`[data-error-for="${CSS.escape(name)}"]`);
      fieldNode?.classList.add("has-error");
      if (errorNode) errorNode.textContent = errors[name];
    });
    if (names.length) {
      form.querySelector(`[name="${CSS.escape(names[0])}"]`)?.focus();
      return true;
    }
    return false;
  }

  function setButtonPending(button, isPending, label = "Сохраняем...") {
    if (!button) return;
    if (isPending) {
      button.dataset.originalLabel = button.textContent;
      button.textContent = label;
      button.disabled = true;
    } else {
      button.textContent = button.dataset.originalLabel || button.textContent;
      button.disabled = false;
      delete button.dataset.originalLabel;
    }
  }

  function showToast(type, title, message) {
    const root = $("#toast-root");
    const id = `toast-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const toast = document.createElement("div");
    toast.className = "toast";
    toast.id = id;
    toast.innerHTML = `
      <span class="status-dot status-${type === "danger" ? "danger" : type === "success" ? "success" : type === "warning" ? "warning" : "info"}" aria-hidden="true"></span>
      <div><strong>${escapeHtml(title)}</strong><p>${escapeHtml(message)}</p></div>
    `;
    root.appendChild(toast);
    setTimeout(() => toast.remove(), 5200);
  }

  function humanizeError(error) {
    if (!error) return "Неизвестная ошибка.";
    if (error.status === 0) return "Нет связи с API. Проверьте, что backend запущен и доступен из браузера.";
    if (error.status === 401) return "Административный токен не принят. Проверьте ADMIN_API_TOKEN.";
    if (error.status === 404) return "Сущность не найдена. Обновите данные и попробуйте ещё раз.";
    if (error.status === 409) return "Конфликт данных: такая сущность уже существует или нарушено уникальное ограничение.";
    if (error.status === 422) return "Проверьте поля формы: API отклонил некорректные данные.";
    if (error.status >= 500) return "Backend не смог выполнить запрос. Проверьте логи API/worker и повторите действие.";
    return error.message || "Запрос не выполнен.";
  }

  function humanStatus(value) {
    const map = {
      active: "Активно",
      scheduled: "Запланировано",
      enabled: "Включено",
      disabled: "Выключено",
      ended: "Завершено",
      cancelled: "Отменено",
      paused: "Пауза",
      created: "Создано",
      pending: "Ожидает",
      paid: "Оплачено",
      succeeded: "Успешно",
      completed: "Завершено",
      failed: "Ошибка",
      retrying: "Повтор",
      running: "В работе",
      revoked: "Отозвано",
      expired: "Истекло",
      provisioning: "Выдаётся",
      online: "Online",
      offline: "Offline",
      unknown: "Unknown",
      ready: "Ready",
      attention: "Внимание",
      dummy: "Dummy",
      yookassa: "YooKassa",
      cryptobot: "CryptoBot",
      heleket: "Heleket",
      ton: "TON",
      env: "ENV",
    };
    return map[String(value).toLowerCase()] || String(value || "—");
  }

  function statusTone(value) {
    const normalized = String(value || "").toLowerCase();
    if (["active", "enabled", "paid", "succeeded", "completed", "online", "ready", "ok"].includes(normalized)) return "success";
    if (["pending", "scheduled", "created", "retrying", "provisioning", "running", "attention"].includes(normalized)) return "warning";
    if (["failed", "revoked", "expired", "disabled", "offline", "cancelled", "error"].includes(normalized)) return "danger";
    if (["dummy", "yookassa", "cryptobot", "heleket", "ton", "env"].includes(normalized)) return "info";
    return "neutral";
  }

  function isPaidOrder(order) {
    return String(order.status || "").toLowerCase() === "paid" || Boolean(order.paid_at);
  }

  function getNodeStatus(node) {
    return String(node.health_status || node.status || "unknown").toLowerCase();
  }

  function formatMoney(minor, currency = "RUB") {
    const value = Number(minor || 0) / 100;
    try {
      return new Intl.NumberFormat("ru-RU", { style: "currency", currency: currency || "RUB" }).format(value);
    } catch {
      return `${value.toFixed(2)} ${currency || ""}`.trim();
    }
  }

  function formatDateTime(value) {
    if (!value) return "—";
    const date = value instanceof Date ? value : new Date(value);
    if (Number.isNaN(date.getTime())) return "—";
    return new Intl.DateTimeFormat("ru-RU", {
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    }).format(date);
  }

  function latestDate(current, ...values) {
    const dates = [current, ...values]
      .filter(Boolean)
      .map((value) => new Date(value))
      .filter((date) => !Number.isNaN(date.getTime()))
      .sort((a, b) => b.getTime() - a.getTime());
    return dates[0]?.toISOString() || current;
  }

  function compareDateDesc(a, b) {
    return new Date(b || 0).getTime() - new Date(a || 0).getTime();
  }

  function isPositiveNumber(value) {
    return Number(value) > 0;
  }

  function isPositiveInteger(value) {
    const number = Number(value);
    return Number.isInteger(number) && number > 0;
  }

  function isPort(value) {
    const number = Number(value);
    return Number.isInteger(number) && number >= 1 && number <= 65535;
  }

  function isValidUrl(value) {
    try {
      const url = new URL(value);
      return ["http:", "https:"].includes(url.protocol);
    } catch {
      return false;
    }
  }

  async function copyToClipboard(value) {
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      showToast("success", "Скопировано", "Значение помещено в буфер обмена.");
    } catch {
      showToast("warning", "Не удалось скопировать", "Скопируйте значение вручную из поля.");
    }
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function escapeAttr(value) {
    return escapeHtml(value);
  }
})();
