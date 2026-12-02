// Execute real voice/composer functions with a fake local Android bridge.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "..", "static", "chat.js"), "utf8");
const range = (start, end) => {
    const a = source.indexOf(start), b = source.indexOf(end, a + start.length);
    assert(a >= 0 && b > a, start);
    return source.slice(a, b);
};
const nodes = {};
const node = () => ({hidden: true, disabled: true, value: "", checked: false, maxLength: 200,
    textContent: "", setAttribute() {}, classList: {toggle() {}}});
const sent = [], starts = [], stops = [], spoken = [];
const bridge = {available: () => true, canSpeak: () => true, start: id => starts.push(id),
    stop: id => stops.push(id), speak: text => spoken.push(text), stopSpeaking() {}};
const events = {};
const doc = {hidden: false, addEventListener(name, callback) { events[name] = callback; }};
const sandbox = vm.createContext({document: doc, location: {pathname: "/mobile/"},
    window: {FormaVoice: bridge, addEventListener() {}},
    $: s => nodes[s] ||= node(), setTimeout: () => 1, clearTimeout() {},
    queueComposerLayout() {}, send: (...args) => sent.push(args)});
vm.runInContext(
    'const input = $("#message"), settings = {open:false}, prompts = {open:false}; ' +
    'let context = {client_id:"demo",account:"DEMO"}, busy=false, connecting=false, activeSection="assistant", activeVersion; ' +
    range("const paymentDecisions =", "const voiceInput =") +
    range("const voiceInput =", "function replaceChildren") +
    range("function setDraft(value", "composer.onsubmit =") +
    range("const nativeVoiceErrors =", "const viewport ="), sandbox);
const run = code => vm.runInContext(code, sandbox);
const event = (type, id, text) => sandbox.window.formaVoiceEvent({type, id, text});
const field = nodes["#message"];
run('speakReply("synthetic answer")');
assert.equal(spoken.length, 0, "speech is opt-in");
run("startRecognition()");
assert.equal(starts.length, 1);
event("partial", starts[0], "Найди платёж");
event("result", starts[0], "Найди платёж Север Снаб");
assert.equal(field.value, "Найди платёж Север Снаб");
assert.equal(sent.length, 0, "recognition must not send");
run("submitDraft()");
assert.equal(sent.length, 1);
assert.equal(sent[0][1], null, "dictated draft cannot carry confirmation version");
run('setDraft(""); activeVersion="preview"; startRecognition()');
assert.equal(starts.length, 1, "no microphone with active preview");
run('setDraft("да", true); submitDraft()');
assert.equal(sent.length, 1, "dictated decision cannot submit");
run('setDraft("да"); submitDraft()');
assert.equal(sent[1][1], "preview", "manual confirmation unchanged");
run('activeVersion=undefined; setDraft(""); startRecognition()');
const old = starts[1];
run("stopRecognition(); setDraft('manual')");
event("result", old, "да");
assert.equal(field.value, "manual", "late callback cannot overwrite manual draft");
run('setDraft(""); startRecognition()');
event("result", old, "old account");
assert.equal(field.value, "", "stale session ignored");
event("result", starts[2], "Да");
run("submitDraft()");
assert.equal(sent.length, 2, "dictated yes blocked even without preview");
run('setDraft(""); startRecognition()');
event("partial", starts[3], "Найди");
run("submitDraft()");
assert.equal(sent.length, 2, "send during recording only stops recording");
event("result", starts[3], "Да");
assert.equal(field.value, "Найди", "cancelled recording cannot overwrite draft");
run('setSpeakReplies(true); speakReply("synthetic answer")');
assert.equal(spoken.length, 1);
run('setDraft(""); startRecognition()');
doc.hidden = true;
events.visibilitychange();
event("result", starts[4], "stale");
assert.equal(field.value, "", "background callback ignored");
run('speakReply("hidden")');
assert.equal(spoken.length, 1);
doc.hidden = false;
events.visibilitychange();
run('speakReply("resumed")');
assert.equal(spoken.length, 1, "speech opt-in cleared in background");
bridge.available = () => false;
run("refreshVoiceSupport(); startRecognition()");
assert.equal(starts.length, 5, "no fallback on unavailable native speech");
console.log("Voice draft, stale callbacks, confirmation and speech opt-in: OK");
