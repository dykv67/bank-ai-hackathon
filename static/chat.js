const $ = selector => document.querySelector(selector);
const conversation = $(".conversation");
const input = $("#message");
const profileSelect = $("#profile");
const accountSelect = $("#account");
let context, profile, activeVersion;
let busy = false;
let awaitingSupplier = false;
let historyGeneration = 0;
let recentGeneration = 0;
let connecting = false;
let decisionUncertain = false;
const settings = $("#settings");
const paymentDecisions = /^(да|подтверждаю|подтвердить в симуляции|нет|отмена|отмени)[.! ]*$/i;

function replaceChildren(node, ...children) {
    node.textContent = "";
    node.append(...children);
}

function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
}

function icon(name) {
    const node = element("i", null, "icon i-" + name);
    node.setAttribute("aria-hidden", "true");
    return node;
}

async function api(url, data) {
    let response;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 35000);
    try {
        const options = {signal: controller.signal, credentials: "same-origin", redirect: "error", cache: "no-store"};
        if (data !== undefined) Object.assign(options, {
            method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
        });
        response = await fetch(url, options);
    } catch (error) {
        const unavailable = new Error("Сервер недоступен. Проверьте соединение.");
        unavailable.connection = true;
        throw unavailable;
    } finally {
        clearTimeout(timer);
    }
    if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        const rejection = new Error(typeof error.detail === "string" ? error.detail : "Ошибка запроса. Попробуйте ещё раз.");
        rejection.status = response.status;
        throw rejection;
    }
    return response.json();
}

function notice(message = "", retry = false) {
    const bar = $("#notice");
    bar.hidden = !message;
    bar.textContent = message;
    if (retry) {
        const button = element("button", "Восстановить соединение", "secondary");
        button.onclick = bootstrap;
        bar.append(button);
    }
}

function money(minor, currency) {
    if (minor == null) return "—";
    return new Intl.NumberFormat("ru-BY", {style: "currency", currency, currencyDisplay: "code"}).format(minor / 100);
}

function date(value) {
    return value ? value.slice(0, 10).split("-").reverse().join(".") : "—";
}

function addMessage(text, role) {
    const node = element("p", text, "message " + role);
    conversation.append(node);
    conversation.scrollTop = conversation.scrollHeight;
    return node;
}

function paymentCard(supplier, minor, currency, fields) {
    const card = element("article", null, "payment");
    const details = element("dl");
    for (const [label, value] of fields) details.append(element("dt", label), element("dd", value));
    card.append(element("h2", supplier), element("p", money(minor, currency),
        minor < 0 ? "amount negative" : "amount"), details);
    conversation.append(card);
    return card;
}

function clearPreview(label = "Превью закрыто") {
    activeVersion = null;
    conversation.querySelectorAll(".decision button").forEach(button => button.disabled = true);
    for (const badge of conversation.querySelectorAll(".preview-status:not([data-closed])")) {
        badge.dataset.closed = "";
        replaceChildren(badge, icon("clock"), document.createTextNode(label));
    }
}

function addAccountChoice() {
    const choice = element("button", "Использовать выбранный счёт", "secondary");
    choice.onclick = () => { choice.disabled = true; send(choice.textContent); };
    conversation.append(choice);
}

function showPreview(preview) {
    clearPreview();
    activeVersion = preview.version;
    const d = preview.details;
    const card = paymentCard(d.supplier, d.amount_minor, d.currency, [
        ["Назначение", d.purpose], ["Счёт списания", d.payer_account], ["Счёт получателя", d.recipient_account],
        ...(preview.source_account ? [["Исходный счёт", preview.source_account]] : []),
        ["УНП получателя", d.unp],
        ["Источник реквизитов", preview.source + (preview.source_date ? " от " + date(preview.source_date) : "")],
    ]);
    const badge = element("p", null, "preview-status");
    badge.append(icon("clock"), document.createTextNode("Превью · документ ещё не создан"));
    card.prepend(badge);
    const actions = element("div", null, "decision");
    for (const label of ["Подтвердить в симуляции", "Отмена"]) {
        const button = element("button", label, label === "Отмена" ? "secondary" : "send");
        button.dataset.version = preview.version;
        button.onclick = () => send(label, preview.version);
        actions.append(button);
    }
    card.append(actions);
}

