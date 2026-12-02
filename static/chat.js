const $ = selector => document.querySelector(selector);
const conversation = $(".conversation");
const input = $("#message");
const profileSelect = $("#profile");
const accountSelect = $("#account");
let context, profile, activeVersion;
let busy = false;
let awaitingSupplier = false;
let connecting = false;
let decisionUncertain = false;
let activeSection;
let activePreviewCard;
let followChat = true;
let chatFrame = 0;
let chatTarget;
let scrollRequested = false;
let viewportDirty = false;
const settings = $("#settings");
const prompts = $("#prompts");
const starter = $("#chat-start");
let composerDirty = false;
const paymentDecisions = /^(да|подтверждаю|подтвердить в симуляции|нет|отмена|отмени)[.! ]*$/i;
const voiceInput = $("#voice-input");
const voiceStatus = $("#voice-status");
const voiceOutput = $("#voice-output");
const voiceSupport = $("#voice-support");
let nativeVoice = null;
try {
    if (window.FormaVoice && typeof window.FormaVoice.start === "function") nativeVoice = window.FormaVoice;
} catch (_) { /* The Android bridge is optional. */ }
const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
const recordingSupported = Boolean(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
const recognitionSupported = Boolean(nativeVoice || SpeechRecognition || recordingSupported);
const synthesisSupported = Boolean(nativeVoice && typeof nativeVoice.speak === "function") || "speechSynthesis" in window;
const VOICE_SAMPLE_RATE = 16000;
let listenActive = false;
let voiceStarting = false;
let voiceCancelled = false;
let voiceFinal = "";
let voiceInterim = "";
let voiceTimer = 0;
let voiceFallbackBusy = false;
let voiceStream = null;
let voiceRecorder = null;
let voiceChunks = [];
let voiceRecordTimer = 0;
let speakReplies = false;
let voicePreference = null;
try {
    voicePreference = localStorage.getItem("forma-voice-output");
    speakReplies = voicePreference === "on";
} catch (_) { /* A voice preference is optional. */ }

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
    const revealError = retry && (bar.hidden || bar.firstChild.textContent !== message);
    bar.hidden = !message;
    bar.textContent = message;
    if (retry) {
        const button = element("button", "Восстановить соединение", "secondary");
        button.onclick = bootstrap;
        bar.append(button);
        if (revealError) appear(bar);
    }
}

const moneyFormats = new Map();
function money(minor, currency) {
    if (minor == null) return "—";
    if (!moneyFormats.has(currency)) {
        moneyFormats.set(currency, new Intl.NumberFormat("ru-BY", {style: "currency", currency, currencyDisplay: "code"}));
    }
    return moneyFormats.get(currency).format(minor / 100);
}

function date(value) {
    return value ? value.slice(0, 10).split("-").reverse().join(".") : "—";
}

conversation.addEventListener("scroll", () => {
    followChat = conversation.scrollHeight - conversation.clientHeight - conversation.scrollTop < 48;
}, {passive: true});

const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
function appear(node, duration = 170) {
    if (!node.animate || reducedMotion.matches) return;
    node.animate(
        [{opacity: .65, transform: "translateY(5px)"}, {opacity: 1, transform: "translateY(0)"}],
        {duration, easing: "cubic-bezier(.2, .7, .3, 1)"}
    );
}

function animateChat(nodes) {
    if (activeSection !== "assistant") return;
    for (const node of nodes) {
        appear(node, node.classList.contains("payment") ? 210 : 170);
    }
}

function queueChatFrame() {
    if (chatFrame) return;
    chatFrame = requestAnimationFrame(() => {
        chatFrame = 0;
        const resized = viewportDirty && layoutKeyboard();
        const composerResized = composerDirty && resizeComposer();
        composerDirty = false;
        viewportDirty = false;
        if ((scrollRequested || resized || composerResized) && activeSection === "assistant" && followChat) {
            conversation.scrollTop = chatTarget ? chatTarget.offsetTop : conversation.scrollHeight;
        }
        scrollRequested = false;
        chatTarget = null;
    });
}

function scheduleChatScroll(target = null) {
    if (activeSection !== "assistant" || !followChat) return;
    chatTarget = target;
    scrollRequested = true;
    queueChatFrame();
}

function appendChat(fragment, target) {
    conversation.append(fragment);
    scheduleChatScroll(target);
}

function messageNode(text, role) {
    return element("p", text, "message " + role);
}

function paymentCard(supplier, minor, currency, fields) {
    const card = element("article", null, "payment");
    const details = element("dl");
    for (const [label, value] of fields) details.append(element("dt", label), element("dd", value));
    card.append(element("p", money(minor, currency),
        minor < 0 ? "amount negative" : "amount"), element("h2", supplier), details);
    return card;
}

function clearPreview(label = "Превью закрыто") {
    activeVersion = null;
    if (!activePreviewCard) return;
    activePreviewCard.querySelectorAll(".decision button").forEach(button => button.disabled = true);
    const badge = activePreviewCard.querySelector(".preview-status");
    badge.dataset.closed = "";
    replaceChildren(badge, icon("clock"), document.createTextNode(label));
    activePreviewCard = null;
}

