"""remote_api.py — Server HTTP JSON ușor pentru telecomanda Android prin Tailscale.

PR #27: oglindire completă pentru DevToolRemote v2 — telefonul vede ce vede
laptopul (status bogat cu etapă/pas/încercare, codul scris de model live,
dialogul Gemini↔model, jurnalul) și poate comanda (proiect, tip, pornire cu
prompt, audit, chestionar de clarificare, feedback onorat în timpul rulării,
raport + APK). Endpointurile vechi (/api/status, /api/logs, /api/stop,
/api/resume, /api/feedback) rămân compatibile: câmpurile vechi își păstrează
numele și formele, cele noi se adaugă.

Serverul rămâne neautentificat pe 0.0.0.0 (accesibil practic prin Tailscale),
ca până acum; endpointurile noi măresc suprafața (pornire de rulări,
descărcare APK) — tokenul de autentificare rămâne pasul de siguranță viitor,
separat. Niciun răspuns nu conține chei sau secrete: se expun doar panourile
interfeței (jurnal, dialog, cod generat) și raportul proiectului.
"""
from __future__ import annotations

import json
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from PyQt6.QtCore import QObject, pyqtSignal

try:
    from config import PROJECT_TYPES
except Exception:  # noqa: BLE001 — API-ul trebuie să pornească și fără config
    PROJECT_TYPES = ("Python", "Android", "Android (Kotlin vechi)", "Web", "C++", "Java")

# Câte linii păstrează fluxurile oglindite (dialog + consolă). Telefonul cere
# doar liniile noi (offset pe număr de secvență), deci memoria rămâne mică.
STREAM_MAXLEN = 400