const explanationStates = {
    completed: "Выполнено", needs_clarification: "Нужно уточнение",
    awaiting_confirmation: "Ожидает подтверждения", blocked: "Заблокировано",
    cancelled: "Отменено", skipped: "Не выполнено", error: "Ошибка",
    uncertain: "Результат не подтверждён", awaiting_signature: "Ожидает второй подписи",
    bank_accepted: "Принят в симуляции",
};

const explanationReasons = {
    context_changed: "Изменился профиль или счёт", changed_intent: "Изменилась задача",
    replaced: "Подготовлена новая версия", stale_preview: "Версия превью больше не действует",
    expired_preview: "Истёк срок подтверждения", changed_details: "Реквизиты изменились",
    decision_already_recorded: "Решение уже обработано",
    insufficient_balance: "Недостаточно средств", balance_unavailable: "Не получен баланс",
    details_mismatch: "Реквизиты не прошли сверку", document_mismatch: "Сохранённые реквизиты не совпали с превью",
    http_error: "Банк вернул ошибку", no_response: "Ответ API не получен", invalid_response: "Некорректный ответ API",
    confirmation_required: "Нужно решение по этой версии", bank_rejected: "Банк отклонил документ",
    second_signature_required: "Ожидается дополнительная подпись",
    unconfirmed_write: "Результат записи не удалось подтвердить", unknown_bank_status: "Статус подписания не подтверждён",
    emergency_stop: "Запись приостановлена оператором", policy_override: "Сработала серверная политика",
    cancellation_after_submission: "Состояние документа сохранилось",
};

function showExplanation(explanation, open) {
    const details = element("details", null, "explanation");
    details.open = Boolean(open);
    details.append(element("summary", "Как получен результат"),
        element("p", explanation.task + " · " + explanationStates[explanation.state], "explanation-heading"));
    const facts = explanation.facts;
    const data = element("dl");
    const labels = {
        supplier: "Контрагент", account: "Счёт", source_account: "Исходный счёт", purpose: "Назначение",
        source_document: "Исходный документ", document_id: "Банковский документ", source: "Источник",
        selection_rule: "Почему выбран документ", context: "Контекст", source_date: facts.date_kind,
        before_id: "Операция для сравнения", search_scope: "Область поиска",
        filter_status: "Учитываемый статус", filter_direction: "Тип операций", date_filter_rule: "Правило отбора по датам",
        excluded_statuses: "Исключения", date_from: "Фильтр от", date_to: "Фильтр до",
        matches: "Совпадений в справочнике", directory_match: "Совпадение названия",
        missing: "Недостаёт", clarification: "Причина уточнения", amount_minor: "Сумма", currency: "Валюта",
        confirmation: "Подтверждение", pending_checks: "Перед запуском", decision_received: "Решение",
        status_check_only: "Сверка после сбоя", bank_status: "Статус mock API", bank_status_id: "Код статуса",
        balance_minor: "Текущий баланс", shortfall_minor: "Недостающая сумма",
        as_of: "Дата расчёта", period_from: "Прогноз от", period_to: "Прогноз до",
        history_from: "История от", history_to: "История до", expected_minor: "Ожидаемые списания",
        remaining_minor: "Прогноз остатка", deficit_date: "Возможная дата дефицита",
    };
    for (const [key, label] of Object.entries(labels)) {
        const value = facts[key];
        if (value == null || !label) continue;
        const formatted = key.endsWith("_minor") ?
            (facts.currency ? money(value, facts.currency) : (value / 100).toLocaleString("ru-BY")) :
            (typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value) ? date(value) : value);
        data.append(element("dt", label), element("dd", formatted));
    }
    if (facts.recipient_entered) details.append(element("p", facts.recipient_entered));
    if (data.childNodes.length) details.append(data);
    if (explanation.steps.length) {
        const steps = element("ol");
        for (const step of explanation.steps) {
            const text = [explanationStates[step.state], step.source, step.method,
                step.http_code == null ? null : "HTTP " + step.http_code, step.bank_status,
                explanationReasons[step.code]].filter(Boolean).join(" · ");
            const item = element("li");
            item.dataset.state = step.state;
            item.append(element("strong", step.label + (step.count ? " × " + step.count : "")),
                element("small", text));
            steps.append(item);
        }
        details.append(steps);
    }
    const calls = explanation.steps.filter(step => step.method);
    if (calls.length) {
        const routes = element("details");
        const list = element("ul");
        for (const step of calls) {
            list.append(element("li", step.method + " " + step.route + (step.count ? " × " + step.count : "")));
        }
        routes.append(element("summary", "Маршруты mock API"), list);
        details.append(routes);
    }
    details.append(element("p", "Запросов записи в банк за этот шаг диалога: " + explanation.write_requests + "."));
    if (explanationReasons[explanation.reason]) details.append(element("p", explanationReasons[explanation.reason]));
    if (explanation.next_action) details.append(element("p", explanation.next_action));
    conversation.append(details);
    return details;
}