function addAccountChoice() {
    const choice = element("button", "Использовать выбранный счёт", "secondary");
    choice.onclick = () => { choice.disabled = true; send(choice.textContent); };
    return choice;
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
    activePreviewCard = card;
    return card;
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
    ]);
    card.classList.add("forecast-card");
    const assessment = element("p", result.deficit_date ? "Возможный дефицит с " + date(result.deficit_date) : status[result.status], "forecast-assessment");
    if (result.status === "deficit") assessment.classList.add("negative");
    card.insertBefore(assessment, card.querySelector("dl"));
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
    const graph = element("div", null, "forecast-graph");
    const marker = element("span", null, "forecast-marker");
    const canvas = element("canvas");
    canvas.width = 600;
    canvas.height = 178;
    graph.setAttribute("aria-hidden", "true");
    graph.append(canvas, marker);
    const label = element("label", "Плановые даты списаний");
    const slider = element("input");
    Object.assign(slider, {type: "range", min: 0, max: points.length - 1, step: 1, value: points.length - 1});
    const output = element("output");
    output.setAttribute("aria-live", "polite");
    label.append(slider);
    chart.append(graph, label, output);
    const times = points.map(point => Date.parse(point.date));
    const balances = points.map(point => point.balance_minor);
    const low = Math.min(...balances), high = Math.max(...balances);
    const padding = 16;
    const positions = points.map((point, index) => [
        padding + (times[index] - times[0]) / (times[times.length - 1] - times[0]) * (canvas.width - 2 * padding),
        padding + (high - balances[index]) / (high - low || 1) * (canvas.height - 2 * padding),
    ]);
    const ctx = canvas.getContext("2d");
    function drawSeries(color) {
        if (!ctx) return;
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.lineWidth = 3;
        ctx.strokeStyle = color.line;
        if (low < 0 && high > 0) {
            const zero = padding + high / (high - low) * (canvas.height - 2 * padding);
            ctx.beginPath(); ctx.moveTo(padding, zero); ctx.lineTo(canvas.width - padding, zero); ctx.stroke();
        }
        ctx.strokeStyle = color.accent;
        ctx.lineWidth = 4;
        ctx.beginPath(); ctx.moveTo(...positions[0]);
        for (let index = 1; index < points.length; index++) {
            const [x, y] = positions[index];
            ctx.lineTo(x, positions[index - 1][1]); ctx.lineTo(x, y);
        }
        ctx.stroke();
    }
    let frame = 0, displayed;
    function showPoint() {
        frame = 0;
        const selected = Number(slider.value);
        if (selected === displayed) return;
        displayed = selected;
        const point = points[selected];
        output.textContent = date(point.date) + " · " + format(point.balance_minor) +
            (point.expense_minor == null ? "" : " · списание " + format(point.expense_minor));
        slider.setAttribute("aria-valuetext", output.textContent);
        const [x, y] = positions[selected];
        marker.style.left = (100 * x / canvas.width) + "%";
        marker.style.top = (100 * y / canvas.height) + "%";
        marker.classList.toggle("negative", point.balance_minor < 0);
    }
    slider.oninput = () => { if (!frame) frame = requestAnimationFrame(showPoint); };
    chart.addEventListener("charttheme", event => drawSeries(event.detail));
    drawSeries(chartPalette);
    showPoint();
    return chart;
}

function resetChat() {
    clearPreview();
    awaitingSupplier = false;
    decisionUncertain = false;
    followChat = true;
    setDraft("");
    input.placeholder = "Напишите сообщение";
    const fragment = document.createDocumentFragment();
    starter.hidden = false;
    fragment.append(starter);
    return fragment;
}

