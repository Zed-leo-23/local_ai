"""로컬 LLM 실행.

llama.cpp를 프로세스 안에 직접 불러 쓴다. 로컬 HTTP 서버(포트)를 열지 않으므로
'AI 프로그램에는 통신 기능이 없다'는 보안 설계를 지킬 수 있다.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Protocol

Message = dict[str, str]


class Backend(Protocol):
    def chat(self, messages: list[Message], *, json_schema: dict | None = None,
             max_tokens: int = 1024, temperature: float = 0.3) -> str: ...


_THINK = re.compile(r"<think>.*?</think>", re.S)


def clean_output(text: str) -> str:
    """추론형 모델의 <think> 블록과 코드 펜스를 걷어낸다."""
    text = _THINK.sub("", text).strip()
    m = re.fullmatch(r"```[a-zA-Z]*\n(.*)\n```", text, re.S)
    return (m.group(1) if m else text).strip()


def parse_json(text: str) -> dict:
    """모델 출력에서 JSON 객체를 꺼낸다(앞뒤 잡담이 붙거나, 길이 제한에 걸려 중간에 끊겨도 처리)."""
    text = clean_output(text)
    start = text.find("{")
    if start == -1:
        raise ValueError("AI가 문서 내용을 만들지 못했습니다. 요청을 조금 더 구체적으로 써 주세요.")
    try:
        return json.loads(text[start:])
    except json.JSONDecodeError:
        pass
    end = text.rfind("}")
    if end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass
    return json.loads(repair_truncated_json(text[start:]))


def repair_truncated_json(text: str) -> str:
    """중간에 끊긴 JSON을, 마지막으로 온전히 끝난 값까지 남기고 괄호를 닫아 되살린다."""
    stack: list[str] = []
    safe_end, safe_stack = 0, []
    in_string = escaped = False
    string_is_value = False
    last_token = ""  # 문자열 밖에서 마지막으로 본 구두점
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
                if string_is_value:
                    safe_end, safe_stack = i + 1, list(stack)
                last_token = '"'
            continue
        if ch == '"':
            in_string = True
            # 배열 안의 문자열이나 ':' 뒤의 문자열은 값, 그 밖(객체의 이름)은 값이 아니다.
            string_is_value = bool(stack) and (stack[-1] == "[" or last_token == ":")
        elif ch in "{[":
            stack.append(ch)
            last_token = ch
        elif ch in "}]":
            if stack:
                stack.pop()
            safe_end, safe_stack = i + 1, list(stack)
            last_token = ch
        elif ch in ",:":
            last_token = ch
    if safe_end == 0:
        raise ValueError("AI가 만든 문서 내용이 너무 짧게 끊겼습니다. 다시 시도해 주세요.")
    closers = "".join("}" if c == "{" else "]" for c in reversed(safe_stack))
    return text[:safe_end] + closers


class LlamaCppBackend:
    def __init__(self, model_path: str | Path, n_ctx: int | None = None,
                 n_threads: int | None = None, n_gpu_layers: int = 0):
        """n_threads를 주지 않으면 물리 코어 수만큼 쓴다(하이퍼스레딩까지 쓰면 2코어 노트북에서 오히려 느려짐)."""
        try:
            from llama_cpp import Llama
        except ImportError as e:
            raise RuntimeError(
                "llama-cpp-python이 설치되지 않았습니다: pip install -e .[llm]") from e
        model_path = Path(model_path)
        with open(model_path, "rb") as f:
            if f.read(4) != b"GGUF":
                raise ValueError(f"{model_path.name}: GGUF 모델 파일이 아닙니다(받다가 끊겼거나 다른 파일).")
        self.cpu = load_cpu_backend()
        self.progress = None  # 작성 중 글자 수를 알려 받을 함수(화면의 진행 표시용)
        self.on_text = None   # 작성 중 그때까지 쓴 글을 받을 함수(장별 미리보기용)
        self.low_spec = is_low_spec()
        threads, batch_threads = thread_counts()
        # 문맥이 길수록 메모리를 미리 많이 잡는다. 저사양 PC는 보고서 초안(1천 토큰 안팎)에 맞게 줄인다.
        n_ctx = n_ctx or (4096 if self.low_spec else 6144)
        self._llm = Llama(model_path=_engine_path(model_path), n_ctx=n_ctx,
                          n_threads=n_threads or threads, n_threads_batch=batch_threads,
                          n_gpu_layers=n_gpu_layers, verbose=False)
        # Qwen3는 답하기 전에 길게 '생각'하는데, CPU에서는 몇 분씩 걸리므로 끈다.
        self.no_think = "qwen3" in Path(model_path).name.lower()
        self.name = Path(model_path).name

    def warm_up(self, system: str) -> None:
        """자주 쓰는 지침(system)을 미리 읽혀 둔다. 엔진은 앞부분이 같은 요청이면 다시 읽지 않으므로,
        저사양 PC에서 첫 초안을 시작하기까지의 시간이 줄어든다."""
        self._llm.create_chat_completion(
            messages=[{"role": "system", "content": system}, {"role": "user", "content": "준비"}],
            max_tokens=1, temperature=0)

    def chat(self, messages, *, json_schema=None, max_tokens=1024, temperature=0.3):
        if self.no_think:
            messages = [*messages[:-1],
                        {**messages[-1], "content": messages[-1]["content"] + " /no_think"}]
        # 같은 말을 되풀이하는 것을 조금 억제한다(작은 모델에서 흔함).
        kwargs = {"repeat_penalty": 1.1}
        if json_schema is not None:
            # 문법 제약으로 작은 모델도 형식이 깨지지 않은 JSON을 내게 한다.
            kwargs["response_format"] = {"type": "json_object", "schema": json_schema}
        if self.progress is None and self.on_text is None:
            out = self._llm.create_chat_completion(
                messages=messages, max_tokens=max_tokens, temperature=temperature, **kwargs)
            return clean_output(out["choices"][0]["message"]["content"])
        # 저사양 PC에서는 몇 분 걸리므로, 조금씩 받아 가며 진행 상황을 알린다.
        parts: list[str] = []
        for chunk in self._llm.create_chat_completion(
                messages=messages, max_tokens=max_tokens, temperature=temperature, stream=True, **kwargs):
            piece = chunk["choices"][0]["delta"].get("content")
            if piece:
                parts.append(piece)
                if self.progress:
                    self.progress(sum(len(p) for p in parts))
                if self.on_text:
                    self.on_text(_THINK.sub("", "".join(parts)).lstrip())
        return clean_output("".join(parts))


_cpu_backend: str | None = None


def load_cpu_backend() -> str:
    """CPU에 맞는 AI 엔진을 고른다.

    윈도우 묶음은 AI 엔진을 CPU 세대별로 여러 벌 넣어 두고(GGML_CPU_ALL_VARIANTS), 실행할 때
    이 PC가 지원하는 가장 빠른 것을 불러온다. 그래서 AVX2가 없는 저사양·구형 CPU에서도 동작한다.
    한 벌만 들어 있는 엔진(일반 설치)이면 아무것도 하지 않는다."""
    global _cpu_backend
    if _cpu_backend is not None:
        return _cpu_backend
    import ctypes
    import llama_cpp
    from llama_cpp._ggml import libggml
    lib_dir = Path(llama_cpp.__file__).parent / "lib"
    if not list(lib_dir.glob("*ggml-cpu-*")):
        _cpu_backend = "기본"
        return _cpu_backend
    forced = os.environ.get("GONGMUN_CPU_VARIANT")  # 시험용: 특정 CPU 세대 엔진을 강제(예: sandybridge)
    search_dir = lib_dir
    if forced:
        # 그 엔진 파일 하나만 든 영문 임시 폴더를 만들어 같은 방식으로 불러온다.
        # (ggml_backend_load는 윈도우에서 경로를 ANSI로 읽어 '공문서AI' 같은 한글 경로를 못 연다.)
        import shutil
        import tempfile
        name = f"ggml-cpu-{forced}.dll" if sys.platform == "win32" else f"libggml-cpu-{forced}.so"
        search_dir = Path(tempfile.gettempdir()) / f"gongmun-cpu-{forced}"
        search_dir.mkdir(exist_ok=True)
        shutil.copy(lib_dir / name, search_dir / name)
    libggml.ggml_backend_load_all_from_path.argtypes = [ctypes.c_char_p]
    libggml.ggml_backend_load_all_from_path(str(_engine_path(search_dir)).encode("utf-8"))
    libggml.ggml_backend_dev_count.restype = ctypes.c_size_t
    if libggml.ggml_backend_dev_count() == 0:
        raise RuntimeError("이 PC의 CPU에 맞는 AI 엔진을 찾지 못했습니다.")
    _cpu_backend = _device_name(libggml, lib_dir) + (f" [{forced}]" if forced else "")
    return _cpu_backend


def _device_name(libggml, lib_dir: Path) -> str:
    """불러온 엔진의 장치 이름(상태 줄 표시용). 못 읽어도 AI 사용에는 지장이 없다."""
    import ctypes
    try:
        libggml.ggml_backend_dev_get.restype = ctypes.c_void_p
        libggml.ggml_backend_dev_get.argtypes = [ctypes.c_size_t]
        dev = libggml.ggml_backend_dev_get(0)
        # 윈도우에서는 이 함수가 ggml.dll이 아니라 ggml-base.dll에 들어 있다.
        from llama_cpp._ctypes_extensions import load_shared_library
        for lib in (libggml, load_shared_library("ggml-base", lib_dir)):
            fn = getattr(lib, "ggml_backend_dev_description", None)
            if fn is not None:
                fn.restype = ctypes.c_char_p
                fn.argtypes = [ctypes.c_void_p]
                return fn(dev).decode("utf-8", "replace").strip()
    except (OSError, AttributeError, RuntimeError):
        pass
    return "CPU"


def total_memory_gb() -> float:
    """이 PC의 메모리(GB). 알 수 없으면 0."""
    try:
        if sys.platform == "win32":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            st = MemoryStatus()
            st.dwLength = ctypes.sizeof(st)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return st.ullTotalPhys / 1024 ** 3
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024 ** 3
    except (OSError, ValueError, AttributeError):
        return 0.0


def has_avx2() -> bool:
    """CPU가 AVX2를 지원하는지. 2013년 이전·보급형 CPU(예: i5-3337U)는 지원하지 않아 AI가 몇 배 느리다."""
    try:
        if sys.platform == "win32":
            import ctypes
            return bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(40))  # PF_AVX2_INSTRUCTIONS_AVAILABLE
        with open("/proc/cpuinfo", encoding="utf-8") as f:
            return " avx2" in f.read()
    except (OSError, AttributeError):
        return True


def thread_counts() -> tuple[int, int]:
    """(글 생성용, 지침 읽기용) 스레드 수. 생성은 물리 코어 수(논리 코어의 절반)가 가장 빠르다."""
    logical = os.cpu_count() or 2
    forced = os.environ.get("GONGMUN_THREADS")  # 시험용: 저사양 PC 흉내
    if forced:
        return int(forced), int(forced)
    return max(1, logical // 2), logical


def is_low_spec() -> bool:
    """저사양 PC인지: AVX2가 없거나, 물리 코어가 2개 이하이거나, 메모리가 8GB 미만."""
    memory = total_memory_gb()
    return (not has_avx2() or thread_counts()[0] <= 2 or 0 < memory < 7.5
            or bool(os.environ.get("GONGMUN_CPU_VARIANT")))


def _engine_path(path: Path) -> str:
    """AI 엔진에 넘길 경로. 윈도우에서 경로에 한글이 있으면 영문 짧은 경로(8.3)로 바꿔
    엔진이 한글 경로를 못 여는 경우를 피한다. 짧은 경로를 못 얻으면 원래 경로를 쓴다."""
    s = str(path.resolve())
    if sys.platform != "win32" or s.isascii():
        return s
    import ctypes
    buf = ctypes.create_unicode_buffer(32768)
    n = ctypes.windll.kernel32.GetShortPathNameW(s, buf, len(buf))
    return buf.value if 0 < n < len(buf) else s


class ScriptedBackend:
    """테스트와 시연용: 미리 정한 답을 차례로 돌려준다."""

    low_spec = False

    def __init__(self, *responses: str):
        self.responses = list(responses)
        self.calls: list[list[Message]] = []

    progress = None
    on_text = None

    def chat(self, messages, *, json_schema=None, max_tokens=1024, temperature=0.3):
        self.calls.append(messages)
        out = self.responses.pop(0)
        if self.progress:
            self.progress(len(out))
        if self.on_text:
            for i in range(1, len(out) + 1):
                if out[i - 1] == "\n":
                    self.on_text(out[:i])
        return out


def find_model(explicit: str | None = None, folder: str | Path = "models") -> Path:
    """--model 인자 > GONGMUN_MODEL 환경변수 > 모델 폴더의 첫 .gguf 순으로 찾는다."""
    for cand in (explicit, os.environ.get("GONGMUN_MODEL")):
        if cand:
            p = Path(cand)
            if not p.is_file():
                raise FileNotFoundError(f"모델 파일이 없습니다: {p}")
            return p
    found = sorted(Path(folder).glob("*.gguf"), key=lambda p: p.stat().st_size)
    if not found:
        raise FileNotFoundError(
            "모델 파일(.gguf)을 찾지 못했습니다. models/ 폴더에 넣거나 --model로 지정하세요.")
    return choose_model(found, is_low_spec())


def choose_model(models: list[Path], low_spec: bool) -> Path:
    """모델이 여럿이면 PC에 맞는 것: 저사양이면 가장 작은 것(빠름), 아니면 가장 큰 것(문장이 좋음)."""
    by_size = sorted(models, key=lambda p: p.stat().st_size)
    return by_size[0] if low_spec else by_size[-1]