function showForecast(result, openDetails) {
    const format = value => money(value, result.currency);
    const status = {enough: "Достаточно по оценке", deficit: "Возможен дефицит", exact: "Остаток ровно ноль",
        no_history: "Нет истории", insufficient_history: "Недостаточно истории",
        no_regular: "Регулярные расходы не выявлены"};
    const card = paymentCard("Прогноз · " + result.account_title, result.remaining_minor, result.currency, [
        ["Счёт", result.account_number],
        ["Расчёт на", date(result.as_of)],
        ["Период", date(result.period_from) + " — " + date(result.period_to)],
        ["Текущий баланс", format(result.balance_minor)],
        ["Ожидаемые расходы", format(result.expected_minor)],
        ["Оценка остатка", format(result.remaining_minor)],
        ["Достаточность средств", status[result.status]],
    ]);
    if (result.deficit_date) {
        card.append(element("p", "Возможный дефицит с " + date(result.deficit_date)));
    }
    if (result.points && result.points.length > 1) card.append(forecastChart(result.points, format));
    const details = element("details");
    details.open = openDetails;
    details.append(element("summary", "Как рассчитан прогноз"),
        element("p", "История запрошена за " + date(result.history_from) + " — " + date(result.history_to) + "."),
        element("p", result.calculation));
    if (result.first_observation) {
        details.append(element("p", "Даты доступных операций " + date(result.first_observation) +
            " — " + date(result.last_observation) + "."));
    }
    if (result.expected_minor !== null) {
        details.append(element("p", format(result.balance_minor) + " − " +
            format(result.expected_minor) + " = " + format(result.remaining_minor)));
    }
    if (result.coverage) {
        const stats = result.coverage;
        details.append(element("p", "История mock API ограничена исполненными операциями выбранного счёта в его валюте."),
            element("p", "Получено " + stats.executed + " операций. Исключено поступлений: " + stats.incoming +
                ", списаний без контрагента: " + stats.unattributed_outgoing +
                ". В регулярных сериях " + stats.used_expenses +
                " списаний, вне серий " + stats.expenses_outside_series + "."));
        const rules = element("ul");
        for (const item of result.method) rules.append(element("li", item));
        details.append(rules);
    }
    const frequency = {weekly: "еженедельно", monthly: "ежемесячно", quarterly: "ежеквартально"};
    for (const series of result.regular) {
        const row = element("details");
        row.append(element("summary", series.supplier + " · " + series.category + " · " + frequency[series.cadence]),
            element("p", format(series.amount_minor) + " × " + series.projected_dates.length + " = " +
                format(series.total_minor)),
            element("p", "Исполненные операции, по которым выявлена повторяемость"));
        const evidence = element("ul");
        for (const observation of series.observations) {
            evidence.append(element("li", date(observation.date) + " · " +
                format(observation.amount_minor) + " · " + observation.document_ids.join(", ")));
        }
        row.append(evidence);
        details.append(row);
    }
    const notes = element("ul");
    for (const note of result.assumptions.concat(result.limitations)) notes.append(element("li", note));
    details.append(notes);
    card.append(details);
    // Keep the summary visible when the explanation contains many observations.
    return card;
}

