"""Eligibility and application information for the Daejeon youth rent policy."""

import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

POLICY_NAME = "대전 청년 월세지원"
_SEOUL = ZoneInfo("Asia/Seoul")
_PORTAL_HOSTS = {"daejeonyouthportal.kr", "www.daejeonyouthportal.kr"}
_APPLICATION_PERIOD = re.compile(r"^[ \t]*신청[ \t]*기간[ \t]*[:：][ \t]*(?:\r?\n[ \t]*)?([^\r\n]+)", re.MULTILINE)
_DATE_SEPARATOR = re.compile(r"\s*[~∼～]\s*|\s+[–—-]\s+")
_APPLICATION_DATE = re.compile(
    r"(?:(?P<year>20\d{2})\s*[.년-]\s*)?(?P<month>\d{1,2})\s*[.월-]\s*(?P<day>\d{1,2})"
    r"\s*[.일]?\s*(?:\([월화수목금토일]\))?(?:\s*(?P<hour>\d{1,2}):(?P<minute>\d{2}))?"
)

def _local_now():
    return datetime.now(_SEOUL)

def _application_time(match, year):
    return datetime(
        year, int(match["month"]), int(match["day"]),
        int(match["hour"] or 0), int(match["minute"] or 0), tzinfo=_SEOUL,
    )

def _application_window(period):
    dates = _DATE_SEPARATOR.split(period.strip(), maxsplit=1)
    if len(dates) != 2:
        return None
    start, end = (_APPLICATION_DATE.fullmatch(date) for date in dates)
    if not start or not end or not start["year"]:
        return None
    try:
        starts_at = _application_time(start, int(start["year"]))
        ends_at = _application_time(end, int(end["year"] or start["year"]))
    except ValueError:
        return None
    # 0_ 마감 시간이 없으면 마지막 날 전체를 접수 기간에 포함
    if end["hour"] is None:
        ends_at += timedelta(days=1)
    if starts_at >= ends_at:
        return None
    return starts_at, ends_at

def _official_portal_url(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value.strip())
    except ValueError:
        return None
    if url.scheme == "https" and url.netloc.lower() in _PORTAL_HOSTS:
        return url.geturl()
    return None

def housing_application(policy, *, now=None):
    """Summarize the published application window and its official portal page."""
    result = {"status": "unknown", "period": None, "url": _official_portal_url(policy.get("url"))}
    periods = _APPLICATION_PERIOD.findall(policy["clean_text"])
    if len(periods) != 1 or (window := _application_window(periods[0])) is None:
        return result

    starts_at, ends_at = window
    if now is None:
        now = _local_now()
    if now < starts_at:
        status = "upcoming"
    elif now < ends_at:
        status = "open"
    else:
        status = "closed"
    return {**result, "status": status, "period": " ".join(periods[0].split())}

_QUESTIONS = {
    "age": "연령 기준을 확인하려면 만 나이 또는 출생연도만 알려주세요. 예를 들어 ‘만 24살이에요’ 또는 ‘2002년생이에요’처럼요.",
    "birth_year": "연령 기준의 경계에 있어요. 출생연도만 알려주실래요? 예를 들어 ‘2002년생이에요’처럼요.",
    "residence": "주소 요건을 확인하려면 ‘주민등록이 대전이에요’ 또는 ‘주민등록이 대전이 아니에요’처럼 알려주세요.",
    "income": "건강보험료 기준으로 산정한 기준 중위소득 비율을 알고 계시면 ‘중위소득 110%예요’처럼 비율만 알려주세요.",
}

_AGE_RANGE = re.compile(
    r"(?:\(연령\)|연령\s*[:：])\s*(?:만\s*)?(?P<minimum>\d{2})\s*세?\s*[~∼～–-]\s*"
    r"(?P<maximum>\d{2})\s*세"
)
_BIRTH_RANGE = re.compile(
    r"\(연령\)\s*생년월일이\s*(?P<first>20\d{2}|19\d{2})\.\s*0?1\.\s*0?1\.\s*[~∼～–-]\s*"
    r"(?P<last>20\d{2}|19\d{2})\.\s*12\.\s*31\.\s*사이인\s*자"
)
_RESIDENCY_RULE = re.compile(r"신청일\s*기준\s*대전광역시에\s*주민등록이\s*되어\s*있고")
_INCOME_RULE = re.compile(
    r"건강보험료\s*고지금액이\s*기준\s*중위소득\s*(?P<limit>\d{1,3})\s*%\s*이하\s*인\s*자"
)

