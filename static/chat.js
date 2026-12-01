const conversation = document.querySelector(".conversation");
const form = document.querySelector("form");
const input = document.querySelector("#message");
const sendButton = document.querySelector(".send");
const example = document.querySelector(".example");
let awaitingSupplier = false;
let sending = false;

function addMessage(text, role) {
    const message = document.createElement("p");
    message.classList.add("message", role);
    message.textContent = text;
    conversation.append(message);
    conversation.scrollTop = conversation.scrollHeight;
    return message;
}

function addPayment(payment) {
    const card = document.createElement("article");
    card.className = "payment";

    const name = document.createElement("h2");
    name.textContent = payment.supplier;
    const amount = document.createElement("p");
    amount.className = "amount";
    amount.textContent = new Intl.NumberFormat("ru-BY", {
        style: "currency",
        currency: payment.currency,
        currencyDisplay: "code",
    }).format(payment.amount_minor / 100);

    const details = document.createElement("dl");
    const fields = [
        [payment.date_kind === "execution" ? "Дата исполнения" : "Дата документа",
            payment.date.split("-").reverse().join(".")],
        ["Назначение", payment.purpose],
        ["Источник", `${payment.source} · ${payment.document_id}`],
    ];
    for (const [label, value] of fields) {
        const term = document.createElement("dt");
        term.textContent = label;
        const description = document.createElement("dd");
        description.textContent = value;
        details.append(term, description);
    }

    card.append(name, amount, details);
    conversation.append(card);
    conversation.scrollTop = conversation.scrollHeight;
}

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const message = input.value.trim();
    if (sending || !message) return;

    sending = true;
    sendButton.disabled = true;
    example.hidden = true;
    input.value = "";
    addMessage(message, "user");
    const pending = addMessage("Обрабатываю запрос…", "assistant");

    try {
        const response = await fetch("/api/chat", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ message, awaiting_supplier: awaitingSupplier }),
        });
        if (!response.ok) throw new Error("Chat request failed");
        const reply = await response.json();
        awaitingSupplier = reply.awaiting_supplier;
        input.placeholder = awaitingSupplier ? "Название поставщика или УНП" : "Напишите сообщение";
        pending.remove();
        addMessage(reply.message, "assistant");
        if (reply.payment) addPayment(reply.payment);
    } catch {
        pending.remove();
        addMessage("Чат временно недоступен. Попробуйте отправить сообщение ещё раз.", "assistant");
        if (!input.value) input.value = message;
    } finally {
        sending = false;
        sendButton.disabled = false;
        input.focus();
    }
});

example.addEventListener("click", () => {
    input.value = example.textContent.trim();
    form.requestSubmit();
});