function forecastChart(points, format) {
    const chart = element("div", null, "forecast-chart");
    const canvas = element("canvas");
    canvas.width = 600;
    canvas.height = 178;
    canvas.setAttribute("aria-hidden", "true");
    const label = element("label", "Плановые даты списаний");
    const slider = element("input");
    Object.assign(slider, {type: "range", min: 0, max: points.length - 1, step: 1, value: points.length - 1});
    const output = element("output");
    output.setAttribute("aria-live", "polite");
    label.append(slider);
    chart.append(canvas, label, output);
    const times = points.map(point => Date.parse(point.date));
    const balances = points.map(point => point.balance_minor);
    const low = Math.min(...balances), high = Math.max(...balances);
    const padding = 16;
    const position = index => [
        padding + (times[index] - times[0]) / (times[times.length - 1] - times[0]) * (canvas.width - 2 * padding),
        padding + (high - balances[index]) / (high - low || 1) * (canvas.height - 2 * padding),
    ];
    function render() {
        const selected = Number(slider.value);
        const point = points[selected];
        output.textContent = date(point.date) + " · " + format(point.balance_minor) +
            (point.expense_minor == null ? "" : " · списание " + format(point.expense_minor));
        slider.setAttribute("aria-valuetext", output.textContent);
        const ctx = canvas.getContext("2d");
        const color = getComputedStyle(document.documentElement);
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.lineWidth = 3;
        ctx.strokeStyle = color.getPropertyValue("--line");
        if (low < 0 && high > 0) {
            const zero = padding + high / (high - low) * (canvas.height - 2 * padding);
            ctx.beginPath(); ctx.moveTo(padding, zero); ctx.lineTo(canvas.width - padding, zero); ctx.stroke();
        }
        ctx.strokeStyle = color.getPropertyValue("--accent");
        ctx.lineWidth = 4;
        ctx.beginPath(); ctx.moveTo(...position(0));
        for (let index = 1; index < points.length; index++) {
            const [x, y] = position(index);
            ctx.lineTo(x, position(index - 1)[1]); ctx.lineTo(x, y);
        }
        ctx.stroke();
        ctx.fillStyle = color.getPropertyValue(point.balance_minor < 0 ? "--danger" : "--accent");
        ctx.beginPath(); ctx.arc(...position(selected), 8, 0, Math.PI * 2); ctx.fill();
    }
    slider.oninput = render;
    render();
    return chart;
}

function resetChat() {
    clearPreview();
    awaitingSupplier = false;
    decisionUncertain = false;
    replaceChildren(conversation);
    input.value = "";
    input.placeholder = "Напишите сообщение";
    addMessage("Какой платёж найти или повторить? Могу также подготовить новый платёж и рассчитать прогноз.", "assistant");
}

