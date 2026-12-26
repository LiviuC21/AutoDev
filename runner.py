"""runner.py — rulare comenzi în terminal, verificare fișiere, venv și instalare dependențe."""
from __future__ import annotations

import json
import os
import re
import shutil
import shlex
import signal
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional, Sequence
from urllib.parse import unquote, urlparse

from config import GRADLE_BUILD_TIMEOUT, IGNORED_DIRS, RUN_TIMEOUT, Cancelled, safe_join
from config import ANDROID_TEMPLATE_DIR, ANDROID_STUDIO_CMD, is_native_android
from python_android import is_python_android, package_python_android, validate_convention

Emit = Callable[[str], None]

IMPORT_CHECK_CODE = r"""
import importlib.util, sys
path, project = sys.argv[1], sys.argv[2]
sys.path.insert(0, project)
spec = importlib.util.spec_from_file_location("autodev_check_module", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print("import OK")
"""


@dataclass
class RunResult:
    ok: bool
    summary: str
    output: str = ""
    template_failure: bool = False

    def as_log(self, limit: int = 5000) -> str:
        out = self.output[-limit:] if len(self.output) > limit else self.output
        status = "OK" if self.ok else "EȘEC"
        return f"[{status}] {self.summary}\n{out}".strip()


# --------------------------------------------------------------------------- #
# Procese
# --------------------------------------------------------------------------- #
def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()


