"""One event journal, with an allowlisted projection for the chat."""
import hashlib
import re
from uuid import uuid4

from mock_api import STATUS

DEFAULT_API_STEPS = {
    "clients": "Получение списка профилей",
    "profile": "Чтение профиля и счетов",
    "counterparties": "Поиск в справочнике контрагентов",
    "documents": "Поиск исполненных платежей",
    "document": "Чтение банковского документа",
    "create": "Создание банковского документа",
    "fill": "Заполнение документа",
    "sign": "Запрос на имитацию подписания",
    "created": "Проверка результата создания",
    "account-balance": "Чтение баланса счёта",
    "account-history": "Чтение страницы истории счёта",
    "operations": "Чтение операций счёта",
}
CHECK_STEPS = {
    "intent": "Интерпретация запроса",
    "clarification": "Уточнение параметров",
    "document_selected": "Выбор исходного документа",
    "preview_checks": "Сверка источника, получателя и счёта",
    "preview_created": "Подготовка локального превью",
    "preview_version": "Проверка версии и срока превью",
    "preview_invalidated": "Закрытие прежнего превью",
    "revalidate": "Повторная сверка реквизитов и принадлежности счёта",
    "balance_check": "Проверка достаточности остатка",
    "confirm": "Запись решения о подтверждении",
    "cancel": "Запись решения об отмене",
    "verify_document": "Сверка сохранённых реквизитов",
    "bank_result": "Проверка итогового банковского статуса",
    "business_calculation": "Расчёт финансовых показателей",
    "forecast_calculation": "Расчёт прогноза по полученным данным",
}
TASKS = {
    "search": "Поиск исполненного платежа", "repeat": "Повтор исполненного платежа",
    "new": "Новый платёж", "forecast": "Прогноз остатка",
    "autopilot_prepare": "Подготовка расхода из календаря",
    "pulse": "Пульс бизнеса", "autopilot": "Календарь расходов", "what_if": "Что, если?",
    "other": "Уточнение задачи",
}
WRITES = {"POST", "PATCH"}
BANK_DISPLAY = {**STATUS, 17020: "Принят в симуляции"}


def migrate(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(events)")}
    for name in ("turn_id", "chain_id", "preview_version", "scope_ref", "scenario", "stage",
                 "state", "reason_code", "model_version", "duration_ms"):
        if name not in columns:
            db.execute(f"ALTER TABLE events ADD COLUMN {name} " + ("INTEGER" if name == "duration_ms" else "TEXT"))
    db.execute("CREATE INDEX IF NOT EXISTS events_turn ON events(turn_id,seq)")
    db.execute("CREATE INDEX IF NOT EXISTS events_chain ON events(chain_id,seq)")


def document_ref(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", value) else None


class Audit:
    def __init__(self, db, session=None, model_version=None):
        self.db = db
        self.turn_id = uuid4().hex
        self.chain_id = self.turn_id
        self.preview_version = None
        self.scope_ref = (hashlib.sha256(
            "\x00".join(session[key] for key in ("id", "client_id", "account")).encode("utf-8")
        ).hexdigest() if session else None)
        self.model_version = model_version
        self.scenario = "other"
        self.state = "completed"
        self.facts = {}
        self.next_action = None
        self.skipped = []
        self.reason = None
        self.summary = None

    def begin(self, scenario, chain_id=None):
        self.scenario = scenario if scenario in TASKS else "other"
        if chain_id:
            self.chain_id = chain_id

    def record(self, event, *, run_id=None, request_id=None, route=None, stage=None, http_code=None,
               state=None, reason=None, outcome=None, doc=None, status=None, duration_ms=None, version=None):
        self.db.execute("""INSERT INTO events
            (run_id,request_id,event,route,http_code,outcome,document_id,bank_status_id,
             turn_id,chain_id,preview_version,scope_ref,scenario,stage,state,reason_code,model_version,duration_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run_id or self.turn_id, request_id, event, route, http_code, outcome, document_ref(doc), status,
             self.turn_id, self.chain_id, version or self.preview_version, self.scope_ref, self.scenario, stage,
             state, reason, self.model_version, duration_ms))

    def check(self, event, state="completed", reason=None, doc=None, status=None, version=None):
        self.record(event, state=state, reason=reason, stage=event, doc=doc, status=status, version=version)

    def settle(self, state, reason=None, next_action=None):
        self.state, self.reason, self.next_action = state, reason, next_action

    def project(self, summary):
        steps = []
        writes = 0
        for row in self.db.execute("SELECT * FROM events WHERE turn_id=? ORDER BY seq", (self.turn_id,)):
            stage = row["stage"]
            api_step = row["route"] is not None
            label = DEFAULT_API_STEPS.get(stage) if api_step else CHECK_STEPS.get(stage)
            if not label:
                continue
            step = {"label": label, "state": row["state"], "code": row["reason_code"]}
            if api_step:
                step.update(method=row["event"], route="/api/v1" + row["route"],
                            source="Локальный mock API", http_code=row["http_code"])
                writes += row["event"] in WRITES
            if row["document_id"]:
                step["document_id"] = row["document_id"]
            if row["bank_status_id"] in BANK_DISPLAY:
                step["bank_status"] = BANK_DISPLAY[row["bank_status_id"]]
                step["bank_status_id"] = row["bank_status_id"]
            # History can span many pages. Group neighbouring identical read results.
            key = tuple(step.items())
            if stage == "account-history" and steps and all(
                    steps[-1].get(k) == v for k, v in key):
                steps[-1]["count"] = steps[-1].get("count", 1) + 1
            else:
                steps.append(step)
        for label in self.skipped:
            steps.append({"label": label, "state": "skipped"})
        return {"task": TASKS[self.scenario], "state": self.state, "summary": self.summary or summary,
                "reason": self.reason, "facts": self.facts, "steps": steps, "write_requests": writes,
                "next_action": self.next_action}
