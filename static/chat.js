const $ = selector => document.querySelector(selector);
const conversation = $(".conversation");
const input = $("#message");
const profileSelect = $("#profile");
const accountSelect = $("#account");
let context, profile, activeVersion;
let busy = false;
let awaitingSupplier = false;
let historyGeneration = 0;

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

async function api(url, data) {
    let response;
    try {
        response = await fetch(url, data === undefined ? {} : {
            method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
        });
    } catch (error) {
        throw new Error("Сервер недоступен. Проверьте соединение.");
    }
    if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        throw new Error(typeof error.detail === "string" ? error.detail : "Ошибка запроса. Попробуйте ещё раз.");
    }
    return response.json();
}

function notice(message = "") {
    $("#notice").hidden = !message;
    $("#notice").textContent = message;
}

function money(minor, currency) {
    if (minor == null) return "—";
    return new Intl.NumberFormat("ru-BY", {style: "currency", currency, currencyDisplay: "code"}).format(minor / 100);
}

function date(value) {
    return value.slice(0, 10).split("-").reverse().join(".");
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
    card.append(element("h2", supplier), element("p", money(minor, currency), "amount"), details);
    conversation.append(card);
    return card;
}

function clearPreview() {
    activeVersion = null;
    conversation.querySelectorAll(".decision button").forEach(button => button.disabled = true);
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
    card.prepend(element("p", "Локальное превью · ожидает решения. Записи в банк ещё не было."));
    const actions = element("div", null, "decision");
    for (const label of ["Подтвердить в симуляции", "Отмена"]) {
        const button = element("button", label, label === "Отмена" ? "secondary" : "send");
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

function resetChat() {
    clearPreview();
    awaitingSupplier = false;
    replaceChildren(conversation);
    input.value = "";
    input.placeholder = "Напишите сообщение";
    addMessage("Какой платёж найти или повторить?", "assistant");
}

async function send(message, version = activeVersion, recheck = false) {
    if (busy || !message || !context) return;
    busy = true;
    updateControls();
    input.value = "";
    addMessage(message, "user");
    const pending = addMessage("Обрабатываю запрос…", "assistant");
    let forecastCard;
    try {
        const reply = recheck ? await api("/api/payment-status", context) :
            await api("/api/chat", {message, context, version, awaiting_supplier: awaitingSupplier});
        $("#review-status").hidden = !reply.can_recheck;
        if (reply.state || reply.version !== activeVersion) clearPreview();
        awaitingSupplier = reply.awaiting_supplier;
        input.placeholder = awaitingSupplier ? "Название поставщика или УНП" : "Напишите сообщение";
        pending.remove();
        addMessage(reply.message, "assistant");
        if (reply.payment) {
            const p = reply.payment;
            paymentCard(p.supplier, p.amount_minor, p.currency, [
                [p.date_kind === "execution" ? "Дата исполнения" : "Дата документа", date(p.date)],
                ["Назначение", p.purpose], ["Источник", p.source + " · " + p.document_id]
            ]);
        }
        if (reply.preview) showPreview(reply.preview);
        if (reply.forecast) forecastCard = showForecast(reply.forecast, reply.forecast_details);
        if (reply.explanation) showExplanation(reply.explanation, reply.explanation_details);
        if (reply.message.includes("Использовать выбранный счёт")) {
            addAccountChoice();
        }
        if (reply.state && $("#operations").hidden === false) await loadOperations();
    } catch (error) {
        pending.remove();
        addMessage(error.message, "assistant");
        input.value = message;
    } finally {
        busy = false;
        updateControls();
        if (forecastCard) {
            conversation.scrollTop += forecastCard.getBoundingClientRect().top -
                conversation.getBoundingClientRect().top;
        } else {
            conversation.scrollTop = conversation.scrollHeight;
        }
        if (!$("#assistant").hidden && awaitingSupplier) input.focus();
        else input.blur();
    }
}

function updateControls() {
    const disabled = !context || busy;
    for (const node of document.querySelectorAll("select, .send, .example, .decision button")) {
        if (node.closest(".decision")) continue;
        node.disabled = disabled;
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
    $("#balance").textContent = money(selected.balance_minor, selected.currency);
    $("#account-caption").textContent = selected.title + " · " + context.account;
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
        if (!$("#operations").hidden) await loadOperations();
    } catch (error) {
        profileSelect.value = context.client_id;
        accountSelect.value = context.account;
        notice(error.message);
    } finally {
        busy = false;
        updateControls();
    }
}

async function loadOperations(offset = 0) {
    if (!context) return;
    const generation = ++historyGeneration;
    const history = $("#history");
    replaceChildren(history, element("p", "Загружаю операции…"));
    try {
        const limit = 50;
        const docs = await api("/api/operations?" + new URLSearchParams({...context, limit, offset}));
        if (generation !== historyGeneration) return;
        replaceChildren(history);
        if (!docs.length && offset === 0) {
            history.append(element("p", "На этом счёте пока нет операций."));
            return;
        }
        const table = element("table");
        const header = table.createTHead().insertRow();
        for (const title of ["Дата", "Получатель и назначение", "Сумма", "Статус"]) header.append(element("th", title));
        const body = table.createTBody();
        for (const d of docs) {
            const row = body.insertRow();
            row.insertCell().textContent = date(d.executed_at || d.document_date);
            row.insertCell().append(element("strong", d.supplier || "Черновик документа"),
                element("small", d.purpose), element("small", d.id));
            row.insertCell().textContent = (d.direction === "in" ? "+ " : "") + money(d.amount_minor, d.currency);
            const statusCell = row.insertCell();
            statusCell.append(element("span", d.status, d.status_id === 17041 ? "status executed" : "status"));
            if (d.note) statusCell.append(element("small", d.note));
        }
        history.append(table);
        for (const [label, target] of [["Предыдущие операции", offset - limit], ["Следующие операции", offset + limit]]) {
            if (target < 0 || (target > offset && docs.length < limit)) continue;
            const button = element("button", label, "secondary");
            button.onclick = () => loadOperations(target);
            history.append(button);
        }
    } catch (error) {
        if (generation === historyGeneration) {
            history.textContent = error.message + " ";
            const retry = element("button", "Повторить чтение", "secondary");
            retry.onclick = () => loadOperations(offset);
            history.append(retry);
        }
    }
}

function navigate() {
    const id = ["assistant", "operations"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "home";
    for (const section of document.querySelectorAll("main > section")) section.hidden = section.id !== id;
    for (const link of document.querySelectorAll(".tabs a")) {
        if (link.hash === "#" + id) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
    }
    if (id === "operations") loadOperations();
}

profileSelect.onchange = () => changeSelection({client_id: profileSelect.value});
accountSelect.onchange = () => changeSelection({client_id: context.client_id, account: accountSelect.value});
$("form").onsubmit = event => { event.preventDefault(); send(input.value.trim()); };
document.querySelectorAll(".example").forEach(b => b.onclick = () => send(b.textContent));
$("#review-status").onclick = event => send(event.currentTarget.textContent, activeVersion, true);
window.addEventListener("hashchange", navigate);
resetChat();
updateControls();
navigate();
function bootstrap() {
    notice("Подключаюсь к серверу…");
    api("/api/workspace").then(data => {
        replaceChildren(profileSelect, ...data.clients.map(c => new Option(c.name, c.id)));
        showContext(data);
        updateControls();
        navigate();
        notice();
    }).catch(() => {
        notice("Сервер недоступен. ");
        const retry = element("button", "Повторить чтение", "secondary");
        retry.onclick = bootstrap;
        $("#notice").append(retry);
    });
}
bootstrap();