def read_hardware_stats() -> dict[str, Optional[float | int]]:
    """Citește temperatura CPU (°C) și turația ventilatoarelor (RPM) din /sys/class/hwmon."""
    stats: dict[str, Optional[float | int]] = {
        "cpu_temp": None,
        "cpu_fan_rpm": None,
        "gpu_fan_rpm": None,
    }
    hwmon = Path("/sys/class/hwmon")
    if not hwmon.is_dir():
        return stats

    temp_priority = ("k10temp", "coretemp", "zenpower", "acpitz")
    temps: dict[str, float] = {}

    for entry in hwmon.iterdir():
        try:
            name = (entry / "name").read_text(encoding="utf-8").strip()
        except OSError:
            continue

        if name in temp_priority:
            try:
                raw = (entry / "temp1_input").read_text(encoding="utf-8").strip()
                temps[name] = round(int(raw) / 1000.0, 1)
            except (OSError, ValueError):
                pass

        # Ventilatoare ASUS / generice (fan1_input, fan2_input)
        for fan_idx, key in ((1, "cpu_fan_rpm"), (2, "gpu_fan_rpm")):
            fan_file = entry / f"fan{fan_idx}_input"
            if fan_file.is_file() and stats[key] is None:
                try:
                    stats[key] = int(fan_file.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    pass

    for key in temp_priority:
        if key in temps:
            stats["cpu_temp"] = temps[key]
            break

    return stats


class RemoteAPIServer(QObject):
    """Server API pe 0.0.0.0:port (accesibil prin Tailscale) conectat prin semnale la PyQt6."""

    stop_requested = pyqtSignal()
    resume_requested = pyqtSignal()
    feedback_requested = pyqtSignal(str)
    # PR #27 — control complet de pe telefon.
    select_requested = pyqtSignal(str)              # folderul proiectului ales
    set_type_requested = pyqtSignal(str)            # tipul ales (selecția lui Liviu)
    start_requested = pyqtSignal(str, str, str)     # (prompt, folder, tip)
    audit_requested = pyqtSignal()
    clarify_answered = pyqtSignal(dict)             # {answers: {...}, skip: bool}

    def __init__(self, port: int = 8765, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.port = port
        self._lock = threading.Lock()
        self._status: dict[str, Any] = {
            "running": False,
            "project_dir": "",
            "project_type": "",
            "ollama_model": "",
            "gemini_model": "",
            "can_resume": False,
            "progress_done": 0,
            "progress_total": 0,
            "current_file": "",
            # PR #27 — status bogat: telefonul distinge generarea de audit,
            # verificarea finală de Gradle, și vede etapa/pasul/încercarea.
            "detected_type": "",
            "mode": "",
            "phase": "oprit",
            "step_index": 0,
            "step_total": 0,
            "stage": None,
            "stage_name": "",
            "attempt": 0,
            "last_verdict": "",
            "build_ok": None,
            "build_summary": "",
            "repair_round": 0,
            "clarify_pending": False,
            "pending_feedback": 0,
            # PR #41: bulina ChromaDB, vizibilă și pe telecomandă.
            "chroma_active": False,
            "chroma_backend": "determinist",
            "chroma_reason": "neverificat încă",
        }
        # Fluxuri cu număr de secvență: clientul cere doar liniile noi.
        self._agent_logs: deque[tuple[int, str, str]] = deque(maxlen=STREAM_MAXLEN)
        self._console_logs: deque[tuple[int, str]] = deque(maxlen=STREAM_MAXLEN)
        self._agent_seq = 0
        self._console_seq = 0
        # Oglinda panoului Rezultat: codul candidat curent, cu versiune.
        self._code: dict[str, Any] = {
            "version": 0, "file": "", "attempt": 0, "title": "", "code": "",
        }
        # Chestionarul de clarificare în așteptare (pornire remote).
        self._clarify: Optional[dict[str, Any]] = None
        # Furnizori înregistrați de interfață (o singură sursă de adevăr:
        # aceleași date pe care le arată panourile de pe laptop).
        self.projects_provider: Optional[Callable[[], list[dict[str, Any]]]] = None
        self.report_provider: Optional[Callable[[], dict[str, Any]]] = None
        self.apk_provider: Optional[Callable[[], Optional[Path]]] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        # Ultima eroare de pornire (ex. port ocupat), pentru mesaje cinstite în UI.
        self.last_error: str = ""

    # ----- actualizare stare din UI ---------------------------------------- #
    def update_status(self, **kwargs: Any) -> None:
        with self._lock:
            self._status.update(kwargs)

    def push_agent_log(self, text: str, kind: str = "info") -> None:
        with self._lock:
            self._agent_seq += 1
            self._agent_logs.append((self._agent_seq, text, kind))

    def push_console_log(self, text: str) -> None:
        with self._lock:
            for line in text.splitlines():
                if line.strip():
                    self._console_seq += 1
                    self._console_logs.append((self._console_seq, line))

    # ----- oglinda codului live (panoul Rezultat) --------------------------- #
    def set_code(self, file: str, attempt: int, title: str, text: str) -> None:
        """Cod nou în panoul Rezultat (înlocuiește): fișier + încercare + text."""
        with self._lock:
            self._code = {
                "version": self._code["version"] + 1,
                "file": file, "attempt": attempt, "title": title, "code": text,
            }

    def append_code(self, chunk: str) -> None:
        """Fragment live de la modelul local, adăugat la codul curent."""
        if not chunk:
            return
        with self._lock:
            self._code["code"] += chunk
            self._code["version"] += 1

    def get_code(self, since_version: Optional[int] = None) -> dict[str, Any]:
        with self._lock:
            code = dict(self._code)
        if since_version is not None and since_version == code["version"]:
            return {"changed": False, "version": code["version"]}
        return {"changed": True, **code}

    # ----- chestionar de clarificare ---------------------------------------- #
    def set_clarify(self, data: Optional[dict[str, Any]]) -> None:
        with self._lock:
            self._clarify = data
            self._status["clarify_pending"] = data is not None

    def get_clarify(self) -> dict[str, Any]:
        with self._lock:
            data = self._clarify
        if not data:
            return {"pending": False, "intro": "", "questions": []}
        return {
            "pending": True,
            "intro": str(data.get("intro", "")),
            "questions": [
                {
                    "id": str(q.get("id", "")),
                    "question": str(q.get("question", "")),
                    "multiple": bool(q.get("multiple", False)),
                    "options": [str(o) for o in q.get("options", [])],
                }
                for q in data.get("questions", [])
            ],
        }

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            data = dict(self._status)
            data["code_version"] = self._code["version"]
            data["dialogue_version"] = self._agent_seq
            data["console_version"] = self._console_seq
        data.update(read_hardware_stats())
        return data

    def get_logs(self, since_agent: int = 0, since_console: int = 0) -> dict[str, Any]:
        """Jurnalul (compatibil cu clientul vechi) + versiunile fluxurilor.

        Fără parametri: toate liniile păstrate, ca până acum. Cu
        since_agent/since_console: doar liniile cu secvență mai mare —
        telefonul derulează fără să reprimească tot istoricul."""
        with self._lock:
            agent = [(s, t, k) for s, t, k in self._agent_logs if s > since_agent]
            console = [(s, t) for s, t in self._console_logs if s > since_console]
            agent_version = self._agent_seq
            console_version = self._console_seq
        return {
            "agent": [t for _s, t, _k in agent],
            "console": [t for _s, t in console],
            "agent_version": agent_version,
            "console_version": console_version,
        }

    def get_dialogue(self, since: int = 0) -> dict[str, Any]:
        """Dialogul Gemini↔model (panoul 2), cu tipul fiecărei linii."""
        with self._lock:
            entries = [
                {"seq": s, "text": t, "kind": k}
                for s, t, k in self._agent_logs if s > since
            ]
            version = self._agent_seq
        return {"version": version, "entries": entries}

    # ----- pornire / oprire server ----------------------------------------- #
    def is_running(self) -> bool:
        """Adevărul serverului: obiectul există ȘI firul care servește cereri e viu.

        Un obiect server rămas după moartea firului (ex. la trezirea din
        repaus, după o resetare de rețea) nu înseamnă server pornit.
        """
        return (
            self._server is not None
            and self._thread is not None
            and self._thread.is_alive()
        )

    def start(self) -> bool:
        if self.is_running():
            return True
        if self._server is not None:
            # Server vechi cu fir mort: curățăm socketul înainte de rebind,
            # altfel pornirea ar raporta „pornit" pe un server care nu răspunde.
            try:
                self._server.server_close()
            except OSError:
                pass
            self._server = None
            self._thread = None
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass  # nu umplem terminalul cu loguri HTTP

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)

            def _send_file(self, path: Path) -> None:
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    self._send_json(500, {"ok": False, "error": f"Nu am putut citi APK-ul: {exc}"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data)

            @staticmethod
            def _int_param(query: dict[str, list[str]], name: str) -> int:
                try:
                    return max(0, int((query.get(name) or ["0"])[0]))
                except (TypeError, ValueError):
                    return 0

            def do_OPTIONS(self) -> None:  # noqa: N802
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path, query = parsed.path, parse_qs(parsed.query)
                if path == "/api/status":
                    self._send_json(200, api.get_snapshot())
                elif path == "/api/logs":
                    self._send_json(200, api.get_logs(
                        since_agent=self._int_param(query, "since_agent"),
                        since_console=self._int_param(query, "since_console"),
                    ))
                elif path == "/api/dialogue":
                    self._send_json(200, api.get_dialogue(since=self._int_param(query, "since")))
                elif path == "/api/code":
                    raw_since = (query.get("since") or [None])[0]
                    since = self._int_param(query, "since") if raw_since is not None else None
                    self._send_json(200, api.get_code(since_version=since))
                elif path == "/api/projects":
                    projects = api.projects_provider() if api.projects_provider else []
                    self._send_json(200, {"projects": projects})
                elif path == "/api/clarify":
                    self._send_json(200, api.get_clarify())
                elif path == "/api/report":
                    report = api.report_provider() if api.report_provider else {}
                    self._send_json(200, report)
                elif path == "/api/apk":
                    apk = api.apk_provider() if api.apk_provider else None
                    if apk is None or not Path(apk).is_file():
                        self._send_json(404, {
                            "ok": False,
                            "error": "APK-ul nu există încă — build-ul nu a produs artefactul.",
                        })
                    else:
                        self._send_file(Path(apk))
                elif path == "/":
                    self._send_json(200, {"service": "AutoDev Studio API", "status": "online"})
                else:
                    self._send_json(404, {"error": "Endpoint inexistent"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    body = {}
                if not isinstance(body, dict):
                    body = {}

                if path == "/api/stop":
                    api.stop_requested.emit()
                    self._send_json(200, {"ok": True, "action": "stop"})
                elif path == "/api/resume":
                    api.resume_requested.emit()
                    self._send_json(200, {"ok": True, "action": "resume"})
                elif path == "/api/audit":
                    api.audit_requested.emit()
                    self._send_json(200, {"ok": True, "action": "audit"})
                elif path == "/api/feedback":
                    msg = str(body.get("message", "")).strip()
                    if not msg:
                        self._send_json(400, {"ok": False, "error": "Lipsește câmpul 'message'"})
                        return
                    api.feedback_requested.emit(msg)
                    self._send_json(200, {"ok": True, "action": "feedback"})
                elif path == "/api/select":
                    project_dir = str(body.get("project_dir", "")).strip()
                    if not project_dir or not Path(project_dir).is_dir():
                        self._send_json(400, {
                            "ok": False,
                            "error": "Folder de proiect invalid (lipsește sau nu există pe disc).",
                        })
                        return
                    api.select_requested.emit(project_dir)
                    self._send_json(200, {"ok": True, "action": "select", "project_dir": project_dir})
                elif path == "/api/set_type":
                    project_type = str(body.get("project_type", "")).strip()
                    if project_type.lower() == "python-android":
                        project_type = "Android"  # alias vechi -> drumul nou
                    match = next(
                        (t for t in PROJECT_TYPES if t.lower() == project_type.lower()), None)
                    if match is None:
                        self._send_json(400, {
                            "ok": False,
                            "error": f"Tip necunoscut: «{project_type}». Tipuri valide: {', '.join(PROJECT_TYPES)}.",
                        })
                        return
                    api.set_type_requested.emit(match)
                    self._send_json(200, {"ok": True, "action": "set_type", "project_type": match})
                elif path == "/api/start":
                    prompt = str(body.get("prompt", "")).strip()
                    if not prompt:
                        self._send_json(400, {"ok": False, "error": "Lipsește câmpul 'prompt'"})
                        return
                    project_dir = str(body.get("project_dir", "")).strip()
                    if project_dir and not Path(project_dir).is_dir():
                        self._send_json(400, {
                            "ok": False,
                            "error": "Folder de proiect invalid (nu există pe disc).",
                        })
                        return
                    project_type = str(body.get("project_type", "")).strip()
                    if project_type.lower() == "python-android":
                        project_type = "Android"  # alias vechi -> drumul nou
                    if project_type:
                        match = next(
                            (t for t in PROJECT_TYPES if t.lower() == project_type.lower()), None)
                        if match is None:
                            self._send_json(400, {
                                "ok": False,
                                "error": f"Tip necunoscut: «{project_type}». Tipuri valide: {', '.join(PROJECT_TYPES)}.",
                            })
                            return
                        project_type = match
                    api.start_requested.emit(prompt, project_dir, project_type)
                    self._send_json(200, {"ok": True, "action": "start"})
                elif path == "/api/clarify":
                    api.clarify_answered.emit({
                        "answers": body.get("answers") or {},
                        "skip": bool(body.get("skip", False)),
                    })
                    self._send_json(200, {"ok": True, "action": "clarify"})
                else:
                    self._send_json(404, {"error": "Endpoint inexistent"})

        try:
            self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        except OSError as exc:
            self._server = None
            self.last_error = f"portul {self.port} nu a putut fi deschis ({exc.strerror or exc})"
            return False

        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.last_error = ""
        return True

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            self._thread = None
