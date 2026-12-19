const tg = window.Telegram?.WebApp;
tg?.ready();
tg?.expand();
if (tg?.themeParams?.bg_color) document.documentElement.style.setProperty("--bg", tg.themeParams.bg_color);

const initData = tg?.initData || "";
const state = { auth: null, deals: [], apiReady: false, showAll: false };

async function api(path, options = {}) {
  const base = window.SAFEDEAL_API_BASE || "";
  const response = await fetch(base + path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      "X-Telegram-Init-Data": initData,
      ...(options.headers || {}),
    },
  });
  let data = null;
  try { data = await response.json(); } catch (_) {}
  if (!response.ok) throw new Error(data?.error || "Ошибка сервера");
  return data;
}

function statusLabel(status) {
  return {
    open: "Ожидает покупателя",
    awaiting_payment: "Ожидает оплаты",
    payment_check: "На проверке",
    funded: "В защите",
    delivered: "Ожидает подтверждения",
    dispute: "Спор",
    payout_details: "Нужны реквизиты",
    payout_wait: "Выплата",
    closed: "Завершена",
    cancelled: "Отменена",
  }[status] || status;
}

function escapeHtml(value) {
  const div = document.createElement("div");
  div.textContent = value ?? "";
  return div.innerHTML;
}

function toast(message) {
  const element = document.querySelector("#toast");
  element.textContent = message;
  element.classList.remove("hidden");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => element.classList.add("hidden"), 2600);
}

function openSheet(html) {
  document.querySelector("#sheetContent").innerHTML = html;
  document.querySelector("#sheet").classList.remove("hidden");
  document.querySelector("#sheetBackdrop").classList.remove("hidden");
  if (tg) tg.HapticFeedback?.selectionChanged();
}

function closeSheet() {
  document.querySelector("#sheet").classList.add("hidden");
  document.querySelector("#sheetBackdrop").classList.add("hidden");
}

function renderStats() {
  if (!state.apiReady) {
    document.querySelector("#stats").classList.add("hidden");
    return;
  }
  document.querySelector("#stats").classList.remove("hidden");
  const active = state.deals.filter(d => !["closed", "cancelled"].includes(d.status)).length;
  const pendingConfirmations = state.deals.filter(d => d.status === "delivered").length;
  document.querySelector("#stats").innerHTML = `
    <div class="stat"><strong>${state.deals.length}</strong><span>Всего сделок</span></div>
    <div class="stat"><strong>${active}</strong><span>Активных</span></div>
    <div class="stat"><strong>${pendingConfirmations}</strong><span>Ждут подтверждения</span></div>
  `;
}

function renderDeals() {
  const container = document.querySelector("#deals");
  if (!state.apiReady) {
    document.querySelector("#showAll").classList.add("hidden");
    container.innerHTML = `
      <div class="empty">
        <strong>Сделки под контролем бота</strong>
        Создайте сделку здесь — бот сохранит её и пришлёт ссылку для покупателя.
        <button class="action secondary" id="openBot">Открыть чат с ботом</button>
      </div>`;
    container.querySelector("#openBot").addEventListener("click", () => {
      tg?.openTelegramLink("https://t.me/garant1r9_bot");
    });
    return;
  }
  document.querySelector("#showAll").classList.remove("hidden");
  if (!state.deals.length) {
    container.innerHTML = `<div class="empty"><strong>Сделок пока нет</strong>Создайте первую безопасную сделку</div>`;
    return;
  }
  const visibleDeals = state.showAll ? state.deals : state.deals.slice(0, 8);
  container.innerHTML = visibleDeals.map(deal => `
    <button class="deal-card" data-deal="${deal.id}">
      <div class="deal-head">
        <span class="deal-title">${escapeHtml(deal.title)}</span>
        <span class="status ${["closed"].includes(deal.status) ? "done" : ""}">${statusLabel(deal.status)}</span>
      </div>
      <div class="deal-meta">
        <div><span>Сумма сделки</span><strong>${deal.amountText} ${deal.currency}</strong></div>
        <div><span>№ ${deal.id}</span><strong>${deal.role === "seller" ? "Исполнитель" : deal.role === "buyer" ? "Покупатель" : "В ожидании"}</strong></div>
      </div>
    </button>
  `).join("");
  container.querySelectorAll("[data-deal]").forEach(card =>
    card.addEventListener("click", () => openDeal(Number(card.dataset.deal)))
  );
  const showAll = document.querySelector("#showAll");
  showAll.textContent = state.showAll ? "Свернуть" : "Все";
  showAll.onclick = () => {
    state.showAll = !state.showAll;
    renderDeals();
  };
}

async function loadDeals() {
  state.deals = await api("/api/deals");
  renderStats();
  renderDeals();
}

