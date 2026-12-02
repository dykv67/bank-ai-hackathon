"""A local classifier for read-only analytical requests, calibrated on authored data."""
import re
from functools import lru_cache

from model.benchmark import corpus, report
from model.intent import fit
from model.requests import normalize


OFF_TOPIC = re.compile(r"\b(?:погод|стих|гриб|ипотек|вклад|курс\w*\s+валют|расписание смен)\w*")
NEGATION = re.compile(r"^\s*(?:пожалуйста[, ]+)?(?:не\s+(?:надо\s+|нужно\s+|хочу\s+)?(?:счита|подсч|рассч|анализ|показы|перевод|оплач|повтор|созда|готов)|ничего не|отмени)")
HYPOTHETICAL = re.compile(
    r"\b(?:если|в случае|при условии|допустим|представим|предположим|гипотетическ\w*|смоделируй)\b")
FLOW = re.compile(r"\b(?:остат\w*|баланс\w*|касс\w*|бюджет\w*|расход\w*|поступ\w*|"
                  r"покуп\w*|перевод\w*|оплат\w*|платеж\w*|куп\w*|прогноз\w*|"
                  r"закуп\w*|перевед\w*|потрат\w*|запас\w*|выруч\w*|списан\w*|"
                  r"обязательств\w*|руб\w*|byn|usd|eur|евро)\b")
PULSE_SIGNAL = re.compile(r"\b(?:оборот\w*|издерж\w*|стать\w*|сводк\w*|категори\w*|"
                          r"динамик\w*|поток\w*|затрат\w*|итог\w*|бизнес\w*|предприяти\w*)\b")
CALENDAR_SIGNAL = re.compile(r"\b(?:регуляр\w*|периодическ\w*|повторяющ\w*|обязательств\w*|"
                             r"график\w*|расписани\w*|календар\w*|следующ\w*|очередн\w*|"
                             r"планов\w*|предстоящ\w*)\b")
FUTURE = re.compile(r"\b(?:ближайш\w*|следующ\w*|очеред\w*|ожида\w*|срок\w*|"
                    r"когда|предст\w*|будущ\w*|график\w*|расписани\w*|календар\w*)\b")


@lru_cache(maxsize=1)
def load():
    training = list(corpus("analysis_train")) + list(corpus("forma121_train"))
    validation = list(corpus("analysis_dev")) + list(corpus("forma121_dev"))
    model = fit(training, 12)
    scores = {text: model.scores(text) for _, text in validation}
    best = None
    for confidence in (.36, .44, .52):
        for margin in (.09, .14, .20):
            def predict(text):
                label, score, gap = scores[text]
                refused = score < confidence or gap < margin
                return ("other" if refused else label), refused
            metrics = report(validation, predict)
            candidate = (metrics["macro_f1"] + .18 * metrics["unknown_recall"], confidence, margin)
            if best is None or candidate > best:
                best = candidate
    model.threshold, model.margin = best[1:]
    return model


def interpret(text):
    """Use learned phrasing with domain evidence. This route can only read bank data."""
    text = normalize(text)
    if NEGATION.search(text) or OFF_TOPIC.search(text):
        return None
    if HYPOTHETICAL.search(text) and FLOW.search(text):
        return "what_if"
    label = load().predict(text)
    if label == "pulse" and PULSE_SIGNAL.search(text):
        return label
    if label == "autopilot" and CALENDAR_SIGNAL.search(text) and FUTURE.search(text) and FLOW.search(text):
        return label
    if label == "what_if" and FLOW.search(text) and re.search(
            r"\b(?:вариант\w*|сценари\w*|возможн\w*|повлия\w*|как\s+(?:поменя|измен)\w*|последств\w*)\b", text):
        return label
    return None