async function send(message, version = activeVersion, recheck = false, draft = null) {
    if (busy || !message || !context) return;
    busy = true;
    voiceMessage();
    const decisionRequest = Boolean(version && paymentDecisions.test(message));
    updateControls();
    if (draft !== null) setDraft("");
    starter.hidden = true;
    const request = document.createDocumentFragment();
    const pending = messageNode("Обрабатываю запрос…", "assistant");
    pending.classList.add("pending");
    const userMessage = messageNode(message, "user");
    request.append(userMessage, pending);
    followChat = true;
    appendChat(request);
    animateChat([userMessage]);
    try {
        const reply = recheck ? await api("/api/payment-status", context) :
            await api("/api/chat", {message, context, version, awaiting_supplier: awaitingSupplier});
        $("#review-status").hidden = !reply.can_recheck;
        if (reply.state || reply.version !== activeVersion) {
            clearPreview(reply.state === "cancelled" ? "Превью отменено" : "Превью закрыто");
        }
        awaitingSupplier = reply.awaiting_supplier;
        input.placeholder = awaitingSupplier ? "Название поставщика или УНП" : "Напишите сообщение";
        const response = document.createDocumentFragment();
        response.append(messageNode(reply.message, "assistant"));
        if (reply.payment) {
            const p = reply.payment;
            const found = paymentCard(p.supplier, p.amount_minor, p.currency, [
                [p.date_kind === "execution" ? "Дата исполнения" : "Дата документа", date(p.date)],
                ["Назначение", p.purpose], ["Счёт списания", context.account], ["Источник", p.source + " · " + p.document_id]
            ]);
            found.prepend(element("p", "Исполненный платёж", "preview-status"));
            response.append(found);
        }
        const forecastCard = reply.forecast && showForecast(reply.forecast, reply.forecast_details);
        const previewCard = reply.preview && showPreview(reply.preview);
        if (previewCard) response.append(previewCard);
        if (forecastCard) response.append(forecastCard);
        if (reply.explanation) response.append(showExplanation(reply.explanation, reply.explanation_details));
        if (reply.document_id && reply.explanation && reply.explanation.facts.bank_status) {
            const result = element("article", null, "result-card");
            result.append(element("strong", reply.explanation.facts.bank_status),
                element("small", reply.document_id));
            response.append(result);
        }
        if (reply.message.includes("Использовать выбранный счёт")) {
            response.append(addAccountChoice());
        }
        const incoming = Array.from(response.children);
        pending.replaceWith(response);
        scheduleChatScroll(forecastCard || (keyboardOpen && previewCard));
        animateChat(incoming);
        speakReply(reply.message);
        if (decisionRequest || recheck || reply.state || reply.document_id) {
            invalidateOperations(Boolean(reply.document_id));
            loadVisibleOperations();
        }
        if (reply.document_id) await refreshBalance();
        if (decisionUncertain && recheck) decisionUncertain = false;
        notice();
    } catch (error) {
        let failure;
        if (decisionRequest) {
            decisionUncertain = true;
            $("#review-status").hidden = false;
            clearPreview("Ответ сервера не получен");
            invalidateOperations(true);
            loadVisibleOperations();
            failure = messageNode("Решение могло дойти до сервера. Восстановите соединение и проверьте состояние в «Операциях» или через проверку статуса.", "assistant");
        } else {
            failure = messageNode(error.message, "assistant");
            if (draft !== null && !input.value) setDraft(draft);
        }
        failure.classList.add("failure");
        pending.replaceWith(failure);
        animateChat([failure]);
        scheduleChatScroll();
        if (error.connection || decisionRequest || error.status === 409) notice(error.message, true);
    } finally {
        busy = false;
        updateControls();
    }
}

function updateControls() {
    const disabled = !context || busy || connecting;
    for (const node of document.querySelectorAll("#profile, #account, #switch-account, #chat-account, #prompt-menu, .composer-send, .example, [data-prompt]")) {
        node.disabled = disabled;
    }
    if (voiceInput) voiceInput.disabled = disabled || !recognitionSupported;
    if (activePreviewCard) {
        activePreviewCard.querySelectorAll(".decision button").forEach(button => button.disabled = disabled);
    }
}

function showContext(data) {
    profile = data.profile;
    context = data.context;
    $("#review-status").hidden = !data.can_recheck && !decisionUncertain;
    profileSelect.value = profile.id;
    replaceChildren(accountSelect, ...profile.accounts.map(a => new Option(a.title + " · " + a.number, a.number)));
    accountSelect.value = context.account;
    const selected = profile.accounts.find(a => a.number === context.account);
    const balance = Number.isFinite(selected.balance_minor) ?
        new Intl.NumberFormat("ru-BY", {minimumFractionDigits: 2, maximumFractionDigits: 2}).format(selected.balance_minor / 100) : "—";
    replaceChildren($("#balance"), document.createTextNode(balance + " "), element("small", selected.currency));
    replaceChildren($("#account-caption"), element("strong", selected.title), element("small", context.account));
    const name = profile.name.replace(/^ИП\s+/i, "");
    $("#home-profile").textContent = profile.name;
    $("#chat-account-caption").textContent = selected.title + " · " + name;
    $("#chat-account-currency").textContent = selected.currency;
    $("#chat-account").setAttribute("aria-label", "Переключить счёт. " + profile.name + " · " + selected.title
        + " · " + selected.currency + " · " + context.account);
    $("#greeting").textContent = "Здравствуйте, " + name.split(/\s+/)[0];
    $("#avatar").textContent = name.split(/\s+/).slice(0, 2).map(part => part[0]).join("");
    document.querySelectorAll(".context").forEach(node => node.textContent = profile.name + " · " + context.account);
}

async function refreshBalance() {
    try {
        const data = await api("/api/workspace");
        if (context && data.context.client_id === context.client_id && data.context.account === context.account) {
            showContext(data);
        }
    } catch (_) {
        // The payment result is already shown. A failed balance refresh must not hide it.
    }
}

async function changeSelection(selection) {
    if (busy) return;
    busy = true;
    updateControls();
    try {
        const result = await api("/api/context", selection);
        showContext(result);
        const fragment = resetChat();
        if (result.followup) {
            starter.hidden = true;
            fragment.append(messageNode(result.followup.message, "assistant"));
            if (result.followup.preview) fragment.append(showPreview(result.followup.preview));
            else if (result.followup.message.includes("Использовать выбранный счёт")) fragment.append(addAccountChoice());
            if (result.followup.explanation) fragment.append(showExplanation(result.followup.explanation, false));
        }
        const incoming = Array.from(fragment.children);
        replaceChildren(conversation, fragment);
        scheduleChatScroll();
        if (result.followup) animateChat(incoming);
        notice();
        invalidateOperations(true);
        loadVisibleOperations();
    } catch (error) {
        profileSelect.value = context.client_id;
        accountSelect.value = context.account;
        notice(error.message, error.connection || error.status === 409);
    } finally {
        busy = false;
        updateControls();
    }
}