async function send(message, version = activeVersion, recheck = false) {
    if (busy || !message || !context) return;
    busy = true;
    const decisionRequest = Boolean(version && paymentDecisions.test(message));
    updateControls();
    input.value = "";
    addMessage(message, "user");
    const pending = addMessage("Обрабатываю запрос…", "assistant");
    pending.classList.add("pending");
    let forecastCard;
    try {
        const reply = recheck ? await api("/api/payment-status", context) :
            await api("/api/chat", {message, context, version, awaiting_supplier: awaitingSupplier});
        $("#review-status").hidden = !reply.can_recheck;
        if (reply.state || reply.version !== activeVersion) {
            clearPreview(reply.state === "cancelled" ? "Превью отменено" : "Превью закрыто");
        }
        awaitingSupplier = reply.awaiting_supplier;
        input.placeholder = awaitingSupplier ? "Название поставщика или УНП" : "Напишите сообщение";
        pending.remove();
        addMessage(reply.message, "assistant");
        if (reply.payment) {
            const p = reply.payment;
            paymentCard(p.supplier, p.amount_minor, p.currency, [
                [p.date_kind === "execution" ? "Дата исполнения" : "Дата документа", date(p.date)],
                ["Назначение", p.purpose], ["Счёт списания", context.account], ["Источник", p.source + " · " + p.document_id]
            ]);
        }
        if (reply.preview) showPreview(reply.preview);
        if (reply.forecast) forecastCard = showForecast(reply.forecast, reply.forecast_details);
        if (reply.preview || reply.forecast || reply.state) input.blur();
        if (reply.explanation) showExplanation(reply.explanation, reply.explanation_details);
        if (reply.document_id && reply.explanation && reply.explanation.facts.bank_status) {
            const result = element("article", null, "result-card");
            result.append(element("strong", reply.explanation.facts.bank_status),
                element("small", reply.document_id));
            conversation.append(result);
        }
        if (reply.message.includes("Использовать выбранный счёт")) {
            addAccountChoice();
        }
        if (reply.document_id) loadRecent();
        if (reply.state && $("#operations").hidden === false) await loadOperations();
        if (decisionUncertain && recheck) decisionUncertain = false;
        notice();
    } catch (error) {
        pending.remove();
        if (decisionRequest) {
            decisionUncertain = true;
            clearPreview("Ответ сервера не получен");
            addMessage("Решение могло дойти до сервера. Восстановите соединение и проверьте состояние в «Операциях» или через проверку статуса.", "assistant").classList.add("failure");
        } else {
            addMessage(error.message, "assistant").classList.add("failure");
            if (!recheck) input.value = message;
        }
        if (error.connection || decisionRequest || error.status === 409) notice(error.message, true);
    } finally {
        busy = false;
        updateControls();
        if (forecastCard) {
            conversation.scrollTop += forecastCard.getBoundingClientRect().top -
                conversation.getBoundingClientRect().top;
        } else {
            conversation.scrollTop = conversation.scrollHeight;
        }
    }
}

function updateControls() {
    const disabled = !context || busy || connecting;
    for (const node of document.querySelectorAll("#profile, #account, #switch-account, .send, .example, [data-prompt], .decision button")) {
        node.disabled = disabled || Boolean(node.dataset.version && node.dataset.version !== activeVersion);
    }
}

function showContext(data) {
    profile = data.profile;
    context = data.context;
    $("#review-status").hidden = !data.can_recheck;
    profileSelect.value = profile.id;
    replaceChildren(accountSelect, ...profile.accounts.map(a => new Option(a.title + " · " + a.number, a.number)));
    accountSelect.value = context.account;
    const selected = profile.accounts.find(a => a.number === context.account);
    const balance = Number.isFinite(selected.balance_minor) ?
        new Intl.NumberFormat("ru-BY", {minimumFractionDigits: 2, maximumFractionDigits: 2}).format(selected.balance_minor / 100) : "—";
    replaceChildren($("#balance"), document.createTextNode(balance + " "), element("small", selected.currency));
    replaceChildren($("#account-caption"), element("strong", selected.title), element("small", context.account));
    const name = profile.name.replace(/^ИП\s+/i, "");
    $("#greeting").textContent = "Здравствуйте, " + name.split(/\s+/)[0];
    $("#avatar").textContent = name.split(/\s+/).slice(0, 2).map(part => part[0]).join("");
    document.querySelectorAll(".context").forEach(node => node.textContent = profile.name + " · " + context.account);
}

async function changeSelection(selection) {
    if (busy) return;
    busy = true;
    updateControls();
    try {
        const result = await api("/api/context", selection);
        showContext(result);
        resetChat();
        if (result.followup) {
            addMessage(result.followup.message, "assistant");
            if (result.followup.preview) showPreview(result.followup.preview);
            else if (result.followup.message.includes("Использовать выбранный счёт")) addAccountChoice();
            if (result.followup.explanation) showExplanation(result.followup.explanation, false);
        }
        notice();
        historyGeneration++;
        recentGeneration++;
        if (!$("#operations").hidden) await loadOperations();
        else if (!$("#home").hidden) loadRecent();
    } catch (error) {
        profileSelect.value = context.client_id;
        accountSelect.value = context.account;
        notice(error.message, error.connection || error.status === 409);
    } finally {
        busy = false;
        updateControls();
    }
}