function createSheet() {
  openSheet(`
    <h2>Новая сделка</h2>
    <label class="field">Предмет сделки
      <input id="dealTitle" maxlength="300" placeholder="Например: разработка лендинга">
    </label>
    <div class="amount-row">
      <label class="field">Сумма
        <input id="dealAmount" inputmode="decimal" placeholder="1500">
      </label>
      <label class="field">Валюта
        <select id="dealCurrency">
          <option>RUB</option><option>UAH</option><option>USD</option><option>USDT</option>
        </select>
      </label>
    </div>
    <button class="action" id="createDeal">Создать сделку</button>
  `);
  document.querySelector("#createDeal").addEventListener("click", createDeal);
  document.querySelector("#dealTitle").focus();
}

async function createDeal() {
  const button = document.querySelector("#createDeal");
  button.disabled = true;
  try {
    const payload = {
      action: "createDeal",
      title: document.querySelector("#dealTitle").value.trim(),
      amount: document.querySelector("#dealAmount").value.trim(),
      currency: document.querySelector("#dealCurrency").value,
    };
    if (!payload.title || !payload.amount || !Number.isFinite(Number(payload.amount)) || Number(payload.amount) <= 0) {
      throw new Error("Укажите предмет сделки и корректную сумму");
    }
    if (!state.apiReady) {
      if (!tg?.initData || !tg?.sendData) {
        throw new Error("Создание сделки доступно в Mini App внутри Telegram");
      }
      tg.sendData(JSON.stringify(payload));
      return;
    }
    const deal = await api("/api/deals", { method: "POST", body: JSON.stringify(payload) });
    closeSheet();
    await loadDeals();
    openDeal(deal.id);
    toast("Сделка создана");
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
  }
}

async function openDeal(dealId) {
  try {
    const deal = await api(`/api/deals/${dealId}`);
    const canConfirm = ["funded", "delivered"].includes(deal.status) &&
      ((deal.role === "buyer" && !deal.buyerConfirmed) ||
       (deal.role === "seller" && !deal.sellerConfirmed));
    const canCancel = ["open", "awaiting_payment"].includes(deal.status);
    const canJoin = deal.status === "open";
    const canProof = deal.status === "awaiting_payment" && deal.role === "buyer";
    const canPayout = deal.status === "payout_details" && deal.role === "seller";
    let actions = "";

    if (deal.status === "open" && deal.role === "seller") {
      actions = `<button class="action secondary" id="copyInvite">Скопировать ссылку-приглашение</button>`;
    } else if (canJoin) {
      actions = `<button class="action" id="joinDeal">Присоединиться как покупатель</button>`;
    }
    if (canConfirm) {
      actions += `<button class="action" id="confirmDeal">Подтвердить выполнение</button>`;
    }
    if (canProof) {
      actions += `<label class="field">Хэш транзакции или данные чека
        <textarea id="proofText" placeholder="TXID или краткое описание перевода"></textarea>
      </label><button class="action" id="sendProof">Отправить чек на проверку</button>`;
    }
    if (canPayout) {
      actions += `<label class="field">Реквизиты для выплаты
        <textarea id="payoutDetails" placeholder="Банк, карта или адрес USDT TRC20"></textarea>
      </label><button class="action" id="sendPayout">Сохранить реквизиты</button>`;
    }
    if (canCancel) actions += `<button class="action danger" id="cancelDeal">Отменить сделку</button>`;

    const inviteUrl = deal.inviteUrl;
    openSheet(`
      <p class="eyebrow">Сделка № ${deal.id}</p>
      <h2>${escapeHtml(deal.title)}</h2>
      <span class="status">${statusLabel(deal.status)}</span>
      <div class="detail-grid">
        <div class="detail"><span>Сумма</span><strong>${deal.amountText} ${deal.currency}</strong></div>
        <div class="detail"><span>К оплате покупателем</span><strong>${deal.totalText} ${deal.currency}</strong></div>
      </div>
      ${["funded","delivered"].includes(deal.status) ? `
        <div class="confirm-bars">
          <div class="confirm-bar ${deal.buyerConfirmed ? "done" : ""}">Покупатель<br><strong>${deal.buyerConfirmed ? "Подтвердил" : "Ожидается"}</strong></div>
          <div class="confirm-bar ${deal.sellerConfirmed ? "done" : ""}">Исполнитель<br><strong>${deal.sellerConfirmed ? "Подтвердил" : "Ожидается"}</strong></div>
        </div>` : ""}
      ${deal.status === "delivered" ? `<div class="notice">Выплата не будет отправлена, пока не подтвердят обе стороны.</div>` : ""}
      ${actions}
    `);

    document.querySelector("#copyInvite")?.addEventListener("click", () => {
      navigator.clipboard?.writeText(inviteUrl);
      toast("Ссылка скопирована");
    });
    document.querySelector("#joinDeal")?.addEventListener("click", () => runAction("join", dealId));
    document.querySelector("#confirmDeal")?.addEventListener("click", () => runAction("confirm", dealId));
    document.querySelector("#cancelDeal")?.addEventListener("click", () => runAction("cancel", dealId));
    document.querySelector("#sendProof")?.addEventListener("click", () => runAction("proof", dealId));
    document.querySelector("#sendPayout")?.addEventListener("click", () => runAction("payout", dealId));
  } catch (error) {
    toast(error.message);
  }
}

