"""Sparse Russian text features shared by local training and inference."""
import math
import re
from collections import Counter

WORD = re.compile(r"[а-яa-z0-9]+")
ENDING = re.compile(r"(?:ыми|ими|ого|ому|его|ему|овать|овать|ать|ять|ить|еть|ные|ный|ная|ные|"
                    r"ировать|ение|ания|ить|ите|ешь|ыми|ами|ями|ах|ов|ей|ом|ем|ия|ий|ый|ое|ая|ые|"
                    r"а|ы|о|е|у|и|ь|й)$")
# These are features, not intent rules. Their weights are fitted on authored examples.
CUES = {
    "search_action": r"най[дт]|посмотр|покаж|поищ|разыщ|отыщ|глян|достан|подним|провер|выписк|архив|журнал|ищу",
    "historic": r"исполн|проведен|прошл|истори|предыдущ|прежн|недавн|вчера|заверш|соверш|уже|стар|заплатил|оплатил",
    "repeat": r"дубл|дублик|повтор|скопир|копи|снова|заново|воссоз|воспроиз|реплик|другой раз|еще раз|еще один|"
              r"таку?ю? же|(?:ту|той|тому|тем) же|те же|по стар|переиспольз",
    "new_action": r"перевед|перевес|отправ|перечисл|выпиш|выписать|заплат|закин|перекин|оформ|состав|созда|уплат|проведи",
    "new_detail": r"нов|с нуля|перв|впервые|без истори|получател|поставщик|подрядчик|по реквизит",
    "bill": r"платеж|платж|платежк|платжк|платежь|платежн|платеж|оплат|платеж|квитанц|проводк|операц|"
            r"перевод|перечислен|транзакц|расчет|списан|накладн|расход",
    "money": r"денег|деньг|средств|сумм|рубл|byn|eur|usd|евро|доллар|баланс|остат|бюджет",
    "future": r"будущ|вперед|предстоя|предстоит|предстоящ|через|спустя|завтра|следующ|в ближайш|до конца|к концу|"
              r"горизонт|предстоящ|по окончании|грядущ",
    "forecast": r"прогноз|прогнос|спрогноз|оцен|хват|достаточ|предска|периодич|регуляр|"
                r"привычн|кассов|остан|законч|сколько будет|нехватк|пережив|ожида|дотян|потян|"
                r"покро|улож|просад|денежн\w* (?:позици|резерв|отток|разрыв|подушк)",
    "why": r"почему|пачему|отчего|откуда|аткуда|объяс|поясн|разъяс|растолк|обосно|обосну|"
           r"логик|доказат|причин|расчет|вычислен|посчита|формул|результат|источник|вывод",
    "cancel": r"отмен|отмни|прекрат|прерв|останов|отзов|отзыва|отбой|откаж|отказ|сним|"
              r"сним|закрой|закрыва|сворач|передум|не (?:проводи|отправ|перевод|выполняй|делай|нужно|надо)",
    "other_topic": r"погод|стих|граммат|суп|кош|овощ|виноград|сахар|океан|акци|"
                   r"аватар|фильм|расписани|процент|кредит|ипотек|вклад|фото|курс валют|рецепт",
    "slot": r"унп|выбранн|сумма|дата|имя получател|только|не позже|имел в виду|а если|лишь|уточня|а предыдущ|"
            r"ровно|включительно|по указанн|в валюте|контрагент назыв|получатель",
}
CUES = {name: re.compile(rf"(?:\b|^)(?:{pattern})") for name, pattern in CUES.items()}


def features(text):
    text = text.casefold().replace("ё", "е")
    words = WORD.findall(text)
    result = Counter()
    stems = []
    for word in words:
        if word.isdecimal():
            stem = "number"
            result["shape:unp" if len(word) == 9 else "shape:number"] = .7
        else:
            shorter = ENDING.sub("", word)
            stem = shorter if len(shorter) >= 3 else word
            result["word:" + word] = 1.15
            result["stem:" + stem] = 1.25
            bounded = "^" + word + "$"
            for n in (2, 3, 4):
                for i in range(len(bounded)-n+1):
                    result["gram:" + bounded[i:i+n]] = .24 if n == 2 else .38
        stems.append(stem)
    for left, right in zip(stems, stems[1:]):
        result[f"pair:{left}:{right}"] = .8
    for stem in stems[:2]:
        result[f"lead:{stem}"] = .65
    cues = [name for name, pattern in CUES.items() if pattern.search(text)]
    for name in cues:
        result["cue:" + name] = 2.4
    for i, left in enumerate(cues):
        for right in cues[i+1:]:
            result[f"mix:{left}:{right}"] = 1.2
    if len(words) <= 3:
        result["short"] = 1.4
    if len(words) <= 6 and re.match(r"^(?:а\s+)?(?:до|к|за|по|ровно|тогда|на|для|только)\b", text):
        result["shape:continuation"] = 1.8
    if re.search(r"\d.*(?:byn|eur|usd|рубл|евро|доллар)", text):
        result["shape:amount"] = 1.5
    if re.search(r"\d[.-]\d|\b(?:через|вчера|завтра|до|за)\b", text):
        result["shape:period"] = 1.1
    norm = math.sqrt(sum(v*v for v in result.values())) or 1
    return {key: value/norm for key, value in result.items()}