function transaction(doc, showDate = true) {
    const incoming = doc.direction === "in";
    const detail = element("details", null, "transaction");
    const row = element("summary", null, "transaction-row");
    const symbol = element("span", null, "transaction-icon");
    symbol.append(icon(incoming ? "incoming" : "outgoing"));
    const title = element("span", null, "transaction-title");
    title.append(element("strong", doc.supplier || "Черновик документа"));
    if (showDate) title.append(element("small", date(doc.executed_at || doc.document_date)));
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
    if (retry) appear(status);
}

const pagePositions = {};
const recent = {pane: $("#recent"), limit: 4, render: renderRecent};
const operations = {pane: $("#history"), limit: 50, render: renderOperations};
let historyOffset = 0;

// Coalesce rapid returns to a view. Every fetch still bypasses the HTTP cache.
const readWindow = 750;

function invalidateOperations(resetPage = false) {
    for (const view of [recent, operations]) {
        view.read = null;
        view.rendered = null;
        replaceChildren(view.pane);
    }
    if (resetPage) {
        historyOffset = 0;
        pagePositions.home = 0;
        pagePositions.operations = 0;
        if (activeSection !== "assistant") window.scrollTo(0, 0);
    }
}

function loadVisibleOperations() {
    if (activeSection === "home") return loadTransactions(recent);
    if (activeSection === "operations") return loadTransactions(operations, historyOffset);
}

async function loadTransactions(view, offset = 0) {
    if (!context) return;
    const url = "/api/operations?" + new URLSearchParams({...context, limit: view.limit, offset});
    if (view.read && view.read.url === url &&
        (!view.read.done || performance.now() - view.read.done < readWindow)) return;

    const read = {url};
    view.read = read;
    if (!view.rendered || view.rendered.url !== url) {
        view.rendered = null;
        readState(view.pane, "loading-state", "Загружаю операции…");
    }
    try {
        const docs = await api(url);
        if (view.read !== read) return;
        const signature = JSON.stringify(docs);
        if (!view.rendered || view.rendered.signature !== signature) {
            view.render(docs, offset);
            view.rendered = {url, signature};
        }
        read.done = performance.now();
    } catch (error) {
        if (view.read !== read) return;
        view.read = null;
        view.rendered = null;
        readState(view.pane, "error-state", error.message, () => loadTransactions(view, offset));
    }
}

function renderRecent(docs) {
    if (!docs.length) {
        readState(recent.pane, "empty-state", "На этом счёте пока нет операций.");
        return;
    }
    const list = element("div", null, "transaction-list");
    list.append(...docs.map(doc => transaction(doc)));
    const fragment = document.createDocumentFragment();
    fragment.append(list);
    const currency = profile.accounts.find(a => a.number === context.account).currency;
    const settled = docs.filter(d => d.status_id === 17041 && d.currency === currency &&
        Number.isSafeInteger(d.amount_minor));
    if (settled.length) {
        const incoming = settled.filter(d => d.direction === "in").reduce((n, d) => n + d.amount_minor, 0);
        const outgoing = settled.filter(d => d.direction === "out").reduce((n, d) => n + d.amount_minor, 0);
        fragment.append(element("p", "Среди показанных исполнено · поступило " + money(incoming, currency)
            + " · списано " + money(outgoing, currency), "recent-totals"));
    }
    replaceChildren(recent.pane, fragment);
}

function renderOperations(docs, offset) {
    if (docs.length === 0 && offset === 0) {
        readState(operations.pane, "empty-state", "На этом счёте пока нет операций.");
        return;
    }
    const fragment = document.createDocumentFragment();
    if (!docs.length) fragment.append(element("p", "Дальше операций нет.", "empty-state"));
    let lastDate, list;
    for (const doc of docs) {
        const day = date(doc.executed_at || doc.document_date);
        if (day !== lastDate) {
            lastDate = day;
            list = element("div", null, "transaction-list");
            fragment.append(element("h2", day, "day-heading"), list);
        }
        list.append(transaction(doc, false));
    }
    const limit = operations.limit;
    const pagination = element("div", null, "history-pagination");
    for (const [label, target] of [["Более новые", offset - limit], ["Более ранние", offset + limit]]) {
        if (target < 0 || target > 10000 || (target > offset && docs.length < limit)) continue;
        const button = element("button", label, "secondary");
        button.onclick = () => {
            historyOffset = target;
            loadVisibleOperations();
            window.scrollTo(0, 0);
        };
        pagination.append(button);
    }
    if (pagination.childNodes.length) fragment.append(pagination);
    replaceChildren(operations.pane, fragment);
}