async function runAction(action, dealId) {
  try {
    let body = {};
    if (action === "proof") body = { proof: document.querySelector("#proofText").value };
    if (action === "payout") body = { details: document.querySelector("#payoutDetails").value };
    const deal = await api(`/api/deals/${dealId}/${action}`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    closeSheet();
    await loadDeals();
    openDeal(deal.id);
    tg?.HapticFeedback?.notificationOccurred("success");
    toast("Готово");
  } catch (error) {
    tg?.HapticFeedback?.notificationOccurred("error");
    toast(error.message);
  }
}

async function init() {
  if (!tg?.initData) {
    document.querySelector("#app").classList.remove("hidden");
    document.querySelector("#tabbar").classList.remove("hidden");
    document.querySelector("#greeting").textContent = "Откройте через Telegram";
    await loadDeals().catch(() => {
      state.apiReady = false;
      renderStats();
      renderDeals();
    });
    return;
  }
  try {
    const auth = await api("/api/auth");
    state.apiReady = true;
    state.auth = auth.user;
    document.querySelector("#avatar").textContent = auth.user.name?.[0]?.toUpperCase() || "S";
    document.querySelector("#greeting").textContent = `Добро пожаловать, ${auth.user.name || "пользователь"}`;
    if (!auth.user.ageOk) {
      document.querySelector("#consent").classList.remove("hidden");
      document.querySelector("#tabbar").classList.add("hidden");
    } else {
      document.querySelector("#app").classList.remove("hidden");
      document.querySelector("#tabbar").classList.remove("hidden");
      await loadDeals();
    }
  } catch (error) {
    state.apiReady = false;
    state.auth = tg.initDataUnsafe?.user ? {
      id: tg.initDataUnsafe.user.id,
      name: tg.initDataUnsafe.user.first_name || "Пользователь",
    } : null;
    document.querySelector("#avatar").textContent = state.auth?.name?.[0]?.toUpperCase() || "S";
    document.querySelector("#greeting").textContent = `Добро пожаловать, ${state.auth?.name || "пользователь"}`;
    document.querySelector("#consent").classList.add("hidden");
    document.querySelector("#app").classList.remove("hidden");
    document.querySelector("#tabbar").classList.remove("hidden");
    renderStats();
    renderDeals();
  }
}

document.querySelector("#acceptConsent").addEventListener("click", async () => {
  try {
    await api("/api/consent", { method: "POST", body: "{}" });
    state.apiReady = true;
    document.querySelector("#consent").classList.add("hidden");
    document.querySelector("#app").classList.remove("hidden");
    document.querySelector("#tabbar").classList.remove("hidden");
    await loadDeals();
  } catch (error) {
    toast(error.message);
  }
});

document.querySelector("#openCreate").addEventListener("click", createSheet);
document.querySelector("#avatar").addEventListener("click", () =>
  document.querySelector('[data-tab="profile"]').click()
);
document.querySelector("#refresh").addEventListener("click", async () => {
  if (!state.apiReady) {
    toast("Актуальные статусы доступны в чате с ботом");
    return;
  }
  await loadDeals().then(() => toast("Обновлено")).catch(error => toast(error.message));
});
document.querySelector("#sheetClose").addEventListener("click", closeSheet);
document.querySelector("#sheetBackdrop").addEventListener("click", closeSheet);
document.querySelectorAll("[data-tab]").forEach(tab => tab.addEventListener("click", () => {
  if (tab.dataset.tab === "create") createSheet();
  if (tab.dataset.tab === "home") closeSheet();
  if (tab.dataset.tab === "profile") openSheet(`<h2>Профиль</h2><div class="detail-grid"><div class="detail"><span>Имя</span><strong>${escapeHtml(state.auth?.name || "—")}</strong></div><div class="detail"><span>Telegram ID</span><strong>${state.auth?.id || "—"}</strong></div></div><div class="notice">Mini App использует только данные Telegram для идентификации сделки.</div>`);
}));

init();
