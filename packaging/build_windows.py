"""설치 없이 쓰는 윈도우용 묶음(공문서AI 폴더와 ZIP)을 만든다.

GitHub Actions의 windows 러너에서 실행한다(.github/workflows/windows-zip.yml).
파이썬·tkinter·AI 엔진(llama.cpp)·HWP 읽기(python-hwpx)·PDF 읽기(pypdf)를 실행 파일 안에 넣는다.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
APP = DIST / "공문서AI"
ZIP = DIST / "GongmunAI_windows.zip"  # GitHub 릴리스는 첨부 파일 이름의 한글을 지우므로 영문으로
FULL_ZIP = DIST / "GongmunAI_windows_with_model.zip"  # 저사양용 모델까지 넣은 것: 풀기만 하면 AI까지 바로 씀


def build_exe() -> None:
    args = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
            "--name", "GongmunAI", "--collect-data", "gongmun_ai",
            "--distpath", str(DIST / "pyinstaller"), "--workpath", str(ROOT / "build")]
    for pkg in ("llama_cpp", "hwpx", "pypdf"):
        if importlib.util.find_spec(pkg) is None:
            raise SystemExit(f"{pkg}이(가) 설치되지 않았습니다.")
        args += ["--collect-all", pkg]
    args.append(str(ROOT / "packaging" / "run_gui.py"))
    subprocess.run(args, check=True)


def assemble() -> None:
    shutil.rmtree(APP, ignore_errors=True)
    shutil.move(DIST / "pyinstaller" / "GongmunAI", APP)
    (APP / "GongmunAI.exe").rename(APP / "공문서AI.exe")
    shutil.copy(ROOT / "설정.toml", APP)
    shutil.copy(ROOT / "packaging" / "AI모델_받기.bat", APP)
    shutil.copy(ROOT / "packaging" / "사용설명.txt", APP)
    for folder in ("profiles", "examples"):
        shutil.copytree(ROOT / folder, APP / folder)
    (APP / "models").mkdir()
    shutil.copy(ROOT / "models" / "README.md", APP / "models")
    (APP / "지식").mkdir()
    (APP / "문서").mkdir()
    shutil.copy(ROOT / "docs" / "공문서_작성_규칙.md", APP / "문서")
    licenses = APP / "문서" / "라이선스"
    licenses.mkdir()
    for f in (ROOT / "src" / "gongmun_ai" / "templates").glob("*.txt"):
        shutil.copy(f, licenses)


def self_test() -> None:
    """만든 실행 파일이 실제로 동작하는지 창 없이 점검한다.
    환경변수 TEST_MODELS(';'로 구분)의 모델을 한글 경로의 models 폴더에 잠시 넣고 실제 AI 초안까지 써 본다.
    이어서 AVX2가 없는 2코어 노트북(예: i5-3337U)을 흉내 내어 저사양용 모델로 한 번 더 써 본다."""
    models = [Path(m) for m in filter(None, os.environ.get("TEST_MODELS", "").split(";")) if Path(m).is_file()]
    _run_self_test(models, {}, "일반")
    if models:
        smallest = min(models, key=lambda p: p.stat().st_size)
        _run_self_test([smallest], {"GONGMUN_CPU_VARIANT": "sandybridge", "GONGMUN_THREADS": "2"},
                       "저사양 흉내(AVX2 없음·2코어)")


def _run_self_test(models: list[Path], env: dict, label: str) -> None:
    print(f"===== 자체 점검: {label} =====")
    args = [str(APP / "공문서AI.exe"), "--self-test"] + (["--ai"] if models else [])
    placed = []
    for model in models:
        placed.append(APP / "models" / model.name)
        shutil.copy(model, placed[-1])
    try:
        result = subprocess.run(args, timeout=2400, env={**os.environ, **env})
    finally:
        for p in placed:
            p.unlink(missing_ok=True)  # 모델은 ZIP에 넣지 않는다(따로 받음)
    report = APP / "selftest.txt"
    text = report.read_text(encoding="utf-8") if report.exists() else "(selftest.txt 없음)"
    print(text)
    report.unlink(missing_ok=True)
    if result.returncode != 0:
        raise SystemExit(f"자체 점검 실패: {label}")


def make_zip() -> None:
    ZIP.unlink(missing_ok=True)
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in sorted(APP.rglob("*")):
            z.write(f, f.relative_to(DIST))
    print(f"{ZIP.name}: {ZIP.stat().st_size / 1e6:.1f} MB")


def make_full_zip() -> None:
    """환경변수 BUNDLE_MODEL의 모델(저사양용 1.7B)을 models 폴더에 넣은 ZIP도 만든다.
    인터넷이 안 되는 업무 PC에 그대로 전달해 쓰는 용도. 모델은 이미 압축된 형식이라 압축하지 않고 담는다."""
    model = Path(os.environ.get("BUNDLE_MODEL", ""))
    if not model.is_file():
        return
    FULL_ZIP.unlink(missing_ok=True)
    with zipfile.ZipFile(FULL_ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in sorted(APP.rglob("*")):
            z.write(f, f.relative_to(DIST))
        z.write(model, Path(APP.name) / "models" / model.name, compress_type=zipfile.ZIP_STORED)
    print(f"{FULL_ZIP.name}: {FULL_ZIP.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    build_exe()
    assemble()
    self_test()
    make_zip()
    make_full_zip()