const tabs = document.querySelectorAll(".tabs a");
const sections = document.querySelectorAll("main > section");
history.scrollRestoration = "manual";

function navigate() {
    const id = ["assistant", "operations"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "home";
    if (id === activeSection) return;
    if (activeSection) pagePositions[activeSection] = window.scrollY;
    activeSection = id;
    if (id === "assistant") queueComposerLayout();
    document.body.classList.toggle("chat-active", id === "assistant");
    queueKeyboardLayout();
    for (const section of sections) section.hidden = section.id !== id;
    for (const link of tabs) {
        if (link.hash === "#" + id) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
    }
    if (id !== "assistant") {
        input.blur();
        stopSpeaking();
        if (listenActive) {
            stopRecognition();
            voiceMessage();
        }
    } else scheduleChatScroll();
    window.scrollTo(0, pagePositions[id] || 0);
    loadVisibleOperations();
}

function showSettings() {
    if (!settings.open) {
        settings.showModal();
        appear(settings, 235);
    }
}

profileSelect.onchange = () => changeSelection({client_id: profileSelect.value});
accountSelect.onchange = () => changeSelection({client_id: context.client_id, account: accountSelect.value});
$("#settings-toggle").onclick = showSettings;
$("#settings-close").onclick = () => settings.close();
$("#switch-account").onclick = $("#chat-account").onclick = () => { showSettings(); accountSelect.focus(); };
$("#native-settings").hidden = location.pathname !== "/mobile/";
const composer = $("#message-form");
let composerHeight;
function resizeComposer() {
    input.style.height = "auto";
    const height = input.scrollHeight + 2;
    input.style.height = height + "px";
    const measured = input.offsetHeight;
    const changed = measured !== composerHeight;
    composerHeight = measured;
    return changed;
}

function queueComposerLayout() {
    composerDirty = true;
    queueChatFrame();
}

function setDraft(value) {
    input.value = value;
    queueComposerLayout();
}

function submitDraft() {
    const draft = input.value;
    send(draft.trim(), activeVersion, false, draft);
}
composer.onsubmit = event => { event.preventDefault(); submitDraft(); };
input.addEventListener("input", () => {
    stopSpeaking();
    queueComposerLayout();
});
input.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        if (!event.repeat) submitDraft();
    }
});
$("#prompt-menu").onclick = () => {
    if (prompts.open) return;
    prompts.showModal();
    appear(prompts, 235);
};
$("#prompts-close").onclick = () => prompts.close();
document.querySelectorAll("[data-prompt]").forEach(button => button.onclick = () => {
    if (prompts.open) prompts.close();
    if (activeSection !== "assistant") {
        location.hash = "#assistant";
        navigate();
    }
    setDraft(button.dataset.prompt);
    input.focus();
});
$("#review-status").onclick = event => send(event.currentTarget.textContent, activeVersion, true);
window.addEventListener("hashchange", navigate);