function transaction(doc) {
    const incoming = doc.direction === "in";
    const detail = element("details", null, "transaction");
    const row = element("summary", null, "transaction-row");
    const symbol = element("span", null, "transaction-icon");
    symbol.append(icon(incoming ? "incoming" : "outgoing"));
    const title = element("span", null, "transaction-title");
    title.append(element("strong", doc.supplier || "Черновик документа"),
        element("small", date(doc.executed_at || doc.document_date)));
    const amount = element("span", null, "transaction-amount" + (incoming ? " incoming" : ""));
    const prefix = doc.amount_minor == null ? "" : incoming ? "+ " : "− ";
    const status = element("small", doc.status);
    status.dataset.status = doc.status_id;
    amount.append(element("strong", prefix + money(doc.amount_minor, doc.currency)), status);
    row.append(symbol, title, amount);
    const extra = element("div", null, "transaction-details");
    extra.append(element("p", doc.purpose || "Назначение ещё не указано"),
        element("p", "Документ " + doc.id));
    if (doc.note) extra.append(element("p", doc.note));
    detail.append(row, extra);
    return detail;
}

function readState(node, className, message, retry) {
    const status = element("div", message, className);
    if (retry) {
        const button = element("button", "Повторить чтение", "secondary");
        button.onclick = retry;
        status.append(button);
    }
    replaceChildren(node, status);
}

async function loadRecent() {
    if (!context) return;
    const generation = ++recentGeneration;
    const accountCurrency = profile.accounts.find(a => a.number === context.account).currency;
    const pane = $("#recent");
    readState(pane, "loading-state", "Загружаю операции…");
    try {
        const docs = await api("/api/operations?" + new URLSearchParams({...context, limit: 4}));
        if (generation !== recentGeneration) return;
        if (!docs.length) {
            readState(pane, "empty-state", "На этом счёте пока нет операций.");
            return;
        }
        const list = element("div", null, "transaction-list");
        list.append(...docs.map(transaction));
        replaceChildren(pane, list);
        const settled = docs.filter(d => d.status_id === 17041 && d.currency === accountCurrency &&
            Number.isSafeInteger(d.amount_minor));
        if (settled.length) {
            const incoming = settled.filter(d => d.direction === "in").reduce((n, d) => n + d.amount_minor, 0);
            const outgoing = settled.filter(d => d.direction === "out").reduce((n, d) => n + d.amount_minor, 0);
            pane.append(element("p", "Среди показанных исполнено · поступило " + money(incoming, accountCurrency)
                + " · списано " + money(outgoing, accountCurrency), "recent-totals"));
        }
    } catch (error) {
        if (generation === recentGeneration) readState(pane, "error-state", error.message, loadRecent);
    }
}

async function loadOperations(offset = 0) {
    if (!context) return;
    const generation = ++historyGeneration;
    const history = $("#history");
    readState(history, "loading-state", "Загружаю операции…");
    try {
        const limit = 50;
        const docs = await api("/api/operations?" + new URLSearchParams({...context, limit, offset}));
        if (generation !== historyGeneration) return;
        if (docs.length === 0 && offset === 0) {
            readState(history, "empty-state", "На этом счёте пока нет операций.");
            return;
        }
        replaceChildren(history);
        if (!docs.length) history.append(element("p", "Дальше операций нет.", "empty-state"));
        let lastDate, list;
        for (const doc of docs) {
            const day = date(doc.executed_at || doc.document_date);
            if (day !== lastDate) {
                lastDate = day;
                list = element("div", null, "transaction-list");
                history.append(element("h2", day, "day-heading"), list);
            }
            list.append(transaction(doc));
        }
        const pagination = element("div", null, "history-pagination");
        for (const [label, target] of [["Более новые", offset - limit], ["Более ранние", offset + limit]]) {
            if (target < 0 || target > 10000 || (target > offset && docs.length < limit)) continue;
            const button = element("button", label, "secondary");
            button.onclick = () => {
                loadOperations(target);
                window.scrollTo(0, 0);
            };
            pagination.append(button);
        }
        if (pagination.childNodes.length) history.append(pagination);
    } catch (error) {
        if (generation === historyGeneration) readState(history, "error-state", error.message, () => loadOperations(offset));
    }
}