def stream_command(
    cmd: Sequence[str],
    cwd: str | Path,
    emit: Emit,
    timeout: Optional[float] = None,
    cancel: Optional[threading.Event] = None,
    env: Optional[dict[str, str]] = None,
    secrets: Sequence[str] = (),
) -> tuple[int, str, bool]:
    """Rulează o comandă și trimite output-ul linie cu linie prin `emit`.

    Returnează (returncode, output_complet, a_depășit_timeout). Secretele sunt mascate.
    """

    def mask(text: str) -> str:
        for secret in secrets:
            if secret:
                text = text.replace(secret, "***")
        return text

    emit("$ " + mask(" ".join(shlex.quote(part) for part in cmd)))
    full_env = os.environ.copy()
    full_env.update(env or {})
    full_env.setdefault("PYTHONUNBUFFERED", "1")
    try:
        proc = subprocess.Popen(
            list(cmd), cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, bufsize=1, env=full_env,
            errors="replace", start_new_session=True,
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        message = f"Nu pot porni comanda '{cmd[0]}': {exc}"
        emit(message)
        return 127, message, False

    lines: list[str] = []

    def reader() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = mask(raw.rstrip("\n"))
            lines.append(line)
            emit(line)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    started = time.monotonic()
    timed_out = False
    while proc.poll() is None:
        if cancel is not None and cancel.is_set():
            _kill(proc)
            thread.join(timeout=2)
            raise Cancelled()
        if timeout and time.monotonic() - started > timeout:
            timed_out = True
            _kill(proc)
            break
        time.sleep(0.05)
    thread.join(timeout=3)
    return proc.returncode if proc.returncode is not None else -1, "\n".join(lines), timed_out


# --------------------------------------------------------------------------- #
# Mediu virtual + dependențe (Arch/CachyOS blochează pip global — PEP 668)
# --------------------------------------------------------------------------- #
def venv_python(project_dir: str | Path) -> str:
    candidate = Path(project_dir) / ".venv" / "bin" / "python"
    return str(candidate) if candidate.exists() else sys.executable


def ensure_venv(project_dir: str | Path, emit: Emit, cancel: Optional[threading.Event]) -> bool:
    if (Path(project_dir) / ".venv" / "bin" / "python").exists():
        return True
    emit("Creez mediul virtual .venv al proiectului…")
    rc, _, _ = stream_command([sys.executable, "-m", "venv", ".venv"], project_dir, emit, 300, cancel)
    return rc == 0


def install_requirements(project_dir: str | Path, emit: Emit, cancel: Optional[threading.Event]) -> RunResult:
    if not (Path(project_dir) / "requirements.txt").exists():
        return RunResult(True, "Nu există requirements.txt.")
    if not ensure_venv(project_dir, emit, cancel):
        return RunResult(False, "Nu am putut crea .venv.")
    rc, out, timed_out = stream_command(
        [venv_python(project_dir), "-m", "pip", "install", "-r", "requirements.txt"],
        project_dir, emit, 900, cancel,
    )
    if timed_out:
        return RunResult(False, "pip install a depășit 15 minute.", out)
    if rc != 0:
        return RunResult(False, f"pip install a eșuat (cod {rc}).", out)
    return RunResult(True, "Dependențele din requirements.txt au fost instalate în .venv.", out)


# --------------------------------------------------------------------------- #
# Rulare / verificare
# --------------------------------------------------------------------------- #
def run_python_file(
    project_dir: str | Path, rel: str, emit: Emit,
    cancel: Optional[threading.Event], timeout: int = RUN_TIMEOUT,
) -> RunResult:
    emit(f"▶ Execut {rel} (timeout {timeout}s)")
    rc, out, timed_out = stream_command([venv_python(project_dir), rel], project_dir, emit, timeout, cancel)
    has_traceback = "Traceback (most recent call last)" in out
    if timed_out:
        if has_traceback:
            return RunResult(False, "Excepție apărută înainte de timeout.", out)
        return RunResult(
            True, f"Încă rulează după {timeout}s (GUI/server) fără erori → considerat funcțional; procesul a fost oprit.", out)
    if rc == 0:
        return RunResult(True, "Rulat cu succes (cod de ieșire 0).", out)
    if "EOFError" in out and "input" in out:
        return RunResult(True, "Programul cere input interactiv (stdin gol în test) → considerat funcțional.", out)
    return RunResult(False, f"Execuția a eșuat (cod de ieșire {rc}).", out)


def _check_import(project_dir: str | Path, rel: str, emit: Emit, cancel: Optional[threading.Event]) -> RunResult:
    path = safe_join(project_dir, rel)
    emit(f"▶ Verific importul modulului {rel}")
    rc, out, timed_out = stream_command(
        [venv_python(project_dir), "-c", IMPORT_CHECK_CODE, str(path), str(Path(project_dir).resolve())],
        project_dir, emit, 30, cancel,
    )
    if timed_out and "Traceback" not in out:
        return RunResult(
            False,
            "Importul execută cod de lungă durată la nivel de modul (nu se termină în 30s). "
            "Mută codul de pornire sub `if __name__ == '__main__':`.",
            out,
        )
    if "EOFError" in out:
        return RunResult(
            False,
            "Modulul cere input() la import (stdin gol în test). "
            "Mută citirea interactivă sub `if __name__ == '__main__':`.",
            out,
        )
    if rc == 0:
        return RunResult(True, "Import reușit.", out)
    return RunResult(False, "Importul modulului a eșuat.", out)


def _validate_python(project_dir: str | Path, rel: str, entry_file: str,
                     emit: Emit, cancel: Optional[threading.Event]) -> RunResult:
    path = safe_join(project_dir, rel)
    source = path.read_text(encoding="utf-8", errors="replace")
    try:
        compile(source, str(path), "exec")
    except SyntaxError as exc:
        message = f"SyntaxError în {rel}, linia {exc.lineno}: {exc.msg}\n{(exc.text or '').rstrip()}"
        emit(message)
        return RunResult(False, "Eroare de sintaxă.", message)
    emit(f"✔ Sintaxă validă: {rel}")
    is_entry = rel.replace("\\", "/") == (entry_file or "")
    has_main_guard = re.search(r"if\s+__name__\s*==\s*['\"]__main__['\"]", source) is not None
    if is_entry or has_main_guard:
        return run_python_file(project_dir, rel, emit, cancel)
    return _check_import(project_dir, rel, emit, cancel)

CPP_SOURCE_EXTS = {".cpp", ".cc", ".cxx"}
CPP_HEADER_EXTS = {".h", ".hpp"}
CPP_FLAGS = ["-std=c++17", "-Wall", "-Wextra", "-Werror=return-type"]
_CRASH_MARKERS = ("Segmentation fault", "SIGSEGV", "SIGABRT", "Aborted", "core dumped")


def _collect_cpp_sources(project_dir: str | Path) -> list[str]:
    """Toate sursele C++ din proiect (căi relative POSIX), fără directoarele ignorate."""
    base = Path(project_dir)
    sources: list[str] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
        for name in sorted(files):
            if Path(name).suffix.lower() in CPP_SOURCE_EXTS:
                sources.append(Path(root, name).relative_to(base).as_posix())
    return sources


def _validate_cpp(project_dir: str | Path, rel: str, emit: Emit,
                  cancel: Optional[threading.Event]) -> RunResult:
    if not shutil.which("g++"):
        emit("⚠ g++ nu este instalat — sar peste verificarea de sintaxă C++.")
        return RunResult(True, "Salvat (g++ lipsește).")
    suffix = Path(rel).suffix.lower()
    if suffix in CPP_HEADER_EXTS:
        emit(f"▶ Verific sintaxa C++ (header): {rel}")
        rc, out, timed_out = stream_command(
            ["g++", "-fsyntax-only", *CPP_FLAGS, rel], project_dir, emit, 90, cancel
        )
        if timed_out:
            return RunResult(False, "Verificarea header-ului C++ a depășit timpul.", out)
        if rc == 0:
            return RunResult(True, "Sintaxă C++ validă (header).", out)
        return RunResult(False, "Eroare de compilare C++.", out)

    sources = _collect_cpp_sources(project_dir) or [rel]
    build_dir = Path(project_dir) / ".build_cpp"
    build_dir.mkdir(exist_ok=True)
    exe_name = "autodev_probe.exe" if os.name == "nt" else "autodev_probe"
    exe_rel = f".build_cpp/{exe_name}"
    emit(f"▶ Compilez și leg C++ ({len(sources)} fișiere) → {exe_rel}")
    rc, out, timed_out = stream_command(
        ["g++", *CPP_FLAGS, *sources, "-o", exe_rel], project_dir, emit, 90, cancel
    )
    if timed_out:
        return RunResult(False, "Compilarea C++ a depășit timpul (90s).", out)
    if rc != 0:
        return RunResult(False, "Eroare de compilare/legare C++.", out)
    if not (Path(project_dir) / exe_rel).is_file():
        return RunResult(False, "Compilarea C++ nu a produs executabilul de probă.", out)

    emit(f"▶ Rulez executabilul de probă (timeout {RUN_TIMEOUT}s)")
    rc, out, timed_out = stream_command(
        [str(Path(project_dir) / exe_rel)], project_dir, emit, RUN_TIMEOUT, cancel
    )
    if timed_out:
        return RunResult(
            True, f"Încă rulează după {RUN_TIMEOUT}s (GUI/server) fără crash → considerat funcțional; procesul a fost oprit.", out)
    if rc < 0 or any(marker in out for marker in _CRASH_MARKERS):
        return RunResult(False, f"Programul C++ a crăpat la rulare (cod {rc}).", out)
    if rc == 0:
        return RunResult(True, "Compilare și rulare C++ reușite.", out)
    return RunResult(False, f"Programul C++ a ieșit cu codul {rc} la rulare.", out)


def _java_fqcn(source: str, rel: str) -> str:
    """Numele complet al clasei principale: pachet declarat + clasă publică (sau numele fișierului)."""
    pkg_match = re.search(r"^\s*package\s+([\w.]+)\s*;", source, re.M)
    class_match = re.search(r"public\s+(?:final\s+)?class\s+(\w+)", source)
    cls = class_match.group(1) if class_match else Path(rel).stem
    return f"{pkg_match.group(1)}.{cls}" if pkg_match else cls


def _validate_java(project_dir: str | Path, rel: str, emit: Emit,
                   cancel: Optional[threading.Event]) -> RunResult:
    if not shutil.which("javac"):
        emit("⚠ javac (JDK) nu este instalat — sar peste verificarea Java.")
        return RunResult(True, "Salvat (javac lipsește).")
    out_dir = Path(project_dir) / ".build_java"
    out_dir.mkdir(exist_ok=True)
    emit(f"▶ Compilez Java: {rel}")
    rc, out, timed_out = stream_command(
        ["javac", "-encoding", "UTF-8", "-d", str(out_dir), "-sourcepath", ".", rel],
        project_dir, emit, 90, cancel,
    )
    if timed_out:
        return RunResult(False, "Compilarea Java a depășit timpul (90s).", out)
    if rc != 0:
        return RunResult(False, "Eroare de compilare Java.", out)

    source = safe_join(project_dir, rel).read_text(encoding="utf-8", errors="replace")
    if "static void main" not in source:
        return RunResult(True, "Compilare Java reușită.", out)
    fqcn = _java_fqcn(source, rel)
    if not shutil.which("java"):
        return RunResult(True, "Compilare Java reușită (java lipsește pentru rulare).", out)
    emit(f"▶ Rulez clasa principală {fqcn} (timeout {RUN_TIMEOUT}s)")
    rc, out, timed_out = stream_command(
        ["java", "-cp", str(out_dir), fqcn], project_dir, emit, RUN_TIMEOUT, cancel
    )
    if timed_out:
        return RunResult(
            True, f"Încă rulează după {RUN_TIMEOUT}s (GUI/server) fără erori → considerat funcțional; procesul a fost oprit.", out)
    if "NoSuchElementException" in out or "EOFError" in out:
        return RunResult(True, "Programul cere input interactiv (stdin gol în test) → considerat funcțional.", out)
    if rc == 0:
        return RunResult(True, "Compilare și rulare Java reușite.", out)
    return RunResult(False, f"Programul Java a eșuat la rulare (cod {rc}).", out)


_JS_MODULE_RE = re.compile(r"^\s*(?:import|export)\s+", re.M)


def _validate_js(project_dir: str | Path, rel: str, emit: Emit,
                 cancel: Optional[threading.Event]) -> RunResult:
    if not shutil.which("node"):
        emit(f"✔ Salvat: {rel} (node nu este instalat pentru verificare JS)")
        return RunResult(True, "Salvat (fără verificare node).")
    source = safe_join(project_dir, rel).read_text(encoding="utf-8", errors="replace")
    is_module = _JS_MODULE_RE.search(source) is not None
    emit(f"▶ Verific sintaxa JS{' (modul ES)' if is_module else ''}: {rel}")
    if not is_module:
        rc, out, _ = stream_command(["node", "--check", rel], project_dir, emit, 15, cancel)
    else:
        # node --check tratează .js ca CommonJS; verificăm ca modul printr-o copie .mjs temporară.
        tmp_path = Path(project_dir) / ".build_js_check.mjs"
        try:
            tmp_path.write_text(source, encoding="utf-8")
            rc, out, _ = stream_command(["node", "--check", tmp_path.name], project_dir, emit, 15, cancel)
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass
    if rc == 0:
        return RunResult(True, "Sintaxă JavaScript validă.", out)
    return RunResult(False, "Eroare de sintaxă JavaScript.", out)


# --------------------------------------------------------------------------- #
# Web: consistență DOM + verificare headless în browser
# --------------------------------------------------------------------------- #
class _HtmlAssetParser(HTMLParser):
    """Colectează id-urile elementelor și resursele locale referite dintr-un HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.assets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if attr_map.get("id"):
            self.ids.add(attr_map["id"])
        if tag == "script" and attr_map.get("src"):
            self.assets.append(attr_map["src"])
        elif tag == "link" and attr_map.get("href"):
            self.assets.append(attr_map["href"])
        elif tag == "img" and attr_map.get("src"):
            self.assets.append(attr_map["src"])


_GET_BY_ID_RE = re.compile(r"""getElementById\(\s*['"]([^'"]+)['"]\s*\)""")


def _check_web_dom_consistency(project_dir: str | Path, emit: Emit) -> RunResult:
    """Verifică resursele locale referite din HTML și id-urile căutate din JS."""
    base = Path(project_dir)
    html_files: list[Path] = []
    js_files: list[Path] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
        for name in sorted(files):
            suffix = Path(name).suffix.lower()
            if suffix in {".html", ".htm"}:
                html_files.append(Path(root, name))
            elif suffix == ".js":
                js_files.append(Path(root, name))
    if not html_files:
        return RunResult(True, "Niciun fișier HTML — sar peste verificarea DOM.")

    errors: list[str] = []
    all_ids: set[str] = set()
    for html_path in html_files:
        parser = _HtmlAssetParser()
        try:
            parser.feed(html_path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:  # noqa: BLE001 — parserul nu trebuie să oprească verificarea
            errors.append(f"{html_path.relative_to(base).as_posix()}: HTML neparsabil ({exc})")
            continue
        all_ids |= parser.ids
        rel_html = html_path.relative_to(base).as_posix()
        for asset in parser.assets:
            asset = asset.strip()
            if not asset or asset.startswith(("#", "//")):
                continue
            parsed = urlparse(asset)
            if parsed.scheme in {"http", "https", "data", "blob", "mailto", "tel"}:
                continue
            asset_path = unquote(parsed.path)
            if not asset_path:
                continue
            target = (base / asset_path.lstrip("/")) if asset_path.startswith("/") else (html_path.parent / asset_path)
            if not target.resolve().is_file():
                errors.append(f"Asset lipsă: {asset} (referit din {rel_html})")

    for js_path in js_files:
        source = js_path.read_text(encoding="utf-8", errors="replace")
        rel_js = js_path.relative_to(base).as_posix()
        for element_id in _GET_BY_ID_RE.findall(source):
            if element_id not in all_ids:
                errors.append(f"getElementById('{element_id}') din {rel_js} nu are element cu acest id în HTML")

    if errors:
        message = "\n".join(errors)
        emit(f"✘ Consistență Web eșuată:\n{message}")
        return RunResult(False, "Probleme de consistență Web (asset-uri/id-uri).", message)
    emit("✔ Consistență Web OK (asset-uri și id-uri).")
    return RunResult(True, "Consistență Web OK (asset-uri și id-uri).")


def _validate_web_headless(project_dir: str | Path, emit: Emit,
                           cancel: Optional[threading.Event]) -> RunResult:
    """Deschide index.html într-un Chromium headless (Playwright) și prinde erorile JS/404."""
    base = Path(project_dir)
    if not (base / "index.html").is_file():
        return RunResult(True, "Nu există index.html — sar peste verificarea în browser.")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        emit("⚠ Playwright nu este instalat — sar peste verificarea în browser.")
        return RunResult(True, "Salvat (Playwright lipsește pentru verificare în browser).")

    class _QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — semnătura stdlib
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(base)))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    js_errors: list[str] = []
    http_errors: list[str] = []
    try:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        emit("▶ Verific aplicația Web în browser headless…")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.on("pageerror", lambda exc: js_errors.append(str(exc)))

                def _on_response(response: object) -> None:
                    status = getattr(response, "status", 0)
                    if status >= 400:
                        http_errors.append(f"{status} {getattr(response, 'url', '')}")

                page.on("response", _on_response)
                page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="networkidle", timeout=15000)
                page.wait_for_timeout(1000)
            finally:
                browser.close()
    except Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001 — infrastructura de test nu trebuie să pice aplicația
        emit(f"⚠ Verificarea în browser nu a putut rula ({exc}) — o sar.")
        return RunResult(True, "Salvat (verificarea în browser nu a putut rula).")
    finally:
        server.shutdown()
        server.server_close()

    problems = [f"Eroare JS: {e}" for e in js_errors] + [f"Răspuns HTTP: {e}" for e in http_errors]
    if problems:
        message = "\n".join(problems)
        emit(f"✘ Verificare Web în browser eșuată:\n{message}")
        return RunResult(False, "Aplicația Web are erori în browser.", message)
    emit("✔ Aplicația Web rulează în browser fără erori JS/404.")
    return RunResult(True, "Aplicația Web rulează în browser fără erori JS/404.")


def _validate_css(project_dir: str | Path, rel: str, emit: Emit) -> RunResult:
    source = safe_join(project_dir, rel).read_text(encoding="utf-8", errors="replace")
    stripped = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    if stripped.count("{") != stripped.count("}"):
        message = f"CSS cu acolade neechilibrate în {rel}: {stripped.count('{')} '{{' vs {stripped.count('}')} '}}'."
        emit(message)
        return RunResult(False, "CSS invalid (acolade neechilibrate).", message)
    emit(f"✔ CSS valid (acolade echilibrate): {rel}")
    return RunResult(True, "CSS valid (acolade echilibrate).")

def validate_file(project_type: str, project_dir: str | Path, rel: str, entry_file: str,
                  emit: Emit, cancel: Optional[threading.Event]) -> RunResult:
    """Verifică un fișier proaspăt salvat, în funcție de tipul lui."""
    path = safe_join(project_dir, rel)
    suffix = path.suffix.lower()
    if suffix == ".py":
        return _validate_python(project_dir, rel, entry_file, emit, cancel)
    if suffix in CPP_SOURCE_EXTS or suffix in CPP_HEADER_EXTS:
        return _validate_cpp(project_dir, rel, emit, cancel)
    if suffix == ".java":
        return _validate_java(project_dir, rel, emit, cancel)
    if suffix == ".js":
        result = _validate_js(project_dir, rel, emit, cancel)
        if result.ok and project_type == "Web":
            result = _check_web_dom_consistency(project_dir, emit)
            if result.ok:
                result = _validate_web_headless(project_dir, emit, cancel)
        return result
    if suffix == ".css":
        return _validate_css(project_dir, rel, emit)
    if suffix in {".html", ".htm"}:
        result = _check_web_dom_consistency(project_dir, emit)
        if result.ok:
            result = _validate_web_headless(project_dir, emit, cancel)
        return result
    if suffix == ".xml":
        try:
            ET.parse(path)
        except ET.ParseError as exc:
            message = f"XML invalid în {rel}: {exc}"
            emit(message)
            return RunResult(False, "XML prost format.", message)
        emit(f"✔ XML bine format: {rel}")
        return RunResult(True, "XML bine format.")
    if suffix == ".json":
        if is_python_android(project_type) and path.name in ("ui.json", "app.json"):
            # Doar structura acestui fișier; convenția întreagă (acțiuni în
            # main.py) se verifică la împachetare, când toate fișierele există.
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as exc:
                emit(f"JSON invalid în {rel}: {exc}")
                return RunResult(False, "JSON invalid.", str(exc))
            if not isinstance(data, dict):
                emit(f"{rel} trebuie să fie un obiect JSON {{...}}.")
                return RunResult(False, f"{rel} nu e obiect JSON.")
            if path.name == "ui.json" and not isinstance(data.get("elements"), list):
                emit('ui.json: lipsește lista "elements" cu elementele ecranului.')
                return RunResult(False, 'ui.json fără lista "elements".')
            emit(f"✔ JSON valid: {rel}")
            return RunResult(True, "JSON valid.")
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            message = f"JSON invalid în {rel}: {exc}"
            emit(message)
            return RunResult(False, "JSON invalid.", message)
        emit(f"✔ JSON valid: {rel}")
        return RunResult(True, "JSON valid.")
    if project_type == "Python" and path.name == "requirements.txt":
        return install_requirements(project_dir, emit, cancel)
    emit(f"✔ Salvat: {rel} (fără verificare automată pentru acest tip de fișier)")
    return RunResult(True, "Fișier salvat (fără verificare automată pentru acest tip).")


def check_syntax_only(project_dir: str | Path, rel: str, emit: Emit,
                      cancel: Optional[threading.Event] = None) -> RunResult:
    """Verificare DOAR de sintaxă/compilare, fără rulare — pentru scheletele cu placeholder-e (Faza 3).

    Python: compile() + import check (sigur și pentru entry: garda __main__ nu rulează la import).
    C++: g++ -fsyntax-only pe fișier. Java: javac compile-only. JS/TS: node --check.
    Kotlin și restul: fără verificator local -> OK (sărit)."""
    path = safe_join(project_dir, rel)
    suffix = path.suffix.lower()
    if suffix == ".py":
        source = path.read_text(encoding="utf-8", errors="replace")
        try:
            compile(source, str(path), "exec")
        except SyntaxError as exc:
            message = f"SyntaxError în {rel}, linia {exc.lineno}: {exc.msg}\n{(exc.text or '').rstrip()}"
            emit(message)
            return RunResult(False, "Eroare de sintaxă.", message)
        emit(f"✔ Sintaxă validă: {rel}")
        return _check_import(project_dir, rel, emit, cancel)
    if suffix in CPP_SOURCE_EXTS or suffix in CPP_HEADER_EXTS:
        if not shutil.which("g++"):
            emit("⚠ g++ nu este instalat — sar peste verificarea de sintaxă C++.")
            return RunResult(True, "Salvat (g++ lipsește).")
        emit(f"▶ Verific sintaxa C++: {rel}")
        rc, out, timed_out = stream_command(
            ["g++", "-fsyntax-only", *CPP_FLAGS, rel], project_dir, emit, 90, cancel)
        if timed_out:
            return RunResult(False, "Verificarea de sintaxă C++ a depășit timpul.", out)
        if rc == 0:
            return RunResult(True, "Sintaxă C++ validă.", out)
        return RunResult(False, "Eroare de compilare C++.", out)
    if suffix == ".java":
        if not shutil.which("javac"):
            emit("⚠ javac (JDK) nu este instalat — sar peste verificarea Java.")
            return RunResult(True, "Salvat (javac lipsește).")
        out_dir = Path(project_dir) / ".build_java"
        out_dir.mkdir(exist_ok=True)
        emit(f"▶ Compilez Java (doar sintaxă): {rel}")
        rc, out, timed_out = stream_command(
            ["javac", "-encoding", "UTF-8", "-d", str(out_dir), "-sourcepath", ".", rel],
            project_dir, emit, 90, cancel)
        if timed_out:
            return RunResult(False, "Compilarea Java a depășit timpul (90s).", out)
        if rc == 0:
            return RunResult(True, "Compilare Java reușită.", out)
        return RunResult(False, "Eroare de compilare Java.", out)
    if suffix in (".js", ".ts"):
        return _validate_js(project_dir, rel, emit, cancel)
    if suffix == ".xml":
        try:
            ET.parse(path)
        except ET.ParseError as exc:
            message = f"XML invalid în {rel}: {exc}"
            emit(message)
            return RunResult(False, "XML prost format.", message)
        emit(f"✔ XML bine format: {rel}")
        return RunResult(True, "XML bine format.")
    emit(f"✔ Salvat: {rel} (fără verificator de sintaxă pentru acest tip de fișier)")
    return RunResult(True, "Fișier salvat (fără verificator de sintaxă pentru acest tip).")


def _run_binary_probe(cmd: list[str], project_dir: str | Path, label: str, emit: Emit,
                      cancel: Optional[threading.Event], timeout: int = 6,
                      interactive_ok: bool = False) -> RunResult:
    """Rulare de probă a unui binar compilat: timeout = OK (GUI/server), crash = eșec."""
    emit(f"▶ Rulez {label} (timeout {timeout}s)")
    rc, out, timed_out = stream_command(cmd, project_dir, emit, timeout, cancel)
    if timed_out:
        return RunResult(
            True, f"Încă rulează după {timeout}s (GUI/server) fără crash → considerat funcțional; procesul a fost oprit.", out)
    if rc < 0 or any(marker in out for marker in _CRASH_MARKERS):
        return RunResult(False, f"Programul a crăpat la rulare (cod {rc}).", out)
    if interactive_ok and ("NoSuchElementException" in out or "EOFError" in out):
        return RunResult(True, "Programul cere input interactiv (stdin gol în test) → considerat funcțional.", out)
    if rc == 0:
        return RunResult(True, "Rulare reușită (cod de ieșire 0).", out)
    return RunResult(False, f"Programul a ieșit cu codul {rc} la rulare.", out)


ANDROIDX_DEP_MARKERS = (
    "androidx.", "appcompat", "material", "recyclerview", "core-ktx",
    "lifecycle", "constraintlayout", "activity-ktx", "fragment-ktx",
    "navigation", "room-runtime", "room-ktx", "work-runtime", "viewpager2",
    "datastore", "paging", "hilt", "compose",
)

ANDROID_CONFIG_FILES = (
    "gradle/libs.versions.toml", "app/build.gradle.kts", "app/build.gradle",
    "build.gradle.kts", "build.gradle",
)


def _android_source_files(base: Path) -> list[Path]:
    """Sursele Kotlin/Java ale modulului app (pentru plasele locale)."""
    out: list[Path] = []
    for root in (base / "app" / "src" / "main" / "java",
                 base / "app" / "src" / "main" / "kotlin"):
        if not root.is_dir():
            continue
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
            for name in sorted(files):
                if Path(name).suffix.lower() in (".kt", ".java"):
                    out.append(Path(dirpath, name))
    return out


def _camel_from_id(view_id: str) -> str:
    """Id de layout `full_play_pause` -> proprietate de binding `fullPlayPause`."""
    parts = view_id.split("_")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def viewbinding_problems(project_dir: str | Path) -> list[str]:
    """ViewBinding folosit fără activare / include fără id (PR #35).

    Cazul real (WizMusic, 2026-12-21, commit 3074025): MainActivity a fost
    rescris pe `ActivityMainBinding`, dar app/build.gradle.kts nu avea
    `viewBinding = true` — clasa de binding nu se genera și ~25 de
    referințe `binding.*` cădeau în cascadă la compileDebugKotlin.
    Al doilea strat: `<include>` fără `android:id` — view-urile din
    layout-ul inclus nu sunt accesibile prin binding nici după activare.
    Ambele se prind determinist, înainte de Gradle."""
    base = Path(project_dir)
    gradle_path = base / "app" / "build.gradle.kts"
    gradle_groovy = base / "app" / "build.gradle"
    if not gradle_path.is_file() and not gradle_groovy.is_file():
        return []
    gradle_rel = "app/build.gradle.kts" if gradle_path.is_file() else "app/build.gradle"
    gradle_text = (gradle_path if gradle_path.is_file() else gradle_groovy).read_text(
        encoding="utf-8", errors="replace")
    viewbinding_on = bool(re.search(
        r"viewBinding\s*(?:=\s*true|true\b)", gradle_text))

    sources: dict[str, str] = {}
    for path in _android_source_files(base):
        try:
            if path.stat().st_size > 2_000_000:
                continue
            sources[path.relative_to(base).as_posix()] = path.read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            continue
    binding_users = [
        rel for rel, text in sorted(sources.items())
        if re.search(r"\.databinding\.\w*Binding\b", text)
        or re.search(r"\b\w+Binding\.inflate\s*\(", text)
    ]
    problems: list[str] = []
    if binding_users and not viewbinding_on:
        problems.append(
            "ViewBinding folosit fără activare: "
            + ", ".join(binding_users)
            + f" folosește clase *Binding, dar {gradle_rel} nu conține "
            "buildFeatures { viewBinding = true } — clasa de binding nu "
            "se generează și toate referințele binding.* pică la "
            f"compilare. Adaugă în blocul android din {gradle_rel}: "
            "buildFeatures { viewBinding = true } (Groovy: "
            "buildFeatures { viewBinding true })."
        )
    if not binding_users:
        return problems

    # Include-uri fără id: view-urile incluse nu sunt accesibile prin
    # binding. Semnalăm doar când codul chiar accesează binding.<view>
    # pentru un id care trăiește doar într-un include fără id.
    layout_dir = base / "app" / "src" / "main" / "res" / "layout"
    if not layout_dir.is_dir():
        return problems
    layouts: dict[str, str] = {}
    for path in sorted(layout_dir.glob("*.xml")):
        try:
            layouts[path.name] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

    def layout_ids(text: str) -> set[str]:
        return set(re.findall(r'android:id\s*=\s*"@\+?id/(\w+)"', text))

    for layout_name, layout_text in sorted(layouts.items()):
        for m in re.finditer(r"<include\b([^>]*?)/?>", layout_text, re.S):
            attrs = m.group(1)
            inc = re.search(r'layout\s*=\s*"@layout/(\w+)"', attrs)
            if not inc or re.search(r'android:id\s*=\s*"@\+?id/\w+"', attrs):
                continue
            included_name = inc.group(1) + ".xml"
            included_text = layouts.get(included_name, "")
            if not included_text:
                continue
            own_ids = layout_ids(layout_text)
            hidden_ids = layout_ids(included_text) - own_ids
            accessed = []
            for rel in binding_users:
                for view_id in sorted(hidden_ids):
                    camel = _camel_from_id(view_id)
                    if re.search(rf"\bbinding\.{re.escape(camel)}\b",
                                 sources[rel]):
                        accessed.append(f"binding.{camel} ({rel})")
            if accessed:
                layout_rel = (layout_dir / layout_name).relative_to(base).as_posix()
                problems.append(
                    f"<include> fără android:id în {layout_rel} "
                    f"(include @layout/{inc.group(1)}): view-urile incluse "
                    "nu sunt accesibile prin binding, dar codul accesează "
                    + ", ".join(accessed[:4])
                    + ". Dă include-ului un android:id (ex. "
                    f"android:id=\"@+id/{inc.group(1)}_root\") și accesează "
                    f"view-urile prin binding.{_camel_from_id(inc.group(1) + '_root')}.<view>."
                )
    return problems


def android_local_config_problems(project_dir: str | Path) -> list[str]:
    """Plasă locală Android: capcane de configurare prinse înainte de Gradle.

    Cazul real (WizMusic, 2026-12-19): build-ul a picat la checkDebugAarMetadata
    pentru că gradle.properties nu avea android.useAndroidX=true, deși proiectul
    folosea appcompat/material — o rundă de build arsă pentru o linie lipsă.
    Aici o semnalăm local, cu linia exactă de adăugat, ca bucla de reparare
    să o repare fără să pornească Gradle.

    PR #35 adaugă ViewBinding folosit fără activare și include-urile fără
    id accesate prin binding (cazul WizMusic 2026-12-21)."""
    base = Path(project_dir)
    if not (base / "app" / "build.gradle.kts").is_file() and not (base / "app" / "build.gradle").is_file():
        return []
    problems: list[str] = []
    dep_text = ""
    for rel in ANDROID_CONFIG_FILES:
        f = base / rel
        if f.is_file():
            dep_text += f.read_text(encoding="utf-8", errors="replace") + "\n"
    uses_androidx = any(marker in dep_text for marker in ANDROIDX_DEP_MARKERS)
    if uses_androidx:
        props_path = base / "gradle.properties"
        props = props_path.read_text(encoding="utf-8", errors="replace") if props_path.is_file() else ""
        if not re.search(r"^\s*android\.useAndroidX\s*=\s*true\s*$", props, re.M):
            problems.append(
                "gradle.properties nu conține linia android.useAndroidX=true, deși "
                "proiectul folosește dependențe AndroidX (appcompat/material/etc.) — "
                "Gradle pică la checkDebugAarMetadata. Adaugă linia "
                "android.useAndroidX=true în gradle.properties."
            )
    problems.extend(viewbinding_problems(base))
    return problems


def detect_project_type(project_dir: str | Path) -> Optional[tuple[str, str]]:
    """Deduce tipul proiectului din structura de pe disc; None dacă e ambiguu.

    Cazul real (WizMusic, 2026-12-20): verificarea finală a rulat ca proiect
    Python pe un proiect Android („Execut MainActivity.kt" cu python3), iar
    rundele de reparație au alergat după o eroare fantomă. Structura de pe
    disc e adevărul: marcajele tari (settings.gradle + AndroidManifest etc.)
    spun tipul fără ambiguitate. Returnează (tip, dovada) sau None când
    structura nu decide (proiect gol/nou) — atunci tipul selectat guvernează.
    """
    base = Path(project_dir)
    if not base.is_dir():
        return None

    def has(*rels: str) -> bool:
        return any((base / rel).is_file() for rel in rels)

    def find(name: str, under: str = "") -> Optional[str]:
        root = base / under if under else base
        if not root.is_dir():
            return None
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and d != ".autodev")
            if name in files:
                return Path(dirpath, name).relative_to(base).as_posix()
        return None

    def any_suffix(suffixes: set[str]) -> bool:
        for dirpath, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and d != ".autodev")
            if any(Path(f).suffix.lower() in suffixes for f in files):
                return True
        return False

    def valid_json_dict(rel: str) -> bool:
        path = base / rel
        if not path.is_file():
            return False
        try:
            return isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
        except (OSError, ValueError):
            return False

    # Convenția robotului Python -> APK (alegerea «Android»): proiectul e
    # pe drumul nou chiar înainte ca main.py să fie scris (jurnalul lui
    # Liviu, 2026-12-25: requirements/app/ui/storage salvate, main.py încă
    # nu — detectarea vedea doar surse .py și oprea rularea ca «Python»).
    # Dovada tare e oricare dintre: ui.json + app.json valide, fișierul de
    # alegere al dialogului tip+design, sau șablonul generat de robot.
    if valid_json_dict("ui.json") and valid_json_dict("app.json"):
        return "Android", ("ui.json + app.json valide (convenția robotului "
                           "Python -> APK, alegerea «Android»)")
    if valid_json_dict(".autodev/python-android-choice.json"):
        return "Android", (".autodev/python-android-choice.json (alegerea "
                           "tip+design pentru drumul Python -> APK)")
    if (base / ".autodev" / "python-android").is_dir():
        return "Android", (".autodev/python-android/ (șablonul generat de "
                           "robotul Python -> APK)")
    manifest = find("AndroidManifest.xml", "app/src/main") or find("AndroidManifest.xml")
    settings_gradle = has("settings.gradle.kts", "settings.gradle")
    app_gradle = has("app/build.gradle.kts", "app/build.gradle")
    if manifest or (settings_gradle and app_gradle):
        evidence = []
        if settings_gradle:
            evidence.append("settings.gradle.kts")
        if app_gradle:
            evidence.append("app/build.gradle.kts")
        if manifest:
            evidence.append(manifest)
        # Proiect Android vechi (Kotlin/Gradle): detectat ca ruta veche
        # explicită, ca alegerea nouă «Android» să nu-l strice tăcut.
        return "Android (Kotlin vechi)", " + ".join(evidence)

    if has("CMakeLists.txt", "Makefile", "makefile") and any_suffix({".cpp", ".cc", ".cxx"}):
        return "C++", "CMakeLists.txt/Makefile + surse .cpp"
    if any_suffix({".java"}):
        return "Java", "surse .java fără marcaje Android"
    if any_suffix({".py"}):
        return "Python", "surse .py fără marcaje Android"
    if has("index.html") or any_suffix({".html", ".htm"}):
        return "Web", "index.html/pagini .html fără surse .py/.java/.cpp"
    return None


def project_type_mismatch_message(selected_type: str,
                                  project_dir: str | Path) -> Optional[str]:
    """Mesajul de oprire când tipul selectat contrazice structura de pe disc.

    Selecția utilizatorului nu e schimbată niciodată pe tăcute: la
    nepotrivire clară, rularea se oprește cu ambele tipuri numite și pasul
    de corectare, fără să atingă vreun fișier. Structură ambiguă (None)
    sau tip corect -> None (rularea continuă normal)."""
    detected = detect_project_type(project_dir)
    if detected is None:
        return None
    detected_type, evidence = detected
    selected = (selected_type or "").strip()
    if not selected or selected.lower() == detected_type.lower():
        return None
    # Aliasul vechi «Python-Android» = alegerea nouă «Android» (checkpointuri).
    if selected.lower() == "python-android" and detected_type == "Android":
        return None
    if selected.lower() == "android" and detected_type == "Android (Kotlin vechi)":
        return (
            "⛔ Proiectul de pe disc e un Android vechi, Kotlin/Gradle "
            f"({evidence}), iar alegerea «Android» înseamnă acum drumul nou "
            "Python -> APK. Opresc rularea fără să ating vreun fișier, ca "
            "proiectul vechi să nu fie stricat tăcut. Dacă vrei să continui "
            "proiectul vechi, schimbă selectorul pe «Android (Kotlin vechi)» "
            "și pornește din nou; pentru o aplicație nouă pe drumul Python, "
            "alege un folder nou cu selectorul pe «Android»."
        )
    return (
        f"⛔ Tip de proiect nepotrivit: tipul selectat e «{selected}», dar structura "
        f"proiectului de pe disc e «{detected_type}» ({evidence}). Opresc rularea fără "
        "să ating vreun fișier — verificarea pe tipul greșit ar „repara” fișiere bune. "
        f"Schimbă selectorul de tip pe «{detected_type}» și pornește din nou."
    )


def run_final_project_check(project_type: str, project_dir: str | Path, entry_file: str,
                            emit: Emit, cancel: Optional[threading.Event] = None) -> RunResult:
    """Verificarea finală cap-coadă a întregului proiect, per limbaj (Faza 3)."""
    base = Path(project_dir)
    emit(f"🏁 Rulez verificarea finală cap-coadă pentru proiect {project_type} …")
    ptype = (project_type or "").strip()

    if ptype == "Python":
        if (base / "requirements.txt").is_file():
            req_res = install_requirements(base, emit, cancel)
            if not req_res.ok:
                return req_res
        entry = entry_file or ("main.py" if (base / "main.py").is_file() else "")
        if not entry or not (base / entry).is_file():
            return RunResult(False, "Lipsește fișierul principal Python (entry_file).")
        return run_python_file(base, entry, emit, cancel, timeout=RUN_TIMEOUT)

    if ptype == "C++":
        if not shutil.which("g++"):
            return RunResult(True, "g++ lipsește; sar peste verificarea finală C++.")
        all_cpp = _collect_cpp_sources(base)
        if not all_cpp:
            return RunResult(False, "Nu există surse .cpp în proiect.")
        build_dir = base / ".build_cpp"
        build_dir.mkdir(exist_ok=True)
        exe_name = "final_app.exe" if os.name == "nt" else "final_app"
        exe_rel = f".build_cpp/{exe_name}"
        emit(f"▶ Linking final C++ ({len(all_cpp)} fișiere) → {exe_rel}")
        rc, out, timed_out = stream_command(
            ["g++", *CPP_FLAGS, *all_cpp, "-o", exe_rel], base, emit, 90, cancel)
        if timed_out:
            return RunResult(False, "Linking-ul final C++ a depășit timpul (90s).", out)
        if rc != 0:
            return RunResult(False, "Linking-ul final C++ a eșuat.", out)
        return _run_binary_probe([str(base / exe_rel)], base, exe_name, emit, cancel, timeout=6)

    if ptype == "Java":
        if not shutil.which("javac") or not shutil.which("java"):
            return RunResult(True, "JDK lipsește; sar peste verificarea finală Java.")
        java_files: list[str] = []
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
            for name in sorted(files):
                if name.endswith(".java"):
                    java_files.append(Path(root, name).relative_to(base).as_posix())
        if not java_files:
            return RunResult(False, "Nu există surse .java în proiect.")
        out_dir = base / ".build_java"
        out_dir.mkdir(exist_ok=True)
        emit(f"▶ Compilare globală Java ({len(java_files)} fișiere)")
        rc, out, timed_out = stream_command(
            ["javac", "-encoding", "UTF-8", "-d", str(out_dir), *java_files], base, emit, 90, cancel)
        if timed_out:
            return RunResult(False, "Compilarea globală Java a depășit timpul (90s).", out)
        if rc != 0:
            return RunResult(False, "Compilarea globală Java a eșuat.", out)
        entry = entry_file if entry_file and (base / entry_file).is_file() else ""
        if not entry:
            entry = "Main.java" if (base / "Main.java").is_file() else ""
        if not entry:
            for rel in java_files:
                if "static void main" in (base / rel).read_text(encoding="utf-8", errors="replace"):
                    entry = rel
                    break
        entry = entry or java_files[-1]
        src = safe_join(base, entry).read_text(encoding="utf-8", errors="replace")
        fqcn = _java_fqcn(src, entry)
        return _run_binary_probe(["java", "-cp", str(out_dir), fqcn], base, fqcn, emit, cancel,
                                 timeout=6, interactive_ok=True)

    if ptype == "Web":
        entry = entry_file or ("index.html" if (base / "index.html").is_file() else "")
        if not entry or not (base / entry).is_file():
            return RunResult(False, "Lipsește fișierul principal HTML (index.html).")
        result = _check_web_dom_consistency(base, emit)
        if not result.ok:
            return result
        return _validate_web_headless(base, emit, cancel)

    if is_python_android(ptype):
        result = package_python_android(base, emit, template_dir=ANDROID_TEMPLATE_DIR,
                                        cancel=cancel)
        return RunResult(result.ok, result.summary, result.output,
                         template_failure=result.template_failure)

    if is_native_android(ptype):
        local_problems = android_local_config_problems(base)
        if local_problems:
            detail = "\n".join(f"- {p}" for p in local_problems)
            emit(f"✘ Verificare locală Android (înainte de Gradle):\n{detail}")
            return RunResult(
                False,
                "Verificare locală Android eșuată (înainte de Gradle): "
                + "; ".join(local_problems),
                detail,
            )
        ok_b, out_b, _ = run_gradle_build(base, log=emit, cancel=cancel)
        return RunResult(ok_b, "Build Android final OK." if ok_b else "Build Android final eșuat.", out_b)

    return RunResult(True, "Verificare finală încheiată (fără verificator dedicat pentru acest tip).")

ANDROID_SPEC_REL = ".autodev/android_spec.json"


def _detect_existing_android_package(project_dir: str | Path) -> Optional[str]:
    """Citește namespace/applicationId din fișierul Gradle al modulului app, dacă există."""
    base = Path(project_dir)
    for rel in ("app/build.gradle.kts", "app/build.gradle"):
        gradle_file = base / rel
        if not gradle_file.is_file():
            continue
        text = gradle_file.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"""namespace\s*=?\s*["']([\w.]+)["']""", text)
        if match:
            return match.group(1)
        match = re.search(r"""applicationId\s*=?\s*["']([\w.]+)["']""", text)
        if match:
            return match.group(1)
    return None


def load_android_spec(project_dir: str | Path) -> dict:
    """Încarcă fișa de proiect Android (.autodev/android_spec.json); {} dacă lipsește/e invalidă."""
    spec_path = Path(project_dir) / ANDROID_SPEC_REL
    if not spec_path.is_file():
        return {}
    try:
        data = json.loads(spec_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_android_spec(project_dir: str | Path, spec: dict) -> Path:
    spec_path = Path(project_dir) / ANDROID_SPEC_REL
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return spec_path


def resolve_android_package(project_dir: str | Path, spec: Optional[dict] = None,
                            app_name: str = "") -> str:
    """Numele de pachet fix al proiectului: spec > namespace existent > com.autodev.<nume>."""
    spec = spec if spec is not None else load_android_spec(project_dir)
    for key in ("package_name", "application_id", "applicationId"):
        value = str(spec.get(key) or "").strip()
        if value:
            return value
    existing = _detect_existing_android_package(project_dir)
    if existing:
        return existing
    raw_name = app_name or Path(project_dir).name
    suffix = re.sub(r"[^A-Za-z0-9]", "", raw_name).lower() or "autodevapp"
    if suffix[0].isdigit():
        suffix = f"app_{suffix}"
    return f"com.autodev.{suffix}"


def prepare_android_project(project_dir: Path, app_name: str = "", log=None,
                            spec: Optional[dict] = None, emit: Optional[Emit] = None) -> str:
    """Pregătește proiectul Android: fixează pachetul în spec, copiază matrița dacă lipsește.

    Contract păstrat față de apelanții existenți: întoarce package_name.
    Pachetul vine din spec (sau namespace-ul existent), nu mai e recalculat din numele folderului.
    """
    emit = emit or log
    project_dir = Path(project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)
    spec = dict(spec) if spec is not None else load_android_spec(project_dir)
    package_name = resolve_android_package(project_dir, spec, app_name)
    spec["package_name"] = package_name
    spec.setdefault("application_id", package_name)
    save_android_spec(project_dir, spec)

    clean_name = re.sub(r"[^A-Za-z0-9]", "", app_name or project_dir.name) or "AutoDevApp"

    # Dacă proiectul există deja, nu îl suprascriem
    if (project_dir / "settings.gradle.kts").exists() or (project_dir / "settings.gradle").exists():
        if emit:
            emit(f"📱 Proiect Android existent detectat — păstrez structura actuală (pachet: {package_name}).")
        return package_name

    if not ANDROID_TEMPLATE_DIR.exists():
        if emit:
            emit(f"⚠ Nu găsesc matrița la {ANDROID_TEMPLATE_DIR}; continui fără ea (pachet fixat: {package_name}).")
        return package_name

    if emit:
        emit(f"📱 Creez proiectul Android '{clean_name}' ({package_name}) din matriță…")

    ignore = shutil.ignore_patterns(".gradle", "build", ".idea", ".git", "local.properties")
    shutil.copytree(ANDROID_TEMPLATE_DIR, project_dir, dirs_exist_ok=True, ignore=ignore)

    # Înlocuiește AppTemplate și com.autodev.apptemplate în fișierele text
    exts = {".kts", ".kt", ".xml", ".pro", ".gradle"}
    for f in project_dir.rglob("*"):
        if f.is_file() and f.suffix in exts:
            try:
                txt = f.read_text(encoding="utf-8")
                new_txt = txt.replace("com.autodev.apptemplate", package_name).replace("AppTemplate", clean_name)
                if new_txt != txt:
                    f.write_text(new_txt, encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                pass

    # Mută folderele de pachet (main, test, androidTest) pe calea pachetului fixat
    pkg_path_parts = package_name.split(".")
    for src_set in ("main", "test", "androidTest"):
        java_root = project_dir / "app" / "src" / src_set / "java"
        old_dir = java_root / "com" / "autodev" / "apptemplate"
        new_dir = java_root.joinpath(*pkg_path_parts)
        if old_dir.exists() and old_dir != new_dir:
            new_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_dir), str(new_dir))
            # Curăță directoarele goale rămase din vechiul pachet
            parent = old_dir.parent
            while parent != java_root and parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent

    gradlew = project_dir / "gradlew"
    if gradlew.exists():
        gradlew.chmod(0o755)

    return package_name


def open_android_studio(project_dir: Path, log=None) -> None:
    """Deschide Android Studio direct pe folderul proiectului (fără să blocheze AutoDev)."""
    try:
        subprocess.Popen(
            [ANDROID_STUDIO_CMD, str(project_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if log:
            log(f"🚀 Android Studio deschis pe: {project_dir}")
    except FileNotFoundError:
        if log:
            log("⚠ Comanda 'android-studio' nu a fost găsită în PATH.")


_KOTLIN_ERROR_RE = re.compile(r"^e:\s*(?:file://)?(.+?):(\d+):(\d+):?\s+(.+)$", re.M)
_KOTLIN_ERROR_OLD_RE = re.compile(r"^e:\s*(?:file://)?(.+?):\s*\((\d+),\s*(\d+)\):\s*(.+)$", re.M)
_GENERIC_ERROR_RE = re.compile(r"^(.+?\.(?:kt|kts|java|xml)):(\d+)(?::(\d+))?:\s*(?:error:\s*)?(.+)$", re.M)
_PATH_TOKEN_RE = re.compile(r"([\w./\\-]+\.(?:kt|kts|java|xml))$")
_ATTR_TOKEN_RE = re.compile(r"attr/(\w+)")
_RESOURCE_TOKEN_RE = re.compile(r"resource (\w+)/([\w.]+)")
_FAILED_TASK_RE = re.compile(r"Execution failed for task ':(?:app:)?(\w+)'")


def _source_values_files(base: Path) -> list[Path]:
    values_dir = base / "app" / "src" / "main" / "res" / "values"
    if not values_dir.is_dir():
        return []
    files = sorted(values_dir.glob("*.xml"))
    # Temele întâi: erorile de stil/atribut trăiesc de obicei acolo.
    files.sort(key=lambda p: (0 if p.name in ("themes.xml", "styles.xml") else 1, p.name))
    return files


def _find_resource_owner(base: Path, token: str) -> Optional[str]:
    """Caută fișierul-sursă care definește sau referă resursa numită în eroare."""
    candidates: list[Path] = []
    manifest = base / "app" / "src" / "main" / "AndroidManifest.xml"
    if manifest.is_file():
        candidates.append(manifest)
    candidates.extend(_source_values_files(base))
    res_dir = base / "app" / "src" / "main" / "res"
    if res_dir.is_dir():
        candidates.extend(p for p in sorted(res_dir.rglob("*.xml")) if p not in candidates)
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if token in text:
            return path.relative_to(base).as_posix()
    return None


def _remap_generated_error(base: Path, rel: str, message: str) -> Optional[str]:
    """Erorile pe fișiere generate (build/intermediates) se duc la sursa reală.

    values.xml fuzionat e regenerat la fiecare build: repararea lui se
    evaporă. Sursa e fișierul din res/values care folosește atributul sau
    resursa numită în mesaj.
    """
    if "/build/" not in f"/{rel}" and not rel.startswith("build/"):
        return rel
    attr = _ATTR_TOKEN_RE.search(message)
    if attr:
        owner = _find_resource_owner(base, attr.group(1))
        if owner:
            return owner
    resource = _RESOURCE_TOKEN_RE.search(message)
    if resource:
        owner = _find_resource_owner(base, resource.group(2))
        if owner:
            return owner
    values = _source_values_files(base)
    if values:
        return values[0].relative_to(base).as_posix()
    return None


def parse_gradle_errors(project_dir: str | Path, build_output: str) -> dict[str, list[str]]:
    """Extrage erorile de compilare din output-ul Gradle, grupate pe fișier (căi relative POSIX).

    Acoperă formatele reale: Kotlin nou (fără „:" după coloană) și vechi
    (paranteze), javac, AAPT2 (inclusiv erorile pe values.xml generat,
    duse la sursa din res/values), resurse negăsite și manifest merger.
    Fișierele generate din build/ nu primesc niciodată reparații.
    """
    base = Path(project_dir).resolve()
    errors: dict[str, list[str]] = {}

    def _clean_path(path_text: str) -> str:
        text = path_text.strip()
        if " " in text:
            token = _PATH_TOKEN_RE.search(text)
            if token:
                return token.group(1)
        return text

    def _rel(path_text: str) -> str:
        candidate = Path(_clean_path(path_text))
        try:
            return candidate.resolve().relative_to(base).as_posix()
        except (ValueError, OSError):
            text = _clean_path(path_text).replace("\\", "/")
            base_text = base.as_posix()
            return text[len(base_text) + 1:] if text.startswith(base_text + "/") else text

    def _add(path_text: str, line: Optional[str], col: Optional[str], message: str) -> None:
        rel = _remap_generated_error(base, _rel(path_text), message)
        if rel is None:
            return
        entry = (f"linia {line}" + (f", coloana {col}" if col else "") + ": " if line else "") + message.strip()
        bucket = errors.setdefault(rel, [])
        if entry not in bucket:
            bucket.append(entry)

    for match in _KOTLIN_ERROR_RE.finditer(build_output):
        _add(match.group(1), match.group(2), match.group(3), match.group(4))
    for match in _KOTLIN_ERROR_OLD_RE.finditer(build_output):
        _add(match.group(1), match.group(2), match.group(3), match.group(4))
    for match in _GENERIC_ERROR_RE.finditer(build_output):
        if match.group(1).startswith("e:") or "file://" in match.group(1):
            continue  # deja prins de pattern-ul Kotlin
        _add(match.group(1), match.group(2), match.group(3), match.group(4))

    # Resurse negăsite fără fișier: „error: resource style/Theme.X not found"
    for match in _RESOURCE_TOKEN_RE.finditer(build_output):
        owner = _find_resource_owner(base, match.group(2))
        if owner:
            _add(owner, None, None,
                 f"resource {match.group(1)}/{match.group(2)} not found")

    # Manifest merger: eroarea nu are format fișier:linie; ținta e manifestul.
    if "Manifest merger failed" in build_output:
        manifest_rel = "app/src/main/AndroidManifest.xml"
        if (base / manifest_rel).is_file():
            for line in build_output.splitlines():
                if "Manifest merger failed" in line or "is also present at" in line:
                    _add(manifest_rel, None, None, line.strip())
    return errors


def gradle_error_excerpt(build_output: str, max_chars: int = 2400) -> str:
    """Extrasul cu erorile reale din output, nu coada oarbă a jurnalului.

    Coada ultimelor caractere poate tăia chiar liniile „error:"; extrasul
    strânge liniile de eroare și contextul lor imediat.
    """
    lines = build_output.splitlines()
    picked: list[str] = []
    markers = ("error:", "FAILED", "What went wrong", "Execution failed",
               "Could not", "Manifest merger", "failed linking")
    for idx, line in enumerate(lines):
        if line.startswith("e: ") or any(m in line for m in markers):
            for j in (idx - 1, idx, idx + 1):
                if 0 <= j < len(lines) and lines[j] not in picked:
                    picked.append(lines[j])
    excerpt = "\n".join(picked).strip()
    if not excerpt:
        return build_output[-1200:]
    return excerpt[-max_chars:]


def gradle_fallback_file(project_dir: str | Path, build_output: str) -> str:
    """Fișierul de reparat când parserul nu atribuie nicio eroare.

    Alegerea urmează task-ul Gradle eșuat: resursele duc la tema sursă,
    manifestul la AndroidManifest.xml, dependențele/configurația la
    app/build.gradle.kts (fallback-ul istoric, acum doar unde se potrivește).
    """
    base = Path(project_dir)
    gradle_file = ("app/build.gradle.kts" if (base / "app/build.gradle.kts").is_file()
                   else "app/build.gradle")
    task_match = _FAILED_TASK_RE.search(build_output)
    task = task_match.group(1) if task_match else ""
    if any(k in task for k in ("Resources", "Resource")):
        values = _source_values_files(base)
        if values:
            return values[0].relative_to(base).as_posix()
    if "Manifest" in task or "Manifest merger failed" in build_output:
        if (base / "app/src/main/AndroidManifest.xml").is_file():
            return "app/src/main/AndroidManifest.xml"
    return gradle_file


def run_gradle_build(project_dir: Path, log=None,
                     cancel: Optional[threading.Event] = None) -> tuple[bool, str, dict[str, list[str]]]:
    """Compilează proiectul Android (assembleDebug) și returnează (ok, output, erori pe fișier)."""
    emit: Emit = log if log is not None else (lambda _msg: None)
    gradlew_name = "gradlew.bat" if os.name == "nt" else "gradlew"
    gradlew = project_dir / gradlew_name
    if gradlew.exists():
        cmd = [str(gradlew), "assembleDebug", "--no-daemon"]
    elif shutil.which("gradle"):
        cmd = ["gradle", "assembleDebug", "--no-daemon"]
    else:
        return True, "Lipsește gradlew și gradle; sar peste build.", {}
    emit("🔨 Compilez proiectul Android (assembleDebug)…")
    rc, out, timed_out = stream_command(cmd, project_dir, emit, GRADLE_BUILD_TIMEOUT, cancel)
    errors = parse_gradle_errors(project_dir, out)
    if timed_out:
        return False, (out + f"\nBuild Gradle oprit la timeout ({GRADLE_BUILD_TIMEOUT}s).")[-4000:], errors
    return rc == 0, out[-4000:], errors

def deploy_and_capture_android(project_dir: Path, package_name: str, log=None) -> tuple[bool, Optional[Path], str]:
    """Instalează APK-ul debug pe telefon prin adb, pornește aplicația și face o captură de ecran."""
    apk = project_dir / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk"
    if not apk.exists():
        return False, None, f"Nu găsesc APK-ul compilat la {apk}"

    # Verifică dacă există telefon conectat
    devs = subprocess.run(["adb", "devices"], capture_output=True, text=True)
    if "\tdevice" not in devs.stdout:
        return False, None, "Niciun telefon conectat prin adb."

    if log:
        log(f"📲 Instalez {apk.name} pe telefon…")
    inst = subprocess.run(["adb", "install", "-r", str(apk)], capture_output=True, text=True, timeout=60)
    if inst.returncode != 0:
        return False, None, f"Eroare adb install: {inst.stderr or inst.stdout}"

    if log:
        log(f"▶ Lansez {package_name} pe telefon…")
    subprocess.run(
        ["adb", "shell", "monkey", "-p", package_name, "-c", "android.intent.category.LAUNCHER", "1"],
        capture_output=True, text=True, timeout=15,
    )
    time.sleep(4)  # Așteptăm să se încarce UI-ul pe ecran

    shot = project_dir / "_last_screenshot.png"
    with open(shot, "wb") as f:
        cap = subprocess.run(["adb", "exec-out", "screencap", "-p"], stdout=f, stderr=subprocess.PIPE, timeout=15)
    if cap.returncode != 0 or shot.stat().st_size == 0:
        return False, None, "Nu am putut face captura de ecran prin adb."

    if log:
        log(f"📸 Captură salvată: {shot.name}")
    return True, shot, "OK"

# --------------------------------------------------------------------------- #
# Export .exe pentru Windows (C++, Java, Python)
# --------------------------------------------------------------------------- #
GITHUB_PYINSTALLER_WORKFLOW = """name: Build Windows EXE
on:
  push:
  workflow_dispatch:

jobs:
  build-exe:
    runs-on: windows-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - name: Install dependencies
        run: |
          python -m pip install --upgrade pip
          pip install pyinstaller
          if (Test-Path requirements.txt) { pip install -r requirements.txt }
      - name: Build EXE
        run: pyinstaller --onefile --noconsole --name "{app_name}" "{entry_file}"
      - name: Upload EXE artifact
        uses: actions/upload-artifact@v4
        with:
          name: {app_name}-windows-exe
          path: dist/{app_name}.exe
"""


def export_windows_exe(project_type: str, project_dir: str | Path, entry_file: str,
                       emit: Emit, cancel: Optional[threading.Event] = None) -> RunResult:
    """Generează (sau pregătește) executabilul .exe pentru Windows în funcție de tipul proiectului."""
    base = Path(project_dir)
    app_name = re.sub(r"[^A-Za-z0-9_-]+", "_", base.name).strip("_") or "AutoDevApp"
    dist_dir = base / "dist"
    dist_dir.mkdir(exist_ok=True)

    if project_type == "C++":
        compiler = shutil.which("x86_64-w64-mingw32-g++")
        if not compiler:
            msg = "Lipsește cross-compilatorul MinGW. Instalează-l cu: sudo pacman -S mingw-w64-gcc"
            emit(f"⚠ {msg}")
            return RunResult(False, msg)
        cpp_files = sorted(str(p.relative_to(base)) for p in base.rglob("*.cpp"))
        if not cpp_files:
            return RunResult(False, "Nu am găsit fișiere .cpp în proiect.")
        out_exe = dist_dir / f"{app_name}.exe"
        emit(f"📦 Cross-compilez C++ → {out_exe.name}…")
        cmd = [compiler, "-std=c++17", "-O2", "-static", "-static-libgcc", "-static-libstdc++",
               *cpp_files, "-o", str(out_exe)]
        rc, out, _ = stream_command(cmd, base, emit, 120, cancel)
        if rc == 0 and out_exe.is_file():
            return RunResult(True, f"Executabil Windows creat: dist/{out_exe.name}", out)
        return RunResult(False, "Cross-compilarea C++ a eșuat.", out)

    if project_type == "Java":
        if not shutil.which("javac") or not shutil.which("jar"):
            return RunResult(False, "Lipsește JDK (javac/jar). Instalează cu: sudo pacman -S jdk-openjdk")
        java_files = sorted(str(p.relative_to(base)) for p in base.rglob("*.java"))
        if not java_files:
            return RunResult(False, "Nu am găsit fișiere .java în proiect.")
        build_dir = base / ".build_java"
        build_dir.mkdir(exist_ok=True)
        rc, out, _ = stream_command(["javac", "-d", str(build_dir), *java_files], base, emit, 60, cancel)
        if rc != 0:
            return RunResult(False, "Compilarea Java a eșuat.", out)
        entry_rel = entry_file or "Main.java"
        entry_path = base / entry_rel
        entry_source = entry_path.read_text(encoding="utf-8", errors="replace") if entry_path.is_file() else ""
        main_class = _java_fqcn(entry_source, entry_rel)
        jar_path = dist_dir / f"{app_name}.jar"
        rc2, out2, _ = stream_command(
            ["jar", "cfe", str(jar_path), main_class, "-C", str(build_dir), "."], base, emit, 30, cancel
        )
        if rc2 != 0:
            return RunResult(False, "Crearea arhivei .jar a eșuat.", out2)
        bat_path = dist_dir / f"Run_{app_name}.bat"
        bat_path.write_text(f"@echo off\njava -jar \"%~dp0{jar_path.name}\"\npause\n", encoding="utf-8")
        return RunResult(True, f"Pachet Windows creat: dist/{jar_path.name} + dist/{bat_path.name}", out2)

    if project_type == "Python":
        entry = entry_file or ("main.py" if (base / "main.py").is_file() else "")
        if not entry:
            py_files = sorted(p.name for p in base.glob("*.py"))
            entry = py_files[0] if py_files else "main.py"
        wf_dir = base / ".github" / "workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)
        wf_file = wf_dir / "build-windows-exe.yml"
        wf_file.write_text(
            GITHUB_PYINSTALLER_WORKFLOW.format(app_name=app_name, entry_file=entry),
            encoding="utf-8",
        )
        emit(f"✔ Creat workflow GitHub Actions: {wf_file.relative_to(base)}")
        emit("💡 Fă push pe GitHub (cu Auto GitHub Push) și descarcă .exe-ul din tab-ul Actions → Artifacts.")
        return RunResult(True, f"Workflow Windows .exe creat (.github/workflows/build-windows-exe.yml) pentru {entry}.")

    return RunResult(False, f"Exportul .exe nu se aplică pentru proiecte de tip {project_type}.")
