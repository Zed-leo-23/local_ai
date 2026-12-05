"""AI 문서 작업: 톤 조정, AI 교정, 기안문 초안.

모든 결과는 규칙 기반 교정을 한 번 더 거치고, 원문의 숫자(날짜·금액·인원)가
바뀌거나 새로 생기지 않았는지 검사한다. 작은 모델이 사실을 지어내는 것을 막는 장치다.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field

from . import report_draft
from .gianmun import SCHEMA, Gianmun
from .report import Report
from .knowledge import prompt_guide
from .llm import Backend, clean_output, parse_json
from .profiles import Profile
from .proofread import Issue, apply_fixes, autofix, check

SYSTEM = (
    "당신은 대한민국 공공기관의 행정 문서 작성을 돕는 보조자입니다.\n"
    "- 원문에 없는 사실, 숫자, 날짜, 기관명을 지어내지 않습니다.\n"
    "- 공문서 표기 규칙을 지킵니다: 날짜 '2025. 1. 6.', 시각 '09:00', '14:30', "
    "금액 '금13,500원(금일만삼천오백원)'.\n"
    "- 어려운 한자어 대신 쉬운 우리말을 쓰고, 한 문장에는 한 가지 내용만 씁니다."
)

TONES: dict[str, str] = {
    "보고서": "개조식으로 바꾼다. 문장은 '~함', '~임', '~할 계획임'처럼 명사형으로 끝내고 핵심부터 쓴다.",
    "대외공문": "다른 기관에 보내는 정중한 문체로 바꾼다. '~합니다', '~하여 주시기 바랍니다'를 쓴다.",
    "쉬운말": "민원인이 한 번에 이해하도록 쉬운 우리말로 바꾼다. 문장을 짧게 나누고 전문 용어는 풀어 쓴다.",
    "간결": "뜻은 그대로 두고 분량을 절반 이하로 줄인다. 꾸밈말과 중복 표현을 없앤다.",
    "안내문": "국민·민원인에게 안내하는 글로 바꾼다. 주어를 읽는 사람으로 두고, 명령조 대신 "
              "'~하실 수 있습니다', '~해 주시기 바랍니다'처럼 부드럽고 긍정적으로 쓴다.",
}

MAX_REFERENCE_CHARS = 2500  # 저사양 PC의 짧은 문맥 길이에 맞춘 참고자료 총량


@dataclass
class Result:
    text: str
    hints: list[Issue] = field(default_factory=list)      # 사람이 판단할 교정 안내
    warnings: list[str] = field(default_factory=list)     # 사실 변경 의심, 결재권자 기준 미달


# ---------------------------------------------------------------- 사실 보존 검사

# 날짜·시각은 통째로 비교해야 '3월 4일'이 '3, 4' 같은 조각으로 흩어지지 않는다.
_FACT = re.compile(r"\d{4}\. \d{1,2}\. \d{1,2}\.|\d{2}:\d{2}|\d[\d,]*")


def _facts(text: str) -> dict[str, str]:
    """정규화한 숫자 표현 → 보여 줄 표기."""
    # 표기 규칙 차이(2026년 10월 → 2026. 10.)로 생기는 오탐을 없애려 먼저 정규화한다.
    norm = apply_fixes(text, check(text, official=False))
    out = {}
    for tok in _FACT.findall(norm):
        tok = tok.rstrip(",")
        key = tok.replace(",", "").lstrip("0") or "0"
        out.setdefault(key, tok)
    return out


def fact_warnings(source: str, output: str) -> list[str]:
    src, out = _facts(source), _facts(output)
    warnings = []
    # '2026'(연도)이 '2026. 3. 4.' 안에 들어 있으면 빠진 것이 아니다.
    if missing := [src[k] for k in src if k not in out and not any(o.startswith(k + ".") for o in out)]:
        warnings.append(f"원문의 숫자가 빠졌습니다: {', '.join(missing)}")
    if added := [out[k] for k in out if k not in src]:
        warnings.append(f"원문에 없던 숫자가 생겼습니다(사실인지 확인하세요): {', '.join(added)}")
    return warnings


def _allowed(key: str, src: dict[str, str]) -> bool:
    """원문에 있는 숫자인지. '2026'(연도)이나 '10'(월)이 원문 날짜 '2026. 10. 12.' 안에 있어도 있는 것으로 본다."""
    if key in src:
        return True
    if re.fullmatch(r"20\d{2}", key) and int(key) - _dt.date.today().year in (0, 1):
        return True  # 올해·내년 연도만 쓴 것('2027년 계획')은 지어낸 사실로 보지 않는다(경고는 남음)
    return any(key in re.findall(r"\d+", s) for s in src if "." in s or ":" in s)


def blank_new_numbers(text: str, source: str) -> tuple[str, list[str]]:
    """AI가 지어낸 숫자(원문에 없는 날짜·금액·인원)를 '○○'으로 바꾼다. (바꾼 글, 바꾼 숫자들)"""
    src = _facts(source)
    removed: list[str] = []

    def repl(m: re.Match) -> str:
        tok = m.group(0).rstrip(",")
        key = tok.replace(",", "").lstrip("0") or "0"
        if _allowed(key, src):
            return m.group(0)
        removed.append(tok)
        return "○○" + m.group(0)[len(tok):]
    out = _FACT.sub(repl, text)
    # '○○(월)'처럼 날짜가 지워지고 남은 요일도 뗀다.
    out = re.sub(r"○○\s?\([월화수목금토일]\)", "○○", out)
    # 금액 표기 규칙이 붙인 한글 읽기('(금오천만원)')에도 지운 숫자가 남아 있으므로 뗀다.
    out = re.sub(r"○○원\s?\(금[가-힣]+원\)", "○○원", out)
    return out, removed


_DAYS = "월화수목금토일"
_DATED = re.compile(r"(?:(\d{4})\. )?(\d{1,2})\. (\d{1,2})\.\s?\(([월화수목금토일])\)")


def fix_weekdays(text: str, default_year: int | None = None) -> tuple[str, list[str]]:
    """'2026. 10. 12.(화)'처럼 틀린 요일을 달력에 맞게 고친다. 연도가 없으면 앞에 나온 연도를 쓴다."""
    year = default_year or _dt.date.today().year
    fixed: list[str] = []
    out, last = [], 0
    for m in _DATED.finditer(text):
        if m.group(1):
            year = int(m.group(1))
        try:
            day = _DAYS[_dt.date(year, int(m.group(2)), int(m.group(3))).weekday()]
        except ValueError:
            continue
        if day != m.group(4):
            start = m.start(4)
            out.append(text[last:start] + day)
            last = m.end(4)
            fixed.append(f"{m.group(2)}. {m.group(3)}.({m.group(4)}→{day})")
    out.append(text[last:])
    return "".join(out), fixed


def _year_in(text: str) -> int | None:
    m = re.search(r"(20\d{2})\s*(?:년|\.)", text)
    return int(m.group(1)) if m else None


class _Guard:
    """AI가 쓴 글마다 지어낸 숫자를 지우고 요일을 고치며, 무엇을 고쳤는지 모은다."""

    def __init__(self, source: str):
        self.source, self.year = source, _year_in(source)
        self.blanked: list[str] = []
        self.weekdays: list[str] = []

    def __call__(self, t: str) -> str:
        t = autofix(t, official=False)[0]
        t, days = fix_weekdays(t, self.year)
        t, gone = blank_new_numbers(t, self.source)
        self.weekdays += days
        self.blanked += gone
        return t

    def warnings(self) -> list[str]:
        out = []
        if self.blanked:
            out.append("요청·참고 문서에 없던 숫자를 ○○으로 비웠습니다(직접 채우세요): "
                       + ", ".join(dict.fromkeys(self.blanked)))
        if self.weekdays:
            out.append("틀린 요일을 달력에 맞게 고쳤습니다: " + ", ".join(self.weekdays))
        return out


# ---------------------------------------------------------------- 작업

def warm_up_text() -> str:
    """보고서 초안의 고정 지침(시스템 메시지 앞부분). 모델을 불러올 때 미리 읽혀 두면 첫 초안이 빨라진다."""
    return report_draft.SYSTEM


def _messages(user: str, profile: Profile | None,
              guide: tuple[str, ...] = ("principles",), learned: str = "") -> list[dict]:
    system = SYSTEM + "\n\n" + prompt_guide(guide)
    if learned:
        system += f"\n\n{learned}"
    if profile:
        system += f"\n\n{profile.to_prompt()}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _with_knowledge(request: str, references: list[tuple[str, str]] | None, kb,
                    low_spec: bool = False) -> tuple[list, str]:
    """사용자가 고른 참고 문서에 지식 DB에서 찾은 관련 문단과 배운 문서 습관을 더한다."""
    refs = list(references or [])
    if kb is None:
        return refs, ""
    refs += [(f"학습한 문서: {name}", text) for name, text in kb.search(request, k=2 if low_spec else 3)]
    return refs, kb.style_hints()


def _reference_block(references: list[tuple[str, str]], low_spec: bool = False,
                     total: int = MAX_REFERENCE_CHARS) -> str:
    """참고 문서를 프롬프트에 넣을 만큼 잘라 붙인다. 저사양 PC는 AI가 읽는 데도 시간이 걸려 절반만 넣는다."""
    if not references:
        return ""
    budget = (total // 2 if low_spec else total) // len(references)
    return "\n\n[참고 문서]\n" + "\n\n".join(f"<{name}>\n{body[:budget]}" for name, body in references)


def _finish(source: str, output: str, profile: Profile | None, official: bool,
            facts: str | None = None) -> Result:
    """facts: 사실 검사 대상(기본은 결과 전체). 서식 번호를 빼고 비교할 때 쓴다."""
    fixed, hints = autofix(output, official=official)
    warnings = fact_warnings(source, fixed if facts is None else facts)
    if facts is not None:
        # 초안은 원문 일부만 쓰므로 '빠진 숫자'는 문제가 아니다. 새로 생긴 숫자만 본다.
        warnings = [w for w in warnings if not w.startswith("원문의 숫자가 빠졌습니다")]
    if profile:
        warnings += [f"[{profile.name}] {p}" for p in profile.check(fixed)]
    return Result(fixed, hints, warnings)


def adjust_tone(backend: Backend, text: str, tone: str,
                profile: Profile | None = None) -> Result:
    if tone not in TONES:
        raise ValueError(f"알 수 없는 톤입니다: {tone} (가능: {', '.join(TONES)})")
    prompt = (f"다음 글의 문체를 바꾸세요. {TONES[tone]}\n"
              "숫자·날짜·이름은 그대로 두고, 바꾼 글만 출력하세요.\n\n"
              f"[원문]\n{text}")
    out = clean_output(backend.chat(_messages(prompt, profile), temperature=0.3))
    return _finish(text, out, profile, official=False)


def ai_proofread(backend: Backend, text: str, official: bool = True) -> Result:
    prompt = ("다음 글의 맞춤법, 띄어쓰기, 어색한 문장만 바로잡으세요. "
              "내용·구성·문체는 바꾸지 말고, 고친 글만 출력하세요.\n\n"
              f"[원문]\n{text}")
    out = clean_output(backend.chat(_messages(prompt, None), temperature=0.1))
    return _finish(text, out, None, official=official)


def draft(backend: Backend, request: str, profile: Profile | None = None,
          references: list[tuple[str, str]] | None = None,
          tone: str = "보고서", kb=None) -> tuple[Gianmun, Result]:
    """요청과 참고 문서로 기안문 초안을 만든다. references는 (이름, 내용) 목록, kb는 지식 DB."""
    low = getattr(backend, "low_spec", False)
    references, learned = _with_knowledge(request, references, kb, low)
    prompt = (
        f"다음 요청에 맞는 기안문 내용을 JSON으로 작성하세요.\n[요청]\n{request}{_reference_block(references, low)}\n\n"
        "작성 방법:\n"
        "- title: 한 가지 안건만 담고 본문 전체를 포괄하는 짧은 제목\n"
        "- recipient: 수신자(내부 보고면 '내부결재')\n"
        "- related: 관련 근거 문서. '부서-번호(날짜)「문서 명칭」' 형식(참고 문서에 있는 것만, 없으면 빈 목록)\n"
        "- items: 본문 항목. text는 한 문장, sub는 세부 내용 목록\n"
        "- attachments: 붙임 파일 이름(없으면 빈 목록)\n"
        f"- 문체: {TONES.get(tone, TONES['보고서'])}\n"
        "- 항목 번호(1., 가.)와 '끝.'은 쓰지 마세요. 서식은 프로그램이 붙입니다.\n"
        "- 참고 문서에 없는 숫자는 쓰지 말고 '○○'으로 비워 두세요."
    )
    out = backend.chat(_messages(prompt, profile, ("principles", "structure", "words"), learned),
                       json_schema=SCHEMA, max_tokens=1200 if low else 1500, temperature=0.4)
    doc = Gianmun.from_dict(parse_json(out))
    source = request + "\n" + "\n".join(body for _, body in references)
    guard = _Guard(source)
    doc.map_text(guard)

    result = _finish(source, doc.render(), profile, official=True, facts=doc.content())
    result.warnings[:0] = guard.warnings()
    return doc, result


REPORT_REFERENCE_CHARS = 1200  # 보고서 초안의 참고자료 총량(저사양은 절반)


def draft_report(backend: Backend, request: str, profile: Profile | None = None,
                 references: list[tuple[str, str]] | None = None, kb=None,
                 on_partial=None) -> tuple[Report, Result]:
    """붙임용 보고서(표지 + Ⅰ·Ⅱ·Ⅲ 장) 초안.

    표지·장·절·표는 보고서 종류별 틀로 프로그램이 만들고, AI는 절마다 ○ 항목 몇 줄만 쓴다.
    on_partial(미리보기 글)을 주면 AI가 한 줄 쓸 때마다 그때까지의 보고서를 보여 준다."""
    low = getattr(backend, "low_spec", False)
    per_sub = 2 if low else 3
    references, _ = _with_knowledge(request, references, kb, low)
    rep, _template = report_draft.skeleton(request)
    prompt = report_draft.user_prompt(
        request, rep, per_sub, _reference_block(references, low, REPORT_REFERENCE_CHARS))
    system = report_draft.SYSTEM + (f"\n\n{profile.to_prompt()}" if profile else "")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]

    lines_seen = [0]

    def partial(text: str) -> None:
        n = text.count("\n")
        if n != lines_seen[0]:
            lines_seen[0] = n
            on_partial(report_draft.fill(rep, text, per_sub, finished=False).to_text())

    if on_partial is not None:
        backend.on_text = partial
    try:
        out = backend.chat(messages, max_tokens=(per_sub + 1) * 5 * 30, temperature=0.3)
    finally:
        if on_partial is not None:
            backend.on_text = None
    report_draft.fill(rep, clean_output(out), per_sub)
    rep.map_text(lambda t: autofix(t, official=False)[0])

    source = request + "\n" + "\n".join(body for _, body in references)
    guard = _Guard(source)
    for s in rep.sections:
        for sub in s.subs:
            sub.bullets = [guard(b) for b in sub.bullets]  # autofix를 한 번 더 해도 결과는 같다
    result = _finish(source, rep.to_text(), profile, official=False, facts=rep.content())
    result.warnings[:0] = guard.warnings()
    if not any(sub.bullets for s in rep.sections for sub in s.subs):
        result.warnings.insert(0, "AI가 내용을 쓰지 못했습니다. 요청을 조금 더 구체적으로 써 주세요.")
    return rep, result
