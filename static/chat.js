const $ = selector => document.querySelector(selector);
const conversation = $(".conversation");
const input = $("#message");
const profileSelect = $("#profile");
const accountSelect = $("#account");
let context, profile, activeVersion;
let busy = false;
let awaitingSupplier = false;
let historyGeneration = 0;

function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
}

async function api(url, data) {
    const response = await fetch(url, data === undefined ? {} : {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
    });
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

function showPreview(preview) {
    clearPreview();
    activeVersion = preview.version;
    const d = preview.details;
    const card = paymentCard(d.supplier, d.amount_minor, d.currency, [
        ["Назначение", d.purpose], ["Счёт списания", d.payer_account], ["Счёт получателя", d.recipient_account],
        ["УНП получателя", d.unp], ["Источник реквизитов", preview.source + " от " + date(preview.source_date)],
    ]);
    const actions = element("div", null, "decision");
    for (const label of ["Подтвердить в симуляции", "Отмена"]) {
        const button = element("button", label, label === "Отмена" ? "secondary" : "send");
        button.onclick = () => send(label, preview.version);
        actions.append(button);
    }
    card.append(actions);
}

function resetChat() {
    clearPreview();
    awaitingSupplier = false;
    conversation.replaceChildren();
    input.value = "";
    input.placeholder = "Напишите сообщение";
    addMessage("Какой платёж найти или повторить?", "assistant");
}

async function send(message, version = activeVersion) {
    if (busy || !message || !context) return;
    busy = true;
    updateControls();
    input.value = "";
    addMessage(message, "user");
    const pending = addMessage("Обрабатываю запрос…", "assistant");
    try {
        const reply = await api("/api/chat", {message, context, version, awaiting_supplier: awaitingSupplier});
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
        if (reply.state && $("#operations").hidden === false) await loadOperations();
    } catch (error) {
        pending.remove();
        addMessage(error.message, "assistant");
        input.value = message;
    } finally {
        busy = false;
        updateControls();
        conversation.scrollTop = conversation.scrollHeight;
        if (!$("#assistant").hidden) input.focus();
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
    profileSelect.value = profile.id;
    accountSelect.replaceChildren(...profile.accounts.map(a => new Option(a.title + " · " + a.number, a.number)));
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
        showContext(await api("/api/context", selection));
        resetChat();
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

async function loadOperations() {
    if (!context) return;
    const generation = ++historyGeneration;
    const history = $("#history");
    history.replaceChildren(element("p", "Загружаю операции…"));
    try {
        const docs = await api("/api/operations?" + new URLSearchParams(context));
        if (generation !== historyGeneration) return;
        history.replaceChildren();
        if (!docs.length) {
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
            row.insertCell().textContent = money(d.amount_minor, d.currency);
            row.insertCell().append(element("span", d.status, d.status_id === 17041 ? "status executed" : "status"));
        }
        history.append(table);
    } catch (error) {
        if (generation === historyGeneration) history.textContent = error.message;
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
window.addEventListener("hashchange", navigate);
resetChat();
updateControls();
navigate();
api("/api/workspace").then(data => {
    profileSelect.replaceChildren(...data.clients.map(c => new Option(c.name, c.id)));
    showContext(data);
    updateControls();
    navigate();
}).catch(error => notice(error.message + " Обновите страницу для повторной загрузки."));