const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
const themeField = $("#theme");
let chartPalette;
function applyTheme() {
    const theme = themeField.value === "auto" ? (systemTheme.matches ? "dark" : "light") : themeField.value;
    if (chartPalette && document.documentElement.dataset.theme === theme) return;
    document.documentElement.dataset.theme = theme;
    document.querySelector('meta[name="theme-color"]').content = theme === "dark" ? "#151d19" : "#f5f6ef";
    const color = getComputedStyle(document.documentElement);
    chartPalette = {line: color.getPropertyValue("--line").trim(), accent: color.getPropertyValue("--accent").trim()};
    for (const chart of conversation.querySelectorAll(".forecast-chart")) {
        chart.dispatchEvent(new CustomEvent("charttheme", {detail: chartPalette}));
    }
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

const recognitionErrors = {
    "not-allowed": "Разрешите доступ к микрофону в настройках браузера.",
    "service-not-allowed": "Браузер запретил распознавание речи.",
    "audio-capture": "Микрофон не найден. Проверьте устройство.",
    "network": "Распознавание речи недоступно без сети.",
    "aborted": "Запись остановлена.",
    "no-speech": "Речь не распознана. Попробуйте ещё раз.",
    "language-not-supported": "Русский язык не поддерживается распознаванием.",
};
const nativeVoiceErrors = {
    "not-allowed": "Разрешите доступ к микрофону в настройках приложения.",
    "unavailable": "На устройстве нет службы распознавания речи.",
    "busy": "Служба распознавания занята. Попробуйте ещё раз.",
};

function voiceMessage(message = "", error = false, timeout = 0) {
    if (!voiceStatus) return;
    clearTimeout(voiceTimer);
    const visible = Boolean(message);
    const changed = voiceStatus.hidden === visible || voiceStatus.textContent !== message;
    voiceStatus.textContent = message;
    voiceStatus.hidden = !visible;
    voiceStatus.classList.toggle("error", visible && error);
    if (changed) queueComposerLayout();
    if (visible && timeout) voiceTimer = setTimeout(() => voiceMessage(), timeout);
}

function voiceDraft(value) {
    return String(value || "").replace(/\s+/g, " ").trimStart().slice(0, input.maxLength || 200);
}

function setVoiceListening(listening) {
    listenActive = listening;
    if (!voiceInput) return;
    voiceInput.setAttribute("aria-pressed", listening ? "true" : "false");
    voiceInput.setAttribute("aria-label", listening ? "Остановить голосовой ввод" : "Голосовой ввод");
    voiceInput.title = listening ? "Остановить запись" : "Сказать голосом";
}

function stopSpeaking() {
    if (nativeVoice && typeof nativeVoice.stopSpeaking === "function") {
        try { nativeVoice.stopSpeaking(); } catch (_) { /* Speech is best effort. */ }
    }
    if ("speechSynthesis" in window) {
        const synth = window.speechSynthesis;
        if (synth.speaking || synth.pending) synth.cancel();
    }
}

function setSpeakReplies(enabled, remember = true) {
    speakReplies = Boolean(enabled);
    if (voiceOutput) voiceOutput.checked = speakReplies;
    if (remember) {
        voicePreference = speakReplies ? "on" : "off";
        try { localStorage.setItem("forma-voice-output", voicePreference); } catch (_) { /* Keep it for this screen. */ }
    }
    if (!speakReplies) stopSpeaking();
}

function russianVoice() {
    if (!("speechSynthesis" in window)) return null;
    return window.speechSynthesis.getVoices()
        .find(voice => /^ru([-_]|$)/i.test(voice.lang || "")) || null;
}

function speakReply(text) {
    const message = String(text || "").replace(/\s+/g, " ").trim();
    if (!speakReplies || !message) return;
    stopSpeaking();
    if (nativeVoice && typeof nativeVoice.speak === "function") {
        try { nativeVoice.speak(message); return; } catch (_) { /* Fall back to the web API. */ }
    }
    if (!("speechSynthesis" in window)) return;
    const voice = russianVoice();
    const pieces = message.match(/[^.!?…]+[.!?…]+|[^.!?…]+$/g) || [message];
    let chunk = "";
    const say = part => {
        const utterance = new SpeechSynthesisUtterance(part.trim());
        utterance.lang = "ru-RU";
        utterance.rate = 1;
        utterance.pitch = 1;
        if (voice) utterance.voice = voice;
        window.speechSynthesis.speak(utterance);
    };
    for (const piece of pieces) {
        if (chunk && chunk.length + piece.length > 180) {
            say(chunk);
            chunk = "";
        }
        chunk += piece;
    }
    if (chunk.trim()) say(chunk);
}

function recorderType() {
    if (!window.MediaRecorder || typeof MediaRecorder.isTypeSupported !== "function") return "";
    return ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/webm", "audio/mp4"]
        .find(type => MediaRecorder.isTypeSupported(type)) || "";
}

async function prepareMicrophone() {
    if (nativeVoice) return true;
    if (!recordingSupported) return true;
    try {
        voiceStream = await navigator.mediaDevices.getUserMedia({audio: true});
    } catch (error) {
        const denied = error && (error.name === "NotAllowedError" || error.name === "SecurityError");
        voiceMessage(denied ? "Разрешите доступ к микрофону в настройках браузера."
                            : "Микрофон не найден. Проверьте устройство.", true, 7000);
        return false;
    }
    try {
        const type = recorderType();
        voiceRecorder = new MediaRecorder(voiceStream, type ? {mimeType: type} : undefined);
        voiceChunks = [];
        voiceRecorder.ondataavailable = event => {
            if (event.data && event.data.size) voiceChunks.push(event.data);
        };
        voiceRecorder.start(200);
        voiceRecordTimer = setTimeout(() => {
            if (listenActive || voiceStarting) stopRecognition(false);
        }, 25000);
    } catch (_) {
        voiceRecorder = null;
    }
    return true;
}

function stopRecording() {
    const recorder = voiceRecorder;
    const stream = voiceStream;
    const chunks = voiceChunks;
    voiceRecorder = null;
    voiceStream = null;
    voiceChunks = [];
    if (voiceRecordTimer) {
        clearTimeout(voiceRecordTimer);
        voiceRecordTimer = 0;
    }
    return new Promise(resolve => {
        const finish = () => {
            if (stream) stream.getTracks().forEach(track => track.stop());
            resolve(chunks.length ? new Blob(chunks, {type: (recorder && recorder.mimeType) || "audio/webm"}) : null);
        };
        if (!recorder || recorder.state === "inactive") {
            finish();
            return;
        }
        recorder.onstop = finish;
        try { recorder.stop(); } catch (_) { finish(); }
    });
}

function discardRecording() {
    void stopRecording();
}

async function recordingPcm(blob) {
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    const OfflineContext = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (!AudioContextClass || !OfflineContext) throw new Error("unsupported");
    const context = new AudioContextClass();
    let decoded;
    try {
        decoded = await context.decodeAudioData(await blob.arrayBuffer());
    } finally {
        if (context.close) await context.close();
    }
    const length = Math.ceil(decoded.duration * VOICE_SAMPLE_RATE);
    if (!length) return new ArrayBuffer(0);
    if (length > VOICE_SAMPLE_RATE * 30) throw new Error("too long");
    const offline = new OfflineContext(1, length, VOICE_SAMPLE_RATE);
    const source = offline.createBufferSource();
    source.buffer = decoded;
    source.connect(offline.destination);
    source.start();
    const samples = (await offline.startRendering()).getChannelData(0);
    const pcm = new Int16Array(samples.length);
    for (let index = 0; index < samples.length; index++) {
        const sample = Math.max(-1, Math.min(1, samples[index]));
        pcm[index] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
    }
    return pcm.buffer;
}

async function fallbackRecognition() {
    if (voiceFallbackBusy) return;
    voiceFallbackBusy = true;
    try {
        const blob = await stopRecording();
        if (!blob || blob.size < 1200) {
            voiceMessage("Речь не распознана. Попробуйте ещё раз.", true, 6000);
            return;
        }
        voiceMessage("Распознаю запись…");
        const pcm = await recordingPcm(blob);
        if (pcm.byteLength < 4800) {
            voiceMessage("Речь не распознана. Попробуйте ещё раз.", true, 6000);
            return;
        }
        const response = await fetch("/api/voice", {
            method: "POST",
            headers: {"Content-Type": "application/octet-stream"},
            body: pcm,
        });
        if (response.status === 503) {
            voiceMessage("Локальное распознавание не настроено. Откройте чат в Chrome или приложении Форма.", true, 8000);
            return;
        }
        if (!response.ok) throw new Error("voice");
        const result = await response.json();
        const text = voiceDraft(result.text || "");
        if (!text) {
            voiceMessage("Речь не распознана. Попробуйте ещё раз.", true, 6000);
            return;
        }
        setDraft(text);
        if (voicePreference === null && synthesisSupported) setSpeakReplies(true);
        voiceMessage("Отправляю голосовой запрос…");
        submitDraft();
    } catch (_) {
        voiceMessage("Не удалось распознать запись. Попробуйте ещё раз.", true, 7000);
    } finally {
        voiceFallbackBusy = false;
    }
}

async function finishRecognition() {
    setVoiceListening(false);
    voiceStarting = false;
    const text = (voiceFinal || voiceInterim).trim();
    if (text) {
        discardRecording();
        setDraft(voiceDraft(text));
        if (voicePreference === null && synthesisSupported) setSpeakReplies(true);
        voiceMessage("Отправляю голосовой запрос…");
        submitDraft();
        return;
    }
    if (voiceCancelled) {
        discardRecording();
        return;
    }
    await fallbackRecognition();
}

function stopRecognition(cancelled = false) {
    voiceCancelled = cancelled;
    if (nativeVoice) {
        try { nativeVoice.stop(); } catch (_) { /* The service may already be stopped. */ }
        setVoiceListening(false);
        void finishRecognition();
        return;
    }
    if (recognition) {
        try { recognition.stop(); } catch (_) { setVoiceListening(false); void finishRecognition(); }
    } else {
        setVoiceListening(false);
        void finishRecognition();
    }
}

let recognition = null;
async function startRecognition() {
    if (!recognitionSupported) {
        voiceMessage("Этот браузер не поддерживает голосовой ввод. Откройте чат в Chrome или приложении Форма.", true);
        return;
    }
    if (listenActive) {
        stopRecognition(false);
        voiceMessage("Останавливаю запись…");
        return;
    }
    if (voiceStarting) return;
    if (busy || connecting || !context) {
        voiceMessage("Сначала дождитесь подключения к серверу.", true, 5000);
        return;
    }
    stopSpeaking();
    voiceFinal = "";
    voiceInterim = "";
    voiceCancelled = false;
    voiceStarting = true;
    voiceMessage("Проверяю микрофон…");
    if (!(await prepareMicrophone())) {
        voiceStarting = false;
        return;
    }
    voiceMessage("Слушаю… Говорите запрос.");
    if (nativeVoice) {
        setVoiceListening(true);
        try { nativeVoice.start(); } catch (_) {
            setVoiceListening(false);
            voiceMessage("Не удалось запустить микрофон.", true, 5000);
        }
        voiceStarting = false;
        return;
    }
    if (!SpeechRecognition) {
        setVoiceListening(true);
        voiceMessage("Слушаю… Нажмите микрофон ещё раз, когда закончите.");
        voiceStarting = false;
        return;
    }
    if (!recognition) {
        recognition = new SpeechRecognition();
        recognition.lang = "ru-RU";
        recognition.interimResults = true;
        recognition.continuous = false;
        recognition.maxAlternatives = 1;
        recognition.onstart = () => {
            voiceStarting = false;
            setVoiceListening(true);
            voiceMessage("Слушаю… Говорите запрос.");
        };
        recognition.onresult = event => {
            let interim = "", final = "";
            for (let index = event.resultIndex; index < event.results.length; index++) {
                const result = event.results[index];
                const text = result[0] ? result[0].transcript : "";
                if (result.isFinal) final += text;
                else interim += text;
            }
            if (final) {
                voiceFinal = (voiceFinal + " " + final).trim();
                voiceInterim = "";
                setDraft(voiceDraft(voiceFinal));
            } else if (interim) {
                voiceInterim = (voiceFinal + " " + interim).trim();
                setDraft(voiceDraft(voiceInterim));
            }
        };
        recognition.onerror = event => {
            const fallback = !["not-allowed", "audio-capture"].includes(event.error);
            voiceCancelled = !fallback;
            setVoiceListening(false);
            voiceStarting = false;
            if (!fallback) voiceMessage(recognitionErrors[event.error] || "Не удалось распознать голос.", true, 7000);
        };
        recognition.onend = () => {
            voiceStarting = false;
            void finishRecognition();
        };
    }
    try { recognition.start(); } catch (_) {
        discardRecording();
        setVoiceListening(false);
        voiceStarting = false;
        voiceMessage("Микрофон уже занят. Попробуйте ещё раз.", true, 5000);
    }
}

window.formaVoiceEvent = payload => {
    let event = payload;
    if (typeof payload === "string") {
        try { event = JSON.parse(payload); } catch (_) { return; }
    }
    if (!event || !event.type) return;
    if (event.type === "start") {
        voiceStarting = false;
        setVoiceListening(true);
        voiceMessage("Слушаю… Говорите запрос.");
        return;
    }
    if (event.type === "partial") {
        voiceInterim = String(event.text || "").trim();
        if (voiceInterim) setDraft(voiceDraft(voiceInterim));
        return;
    }
    if (event.type === "result") {
        voiceFinal = String(event.text || "").trim();
        voiceInterim = "";
        if (voiceFinal) setDraft(voiceDraft(voiceFinal));
        if (voiceCancelled) {
            setVoiceListening(false);
            return;
        }
        void finishRecognition();
        return;
    }
    if (event.type === "error") {
        voiceCancelled = true;
        voiceStarting = false;
        setVoiceListening(false);
        const code = String(event.code || "");
        voiceMessage(nativeVoiceErrors[code] || recognitionErrors[code] || "Не удалось распознать голос.", true, 6000);
    }
};

if (voiceInput) {
    voiceInput.disabled = !recognitionSupported;
    voiceInput.onclick = () => { void startRecognition(); };
}
if (voiceOutput) {
    voiceOutput.checked = speakReplies;
    voiceOutput.disabled = !synthesisSupported;
    if (!synthesisSupported) speakReplies = false;
    voiceOutput.onchange = () => setSpeakReplies(voiceOutput.checked);
}
if (voiceSupport) {
    if (nativeVoice) voiceSupport.textContent = "Доступно системное распознавание речи Android.";
    else if (recognitionSupported) voiceSupport.textContent = "Нажмите микрофон и скажите запрос. Если браузер не распознал речь, запись обработает локальный сервер.";
    else voiceSupport.textContent = "Этот браузер не поддерживает голосовой ввод. Откройте чат в Chrome или приложении Форма.";
    if (!synthesisSupported) voiceSupport.textContent += " Озвучивание ответов недоступно.";
}

const viewport = window.visualViewport;
let restHeight, viewportHeight, viewportWidth, keyboardOpen = false;
let navTaken = 0;
function layoutKeyboard() {
    const height = Math.round(viewport ? viewport.height : window.innerHeight);
    const width = Math.round(window.innerWidth);
    const editing = activeSection === "assistant" && (document.activeElement === input || keyboardOpen);
    if (!editing || width !== viewportWidth || height > restHeight) restHeight = height;
    const inset = editing ? Math.max(0, restHeight - height) : 0;
    // Keep using the actual visible height throughout dismissal, even if the input has blurred.
    const keyboard = inset > (keyboardOpen ? 24 : 90);
    const covered = editing ? Math.min(64, inset) : 0;
    const changed = height !== viewportHeight || covered !== navTaken;
    if (keyboard !== keyboardOpen) document.body.classList.toggle("keyboard", keyboard);
    if (height !== viewportHeight) document.documentElement.style.setProperty("--viewport", height + "px");
    if (covered !== navTaken) document.documentElement.style.setProperty("--nav-covered", covered + "px");
    if (width !== viewportWidth && activeSection === "assistant") composerDirty = true;
    viewportWidth = width;
    viewportHeight = height;
    keyboardOpen = keyboard;
    navTaken = covered;
    return changed;
}

function queueKeyboardLayout() {
    viewportDirty = true;
    queueChatFrame();
}
window.addEventListener("resize", queueKeyboardLayout);
if (viewport) viewport.addEventListener("resize", queueKeyboardLayout);
input.addEventListener("focus", queueKeyboardLayout);
input.addEventListener("blur", queueKeyboardLayout);
layoutKeyboard();

appendChat(resetChat());
updateControls();
navigate();
async function bootstrap() {
    if (connecting || busy) return;
    connecting = true;
    updateControls();
    notice("Подключаюсь к серверу…");
    try {
        const data = await api("/api/workspace");
        const changed = context && (context.client_id !== data.context.client_id || context.account !== data.context.account);
        if (changed) {
            replaceChildren(conversation, resetChat());
            scheduleChatScroll();
        }
        replaceChildren(profileSelect, ...data.clients.map(c => new Option(c.name, c.id)));
        showContext(data);
        invalidateOperations(changed);
        loadVisibleOperations();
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
