"""보고서 초안의 뼈대를 규칙으로 만들고, AI에게는 절마다 짧은 ○ 항목만 쓰게 한다.

저사양 PC(AVX2 없는 2코어)에서 AI는 초당 몇 글자밖에 쓰지 못한다. 그래서 표지 제목·요약 상자·
장과 절 제목·표 틀은 보고서 종류(계획·결과·교육 행사)별 틀로 프로그램이 찍고, AI는 내용 줄만 쓴다.
AI 답은 JSON이 아닌 줄 단위 글로 받는다(문법 제약이 없어 빠르고, 쓰는 도중에도 장별로 보여 줄 수 있다).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .report import Report, Section, Sub, Table


@dataclass(frozen=True)
class Template:
    kind: str
    sections: tuple[tuple[str, tuple[str, ...]], ...]
    table_at: str          # 표를 붙일 절 제목
    table: Table


def _table(title: str, columns: list[str], rows: list[list[str]]) -> Table:
    return Table(title, columns, rows)


TEMPLATES = {
    "계획": Template(
        "계획",
        (("개요", ("추진 배경", "목적")),
         ("추진 계획", ("추진 방향", "세부 추진 내용")),
         ("행정 사항", ("협조 사항",))),
        "세부 추진 내용",
        _table("추진 일정", ["구 분", "일 정", "주요 내용", "비 고"],
               [["준 비", "○○", "○○", ""], ["시 행", "○○", "○○", ""], ["결과 정리", "○○", "○○", ""]])),
    "결과": Template(
        "결과",
        (("개요", ("추진 배경", "추진 경과")),
         ("주요 성과", ("주요 실적", "성과와 한계")),
         ("향후 계획", ("보완 사항",))),
        "주요 실적",
        _table("추진 실적", ["구 분", "계 획", "실 적", "비 고"],
               [["○○", "○○", "○○", ""], ["○○", "○○", "○○", ""], ["○○", "○○", "○○", ""]])),
    "행사": Template(
        "행사",
        (("개요", ("목적", "주요 내용")),
         ("세부 계획", ("운영 방법", "준비 사항")),
         ("행정 사항", ("협조 사항",))),
        "주요 내용",
        _table("행사 개요", ["구 분", "내 용"],
               [["일 시", "○○"], ["장 소", "○○"], ["대 상", "○○"]])),
}

_EVENT_WORDS = ("교육", "행사", "회의", "워크숍", "설명회", "간담회", "세미나", "연수")
_RESULT_WORDS = ("결과", "실적", "성과", "정리", "추진 현황")


def choose_template(request: str) -> Template:
    """제목으로 보고서 종류를 고른다. '작년 결과보고 형식으로 ~ 계획' 같은 요청은 제목(계획)을 따른다."""
    title = make_title(request)
    if any(w in title for w in _EVENT_WORDS):
        return TEMPLATES["행사"]
    if "계획" not in title and any(w in title for w in _RESULT_WORDS):
        return TEMPLATES["결과"]
    return TEMPLATES["계획"]


_ASK = re.compile(r"\s*(?:에\s*대한\s*)?(?:보고서|보고)?\s*(?:를|을)?\s*"
                  r"(?:작성|만들|써|정리해\s*줘|부탁)[^\n]*$")


def make_title(request: str) -> str:
    """요청 첫 문장에서 표지 제목을 만든다(예: '...계획 보고서 작성해 줘' → '...계획')."""
    first = re.split(r"[.\n]", request.strip(), maxsplit=1)[0].strip()
    first = _ASK.sub("", first).strip()
    first = re.sub(r"\s*(?:보고서|보고)$", "", first).strip()
    return first[:40] or "○○ 보고"


def _field(request: str, name: str) -> str:
    """요청에 '대상은 ~', '기간: ~'처럼 적힌 값. 없으면 '○○'(사람이 채움)."""
    m = re.search(name + r"\s*(?:은|는|:|으로|로)?\s*([^,\n]+?)"
                  r"(?=,|\n|(?:이고|이며|이고요)\s|\.\s*(?=[^\d\s(~])|\.?\s*$)", request)
    if not m:
        return "○○"
    value = re.sub(r"\s*(?:입니다|임|이다)$", "", m.group(1).strip())
    return value[:40] or "○○"


def skeleton(request: str) -> tuple[Report, Template]:
    """AI 없이 만드는 보고서 뼈대. 항목은 비어 있다."""
    t = choose_template(request)
    title = make_title(request)
    summary = [f"{title} 보고임.", f"기간: {_field(request, '기간')}", f"대상: {_field(request, '대상')}"]
    sections = []
    for sec_title, headings in t.sections:
        subs = []
        for h in headings:
            sub = Sub(h)
            if h == t.table_at:
                sub.table = Table(t.table.title, list(t.table.columns), [list(r) for r in t.table.rows])
            subs.append(sub)
        sections.append(Section(sec_title, subs))
    return Report(title, summary, sections), t


def headings(rep: Report) -> list[str]:
    return [sub.heading for s in rep.sections for sub in s.subs]


_ENDED = re.compile(r"(함|임|음|됨|있음|없음|것|요|다|\.|\))$")


def fill(rep: Report, text: str, per_sub: int, finished: bool = True) -> Report:
    """AI가 쓴 줄 글('# 소제목' 다음 '○ 항목')을 뼈대의 절에 채운다.
    소제목 줄을 빠뜨렸으면 차례대로 per_sub개씩 나눠 넣는다. finished가 아니면 마지막 줄은 쓰는 중이라 뺀다."""
    subs = [sub for s in rep.sections for sub in s.subs]
    for sub in subs:
        sub.bullets = []
    by_name = {sub.heading.replace(" ", ""): sub for sub in subs}
    lines = text.splitlines()
    if not finished and lines and not text.endswith("\n"):
        lines = lines[:-1]
    current, seen, loose = None, set(), []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("<"):  # 빈 줄, 추론형 모델의 <think> 표시
            continue
        if line.startswith("#"):
            name = line.lstrip("#").strip().replace(" ", "")
            current = by_name.get(name) or next(
                (sub for key, sub in by_name.items() if key in name or name in key), None)
            continue
        item = re.sub(r"^(?:[○◦•·\-*]|\d+[.)])\s*", "", line).strip()
        if len(item) < 4 or item.replace(" ", "") in seen:
            continue  # 빈 줄, 같은 말 되풀이
        seen.add(item.replace(" ", ""))
        if current is not None:
            if len(current.bullets) < per_sub + 1:
                current.bullets.append(item)
        else:
            loose.append(item)
    # 소제목 없이 쓴 줄은 빈 절에 차례로 나눠 넣는다.
    for sub in subs:
        while loose and len(sub.bullets) < per_sub:
            sub.bullets.append(loose.pop(0))
    # 길이 제한에 걸려 끊긴 마지막 항목은 뺀다.
    if finished:
        last = next((sub for sub in reversed(subs) if sub.bullets), None)
        if last and not _ENDED.search(last.bullets[-1]) and len(last.bullets) > 1:
            last.bullets.pop()
    return rep


SYSTEM = (
    "당신은 대한민국 공공기관의 보고서 작성을 돕는 보조자입니다.\n"
    "보고서의 각 소제목 아래에 들어갈 내용 줄만 씁니다.\n"
    "- 소제목 줄('# 소제목')을 그대로 쓰고, 그 아래에 '○ '로 시작하는 줄을 씁니다.\n"
    "- 한 줄은 한 문장, 40자 안팎으로 짧게 쓰고 '~함', '~임', '~할 계획임'으로 끝냅니다.\n"
    "- 요청과 참고 문서에 없는 날짜·숫자·금액·인명은 지어내지 말고 '○○'으로 씁니다.\n"
    "- 같은 내용을 되풀이하지 않고, 소제목 줄과 ○ 줄 말고는 아무것도 쓰지 않습니다.\n\n"
    "[예시]\n"
    "# 추진 배경\n"
    "○ 작년 국정감사에서 자료 제출 지연이 지적됨\n"
    "○ 부서마다 답변 자료 형식이 달라 정리에 시간이 걸림\n"
)


def user_prompt(request: str, rep: Report, per_sub: int, reference_block: str = "") -> str:
    return (f"[요청]\n{request}{reference_block}\n\n"
            f"아래 소제목마다 ○ 줄을 {per_sub}개씩 쓰세요.\n\n"
            + "\n".join(f"# {h}" for h in headings(rep)))