_AGE = re.compile(
    r"(?<![\d~])(?:만\s*)?(?P<value>\d{1,2})\s*(?:살|세)\s*"
    r"(?:(?:대학생|재학생|직장인|취업\s*준비생)\s*)?"
    r"(?:이에요|예요|입니다만|입니다|이야|이거든요|인데(?:요)?|이고요|이고)(?=\W|$)"
)
_SHORT_AGE = re.compile(r"(?:만\s*)?(?P<value>\d{1,2})\s*(?:살|세)")
_BIRTH_YEAR = re.compile(
    r"(?<!\d)(?P<value>19\d{2}|20\d{2})\s*년\s*생\s*(?:이에요|예요|입니다|이야|인데(?:요)?|이고)?"
    r"(?![\w])"
)
_RESIDENCE = re.compile(
    r"주민등록\s*(?:주소\s*)?(?:이|은|는)?\s*대전(?:광역시)?\s*(?P<negative>이\s*아니)?"
    r"\s*(?:에요|예요|이에요|입니다|이야|에\s*있어요|에\s*되어\s*있어요|에\s*돼\s*있어요)|"
    r"대전(?:광역시)?(?:에|으로)\s*주민등록(?:이|은|을)?\s*(?:되어|돼)\s*있어요"
)
_INCOME = re.compile(
    r"(?:기준\s*)?중위소득\s*(?P<value>\d{1,3}(?:\.\d{1,2})?)\s*%\s*"
    r"(?:예요|에요|입니다|야|인데(?:요)?|이고)(?=\W|$)"
)
_FACT_PATTERNS = {"age": _AGE, "birth_year": _BIRTH_YEAR, "residence": _RESIDENCE, "income": _INCOME}

def _reported_facts(history, query):
    facts = {}
    messages = [message["content"] for message in history if message["role"] == "user"]
    for message in [*messages, query]:
        for field, pattern in _FACT_PATTERNS.items():
            matches = [match for match in pattern.finditer(message)
                       if not message[match.end():].lstrip().startswith(("?", "？"))]
            if field == "age" and not matches:
                match = _SHORT_AGE.fullmatch(message.strip().rstrip(".!"))
                matches = [match] if match else []
            if matches:
                match = matches[-1]
                if field == "residence":
                    facts[field] = not bool(match["negative"])
                else:
                    facts[field] = float(match["value"]) if field == "income" else int(match["value"])
    return facts

def housing_followup(history, query):
    """Keep a short, direct response to our question on the same policy."""
    if not history or history[-1]["role"] != "assistant":
        return False
    last_reply = history[-1]
    if POLICY_NAME not in last_reply.get("policies", []):
        return False
    response = query.strip().rstrip(".!")
    for field, question in _QUESTIONS.items():
        if question in last_reply["content"]:
            fields = ("age", "birth_year") if field in ("age", "birth_year") else (field,)
            return any(_FACT_PATTERNS[item].fullmatch(response) for item in fields) or (
                field == "age" and bool(_SHORT_AGE.fullmatch(response))
            )
    return False

def _check(label, evidence, applies=None):
    if not evidence:
        status = "공고 확인 필요"
    elif applies is None:
        status = "추가 확인 필요"
    else:
        status = "충족" if applies else "미충족"
    return {"label": label, "status": status, "evidence": evidence}

def housing_eligibility(policy, history, query):
    if policy["policy_name"] != POLICY_NAME:
        return None
    text = policy["clean_text"]
    facts = _reported_facts(history, query)
    age = _AGE_RANGE.search(text)
    birth = _BIRTH_RANGE.search(text)
    registration = _RESIDENCY_RULE.search(text)
    income = _INCOME_RULE.search(text)

    age_applies = None
    age_question = "age"
    if birth:
        first, last = int(birth["first"]), int(birth["last"])
        if "birth_year" in facts:
            age_applies = first <= facts["birth_year"] <= last
        elif "age" in facts:
            year = _local_now().year
            possible_years = (year - facts["age"] - 1, year - facts["age"])
            outcomes = {first <= birth_year <= last for birth_year in possible_years}
            if len(outcomes) == 1:
                age_applies = outcomes.pop()
            else:
                age_question = "birth_year"
    elif age and "생년월일" not in text and "age" in facts:
        age_applies = int(age["minimum"]) <= facts["age"] <= int(age["maximum"])

    # 1_ 원문에서 확인한 조건만 판정
    age_evidence = birth.group() if birth else age.group() if age and "생년월일" not in text else None
    checks = [
        _check("나이", age_evidence, age_applies),
        _check("거주지(주민등록)", registration.group() if registration else None, facts.get("residence")),
        _check("소득", income.group() if income else None,
               facts["income"] <= int(income["limit"]) if income and "income" in facts else None),
    ]
    next_question = next((
        _QUESTIONS[field] for field, check in zip((age_question, "residence", "income"), checks)
        if check["status"] == "추가 확인 필요"
    ), None)
    return {"checks": checks, "next_question": next_question}