function navigate() {
    const id = ["assistant", "operations"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "home";
    for (const section of document.querySelectorAll("main > section")) section.hidden = section.id !== id;
    for (const link of document.querySelectorAll(".tabs a")) {
        if (link.hash === "#" + id) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
    }
    if (id !== "assistant") input.blur();
    else conversation.scrollTop = conversation.scrollHeight;
    if (id === "operations") loadOperations();
    if (id === "home") loadRecent();
    window.scrollTo(0, 0);
}

function showSettings() {
    if (!settings.open) settings.showModal();
}

profileSelect.onchange = () => changeSelection({client_id: profileSelect.value});
accountSelect.onchange = () => changeSelection({client_id: context.client_id, account: accountSelect.value});
$("#settings-toggle").onclick = showSettings;
$("#settings-close").onclick = () => settings.close();
$("#switch-account").onclick = () => { showSettings(); accountSelect.focus(); };
$("#native-settings").hidden = location.pathname !== "/mobile/";
$("#message-form").onsubmit = event => { event.preventDefault(); send(input.value.trim()); };
document.querySelectorAll("[data-prompt]").forEach(b => b.onclick = () => {
    input.blur();
    if (b.closest(".quick-actions")) {
        location.hash = "#assistant";
        navigate();
    }
    send(b.dataset.prompt);
});
$("#review-status").onclick = event => send(event.currentTarget.textContent, activeVersion, true);
window.addEventListener("hashchange", navigate);

const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
const themeField = $("#theme");
function applyTheme() {
    const theme = themeField.value === "auto" ? (systemTheme.matches ? "dark" : "light") : themeField.value;
    document.documentElement.dataset.theme = theme;
    document.querySelector('meta[name="theme-color"]').content = theme === "dark" ? "#151d19" : "#f5f6ef";
    for (const range of document.querySelectorAll(".forecast-chart input")) range.dispatchEvent(new Event("input"));
}
try {
    const savedTheme = localStorage.getItem("forma-theme");
    if (["light", "dark", "auto"].includes(savedTheme)) themeField.value = savedTheme;
} catch (_) { /* A theme preference is optional. */ }
themeField.onchange = () => {
    try { localStorage.setItem("forma-theme", themeField.value); } catch (_) { /* Keep the choice for this screen. */ }
    applyTheme();
};
if (systemTheme.addEventListener) systemTheme.addEventListener("change", applyTheme);
applyTheme();

const viewport = window.visualViewport;
let restHeight = viewport ? viewport.height : window.innerHeight;
function layoutKeyboard() {
    const height = viewport ? viewport.height : window.innerHeight;
    const focused = document.activeElement === input;
    if (!focused) restHeight = height;
    const keyboard = focused && restHeight - height > 90;
    document.body.classList.toggle("keyboard", keyboard);
    document.documentElement.style.setProperty("--viewport", Math.round(height) + "px");
    if (keyboard) conversation.scrollTop = conversation.scrollHeight;
}
window.addEventListener("resize", layoutKeyboard);
if (viewport) viewport.addEventListener("resize", layoutKeyboard);
input.addEventListener("focus", layoutKeyboard);
input.addEventListener("blur", layoutKeyboard);
layoutKeyboard();

resetChat();
updateControls();
navigate();
async function bootstrap() {
    if (connecting || busy) return;
    connecting = true;
    updateControls();
    notice("Подключаюсь к серверу…");
    try {
        const data = await api("/api/workspace");
        if (context && (context.client_id !== data.context.client_id || context.account !== data.context.account)) {
            resetChat();
            historyGeneration++;
            recentGeneration++;
        }
        replaceChildren(profileSelect, ...data.clients.map(c => new Option(c.name, c.id)));
        showContext(data);
        navigate();
        if (decisionUncertain) {
            notice("Соединение восстановлено. Сверьте результат в «Операциях» или через проверку статуса.");
        } else {
            notice();
        }
    } catch (error) {
        notice(error.message, true);
        if (!context) {
            $("#balance").textContent = "Недоступен";
            readState($("#recent"), "empty-state", "Операции появятся после подключения.");
        }
    } finally {
        connecting = false;
        updateControls();
    }
}
bootstrap();
