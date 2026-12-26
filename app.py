"""app.py — AutoDev Studio: interfață PyQt6 (temă dark) care orchestrează Gemini (Arhitect) și modelul local (Muncitor)."""
from __future__ import annotations

import ast
import html
import hashlib
import json
import os
import queue
import sys
import zipfile
import threading
import time
import traceback
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from runner import (
    RunResult, android_local_config_problems, check_syntax_only,
    viewbinding_problems,
    deploy_and_capture_android, detect_project_type, export_windows_exe,
    gradle_error_excerpt, gradle_fallback_file,
    load_android_spec, open_android_studio, prepare_android_project,
    project_type_mismatch_message, resolve_android_package, run_final_project_check,
    run_gradle_build,
    save_android_spec, validate_file,
)
from pathlib import Path
from typing import Optional
from remote_api import RemoteAPIServer

from PyQt6.QtCore import QSettings, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QKeySequence, QPalette, QShortcut, QTextCursor
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QMessageBox, QPlainTextEdit, QPushButton, QRadioButton, QScrollArea, QSpinBox, QSplitter,
    QTextEdit, QVBoxLayout, QListWidget, QWidget,
)

from agents import (
    AgentError, GeminiArchitect, IdenticalCodeError, ModelRefusalError, PatchError, QwenWorker,
    apply_patches, build_file_index, empty_function_bodies, extract_code, format_contract_compact,
    collapsed_candidate_problem, inject_android_constraints, list_ollama_models,
    escalation_json_content, normalize_android_spec, parse_escalation_response,
    diff_marker_problem, layout_overlap_problems, resolve_need_request,
    runtime_safety_problems, sanity_problem,
    sanitize_code_output, use_patch_mode,
)
from agents import ANDROID_STAGE_NAMES, classify_android_stages, order_steps_by_stage
from agents import dishonest_download_problem
from agents import _function_bodies, dedupe_requirements
from agents import (
    decisions_from_code, merge_thinking_plan, plan_contradicted_identifiers,
    render_thinking_plan,
)
from config import (
    CONTEXT_CHAR_BUDGET, GEMINI_MODELS, IGNORED_DIRS, MAX_ATTEMPTS, PROJECT_TYPES,
    Cancelled, Settings, is_native_android, list_project_files, safe_join,
)
from model_rules import SETTING_HELP, local_model_label, profile_for, supports_thinking
import github_manager
from github_manager import push_project
from python_android import (
    APP_TYPES, DEFAULT_APP_TYPE, DEFAULT_THEME, THEMES,
    choice_prompt_block, is_python_android, link_missing_actions,
    link_payload_keys, link_return_keys, link_untriggered_actions,
    save_choice, validate_convention,
)
from bibliotecar import Librarian
from harta_legaturi import link_map_signals, save_link_map
from munca_usoara import (
    easy_help_block, emulator_smoke, name_dictionary, name_problems,
)
from scoala import (
    School, evidence_lines_exist, extract_magic_keys, group_requirements,
    lesson_from_confirmed, magic_keys_block, parse_already_implemented,
    pure_logic_problems,
)

TEXT_SUFFIXES = {
    ".py", ".kt", ".java", ".xml", ".json", ".txt", ".gradle", ".kts", ".md",
    ".properties", ".toml", ".cfg", ".ini", ".yml", ".yaml", ".pro",
    ".html", ".htm", ".css", ".js", ".ts", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".c",
}
MAX_CONTEXT_FILE_BYTES = 20000

STATE_FILENAME = ".autodev_state.json"


def load_state(project_dir: str) -> Optional[dict]:
    if not project_dir:
        return None
    path = Path(project_dir) / STATE_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def atomic_write_verified(target: Path, content: str) -> None:
    """Scrie atomic prin fișier temporar + fsync + os.replace, apoi recitește și verifică conținutul."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.tmp"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    verified = target.read_text(encoding="utf-8")
    if verified != content:
        raise RuntimeError(f"Verificarea post-scriere a eșuat pentru {target.name}: conținut diferit pe disc.")


def save_state(project_dir: str, state: dict) -> None:
    path = Path(project_dir) / STATE_FILENAME
    atomic_write_verified(path, json.dumps(state, ensure_ascii=False, indent=2))


# --------------------------------------------------------------------------- #
# Istoricul încercărilor: versionare, scor, jurnal (Pasul 10 & Pasul 7)
# --------------------------------------------------------------------------- #
HISTORY_DIRNAME = ".autodev/history"


def _history_dir_for(project_dir: str, rel: str) -> Path:
    base = Path(project_dir).resolve()
    history_root = (base / HISTORY_DIRNAME).resolve()
    hist = (history_root / rel).resolve()
    if hist != history_root and history_root not in hist.parents:
        raise ValueError(f"Cale istoric nesigură: {rel}")
    hist.mkdir(parents=True, exist_ok=True)
    return hist


def _record_attempt_artifact(
    project_dir: str,
    rel: str,
    attempt: int,
    code: str,
    status: str,
    reason: str,
    score: int,
) -> Path:
    """Salvează codul și metadatele fiecărei încercări (inclusiv cele respinse) în .autodev/history."""
    hist_dir = _history_dir_for(project_dir, rel)
    suffix = Path(rel).suffix or ".txt"
    code_path = hist_dir / f"attempt_{attempt}{suffix}"
    meta_path = hist_dir / f"attempt_{attempt}.meta.json"

    atomic_write_verified(code_path, code)
    meta = {
        "file": rel,
        "attempt": attempt,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": status,  # rejected_sanity | validation_failed | review_refa | accepted | identical_code | escalated | generation_failed
        "score": score,
        "lines": len(code.splitlines()),
        "reason": reason,
    }
    atomic_write_verified(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))
    return code_path


@dataclass
class AttemptRecord:
    attempt: int
    code: str
    sanity_ok: bool
    syntax_ok: bool
    verdict: str
    score: int
    unmet_issues: list[str] = field(default_factory=list)
    raw_notes: str = ""


def _compute_attempt_score(
    sanity_ok: bool,
    syntax_ok: bool,
    verdict: str,
    unmet_issues: list[str],
) -> int:
    """Calculează un scor determinist pentru a compara încercările aceluiași fișier."""
    if not sanity_ok:
        return -1000
    if verdict == "OK" and syntax_ok:
        return 1000
    score = 100 if syntax_ok else 0
    score -= 10 * len(unmet_issues)
    return score


def _update_attempt_journal(
    project_dir: str,
    rel: str,
    record: AttemptRecord,
    best: Optional[AttemptRecord],
) -> dict:
    """Salvează pe disc jurnalul structurat al încercărilor (pentru audit/UI, NU se injectează brut în prompt)."""
    hist_dir = _history_dir_for(project_dir, rel)
    journal_path = hist_dir / "journal.json"
    entries: list[dict] = []
    if journal_path.is_file():
        try:
            existing = json.loads(journal_path.read_text(encoding="utf-8"))
            if isinstance(existing.get("entries"), list):
                entries = existing["entries"]
        except (OSError, ValueError):
            entries = []

    entries.append({
        "attempt": record.attempt,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "sanity_ok": record.sanity_ok,
        "syntax_ok": record.syntax_ok,
        "verdict": record.verdict,
        "score": record.score,
        "unmet_issues": record.unmet_issues,
    })
    journal = {
        "file": rel,
        "best_attempt": best.attempt if best else None,
        "best_score": best.score if best else None,
        "entries": entries,
    }
    atomic_write_verified(journal_path, json.dumps(journal, ensure_ascii=False, indent=2))
    return journal


def _load_attempt_journal(project_dir: str, rel: str) -> dict:
    """Citește jurnalul încercărilor unui fișier ({} dacă lipsește sau e corupt)."""
    try:
        journal_path = _history_dir_for(project_dir, rel) / "journal.json"
    except ValueError:
        return {}
    if not journal_path.is_file():
        return {}
    try:
        data = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _journal_resume_state(journal: dict) -> tuple[int, list[str], Optional[int], Optional[int]]:
    """Starea de reluare din jurnal: (încercări consumate în ciclul curent,
    unmet din ultima încercare, best_attempt, best_score).

    Un ciclu nou de producere se recunoaște după o intrare cu attempt=1 apărută
    după încercări anterioare (numerotarea a repornit) — contează doar ciclul
    curent. Intrările cu attempt=0 (INVALID_BASE) nu consumă buget. O intrare
    de escaladare (attempt=MAX_ATTEMPTS+1) înseamnă buget consumat complet.
    """
    entries = [e for e in journal.get("entries", []) if isinstance(e, dict)]
    attempts_done = 0
    last_unmet: list[str] = []
    for entry in entries:
        att = entry.get("attempt")
        if not isinstance(att, int) or att < 1:
            continue
        if att == 1 and attempts_done >= 1:
            attempts_done = 1  # ciclu nou de producere
        else:
            attempts_done = max(attempts_done, att)
        last_unmet = [str(u) for u in entry.get("unmet_issues", []) if str(u).strip()]
    best_attempt = journal.get("best_attempt")
    best_score = journal.get("best_score")
    return (
        min(attempts_done, MAX_ATTEMPTS),
        last_unmet,
        best_attempt if isinstance(best_attempt, int) else None,
        best_score if isinstance(best_score, int) else None,
    )


def _load_attempt_artifact_code(project_dir: str, rel: str, attempt: int) -> Optional[str]:
    """Codul salvat al unei încercări din .autodev/history (None dacă lipsește)."""
    try:
        hist_dir = _history_dir_for(project_dir, rel)
    except ValueError:
        return None
    suffix = Path(rel).suffix or ".txt"
    artifact = hist_dir / f"attempt_{attempt}{suffix}"
    if not artifact.is_file():
        return None
    try:
        return artifact.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _build_clean_retry_feedback(unmet_issues: list[str], fallback_log: str) -> str:
    """Construiește feedback curat, fără istoricul eșecurilor anterioare (previne context poisoning)."""
    if unmet_issues:
        bullets = "\n".join(f"- {item.lstrip('-* ')}" for item in unmet_issues[:5])
        return f"Fix ONLY these exact issues in the current version:\n{bullets}"
    trimmed = fallback_log.strip()[-2000:] if fallback_log else ""
    return f"Fix the validation error below:\n{trimmed}" if trimmed else "Fix all remaining errors."


# --------------------------------------------------------------------------- #
# Generare incrementală pentru fișiere mari (Faza 3): schelet + loturi
# --------------------------------------------------------------------------- #
INCREMENTAL_SUFFIXES = {".py", ".kt", ".java", ".cpp", ".cc", ".cxx", ".js", ".ts"}
MAX_GRADLE_REPAIR_ROUNDS = 3
# Rundele buclei verificare finală -> audit -> reverificare. Eșecurile de
# build vin în straturi (configurare, apoi cod), deci o singură rundă urmată
# de upload e o finalizare falsă (cazul WizMusic, 2026-12-19).
MAX_FINAL_REPAIR_ROUNDS = 3
_STUB_MARKERS = (
    "NotImplementedError", "TODO(", "TODO:", 'throw new Error("TODO', 'std::runtime_error("TODO',
)


def _symbol_name_from_export(export: str) -> str:
    """Numele simbolului dintr-o semnătură de export (def/fun/class/... sau nume(...))."""
    m = re.search(r"(?:def|fun|function|class|interface|struct)\s+(\w+)", export)
    if m:
        return m.group(1)
    m = re.search(r"\b(\w+)\s*\(", export)
    return m.group(1) if m else export.strip()[:60]


def _base_invalid_reason(rel: str, code: Optional[str]) -> Optional[str]:
    """Motivul pentru care baza existentă e invalidă (marcaje de conflict, trunchiată, XML malformat).

    O bază invalidă NU devine „versiunea #0": generarea pornește de la zero, în mod
    complet, fără patch peste fișierul stricat. Întoarce None dacă baza e utilizabilă."""
    if not code or not code.strip():
        return None
    prob = sanity_problem(code, rel)
    if prob:
        return prob
    if rel.lower().endswith(".xml"):
        try:
            ET.fromstring(code)
        except ET.ParseError as exc:
            return f"XML malformat în fișierul existent: {exc}"
    return None


def _is_loop_or_truncation(text: str) -> bool:
    """Eșec de generare de tip buclă repetitivă / trunchiere / răspuns gol (după mesajul de eroare)."""
    lowered = (text or "").lower()
    return ("bucl" in lowered or "trunch" in lowered or "loop" in lowered
            or "truncat" in lowered or "răspuns gol" in lowered
            or "raspuns gol" in lowered or "schelet gol" in lowered
            or "empty response" in lowered)


def _is_truncation_or_empty(text: str) -> bool:
    """Eșec de buget (trunchiere sau răspuns gol), fără bucla repetitivă."""
    lowered = (text or "").lower()
    return ("trunch" in lowered or "truncat" in lowered
            or "răspuns gol" in lowered or "raspuns gol" in lowered
            or "schelet gol" in lowered or "empty response" in lowered)


def _is_android_layout(rel: str) -> bool:
    """Layout Android: res/layout*/<nume>.xml (inclusiv calificatori ca layout-land)."""
    norm = (rel or "").replace("\\", "/")
    return bool(re.search(r"(^|/)res/layout[^/]*/[^/]+\.xml$", norm))


_XML_ID_PATTERNS = (
    re.compile(r"@\+?id/([A-Za-z0-9_]+)"),
    re.compile(r"\bR\.id\.([A-Za-z0-9_]+)"),
    re.compile(r"\bid\s+([A-Za-z][A-Za-z0-9_]*)"),
)
_XML_ID_STOPWORDS = {
    "ids", "id", "layout", "xml", "android", "view", "views", "textview", "button",
    "linearlayout", "drawerlayout", "section", "sections",
    "complete", "including", "with", "the", "and", "for", "file", "main",
}


def _xml_required_ids(step: Optional[dict], contract: Optional[dict]) -> list[str]:
    """ID-urile de view cerute pentru un layout, din contract + sarcină (fără duplicate)."""
    ids: list[str] = []

    def _add(value: str) -> None:
        value = (value or "").strip()
        if value and value not in ids and value.lower() not in _XML_ID_STOPWORDS:
            ids.append(value)

    def _scan(text: str, plain_tokens: bool = False) -> None:
        for pattern in _XML_ID_PATTERNS:
            for match in pattern.findall(text or ""):
                _add(match)
        # ID-uri snake_case listate în text („including drawer, status_indicator, ...").
        for token in re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", text or ""):
            _add(token)
        if plain_tokens:
            for token in re.split(r"[,\s]+", text or ""):
                token = token.strip("`'\"():;")
                if re.fullmatch(r"[a-z][a-z0-9_]*", token):
                    _add(token)

    contract = contract or {}
    for export in contract.get("exports") or []:
        _scan(str(export), plain_tokens=True)
    for key in ("requirements", "constraints"):
        raw = contract.get(key) or []
        if isinstance(raw, list):
            for item in raw:
                _scan(str(item))
        else:
            _scan(str(raw))
    _scan(str(contract.get("purpose") or ""))
    step = step or {}
    _scan(str(step.get("requirements") or ""))
    _scan(str(step.get("description") or ""))
    return ids


def _plan_xml_batches(step: Optional[dict], contract: Optional[dict]) -> list[list[str]]:
    """Loturi de câte 2 ID-uri de view pentru umplerea secțiunilor XML."""
    ids = _xml_required_ids(step, contract)
    return [ids[i:i + 2] for i in range(0, len(ids), 2)]


def _should_use_incremental(step: dict, contract: Optional[dict], initial_code: Optional[str],
                            base_invalid: bool = False) -> bool:
    """Fișierele mari se generează incremental: schelet, apoi loturi mici.

    Cod: fișiere noi mari (sau cu baza invalidă, rescrise de la zero).
    XML: layout-uri Android cu ≥5 ID-uri cerute sau estimate >100 de linii —
    inclusiv layout-uri existente a căror bază a fost declarată invalidă."""
    rel = str(step.get("path") or "")
    suffix = Path(rel).suffix.lower()
    is_xml_layout = suffix == ".xml" and _is_android_layout(rel)
    if suffix not in INCREMENTAL_SUFFIXES and not is_xml_layout:
        return False
    if initial_code and initial_code.strip() and not base_invalid:
        return False
    contract = contract or step.get("contract") or {}
    exports = contract.get("exports") or []
    reqs = contract.get("requirements") or []
    try:
        estimated = int(step.get("estimated_lines") or contract.get("estimated_lines") or 0)
    except (TypeError, ValueError):
        estimated = 0
    if is_xml_layout:
        if not estimated and initial_code:
            estimated = len(initial_code.splitlines())
        return len(_xml_required_ids(step, contract)) >= 5 or estimated > 100 or len(reqs) >= 5
    return estimated > 100 or len(exports) >= 4 or len(reqs) >= 5


def _plan_increment_batches(contract: Optional[dict]) -> list[list[str]]:
    """Câte UN simbol per increment, în ordinea contractului (design Liviu:
    scrie o funcție, o termină, recitește fișierul, mai scrie una)."""
    exports = list((contract or {}).get("exports") or [])
    return [[str(e)] for e in exports]


_DEF_START_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class|fun|function|interface|struct)\s+(\w+)")


def _stub_symbol_names(rel: str, code: str) -> set[str]:
    """Numele simbolurilor cu corp gol sau placeholder, judecate pe corpul întreg.

    Două semne: corpul gol (fără instrucțiuni după curățarea comentariilor —
    cazul MainActivity 2026-12-21, unde metodele goale au trecut validarea)
    și marcajele placeholder (TODO/pass/...) în fereastra corpului. Fereastra
    se oprește la următoarea definiție, ca markerul vecinului să nu marcheze
    fals simbolul curent."""
    names = {name for name, _line in empty_function_bodies(code, rel)}
    lines = code.splitlines()
    for idx, line in enumerate(lines):
        m = _DEF_START_RE.match(line)
        if not m:
            continue
        symbol = m.group(1)
        window_lines = [line]
        for follow in lines[idx + 1:idx + 6]:
            fm = _DEF_START_RE.match(follow)
            if fm and fm.group(1) != symbol:
                break
            window_lines.append(follow)
        window = "\n".join(window_lines)
        if (any(marker in window for marker in _STUB_MARKERS)
                or re.search(r"^\s*pass\s*$", window, re.M)
                or re.search(r"^\s*\.\.\.\s*$", window, re.M)):
            names.add(symbol)
    return names


def _class_spans(rel: str, code: str) -> list[tuple[str, int, int]]:
    """Intervalele (nume, linie_start, linie_final) ale claselor definite în fișier.

    Folosit ca metodele stub să fie atribuite clasei lor, nu întregului
    fișier: o funcție stub de nivel superior nu face stub o clasă vecină
    deja implementată (cazul models.py din PR #4)."""
    lines = (code or "").splitlines()
    spans: list[tuple[str, int, int]] = []
    if Path(rel).suffix.lower() == ".py":
        for idx, line in enumerate(lines):
            m = re.match(r"^(\s*)class\s+(\w+)", line)
            if not m:
                continue
            base_indent = len(m.group(1))
            end = len(lines)
            for j in range(idx + 1, len(lines)):
                if lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip(" "))) <= base_indent:
                    end = j
                    break
            spans.append((m.group(2), idx + 1, end))
        return spans
    for idx, line in enumerate(lines):
        m = re.search(r"\b(?:class|interface|object|struct|enum)\s+(\w+)", line)
        if not m:
            continue
        brace_at = None
        for k in range(idx, min(idx + 6, len(lines))):
            if "{" in lines[k]:
                brace_at = k
                break
        if brace_at is None:
            spans.append((m.group(1), idx + 1, idx + 1))
            continue
        depth = 0
        end = len(lines)
        for j in range(brace_at, len(lines)):
            depth += lines[j].count("{") - lines[j].count("}")
            if depth <= 0:
                end = j + 1
                break
        spans.append((m.group(1), idx + 1, end))
    return spans


def _member_stubs_in_class(rel: str, code: str, class_name: str) -> list[str]:
    """Metodele stub definite în interiorul clasei numite (nu oriunde în fișier)."""
    spans = [(s, e) for name, s, e in _class_spans(rel, code) if name == class_name]
    if not spans:
        return []
    stubs = _stub_symbol_names(rel, code)
    members: list[str] = []
    for name, _body, line_no in _function_bodies(code, rel):
        if name == class_name or name not in stubs:
            continue
        if any(s <= line_no <= e for s, e in spans) and name not in members:
            members.append(name)
    return members


def _remaining_member_stubs(rel: str, code: str, contract: Optional[dict]) -> list[str]:
    """Metodele definite în fișier dar încă stub (corp gol/placeholder), în ordinea din fișier.

    Exporturile de clasă (ex. `class MainActivity`) ascund metodele: clasa
    există, dar metodele ei pot fi goale. Sweep-ul de completitudine le
    țintește pe nume, ca fiecare să primească incrementul ei."""
    if _is_android_layout(rel):
        return []
    stubs = _stub_symbol_names(rel, code)
    members: list[str] = []
    for name, _body, _line in _function_bodies(code, rel):
        if name in stubs and name not in members:
            members.append(name)
    return members


def _find_remaining_stubs(rel: str, code: str, contract: Optional[dict],
                          step: Optional[dict] = None) -> list[str]:
    """Exporturile încă neimplementate: simbol lipsă sau corp placeholder (TODO/pass gol).

    Pentru layout-uri XML: ID-urile cerute al căror marcaj <!-- SECTION: id --> e
    încă prezent sau care lipsesc din cod. Pentru cod: corpul se judecă întreg
    (gol = stub, PR #32), iar un export de clasă e stub dacă oricare dintre
    metodele definite în interiorul clasei respective are corpul gol — clasa
    există, dar e un schelet. O funcție stub din afara clasei nu o marchează."""
    if _is_android_layout(rel):
        remaining_xml: list[str] = []
        for view_id in _xml_required_ids(step, contract):
            has_marker = f"SECTION: {view_id}" in code or f"SECTION:{view_id}" in code
            present = f"@+id/{view_id}" in code or f"@id/{view_id}" in code
            if has_marker or not present:
                remaining_xml.append(view_id)
        return remaining_xml
    remaining: list[str] = []
    stub_names = _stub_symbol_names(rel, code)
    defined = _defined_symbol_names(rel, code)
    exports = list((contract or {}).get("exports") or [])
    for export in exports:
        symbol = _symbol_name_from_export(str(export))
        if symbol not in defined:
            remaining.append(str(export))
        elif symbol in stub_names:
            remaining.append(str(export))
        elif re.search(r"\b(?:class|interface|object|struct)\b", str(export)) \
                and _member_stubs_in_class(rel, code, symbol):
            # Export de clasă cu metode goale în interiorul ei: clasa e un schelet.
            remaining.append(str(export))
    return remaining


def _dedupe_requirement_text(text: str) -> tuple[str, int]:
    """Scoate liniile R# duplicate dintr-un text de sarcină; restul rămâne intact.

    Sarcina unui fișier de legătură adună cerințe din contract + audit +
    plase, iar aceleași cerințe apar de două ori cu formulări ușor diferite
    (R1≈R10, R2≈R11...). Liniile non-R (blocuri de reparație, precizări)
    nu se ating. Întoarce (text_curățat, câte_duplicate_scoase)."""
    lines = str(text or "").splitlines()
    req_items: list[dict] = []
    positions: list[int] = []
    for i, line in enumerate(lines):
        m = re.match(r"\s*(R\d+)\s*[:.\-]\s*(.+)$", line)
        if m:
            req_items.append({"id": m.group(1), "desc": m.group(2).strip()})
            positions.append(i)
    if len(req_items) < 2:
        return text, 0
    kept, removed = dedupe_requirements(req_items)
    if not removed:
        return text, 0
    kept_descs = [k["desc"] for k in kept]
    out: list[str] = []
    kept_idx = 0
    seen_positions = set(positions)
    for i, line in enumerate(lines):
        if i not in seen_positions:
            out.append(line)
            continue
        desc = req_items[positions.index(i)]["desc"]
        if kept_idx < len(kept_descs) and desc == kept_descs[kept_idx]:
            out.append(f"R{kept_idx + 1}: {desc}")
            kept_idx += 1
        # linia duplicat dispare
    return "\n".join(out), removed


_REQ_CLUSTERS = (
    ("cautare", ("search", "caut", "performsearch", "filter", "magnifier", "lupă", "lupa", "query")),
    ("player", ("play", "pause", "resume", "next", "prev", "seek", "player", "playlist", "rewind", "forward", "redare")),
    ("descarcare", ("download", "descărc", "descarc")),
    ("taburi", ("tab", "section", "visibility", "naviga", "secțiun", "sectiun")),
    ("biblioteca", ("library", "delete", "remove", "bibliotec", "șterg", "sterg")),
    ("motor", ("update", "engine", "motor", "actualiz")),
)


def _requirement_groups(reqs: list[dict], max_group: int = 2) -> list[list[dict]]:
    """Grupare după înrudire semantică, plafon mic (PR #40, G8).

    Decis cu Liviu: înrudirea întâi, mărime mică mereu — 2 cerințe de
    regulă, 3 doar când a treia e lipită de celelalte două
    (producător/consumator, deschidere/închidere gândite împreună).
    `max_group` rămâne pentru compatibilitate; plafonul real e în
    scoala.group_requirements."""
    return group_requirements(reqs)

def _requirement_satisfied(rel: str, desc: str, code: str) -> tuple[bool, str]:
    """Cerința e îndeplinită în cod? (verificare locală, deterministă)

    Semne verificate, în ordine: apelul capacității cerute există
    (`Owner.method(...)` sau `method(` din „Capability: `fun method`"),
    declanșatorul explicit de căutare (buton/lupă/IME) când cerința îl
    cere, altfel apelurile numite în cerință apar ca apeluri în cod.
    Fără semn extractabil: (False, motiv) — apelantul decide pe baza
    patch-ului aplicat + sintaxei, jurnalizat cinstit."""
    text = str(desc or "")
    scrubbed = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", "", code or "")
    cap = re.search(r"Capability:\s*`[^`]*?\b(\w+)\s*\(", text)
    if cap:
        method = cap.group(1)
        # Apelul trebuie să existe în afara definiției metodei însăși.
        calls = [m for m in re.finditer(rf"\b{re.escape(method)}\s*\(", scrubbed)
                 if not re.search(rf"\bfun\s+{re.escape(method)}\s*\($", scrubbed[max(0, m.start() - 12):m.start() + len(method) + 1])]
        if calls:
            return True, f"{method} legat"
        return False, f"apelul {method}(...) lipsește încă"
    owner_call = re.search(r"\b([A-Z]\w*)\.(\w+)\s*\(", text)
    if owner_call:
        owner, method = owner_call.group(1), owner_call.group(2)
        if re.search(rf"\b{re.escape(owner)}\.{re.escape(method)}\s*\(", scrubbed) or \
                re.search(rf"\b{re.escape(method)}\s*\(", scrubbed):
            return True, f"{owner}.{method} chemat"
        return False, f"apelul {owner}.{method}(...) lipsește încă"
    low = text.lower()
    if any(k in low for k in ("magnifier", "lupă", "lupa", "search button", "buton de căutare", "ime")):
        if re.search(r"search_?button|btn_?search|searchButton|fab_?search|magnifier|IME_ACTION_SEARCH|imeOptions|ic_menu_search|ic_search|setOnEditorActionListener", scrubbed, re.I):
            return True, "declanșator explicit de căutare prezent"
        return False, "declanșatorul explicit de căutare (lupă/IME) lipsește încă"
    # Referința de metodă (::playSong) și numele în backticks sunt
    # semne la fel de bune ca apelul direct (fals-negative, PR #44).
    named_calls = re.findall(r"\b([a-z]\w{3,})\s*\(", text)
    named_calls += re.findall(r"::([a-z]\w{3,})\b", text)
    named_calls += [n for n in re.findall(r"`([a-z]\w{3,})`", text)
                    if n not in named_calls]
    for name in named_calls:
        if re.search(rf"\b{re.escape(name)}\s*\(|::{re.escape(name)}\b", scrubbed):
            return True, f"{name}(...) prezent"
    if named_calls:
        return False, f"apelurile numite în cerință ({', '.join(named_calls[:3])}) lipsesc încă"
    return False, "niciun semn verificabil local în cerință"


# --------------------------------------------------------------------------- #
# Convergență (PR #36): cerințe validate contra semnăturilor reale, cerințe
# îndeplinite care nu se mai re-adaugă și frâna de buclă fără progres.
# Cazul real (WizMusic, 2026-12-21, Liviu: „simt ca nu mai termina"):
# cerința R6 cerea `getDuration()`, plasa îl declara inexistent pe o listă
# de metode tăiată, iar cerințele creșteau la fiecare rundă (8 → 17 → 20).
# --------------------------------------------------------------------------- #

_DURATION_GETTER_NAMES = {
    "getduration", "getcurrentduration", "currentduration",
    "gettotalduration", "totalduration",
}
_DURATION_PARAM_NAMES = ("totalms", "totalduration", "durationms", "total")


def _peer_api_index(project_dir: str, exclude_rel: str = "") -> dict[str, dict]:
    """Indexul API real al vecinilor: {tip_minuscule: {display, rel, methods,
    properties, duration_source}} + intrări imbricate `tip.membru` pentru
    object-urile dintr-o clasă sealed (ex. DownloadState.Downloaded).

    Semnăturile sunt cele complete (PR #36): metodele din specs + semnături,
    proprietățile din val/var și parametrii constructorilor data class."""
    index: dict[str, dict] = {}
    for peer_rel in list_project_files(project_dir, limit=300):
        if peer_rel == exclude_rel:
            continue
        if Path(peer_rel).suffix.lower() not in (
                ".kt", ".java", ".py", ".js", ".ts", ".cpp", ".cc", ".cxx", ".h", ".hpp"):
            continue
        try:
            path = safe_join(project_dir, peer_rel)
            if not path.is_file() or path.stat().st_size > MAX_MAP_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        specs = _peer_method_specs(peer_rel, text)
        methods: set[str] = set(specs)
        properties: set[str] = set()
        for sig in _extract_signatures(peer_rel, text):
            fn = re.search(r"\b([A-Za-z_]\w*)\s*\(", sig)
            if fn:
                methods.add(fn.group(1))
            prop = re.search(r"\b(?:val|var)\s+([A-Za-z_]\w*)", sig)
            if prop:
                properties.add(prop.group(1))
        duration_source: Optional[tuple[str, str]] = None
        for method_name, spec_list in specs.items():
            for spec in spec_list:
                for param in spec.get("params") or []:
                    pname = str(param.get("name") or "")
                    if pname.lower() in _DURATION_PARAM_NAMES:
                        duration_source = (method_name, pname)
                        break
                if not duration_source:
                    # Durata poate veni ca parametru al lambda-ului listener
                    # (ex. setOnProgressListener((currentMs, totalMs) -> Unit)).
                    lm = re.search(r"\b(totalMs|totalDuration|durationMs)\b",
                                   spec.get("signature") or "")
                    if lm:
                        duration_source = (method_name, lm.group(1))
                if duration_source:
                    break
            if duration_source:
                break
        decls = _type_declarations(peer_rel, text)
        sealed_names = [d["name"] for d in decls if d["kind"] == "sealed class"]
        for decl in decls:
            name = decl["name"]
            ctor_props: set[str] = set()
            if decl.get("ctor"):
                params, _variadic = _parse_param_list(
                    decl["ctor"], Path(peer_rel).suffix.lower())
                ctor_props = {str(p.get("name")) for p in params if p.get("name")}
            index.setdefault(name.lower(), {
                "display": name, "rel": peer_rel, "kind": decl["kind"],
                "methods": set(methods), "properties": properties | ctor_props,
                "duration_source": duration_source,
            })
            for sealed in sealed_names:
                if name != sealed:
                    index.setdefault(f"{sealed}.{name}".lower(), {
                        "display": f"{sealed}.{name}", "rel": peer_rel,
                        "kind": decl["kind"], "methods": set(),
                        "properties": ctor_props, "duration_source": None,
                    })
        if not decls and methods:
            stem = Path(peer_rel).stem
            index.setdefault(stem.lower(), {
                "display": stem, "rel": peer_rel, "kind": "module",
                "methods": set(methods), "properties": properties,
                "duration_source": duration_source,
            })
    return index


def _validate_requirement_desc(desc: str, index: dict[str, dict]) -> tuple[Optional[str], Optional[str]]:
    """Validează o cerință contra API-ului real al vecinilor (PR #36).

    Întoarce (descriere_nouă, notă) sau (None, notă) când cerința numește o
    metodă inexistentă fără echivalent real și trebuie scoasă. Rescrierile
    deterministe, conservatoare: getter de durată inventat → parametrul de
    durată totală al listenerului de progres; proprietate inexistentă cu un
    singur echivalent real (filePath → localFilePath); `object` imbricat
    instanțiat cu argumente → folosit direct. Nicio cerință nu mai cere ce
    plasa între fișiere interzice."""
    text = str(desc or "")
    new = text
    notes: list[str] = []
    # 1) object imbricat instanțiat: DownloadState.Downloaded(...) → direct.
    for m in list(re.finditer(r"\b([A-Z]\w*)\.([A-Z]\w*)\s*\(", new)):
        info = index.get(f"{m.group(1)}.{m.group(2)}".lower())
        if info and info.get("kind") == "object":
            new = new.replace(
                m.group(0),
                f"{m.group(1)}.{m.group(2)} (object singleton, fără argumente) ",
                1)
            notes.append(
                f"{m.group(1)}.{m.group(2)} e object singleton — se folosește direct")
    # 2) apeluri Owner.metodă( către metode inexistente.
    for m in list(re.finditer(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*\(", new)):
        owner, method = m.group(1), m.group(2)
        if f"{owner}.{method}".lower() in index:
            continue  # tip imbricat (ex. DownloadState.Downloaded), nu metodă
        info = index.get(owner.lower())
        if info is None:
            continue
        if method in info["methods"] or method in _CROSSFILE_COMMON_METHODS:
            continue
        if method.lower() in _DURATION_GETTER_NAMES and info.get("duration_source"):
            src_method, param = info["duration_source"]
            new = re.sub(
                rf"\b{re.escape(owner)}\.{re.escape(method)}\s*\(\s*\)",
                f"{param} (durata totală primită de {src_method})", new, count=1)
            notes.append(
                f"{owner}.{method}() nu există — rescriu pe {param} din {src_method}")
            continue
        return None, (f"metoda inexistentă {owner}.{method}() "
                      f"(în {info['rel']}) fără echivalent real")
    # 3) proprietăți inexistente cu un singur echivalent real.
    all_props: set[str] = set()
    for info in index.values():
        all_props |= set(info.get("properties") or set())
    for m in list(re.finditer(r"\.([a-z]\w{4,})\b(?!\s*\()", new)):
        prop = m.group(1)
        if prop in all_props or prop in _CROSSFILE_COMMON_METHODS:
            continue
        candidates = sorted(
            p for p in all_props
            if p != prop and p.lower().endswith(prop.lower()))
        if len(candidates) == 1:
            new = new.replace(f".{prop}", f".{candidates[0]}", 1)
            notes.append(
                f"proprietatea .{prop} nu există — rescriu pe .{candidates[0]}")
    return new, ("; ".join(notes) if notes else None)


def _validate_requirements(project_dir: str, rel: str,
                           reqs: list[dict]) -> tuple[list[dict], list[str]]:
    """Validează cerințele unui fișier contra vecinilor reali (PR #36).

    Întoarce (cerințe_curățate_renumerotate, note_de_jurnal). Cerințele
    imposibile dispar înainte de sarcină, cu motivul numit în română."""
    if not reqs:
        return reqs, []
    index = _peer_api_index(project_dir, exclude_rel=rel)
    if not index:
        return reqs, []
    kept: list[dict] = []
    notes: list[str] = []
    for req in reqs:
        desc = str((req or {}).get("desc", "")).strip()
        if not desc:
            continue
        rid = str((req or {}).get("id", "") or f"R{len(kept) + 1}")
        new_desc, note = _validate_requirement_desc(desc, index)
        if new_desc is None:
            notes.append(
                f"⚠ Cerința {rid} numea o metodă inexistentă ({note}) — o scot.")
            continue
        if note:
            notes.append(
                f"⚠ Cerința {rid} numea o metodă inexistentă — o rescriu: {note}.")
        kept.append({"id": f"R{len(kept) + 1}", "desc": new_desc})
    return kept, notes


def _drop_satisfied_requirements(rel: str, reqs: list[dict],
                                 code: str) -> tuple[list[dict], int]:
    """Scoate cerințele deja îndeplinite în codul curent (PR #36).

    Verificarea e cea locală din PR #32 (`_requirement_satisfied`): o
    cerință îndeplinită și verificată în cod nu se mai re-adaugă la runda
    următoare — cerințele nu mai cresc la nesfârșit (8 → 17 → 20)."""
    if not reqs or not (code or "").strip():
        return reqs, 0
    kept: list[dict] = []
    dropped = 0
    for req in reqs:
        desc = str((req or {}).get("desc", "")).strip()
        if not desc:
            continue
        ok, _evidence = _requirement_satisfied(rel, desc, code)
        if ok:
            dropped += 1
            continue
        kept.append({"id": f"R{len(kept) + 1}", "desc": desc})
    return kept, dropped


def _clean_requirement_text(project_dir: str, rel: str, text: str,
                            code: str) -> tuple[str, list[str], int]:
    """Validează + curăță liniile R# dintr-un text de sarcină (PR #36).

    Același tratament ca pentru cerințele din contract: metodele
    inexistente se rescriu sau dispar, cerințele deja îndeplinite în cod
    nu se mai re-adaugă. Liniile non-R rămân intacte."""
    lines = str(text or "").splitlines()
    req_items: list[dict] = []
    positions: list[int] = []
    for i, line in enumerate(lines):
        m = re.match(r"\s*(R\d+)\s*[:.\-]\s*(.+)$", line)
        if m:
            req_items.append({"id": m.group(1), "desc": m.group(2).strip()})
            positions.append(i)
    if not req_items:
        return text, [], 0
    validated, notes = _validate_requirements(project_dir, rel, req_items)
    kept, dropped = _drop_satisfied_requirements(rel, validated, code)
    kept_descs = [k["desc"] for k in kept]
    out: list[str] = []
    kept_idx = 0
    seen_positions = set(positions)
    for i, line in enumerate(lines):
        if i not in seen_positions:
            out.append(line)
            continue
        if kept_idx < len(kept_descs):
            out.append(f"R{kept_idx + 1}: {kept_descs[kept_idx]}")
            kept_idx += 1
    return "\n".join(out), notes, dropped


def _finding_key(text: str) -> str:
    """Cheia normalizată a unei constatări (pentru amprenta de buclă)."""
    norm = re.sub(r"[^a-z0-9_]+", " ", str(text or "").lower())
    norm = re.sub(r"\b\d+\b", " ", norm)
    return " ".join(norm.split())[:160]


def _round_findings(tasks: list[dict]) -> dict[str, frozenset]:
    """Amprenta constatărilor per fișier dintr-o rundă: cerințele task-urilor."""
    by_file: dict[str, set[str]] = {}
    for task in tasks or []:
        rel = str((task or {}).get("path", "") or "")
        if not rel:
            continue
        keys = by_file.setdefault(rel, set())
        contract = (task or {}).get("contract") or {}
        for req in contract.get("requirements") or []:
            if isinstance(req, dict) and str(req.get("desc", "")).strip():
                keys.add(_finding_key(str(req["desc"])))
        for line in str((task or {}).get("requirements") or "").splitlines():
            m = re.match(r"\s*R\d+\s*[:.\-]\s*(.+)$", line)
            if m:
                keys.add(_finding_key(m.group(1)))
    # Doar cerințele sunt constatări măsurabile: un task fără cerințe nu
    # are amprentă și nu poate declanșa frâna (bucla își păstrează
    # rundele pentru epuizarea obișnuită).
    return {rel: frozenset(keys) for rel, keys in by_file.items() if keys}


def _loop_brake(prev_by_file: dict[str, frozenset],
                cur_by_file: dict[str, frozenset]) -> dict[str, dict]:
    """Fișierele fără progres între două runde (PR #36).

    Un fișier e în buclă când amprenta constatărilor lui nu s-a micșorat:
    nicio constatare închisă (setul anterior e inclus în cel curent) —
    inclusiv cazul în care cerințele cresc. Întoarce {fișier: {remaining,
    cause}} doar pentru fișierele blocate."""
    braked: dict[str, dict] = {}
    for rel, cur in (cur_by_file or {}).items():
        prev = (prev_by_file or {}).get(rel)
        if not prev or not cur:
            continue
        if prev <= cur:
            joined = " ".join(sorted(cur))
            if "does not exist" in joined or "inexistent" in joined:
                cause = ("cerință contradictorie sau semnătură lipsă — "
                         "cerința cere ce plasa interzice")
            elif "capability" in joined:
                cause = "capacitate fără echivalent real în vecini"
            else:
                cause = "constatări neschimbate între runde, fără progres măsurabil"
            braked[rel] = {"remaining": sorted(cur), "cause": cause}
    return braked


def _req_mode_applicable(step: dict, contract: Optional[dict], previously_refused: bool) -> bool:
    """Modul cerință cu cerință: fișiere de legătură, sarcini mari sau refuz anterior."""
    if previously_refused:
        return True
    if step.get("stage") == 5:
        return True
    reqs = (contract or {}).get("requirements") or []
    if len(reqs) > 8:
        return True
    r_lines = re.findall(r"(?m)^\s*R\d+\s*[:.\-]", str(step.get("requirements") or ""))
    return len(r_lines) > 8


def _plan_member_batches(rel: str, skeleton_code: str, contract: Optional[dict],
                         stage: Optional[int] = None) -> list[list[str]]:
    """Loturi de increment din metodele scheletului, nu doar din exporturile contractului.

    Cazul real (MainActivity, etapa 5): contractul exportă o singură clasă,
    deci planul vechi dădea UN increment pentru toată clasa — o piesă prea
    mare pentru un apel. Scheletul numește metodele; fiecare metodă stub
    din interiorul unei clase exportate (și care nu e ea însăși export)
    devine simbol de increment, în ordinea din schelet. Funcțiile de nivel
    superior care sunt exporturi rămân pe planul din contract (PR #4:
    un simbol per increment, în ordinea contractului). La fișierele de
    legătură (etapa 5) loturile au maxim 3 simboluri; în rest, câte unul
    (designul lui Liviu: o funcție, terminată, recitită, următoarea)."""
    if _is_android_layout(rel):
        return []
    exports = [str(e) for e in ((contract or {}).get("exports") or [])]
    export_symbols = {_symbol_name_from_export(e) for e in exports}
    class_export_symbols = {
        _symbol_name_from_export(e) for e in exports
        if re.search(r"\b(?:class|interface|object|struct)\b", e)
    }
    class_spans = [(s, e) for name, s, e in _class_spans(rel, skeleton_code)
                   if name in class_export_symbols]
    stubs = _stub_symbol_names(rel, skeleton_code)
    todo: list[str] = []
    for name, _body, line_no in _function_bodies(skeleton_code, rel):
        if name in todo or name not in stubs or name in export_symbols:
            continue
        if class_export_symbols and not any(s <= line_no <= e for s, e in class_spans):
            continue
        todo.append(name)
    if not todo:
        return []
    size = 2 if stage == 5 else 1  # PR #37: câte 2, nu 3 — atenția e resursa
    return [todo[i:i + size] for i in range(0, len(todo), size)]


def _defined_symbol_names(rel: str, code: str) -> set[str]:
    """Numele simbolurilor definite efectiv în fișier (AST pentru Python, semnături altfel)."""
    suffix = Path(rel).suffix.lower()
    names: set[str] = set()
    if suffix == ".py":
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return names
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
        return names
    for sig in _extract_signatures(rel, code):
        for m in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", sig):
            names.add(m.group(1))
        m = re.search(r"(?:class|interface|struct|enum)\s+(\w+)", sig)
        if m:
            names.add(m.group(1))
    return names


def _missing_exports(rel: str, code: str, contract: Optional[dict]) -> list[str]:
    """Exporturile din contract care NU sunt definite nicăieri în fișier (verificare programatică)."""
    exports = list((contract or {}).get("exports") or [])
    if not exports:
        return []
    defined = _defined_symbol_names(rel, code)
    return [str(e) for e in exports if _symbol_name_from_export(str(e)) not in defined]


# Metode moștenite/convenționale care nu apar în semnăturile fișierului vecin,
# dar există legitim (Object, scope functions Kotlin, Adapter/Activity Android,
# convenții de operatori) — verificarea între fișiere nu le semnalează.
_CROSSFILE_COMMON_METHODS = {
    "toString", "equals", "hashCode", "copy", "clone", "let", "run", "apply",
    "also", "with", "invoke", "get", "set", "iterator", "contains", "plus",
    "minus", "times", "div", "rem", "compareTo", "toInt", "toLong", "toDouble",
    "toFloat", "toBoolean", "isEmpty", "isNotEmpty", "size", "length",
    "notifyDataSetChanged", "notifyItemInserted", "notifyItemRemoved",
    "notifyItemChanged", "notifyItemMoved", "setContentView", "findViewById",
    "startActivity", "finish", "getString", "getResources", "requireContext",
    "requireActivity", "getContext", "getActivity", "observe", "postValue",
    "setValue", "getValue", "addObserver", "removeObserver", "onCreate",
    "onDestroy", "onResume", "onPause", "onStart", "onStop",
}


# --------------------------------------------------------------------------- #
# Aritatea și tipul de întoarcere la apelurile între fișiere (PR #35)
#
# Cazul real (WizMusic, 2026-12-21, commit 3074025): plasa între fișiere
# prindea numele inexistente, dar nu numărul de argumente sau tipul folosit
# greșit — `playNext()` fără contextul obligatoriu, `downloadSong(...)` cu
# 3 din 4 argumente (lipsea onProgress) și rezultatul `File?` tratat ca
# `Result` (.isSuccess/.getOrNull). Toate au picat abia la Gradle. Aici
# semnăturile reale se parsează în parametri (cu valori implicite) + tip de
# întoarcere, iar apelurile se verifică determinist. Conservator: overload-uri
# (se semnalează doar dacă nicio semnătură nu acceptă apelul), vararg/rest
# și spread opresc verificarea de număr, tipurile necunoscute nu se judecă.
# --------------------------------------------------------------------------- #

def _split_top_level(text: str) -> list[str]:
    """Împarte la virgulele de nivel superior (paranteze/acolade echilibrate)."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in text or "":
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return [p for p in parts if p]


def _has_top_level_default(param: str) -> bool:
    """Parametrul are valoare implicită (`=` la nivel superior, nu `==`)."""
    depth = 0
    for i, ch in enumerate(param):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "=" and depth == 0:
            prev = param[i - 1] if i > 0 else ""
            nxt = param[i + 1] if i + 1 < len(param) else ""
            if prev not in "=!<>" and nxt != "=":
                return True
    return False


def _parse_param_list(params_text: str, suffix: str) -> tuple[list[dict], bool]:
    """Parametrii unei semnături: [{name, required}] + are_vararg.

    Kotlin: `context: Context, onProgress: ((Float, Long) -> Unit)? = null`.
    Java: `Context context, String... rest`. Python: `self, a, b=1, *args`.
    JS/TS: `a, b = 1, ...rest`. Numele necunoscute rămân "" (verificarea de
    argumente numite se oprește atunci, numărul rămâne verificabil)."""
    params: list[dict] = []
    variadic = False
    for raw in _split_top_level(params_text):
        p = raw.strip()
        if not p:
            continue
        if p.startswith("*") or p.startswith("...") or "..." in p.split("=")[0]:
            variadic = True
            continue
        if suffix == ".py" and p in ("self", "cls"):
            continue
        if suffix == ".py" and p == "/":
            continue
        has_default = _has_top_level_default(p)
        name = ""
        if suffix in (".kt", ".kts"):
            m = re.search(r"(?:^|\s)(\w+)\s*:", p)
            name = m.group(1) if m else ""
        elif suffix == ".java":
            tokens = re.findall(r"[A-Za-z_]\w*", p.split("=")[0])
            name = tokens[-1] if len(tokens) >= 2 else ""
        elif suffix == ".py":
            m = re.match(r"(\w+)", p)
            name = m.group(1) if m else ""
        else:  # JS/TS
            m = re.match(r"(\w+)", p)
            name = m.group(1) if m else ""
        params.append({"name": name, "required": not has_default})
    return params, variadic


def _balanced_parens_span(text: str, open_idx: int) -> tuple[str, int]:
    """(textul interior, poziția de după paranteza închisă) sau ("", -1)."""
    depth = 0
    for i in range(open_idx, len(text)):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i].replace("\n", " "), i + 1
    return "", -1


def _peer_method_specs(rel: str, text: str) -> dict[str, list[dict]]:
    """Semnăturile parsate ale metodelor unui fișier vecin.

    {metodă: [{params, variadic, return_type, signature}]} — overload-urile
    păstrează toate variantele. Parsarea e deterministă și conservatoare:
    ce nu se parsează sigur nu intră (verificarea tace, nu ghicește)."""
    suffix = Path(rel).suffix.lower()
    specs: dict[str, list[dict]] = {}
    if suffix not in (".kt", ".java", ".py", ".js", ".ts"):
        return specs
    scrubbed = _scrub_strings_comments(text or "")

    def add(name: str, params_text: str, return_type: str, signature: str) -> None:
        if not name or name in ("if", "for", "while", "when", "catch", "return"):
            return
        params, variadic = _parse_param_list(params_text, suffix)
        specs.setdefault(name, []).append({
            "params": params, "variadic": variadic,
            "return_type": (return_type or "").strip(),
            "signature": signature.strip()[:220],
        })

    if suffix == ".kt":
        for m in re.finditer(r"\bfun\s+(?:<[^>]+>\s*)?(?:[\w<>?,.\[\] ]+\.)?(\w+)\s*\(",
                             scrubbed):
            name = m.group(1)
            open_idx = scrubbed.find("(", m.start())
            params_text, end = _balanced_parens_span(scrubbed, open_idx)
            if end < 0:
                continue
            tail = scrubbed[end:end + 120]
            ret = ""
            rm = re.match(r"\s*:\s*([\w<>?,.\[\] ]+?)(?=\s*(?:\{|=|\n|$))", tail)
            if rm:
                ret = rm.group(1).strip()
            add(name, params_text, ret,
                f"fun {name}({params_text})" + (f": {ret}" if ret else ""))
    elif suffix == ".java":
        for m in re.finditer(
                r"(?:public|private|protected)\s+(?:static\s+|final\s+|synchronized\s+)*"
                r"([\w<>\[\],.?]+)\s+(\w+)\s*\(", scrubbed):
            name = m.group(2)
            open_idx = scrubbed.find("(", m.start())
            params_text, end = _balanced_parens_span(scrubbed, open_idx)
            if end < 0:
                continue
            add(name, params_text, m.group(1),
                f"{m.group(1)} {name}({params_text})")
    elif suffix == ".py":
        for m in re.finditer(r"^\s*(?:async\s+)?def\s+(\w+)\s*\(", scrubbed, re.M):
            name = m.group(1)
            open_idx = scrubbed.find("(", m.start())
            params_text, end = _balanced_parens_span(scrubbed, open_idx)
            if end < 0:
                continue
            tail = scrubbed[end:end + 80]
            ret = ""
            rm = re.match(r"\s*->\s*([\w\[\], |.'\"]+?)(?=\s*:)", tail)
            if rm:
                ret = rm.group(1).strip()
            add(name, params_text, ret,
                f"def {name}({params_text})" + (f" -> {ret}" if ret else ""))
    else:  # JS/TS
        for m in re.finditer(
                r"(?:function\s+(\w+)|(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?|"
                r"^\s*(?:async\s+)?(\w+)\s*)\s*\(", scrubbed, re.M):
            name = m.group(1) or m.group(2) or m.group(3)
            if not name:
                continue
            open_idx = scrubbed.find("(", m.start())
            params_text, end = _balanced_parens_span(scrubbed, open_idx)
            if end < 0:
                continue
            tail = scrubbed[end:end + 80]
            ret = ""
            rm = re.match(r"\s*:\s*([\w<>?,.\[\] |]+?)(?=\s*(?:\{|=>|\n|$))", tail)
            if rm:
                ret = rm.group(1).strip()
            add(name, params_text, ret, f"{name}({params_text})")
    return specs


def _call_arguments(scrubbed: str, open_idx: int) -> Optional[tuple[list[str], int]]:
    """Argumentele unui apel de la `open_idx` (paranteza deschisă).

    Întoarce (segmente, poziția de după paranteza închisă) sau None când
    parantezele nu se echilibrează (apel neparsabil — verificarea tace).
    Lambda-ul final Kotlin (`metodă(...) { ... }`) contează ca un argument
    pozițional în plus (ultimul parametru funcțional)."""
    depth = 0
    for i in range(open_idx, len(scrubbed)):
        ch = scrubbed[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                inner = scrubbed[open_idx + 1:i]
                args = _split_top_level(inner) if inner.strip() else []
                end = i + 1
                j = end
                while j < len(scrubbed) and scrubbed[j] in " \t":
                    j += 1
                if j < len(scrubbed) and scrubbed[j] == "{":
                    args = args + ["<trailing lambda>"]
                return args, end
    return None


_RESULT_MEMBERS = ("isSuccess", "isFailure", "getOrNull", "getOrThrow",
                   "exceptionOrNull")


def _arity_type_problems(display: str, method: str, specs: list[dict],
                         args: list[str], suffix: str,
                         return_use: str) -> list[str]:
    """Problemele de număr/tip pentru un apel concret (PR #35).

    `return_use` = membrul Result folosit pe rezultat ("" dacă niciunul).
    Se semnalează doar dacă NICIUN overload nu acceptă apelul."""
    problems: list[str] = []
    positional = 0
    named: list[str] = []
    spread = False
    for arg in args:
        a = arg.strip()
        if a.startswith("*"):
            spread = True
            continue
        nm = re.match(r"^(\w+)\s*=(?!=)", a) if suffix in (".kt", ".py") else None
        if nm:
            named.append(nm.group(1))
        else:
            positional += 1
    provided = positional + len(named)

    def accepts(spec: dict) -> bool:
        params = spec["params"]
        required = sum(1 for p in params if p["required"])
        if provided < required:
            return False
        if not spec["variadic"] and not spread and provided > len(params):
            return False
        names = {p["name"] for p in params if p["name"]}
        if named and names and not set(named) <= names:
            return False
        return True

    if not any(accepts(s) for s in specs):
        spec = specs[0]
        params = spec["params"]
        required_names = [p["name"] or "?" for p in params if p["required"]]
        all_names = [p["name"] or "?" for p in params]
        if provided < len(required_names):
            detail_ro = (f"lipsesc argumente obligatorii "
                         f"({', '.join(required_names)}) — apelul dă "
                         f"{provided} din {len(params)}")
            detail_en = (f"missing required argument(s) "
                         f"({', '.join(required_names)}); the call passes "
                         f"{provided} of {len(params)}")
        elif named and {p['name'] for p in params if p['name']} and \
                not set(named) <= {p['name'] for p in params if p['name']}:
            detail_ro = (f"argumente numite necunoscute "
                         f"({', '.join(named)}); parametrii reali: "
                         f"{', '.join(all_names)}")
            detail_en = (f"unknown named argument(s) ({', '.join(named)}); "
                         f"real parameters: {', '.join(all_names)}")
        else:
            detail_ro = (f"prea multe argumente ({provided} date, "
                         f"{len(params)} parametri reali)")
            detail_en = (f"too many arguments ({provided} passed, "
                         f"{len(params)} real parameters)")
        problems.append(
            f"[cross-file] Apelul {display}.{method}() are numărul/tipul "
            f"de argumente greșit: {detail_ro}. Semnătura reală: "
            f"{spec['signature']}. / Call {display}.{method}() has wrong "
            f"arguments: {detail_en}. Real signature: {spec['signature']}.")
    if return_use:
        for spec in specs:
            ret = spec["return_type"]
            if ret and "Result" not in ret and len(ret) > 1:
                problems.append(
                    f"[cross-file] Rezultatul lui {display}.{method}() e "
                    f"`{ret}`, nu Result — `.{return_use}` nu există pe el. "
                    f"Tratează rezultatul după tipul real (null/verificare "
                    f"de existență), nu ca Result. / {display}.{method}() "
                    f"returns `{ret}`, not Result — `.{return_use}` does "
                    f"not exist on it. Handle the real return type.")
                break
    return problems


def _cross_file_call_problems(project_dir: str, rel: str,
                              code: str) -> tuple[list[str], list[str]]:
    """Verificare programatică între fișiere: chemări `Vecin.metodă()` inexistente.

    Cercul contract↔realitate (WizMusic, 2026-12-19): contractul cerea
    `YtdlManager.downloadSong`, fișierul reparat avea alt nume, modelul
    asculta contractul, reviewer-ul asculta fișierul — 5 încercări arse.
    Verificarea asta rupe cercul determinist, fără Gemini: extrage
    metodele reale din fișierele vecine de pe disc și semnalează chemările
    către metode absente, numind metodele reale disponibile. Nu semnalează
    metode definite oriunde în proiect (extensii), metode moștenite comune
    sau receptori care nu sunt clase/module ale proiectului.
    Întoarce (probleme, fișierele vecine implicate)."""
    suffix = Path(rel).suffix.lower()
    if suffix not in (".kt", ".java", ".py", ".js", ".ts", ".cpp", ".cc", ".cxx"):
        return [], []
    peers: dict[str, dict] = {}  # cheie: nume clasă/modul, minuscule
    peer_types: dict[str, dict] = {}  # PR #33: nume tip (minuscule) -> {kind, rel, display}
    # Extensii Kotlin reale (`fun Vecin.metodă(...)`) nu se semnalează.
    # PR #41 (precizare): scutirea veche „definit oriunde în proiect"
    # masca metode inventate pe singletoni — `MusicPlayerManager.play()`
    # trecea pentru că un `play` exista în altă clasă. Doar extensia
    # pe receptor scutește acum.
    global_defined: set[str] = set()
    for sig in _extract_signatures(rel, code):
        ext = re.search(r"\bfun\s+(?:[\w<>]+\.)(\w+)\s*\(", sig)
        if ext:
            global_defined.add(ext.group(1))
    for ext in re.finditer(r"\bfun\s+(?:[\w<>]+\.)(\w+)\s*\(", code):
        global_defined.add(ext.group(1))
    for peer_rel in list_project_files(project_dir, limit=300):
        if peer_rel == rel or Path(peer_rel).suffix.lower() not in (
                ".kt", ".java", ".py", ".js", ".ts", ".cpp", ".cc", ".cxx", ".h", ".hpp"):
            continue
        try:
            path = safe_join(project_dir, peer_rel)
            if not path.is_file() or path.stat().st_size > MAX_MAP_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        for ext in re.finditer(r"\bfun\s+(?:[\w<>]+\.)(\w+)\s*\(", text):
            global_defined.add(ext.group(1))
        for decl in _type_declarations(peer_rel, text):
            peer_types.setdefault(decl["name"].lower(),
                                  {"kind": decl["kind"], "rel": peer_rel,
                                   "display": decl["name"]})
        methods: dict[str, str] = {}
        class_names: list[str] = []
        for sig in _extract_signatures(peer_rel, text):
            m = re.search(r"(?:class|interface|object|struct|enum)\s+(\w+)", sig)
            if m:
                class_names.append(m.group(1))
            fn = re.search(r"\b([A-Za-z_]\w*)\s*\(", sig)
            if fn and fn.group(1) not in class_names:
                methods.setdefault(fn.group(1), sig)
        specs = _peer_method_specs(peer_rel, text)
        # PR #36: existența se judecă pe semnăturile complete — metodele
        # parsate în specs (inclusiv cele pe mai multe linii, pe care
        # regexul de semnături le poate rata) intră și ele în hartă.
        for spec_name, spec_list in specs.items():
            if spec_list:
                methods.setdefault(spec_name, spec_list[0]["signature"])
        if not methods:
            continue
        entry = {"rel": peer_rel, "methods": methods, "specs": specs,
                 "classes": set(class_names)}
        for name in class_names + [Path(peer_rel).stem]:
            peers.setdefault(name.lower(), {**entry, "display": name})

    # Fără șiruri de caractere și comentarii: chemările din text nu contează.
    scrubbed = re.sub(r'"""[\s\S]*?"""', '""', code)
    scrubbed = re.sub(r'"(?:\\.|[^"\\])*"', '""', scrubbed)
    scrubbed = re.sub(r"'(?:\\.|[^'\\])*'", "''", scrubbed)
    scrubbed = re.sub(r"//[^\n]*", "", scrubbed)
    scrubbed = re.sub(r"/\*[\s\S]*?\*/", "", scrubbed)

    problems: list[str] = []
    peer_rels: list[str] = []
    # PR #33: instanțierea unui tip neinstanțiabil al unui vecin (cazul real:
    # `YtdlManager()` pe un `object` Kotlin — singleton). Motivul e numit în
    # română, corecția în engleză pentru model. Tipurile definite chiar în
    # fișierul candidat nu se semnalează.
    own_names = {d["name"].lower() for d in _type_declarations(rel, code)}
    own_names |= {n.lower() for n in _defined_symbol_names(rel, code)}
    instantiation_problems: list[str] = []
    for key_name, info in peer_types.items():
        if key_name in own_names:
            continue
        display, kind = info["display"], info["kind"]
        hit = False
        if suffix in (".kt", ".kts") and kind in ("object", "interface", "enum class", "abstract class"):
            hit = bool(re.search(rf"(?<![\w.:]){re.escape(display)}\s*\(", scrubbed))
        elif suffix == ".java" and kind in ("interface", "enum", "abstract class"):
            hit = bool(re.search(rf"\bnew\s+{re.escape(display)}\s*\(", scrubbed))
        if not hit:
            continue
        if kind == "object":
            reason = (f"[cross-file] {display} e declarat `object` (singleton) în "
                      f"{info['rel']} — nu se instanțiază cu {display}(); "
                      f"folosește-l direct ({display}.metodă()). "
                      f"/ {display} is a Kotlin object (singleton) in {info['rel']}: "
                      f"use it directly, never instantiate it.")
        elif kind == "interface":
            reason = (f"[cross-file] {display} e o interfață în {info['rel']} — "
                      f"nu se instanțiază direct; folosește o implementare existentă. "
                      f"/ {display} is an interface in {info['rel']}: "
                      f"do not instantiate it directly.")
        elif kind == "abstract class":
            reason = (f"[cross-file] {display} e o clasă abstractă în {info['rel']} — "
                      f"nu se instanțiază direct; folosește o subclasă existentă. "
                      f"/ {display} is an abstract class in {info['rel']}: "
                      f"do not instantiate it directly.")
        else:
            reason = (f"[cross-file] {display} e un enum în {info['rel']} — "
                      f"nu se instanțiază; folosește valorile lui. "
                      f"/ {display} is an enum in {info['rel']}: "
                      f"do not instantiate it; use its values.")
        instantiation_problems.append(reason)
        if info["rel"] not in peer_rels:
            peer_rels.append(info["rel"])
    # PR #35: variabilele locale cu tip de vecin (`val musicPlayerManager =
    # MusicPlayerManager`, `val ytdlManager: YtdlManager = ...`, Java
    # `MusicPlayerManager player = ...`, Python `mgr = Manager()`, JS
    # `const mgr = new Manager()`) — apelurile prin ele se verifică la fel
    # ca apelurile prin numele clasei (cazul real: playNext() fără context).
    var_types: dict[str, str] = {}
    for vm in re.finditer(
            r"\b(?:val|var)\s+(\w+)\s*(?::\s*([\w<>?]+))?\s*=\s*(\w+)(?!\s*\.)",
            scrubbed):
        # RHS urmat de `.` e un apel de metodă (`val result =
        # ytdlManager.downloadSong(...)`), nu referința la singleton:
        # tipul variabilei e tipul de întoarcere, nu YtdlManager.
        type_name = (vm.group(2) or vm.group(3) or "").split("<")[0].rstrip("?")
        if type_name.lower() in peers:
            var_types[vm.group(1).lower()] = type_name.lower()
    for vm in re.finditer(r"\b([A-Z]\w*)\s+(\w+)\s*=", scrubbed):
        if vm.group(1).lower() in peers:
            var_types.setdefault(vm.group(2).lower(), vm.group(1).lower())
    for vm in re.finditer(
            r"\b(\w+)\s*=\s*(?:new\s+)?(?:\w+\.)?([A-Z]\w*)\s*\(", scrubbed):
        if vm.group(2).lower() in peers:
            var_types.setdefault(vm.group(1).lower(), vm.group(2).lower())

    seen: set[tuple[str, str]] = set()
    arity_problems: list[str] = []
    arity_seen: set[tuple[str, str, str]] = set()
    for cm in re.finditer(
            r"(?<![\w.])([A-Za-z_]\w*)\s*\.\s*([A-Za-z_]\w*)\s*\(", scrubbed):
        receiver, method = cm.group(1), cm.group(2)
        if receiver in ("this", "super", "self", "cls"):
            continue
        peer = peers.get(receiver.lower()) or peers.get(
            var_types.get(receiver.lower(), ""))
        if peer is None:
            continue
        # PR #54: player.PlayerController() e instanțierea clasei vecine,
        # chemare validă — nu metodă inexistentă.
        if method in peer.get("classes", set()):
            continue
        if method in peer["methods"]:
            # PR #35: metoda există — verificăm numărul de argumente și
            # folosirea tipului de întoarcere (cazurile reale: playNext()
            # fără context, downloadSong cu 3/4 argumente, File? tratat
            # ca Result).
            specs = peer.get("specs", {}).get(method) or []
            if specs:
                open_idx = scrubbed.find("(", cm.start())
                parsed = _call_arguments(scrubbed, open_idx)
                if parsed is not None:
                    args, end = parsed
                    return_use = ""
                    chained = re.match(
                        r"\s*\.\s*(\w+)", scrubbed[end:end + 40])
                    if chained and chained.group(1) in _RESULT_MEMBERS:
                        return_use = chained.group(1)
                    if not return_use:
                        assign = re.search(
                            r"(?:val|var|let|const)?\s*(\w+)\s*=\s*$",
                            scrubbed[max(0, cm.start() - 60):cm.start()])
                        if assign:
                            var = assign.group(1)
                            use = re.search(
                                rf"\b{re.escape(var)}\s*\.\s*"
                                rf"({'|'.join(_RESULT_MEMBERS)})\b",
                                scrubbed[end:])
                            if use:
                                return_use = use.group(1)
                    for prob in _arity_type_problems(
                            peer["display"], method, specs, args,
                            suffix, return_use):
                        akey = (peer["rel"], method, prob[:60])
                        if akey not in arity_seen:
                            arity_seen.add(akey)
                            arity_problems.append(prob)
                            if peer["rel"] not in peer_rels:
                                peer_rels.append(peer["rel"])
            continue
        if (method in global_defined
                or method in _CROSSFILE_COMMON_METHODS
                or re.fullmatch(r"component\d+", method)):
            continue
        key = (peer["rel"], method)
        if key in seen:
            continue
        seen.add(key)
        # PR #36: lista metodelor reale e completă (publice întâi) — tăierea
        # la 12 ascundea metode reale (getDuration) și modelul învăța că nu
        # există, în timp ce cerința i-o cerea.
        real = ", ".join(_public_first(list(peer["methods"].values())))
        problems.append(
            f"[cross-file] {peer['display']}.{method}() does not exist in "
            f"{peer['rel']}. Real methods there: {real}. Use a real method "
            f"that fulfills the intent, or stub the logic without referencing "
            f"the absent name. Do NOT call {method}.")
        if peer["rel"] not in peer_rels:
            peer_rels.append(peer["rel"])
    return (instantiation_problems + arity_problems + problems)[:5], peer_rels


# --------------------------------------------------------------------------- #
# Plase funcționale între fișiere (PR #30): capacități nelegate, descărcare
# cinstită, progres normalizat o singură dată. Cazurile reale (WizMusic,
# 2026-12-20): build verde + scor 1000, dar setPlaylist/removeSongFromLibrary
# nechemate niciodată (next/prev fără efect, ștergerea lăsa melodia în
# listă), downloadSong raporta succes pe un .m4a presupus, iar progresul
# era înmulțit de două ori cu 100. Structura trecea; funcționalitatea nu.
# --------------------------------------------------------------------------- #

_SOURCE_SUFFIXES = (".kt", ".java", ".py", ".js", ".ts", ".cpp", ".cc", ".cxx", ".h", ".hpp")

# Metode chemate de framework (cicluri de viață, callback-uri de adapter/
# listener, convenții) — nu sunt capacități nelegate, chiar dacă niciun
# fișier al proiectului nu le cheamă explicit.
_CAPABILITY_EXEMPT_NAMES = {
    "main", "run", "call", "invoke", "iterator", "hasNext", "next", "remove",
    "add", "clear", "get", "set", "contains", "size", "length", "isEmpty",
    "isNotEmpty", "onCreate", "onDestroy", "onResume", "onPause", "onStart",
    "onStop", "onRestart", "onCreateView", "onViewCreated", "onDestroyView",
    "onAttach", "onDetach", "onActivityResult", "onRequestPermissionsResult",
    "onCreateViewHolder", "onBindViewHolder", "getItemCount",
    "getItemViewType", "onCreateOptionsMenu", "onOptionsItemSelected",
    "onBackPressed", "onSaveInstanceState", "onRestoreInstanceState",
    "onNewIntent", "onConfigurationChanged", "onLowMemory", "onTrimMemory",
    "onWindowFocusChanged", "onAttachedToWindow", "onDetachedFromWindow",
    "onMeasure", "onLayout", "onDraw", "onTouchEvent", "onClick",
    "onLongClick", "beforeTextChanged", "onTextChanged", "afterTextChanged",
    "onProgressChanged", "onStartTrackingTouch", "onStopTrackingTouch",
    "onTabSelected", "onTabUnselected", "onTabReselected",
}

_PROVIDER_DIR_HINTS = {
    "model", "models", "data", "service", "services", "manager", "managers",
    "repository", "repositories", "store", "stores", "engine", "player",
    "client", "api", "helper", "helpers", "util", "utils",
}
_PROVIDER_STEM_HINTS = (
    "manager", "service", "repository", "store", "model", "engine",
    "player", "client", "helper",
)


def _scrub_strings_comments(code: str) -> str:
    """Cod fără șiruri și comentarii: mențiunile din text nu sunt chemări."""
    scrubbed = re.sub(r'"""[\s\S]*?"""', '""', code or "")
    scrubbed = re.sub(r"'''[\s\S]*?'''", "''", scrubbed)
    scrubbed = re.sub(r'"(?:\\.|[^"\\])*"', '""', scrubbed)
    scrubbed = re.sub(r"'(?:\\.|[^'\\])*'", "''", scrubbed)
    scrubbed = re.sub(r"//[^\n]*", "", scrubbed)
    scrubbed = re.sub(r"/\*[\s\S]*?\*/", "", scrubbed)
    scrubbed = re.sub(r"#[^\n]*", "", scrubbed)
    return scrubbed


def _is_test_file(rel: str) -> bool:
    p = rel.replace("\\", "/").lower()
    name = Path(rel).name
    return ("/test/" in p or "/tests/" in p or "/androidtest/" in p
            or name.startswith("test_") or name.endswith("_test.py")
            or name.endswith(("Test.kt", "Tests.kt", "Test.java", "Tests.java")))



# ----- PR #60: convenția proiectului decide fișierele de lucru ---------- #
# Cazul real (2026-12-26): proiectul de muzică pe drumul Python -> APK
# (main.py/ui.json/app.json, APK compilat, checkpoint închis) a fost
# reverificat și plasele/auditul au deschis muncă pe fișierele vechi
# Kotlin rămase în repo din WizMusic-ul abandonat (MainActivity.kt,
# activity_main.xml, manageri Kotlin). Convenția detectată pe disc e
# adevărul: fișierele din afara ei sunt ignorate, niciodată reparate.
_PY_ANDROID_ROOT_FILES = {"main.py", "ui.json", "app.json", "requirements.txt"}
_KOTLIN_SUFFIXES = {".kt", ".java", ".xml", ".gradle", ".kts", ".properties"}


def _convention_kind(project_dir: str, project_type: str = "") -> str:
    """"python_android", "kotlin" sau "" (alt tip: fără filtrare)."""
    detected = detect_project_type(project_dir) if project_dir else None
    detected_type = detected[0] if detected else ""
    if is_python_android(detected_type):
        return "python_android"
    if is_native_android(detected_type):
        return "kotlin"
    # Fără dovadă tare pe disc, tipul selectat singur nu șterge fișiere:
    # un proiect doar-Kotlin (fără ui.json/app.json) rămâne Kotlin chiar
    # dacă selectorul spune «Android», și invers.
    files = list_project_files(project_dir, limit=300) if project_dir else []
    has_python = any(Path(f).suffix.lower() == ".py" for f in files)
    has_kotlin = any(Path(f).suffix.lower() in (".kt", ".java")
                     for f in files)
    if is_python_android(project_type) and has_python:
        return "python_android"
    if is_native_android(project_type) and has_kotlin:
        return "kotlin"
    if has_kotlin and not has_python:
        return "kotlin"
    if has_python and not has_kotlin and is_python_android(project_type):
        return "python_android"
    return ""


def _is_convention_file(rel: str, kind: str) -> bool:
    """Fișierul aparține convenției? Fără convenție, totul aparține."""
    if not kind:
        return True
    rel_posix = str(rel).replace("\\", "/")
    suffix = Path(rel_posix).suffix.lower()
    if kind == "python_android":
        if rel_posix in _PY_ANDROID_ROOT_FILES:
            return True
        # Modulele Python ale proiectului; arborele vechi Android
        # (app/src/main/java/...) nu e convenția robotului.
        return suffix == ".py" and not rel_posix.startswith("app/src/")
    # kotlin vechi: sursele Android; Python-ul rămas nu poluează.
    if rel_posix in _PY_ANDROID_ROOT_FILES or suffix == ".py":
        return False
    return suffix in _KOTLIN_SUFFIXES or suffix not in _SOURCE_SUFFIXES


def _is_foreign_convention_file(rel: str, kind: str) -> bool:
    """Fișier-sursă al celeilalte convenții (numărat ca ignorat)."""
    if not kind or _is_convention_file(rel, kind):
        return False
    rel_posix = str(rel).replace("\\", "/")
    suffix = Path(rel_posix).suffix.lower()
    if kind == "python_android":
        return suffix in _KOTLIN_SUFFIXES or rel_posix.startswith("app/src/")
    return suffix == ".py" or rel_posix in _PY_ANDROID_ROOT_FILES


def _filter_convention_files(files: list[str], project_dir: str,
                             project_type: str = "",
                             ) -> tuple[list[str], list[str]]:
    """(fișierele convenției, fișierele vechi ignorate)."""
    kind = _convention_kind(project_dir, project_type)
    if not kind:
        return list(files), []
    kept = [f for f in files if _is_convention_file(f, kind)]
    ignored = [f for f in files if _is_foreign_convention_file(f, kind)]
    return kept, ignored


def _ignored_convention_line(ignored: list[str]) -> str:
    return (f"ℹ Fișiere vechi în afara convenției ignorate: {len(ignored)} "
            "(nu deschid muncă pe ele).")


def _read_project_sources(project_dir: str,
                          project_type: str = "") -> dict[str, str]:
    """{rel: text} pentru fișierele-sursă ale convenției (citire sigură).

    PR #60: fișierele vechi din afara convenției (Kotlin într-un proiect
    Python-Android sau invers) nu intră în plase/audit."""
    sources: dict[str, str] = {}
    files, _ignored = _filter_convention_files(
        list_project_files(project_dir, limit=300), project_dir, project_type)
    for rel in files:
        if Path(rel).suffix.lower() not in _SOURCE_SUFFIXES:
            continue
        try:
            path = safe_join(project_dir, rel)
            if not path.is_file() or path.stat().st_size > MAX_MAP_FILE_BYTES:
                continue
            sources[rel] = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
    return sources


def _capability_provider_files(files: list[str], project_type: str) -> set[str]:
    """Fișierele care oferă capacități: modele + manageri/servicii (etapele 2–3).

    La Android, etapa de bază a schemei PR #24 (2 modele, 3 manageri);
    în rest, indicii de drum/nume (manager/service/repository/model...).
    Fișierele de test nu sunt furnizori."""
    providers: set[str] = set()
    android_stages: dict[str, int] = {}
    if is_native_android(project_type):
        android_stages = classify_android_stages([{"path": f} for f in files])
    for rel in files:
        if _is_test_file(rel) or Path(rel).suffix.lower() not in _SOURCE_SUFFIXES:
            continue
        if android_stages:
            if android_stages.get(rel) in (2, 3):
                providers.add(rel)
            continue
        parts = [p.lower() for p in Path(rel).parts]
        stem = Path(rel).stem.lower()
        if any(p in _PROVIDER_DIR_HINTS for p in parts[:-1]):
            providers.add(rel)
        elif any(h in stem for h in _PROVIDER_STEM_HINTS):
            providers.add(rel)
    return providers


def _class_blocks(rel: str, text: str) -> list[tuple[str, int, int]]:
    """Blocurile claselor/obiectelor: [(nume, linie_start, linie_final)] (1-indexat)."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    suffix = Path(rel).suffix.lower()
    blocks: list[tuple[str, int, int]] = []
    if suffix == ".py":
        idx = 0
        while idx < len(lines):
            m = re.match(r"^(\s*)class\s+(\w+)", lines[idx])
            if not m:
                idx += 1
                continue
            base_indent = len(m.group(1))
            end = len(lines)
            for j in range(idx + 1, len(lines)):
                if lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip(" "))) <= base_indent:
                    end = j
                    break
            blocks.append((m.group(2), idx + 1, end))
            idx += 1
        return blocks
    decl_re = re.compile(r"\b(?:class|interface|object|enum\s+class|struct)\s+(\w+)")
    depth = 0
    open_stack: list[tuple[str, int, int]] = []  # (nume, linie_start, adâncime_bază)
    for idx, line in enumerate(lines, 1):
        m = decl_re.search(line)
        if m and "{" in line:
            open_stack.append((m.group(1), idx, depth))
        depth += line.count("{") - line.count("}")
        while open_stack and depth <= open_stack[-1][2]:
            name, start, _base = open_stack.pop()
            blocks.append((name, start, idx))
    return blocks


def _owner_at(blocks: list[tuple[str, int, int]], line_no: int, fallback: str) -> str:
    owner = fallback
    best_start = -1
    for name, start, end in blocks:
        if start <= line_no <= end and start > best_start:
            owner = name
            best_start = start
    return owner


def _public_capabilities(rel: str, text: str) -> list[dict]:
    """Metodele/funcțiile publice ale unui fișier furnizor.

    Conservator: doar declarații publice explicite (fără private/protected,
    fără override — callback-urile de framework sunt chemate de framework),
    fără extensii, fără constructori, fără nume scutite. Întoarce
    [{name, owner, signature, line}]."""
    suffix = Path(rel).suffix.lower()
    lines = (text or "").replace("\r\n", "\n").split("\n")
    blocks = _class_blocks(rel, text)
    stem = Path(rel).stem
    caps: list[dict] = []

    def add(name: str, line_no: int) -> None:
        if (not name or name in _CAPABILITY_EXEMPT_NAMES
                or name in _CROSSFILE_COMMON_METHODS
                or re.fullmatch(r"component\d+", name)
                or name.startswith("_") or name == "constructor"):
            return
        owner = _owner_at(blocks, line_no, stem)
        if name == owner:
            return  # constructor
        # Semnătura: linia declarației + continuări până la închiderea parantezei.
        sig_lines = [lines[line_no - 1].strip()]
        balance = sig_lines[0].count("(") - sig_lines[0].count(")")
        nxt = line_no
        while balance > 0 and nxt < len(lines) and len(sig_lines) < 4:
            sig_lines.append(lines[nxt].strip())
            balance += lines[nxt].count("(") - lines[nxt].count(")")
            nxt += 1
        caps.append({
            "name": name, "owner": owner,
            "signature": " ".join(sig_lines)[:220], "line": line_no,
        })

    if suffix == ".py":
        # Decoratori de framework: funcția e chemată de framework
        # (rute Flask/FastAPI, comenzi click, fixture-uri pytest,
        # callback-uri de eveniment), nu de codul proiectului.
        framework_dec = re.compile(
            r"^\s*@[\w.]*\b(?:route|get|post|put|delete|patch|command|"
            r"callback|event|listener|task|fixture|property|"
            r"on_event|websocket|api_route)\b")
        for idx, line in enumerate(lines, 1):
            m = re.match(r"^\s*(?:async\s+)?def\s+(\w+)\s*\(", line)
            if not m or (m.group(1).startswith("__") and m.group(1).endswith("__")):
                continue
            prev = [lines[j] for j in range(idx - 2, max(-1, idx - 5), -1)
                    if lines[j].strip().startswith("@")]
            if any(framework_dec.match(p) for p in prev):
                continue
            add(m.group(1), idx)
        return caps
    if suffix in (".cpp", ".cc", ".cxx", ".h", ".hpp"):
        # Metode în secțiunea public: a unei clase + funcții libere cu
        # corp. Scutiri: main (nume scutit), virtual/override (chemate
        # prin vtable de framework/bază), constructori (nume == clasă).
        in_public = False
        depth = 0
        for idx, line in enumerate(lines, 1):
            if re.match(r"^\s*public\s*:", line):
                in_public = True
            elif re.match(r"^\s*(?:private|protected)\s*:", line):
                in_public = False
            depth += line.count("{") - line.count("}")
            if depth <= 0:
                in_public = False
            m = re.match(
                r"^\s*(?:virtual\s+|static\s+|inline\s+|constexpr\s+)*"
                r"[\w:<>\*&]+\s+(?:\w+::)?(\w+)\s*\([^;]*\)\s*"
                r"(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?[{;]", line)
            if not m:
                continue
            if "virtual" in line or "override" in line:
                continue
            if depth > 0 and not in_public:
                continue  # metodă în afara secțiunii public
            add(m.group(1), idx)
        return caps
    if suffix == ".kt":
        decl = re.compile(
            r"^\s*(?P<mods>(?:(?:public|private|protected|internal|override|"
            r"suspend|inline|final|open|abstract|operator|infix|tailrec)\s+)*)"
            r"fun\s+(?:<[^>]+>\s*)?(?P<recv>[\w<>?,.\[\] ]+\.)?(?P<name>\w+)\s*\(")
        for idx, line in enumerate(lines, 1):
            m = decl.match(line)
            if not m:
                continue
            mods = m.group("mods") or ""
            if "private" in mods or "protected" in mods or "override" in mods:
                continue
            if m.group("recv"):
                continue  # extensie: chemarea ei e prin receptor, greu de dovedit
            add(m.group("name"), idx)
        return caps
    if suffix == ".java":
        decl = re.compile(
            r"^\s*(?P<mods>(?:public|private|protected|static|final|"
            r"synchronized|abstract|native|strictfp|\s)+?)\s*"
            r"[\w<>\[\],.?]+\s+(?P<name>\w+)\s*\(")
        for idx, line in enumerate(lines, 1):
            m = decl.match(line)
            if not m or "public" not in (m.group("mods") or ""):
                continue
            prev = next((lines[j].strip() for j in range(idx - 2, -1, -1)
                         if lines[j].strip()), "")
            if prev.startswith("@Override"):
                continue
            add(m.group("name"), idx)
        return caps
    if suffix in (".js", ".ts"):
        for idx, line in enumerate(lines, 1):
            m = re.match(r"^\s*export\s+(?:async\s+)?function\s+(\w+)\s*\(", line)
            if m:
                add(m.group(1), idx)
                continue
            # Funcții de nivel superior (exportate sau nu): capacități ale
            # fișierului furnizor. Referințele prin addEventListener/
            # onclick inline contează ca legare (corpusul include HTML).
            m = re.match(r"^(?:async\s+)?function\s+(\w+)\s*\(", line)
            if m:
                add(m.group(1), idx)
                continue
            m = re.match(
                r"^(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*"
                r"(?:async\s*)?\([^)]*\)\s*=>", line)
            if m:
                add(m.group(1), idx)
                continue
            m = re.match(
                r"^\s*(?P<mods>(?:public\s+|private\s+|protected\s+|static\s+|"
                r"async\s+|get\s+|set\s+)*)(?P<name>[A-Za-z_]\w*)\s*"
                r"\([^)]*\)\s*(?::[^{]+)?\{", line)
            if m and "private" not in (m.group("mods") or ""):
                # Doar metode în interiorul unei clase exportate.
                if any(start <= idx <= end for _n, start, end in blocks):
                    add(m.group("name"), idx)
        return caps
    return caps


def _unbound_capability_findings(project_dir: str, project_type: str = "") -> list[dict]:
    """Capacități publice scrise dar nechemate de niciun fișier al proiectului.

    Cazul real (WizMusic, 2026-12-20): MusicPlayerManager.setPlaylist și
    LibraryManager.removeSongFromLibrary existau, dar MainActivity nu le
    chema niciodată — next/prev fără efect, ștergerea lăsa melodia în
    listă. Build-ul era verde; funcționalitatea, moartă pe jumătate.

    „Chemată" = numele apare în codul curățat (fără șiruri/comentarii) al
    proiectului, în afara liniei de declarație: apeluri, referințe ::nume,
    referințe de atribut (callback-uri înregistrate) contează. Coliziunile
    de nume maschează (ratăm, nu semnalăm fals) — plasa e conservatoare."""
    sources = _read_project_sources(project_dir, project_type)
    if not sources:
        return []
    providers = _capability_provider_files(list(sources), project_type)
    if not providers:
        return []
    scrubbed = {rel: _scrub_strings_comments(text) for rel, text in sources.items()}
    corpus = "\n".join(scrubbed.values())
    # Referințele din HTML (onclick inline, <script> cu apeluri) leagă
    # capacitățile JS: corpusul de referințe include și paginile.
    for rel in list_project_files(project_dir, limit=300):
        if Path(rel).suffix.lower() not in (".html", ".htm"):
            continue
        try:
            path = safe_join(project_dir, rel)
            if path.is_file() and path.stat().st_size <= MAX_MAP_FILE_BYTES:
                corpus += "\n" + path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
    caps_by_file = {rel: _public_capabilities(rel, sources[rel])
                    for rel in providers}
    findings: list[dict] = []
    for rel in sorted(providers):
        for cap in caps_by_file[rel]:
            name = cap["name"]
            occurrences = len(re.findall(rf"\b{re.escape(name)}\b", corpus))
            # Scădem declarațiile (una per fișier furnizor cu același nume).
            decls = sum(1 for caps in caps_by_file.values()
                        if any(c["name"] == name for c in caps))
            if occurrences - decls > 0:
                continue  # referită undeva: legată
            findings.append({
                "rel": rel, "owner": cap["owner"], "method": name,
                "signature": cap["signature"],
            })
            if len(findings) >= 8:
                return findings
    return findings


_PROGRESS_PERCENT_RE = re.compile(
    r"(?i)(procent|percent|0\s*[-–—]\s*100|0\.0f?\s*[-–—]\s*100)")
_PROGRESS_FRACTION_RE = re.compile(
    r"(?i)(0\.0f?\s*[-–—]\s*1\.0f?|fracți|fraction)")
_PROGRESS_PRODUCER_RE = re.compile(
    r"(?i)(onProgress\s*\(|progressCallback|DownloadCallback)")
_PROGRESS_WORD_RE = re.compile(r"(?i)progress|progres")


def _double_progress_findings(project_dir: str, project_type: str = "") -> list[dict]:
    """Progres înmulțit de două ori cu 100 (sau fracție neconvertită).

    Cazul real (WizMusic, 2026-12-20): callback-ul youtubedl-android dă
    deja procent 0–100 (documentat „procent" în YtdlManager), dar
    SearchAdapter făcea `(state.progress * 100).toInt()` cu max=100 —
    bara sărea la plin de la 1%.

    Conservator: semnalăm doar cu dovadă de unitate — producătorul (fișier
    furnizor care invocă un callback de progres) își documentează unitatea;
    consumatorul (widget cu .progress/.max) o contrazice. Fără documentație
    de unitate, nu semnalăm (checklist-ul de review rămâne plasa)."""
    sources = _read_project_sources(project_dir, project_type)
    if not sources:
        return []
    providers = _capability_provider_files(list(sources), project_type)
    producer_unit: Optional[str] = None
    producer_rel = ""
    for rel in sorted(providers):
        text = sources[rel]
        is_producer = bool(_PROGRESS_PRODUCER_RE.search(text)) or (
            bool(re.search(r"\bexecute\s*\(", text))
            and bool(_PROGRESS_WORD_RE.search(text)))
        if not is_producer:
            continue
        has_percent = bool(_PROGRESS_PERCENT_RE.search(text))
        has_fraction = bool(_PROGRESS_FRACTION_RE.search(text))
        if has_percent == has_fraction:
            continue  # ambiguu sau nedocumentat: nu ghicim
        unit = "percent" if has_percent else "fraction"
        if producer_unit is not None and producer_unit != unit:
            return []  # producători în dezacord: conservator, tăcem
        producer_unit = unit
        producer_rel = rel
    if producer_unit is None:
        return []
    findings: list[dict] = []
    for rel, text in sorted(sources.items()):
        if _is_test_file(rel) or ".progress" not in text:
            continue
        scrubbed = _scrub_strings_comments(text)
        x100 = re.search(
            r"\.progress\s*=\s*\(?\s*[\w.]*[Pp]rogress\w*\s*\*\s*100(?:\.0)?\b",
            scrubbed)
        direct = re.search(
            r"\.progress\s*=\s*\(?\s*[\w.]*[Pp]rogress\w*\s*(?:\.toInt\(\)|\.roundToInt\(\))?\s*$",
            scrubbed, re.M)
        if producer_unit == "percent" and x100:
            findings.append({"rel": rel, "kind": "percent_x100",
                             "producer_rel": producer_rel})
        elif (producer_unit == "fraction" and direct and not x100
              and re.search(r"\.max\s*=\s*100\b", scrubbed)):
            findings.append({"rel": rel, "kind": "fraction_direct",
                             "producer_rel": producer_rel})
    return findings


def _net_task_contract(project_dir: str, rel: str, description: str,
                       req_descs: list[str], depends_on: list[str]) -> dict:
    """Task de reparație din plasele locale, cu contractul fișierului păstrat.

    Contractul existent rămâne (exporturile lui sunt datoria fișierului);
    cerințele de legare se adaugă cu numerotare continuată, fără duplicate.
    Fără contract pe disc, exporturile se extrag din codul real."""
    existing = load_step_contract(project_dir, rel)
    if isinstance(existing, dict) and existing:
        contract = dict(existing)
        reqs = [dict(r) for r in contract.get("requirements") or [] if isinstance(r, dict)]
        for desc in req_descs:
            reqs.append({"id": "", "desc": desc})
        # Deduplicare pe similaritate (PR #32): cerințele de legare aproape
        # identice cu cele din contract nu umflă sarcina a doua oară.
        reqs, _removed = dedupe_requirements(reqs)
        contract["requirements"] = reqs
        deps = list(contract.get("depends_on") or [])
        for d in depends_on:
            if d not in deps:
                deps.append(d)
        contract["depends_on"] = deps
    else:
        code = ""
        try:
            target = safe_join(project_dir, rel)
            if target.is_file():
                code = target.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            code = ""
        exports = [s for s in _extract_signatures(rel, code)
                   if not s.startswith("ids:")][:20] if code else []
        contract = {
            "file_path": rel,
            "purpose": description,
            "depends_on": list(depends_on),
            "exports": exports,
            "requirements": [{"id": f"R{i}", "desc": d}
                             for i, d in enumerate(req_descs, 1)],
            "constraints": [],
        }
    req_text = "\n".join(f"{r['id']}: {r['desc']}" for r in contract["requirements"])
    return {
        "path": rel,
        "description": description,
        "requirements": req_text or description,
        "depends_on": list(contract.get("depends_on") or []),
        "contract": contract,
        "estimated_lines": 0,
    }


def _wiring_requirement(finding: dict) -> str:
    """Cerința de legare pentru o capacitate nelegată (cu indiciu de intenție)."""
    owner = finding["owner"]
    method = finding["method"]
    sig = finding["signature"]
    low = method.lower()
    if "playlist" in low:
        action = ("When a song/item is tapped for playback, call "
                  f"{owner}.{method}(...) with the current list and the "
                  "tapped index BEFORE starting playback, so next/previous "
                  "and auto-advance work.")
    elif low.startswith(("remove", "delete")):
        action = ("The delete action must call "
                  f"{owner}.{method}(...) so the stored record is removed "
                  "together with the file, then refresh the list. Deleting "
                  "only the file is not enough.")
    elif "filter" in low or "search" in low:
        action = ("The filter/search UI must call "
                  f"{owner}.{method}(...) instead of reimplementing the "
                  "filtering inline.")
    else:
        action = (f"Wire {owner}.{method} to the user action it exists for "
                  "in this file: call it where that action happens "
                  "(playback start sets the playlist and index first; "
                  "delete removes the stored record and the file, then "
                  "refreshes; filter/search calls the filter capability).")
    return f"{action} Capability: `{sig}`. Do not delete the capability."


def _web_overlap_findings(project_dir: str, project_type: str = "") -> list[dict]:
    """Secțiuni Web suprapuse: elemente comutate din JS, vizibile toate.

    Echivalentul Web al suprapunerii FrameLayout (PR #29): secțiunile
    comutate prin style.display din JS trebuie să pornească cu exact
    una vizibilă în HTML — celelalte cu hidden/display:none. Semnalăm
    doar id-urile dovedit comutate (getElementById/querySelector +
    style.display în același fișier JS)."""
    if _convention_kind(project_dir, project_type):
        return []  # PR #60: nu e proiect Web, fișierele vechi nu contează
    sources = _read_project_sources(project_dir, project_type)
    toggled: set[str] = set()
    for rel, text in sources.items():
        if Path(rel).suffix.lower() not in (".js", ".ts"):
            continue
        if "style.display" not in text:
            continue
        for m in re.finditer(
                r"getElementById\s*\(\s*['\"]([\w-]+)['\"]|"
                r"querySelector\s*\(\s*['\"]#([\w-]+)['\"]", text):
            toggled.add(m.group(1) or m.group(2))
    if len(toggled) < 2:
        return []
    findings: list[dict] = []
    for rel in list_project_files(project_dir, limit=300):
        if Path(rel).suffix.lower() not in (".html", ".htm"):
            continue
        try:
            path = safe_join(project_dir, rel)
            if not path.is_file() or path.stat().st_size > MAX_MAP_FILE_BYTES:
                continue
            html = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        visible: list[str] = []
        for m in re.finditer(
                r"<(\w+)\b([^>]*\bid\s*=\s*['\"]([\w-]+)['\"][^>]*)>",
                html, re.I):
            attrs = m.group(2)
            eid = m.group(3)
            if eid not in toggled:
                continue
            hidden = bool(re.search(r"\bhidden\b", attrs, re.I)) or bool(
                re.search(r"display\s*:\s*none", attrs, re.I)) or bool(
                re.search(r"class\s*=\s*['\"][^'\"]*\b(?:hidden|d-none)\b",
                          attrs, re.I))
            if not hidden:
                visible.append(eid)
        if len(visible) > 1:
            findings.append({"rel": rel, "visible": visible})
    return findings


# --------------------------------------------------------------------------- #
# Ajungibilitatea drumurilor de acțiune (PR #35)
#
# Cazul real (WizMusic, 2026-12-21, commit 3074025): plasa de capacități
# număra apelul textual, dar „legat" nu înseamnă „ajungibil de utilizator" —
# performSearch era definită dar nechemată de niciun declanșator, filtrul
# bibliotecii nu avea listener, TabLayout-ul nu avea taburi, iar redarea
# chema togglePlayPause în loc de playSong (playSong era chemat doar intern
# în MusicPlayerManager, deci plasa îl vedea „legat"). Aici construim
# închiderea de ajungibilitate: rădăcini = metodele de ciclu de viață,
# declanșatoarele UI înregistrate, callback-urile de adaptor și handler-ele
# din XML/HTML; o metodă e ajungibilă dacă e chemată dintr-o rădăcină sau
# dintr-o metodă ajungibilă. Conservator: numele referite oriunde altundeva
# în proiect nu se semnalează (ratăm, nu semnalăm fals).
# --------------------------------------------------------------------------- #

_LIFECYCLE_ROOT_NAMES = {
    "main", "onCreate", "onStart", "onResume", "onPause", "onStop",
    "onDestroy", "onRestart", "onCreateView", "onViewCreated",
    "onActivityResult", "onRequestPermissionsResult", "onOptionsItemSelected",
    "onCreateOptionsMenu", "onBackPressed", "onNewIntent", "onAttach",
    "onDetach", "onDestroyView", "onSaveInstanceState",
    "onRestoreInstanceState", "onConfigurationChanged",
}

_TRIGGER_PATTERNS = (
    "setOnClickListener", "setOnLongClickListener", "setOnTouchListener",
    "setOnEditorActionListener", "addTextChangedListener",
    "addOnTabSelectedListener", "setOnItemClickListener",
    "setOnItemSelectedListener", "setOnCheckedChangeListener",
    "setOnSeekBarChangeListener", "setOnRefreshListener",
    "addOnScrollListener", "setOnQueryTextListener", "observe(",
    "setOnItemLongClickListener", "setNavigationItemSelectedListener",
    "addEventListener", "setOnClickListener", "setOnKeyListener",
)

# Declanșatoare Python (tkinter/Qt/CLI): numele pasate ca callback sunt rădăcini.
_PY_CALLBACK_KWARGS = ("command=", "bind(", ".connect(", "after(", "on_click",
                      "on_press", "callback=", "handler=")


def _camel_from_id(view_id: str) -> str:
    parts = view_id.split("_")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def _glue_files(sources: dict[str, str], entry_file: str) -> list[str]:
    """Fișierele de legătură/intrare unde trăiesc declanșatoarele UI."""
    glue: list[str] = []
    if entry_file and entry_file in sources:
        glue.append(entry_file)
    for rel in sorted(sources):
        name = Path(rel).name
        if name.endswith(("Activity.kt", "Activity.java", "Fragment.kt",
                          "Fragment.java")) and rel not in glue:
            glue.append(rel)
    if not glue:
        entry_names = ("main.py", "app.py", "main.js", "index.js", "app.js",
                       "main.ts", "index.ts", "Main.java", "main.cpp",
                       "main.cc", "main.cxx", "main.kt")
        for cand in entry_names:
            glue.extend(r for r in sorted(sources)
                        if Path(r).name == cand and r not in glue)
    return glue


def _reachable_methods(rel: str, text: str,
                       extra_roots: Optional[set[str]] = None) -> tuple[set[str], dict[str, str]]:
    """Închiderea de ajungibilitate a metodelor unui fișier.

    Întoarce (nume ajungibile, {nume: corp}). Rădăcini: ciclul de viață,
    override-urile, metodele referite în înregistrările de declanșatoare
    (inclusiv `::nume`), callback-urile Python (command=/bind/connect),
    handler-ele din XML/HTML (extra_roots) și — la Python — codul de nivel
    superior + blocul `if __name__`. Apoi, tranzitiv: o metodă chemată
    dintr-un corp ajungibil e ajungibilă (lambda-urile din corpurile
    rădăcină fac parte din corp, deci apelurile lor contează)."""
    suffix = Path(rel).suffix.lower()
    scrubbed = _scrub_strings_comments(text)
    bodies: dict[str, str] = {}
    for name, body, _line in _function_bodies(text, rel):
        bodies.setdefault(name, body)
    lines = (text or "").splitlines()
    roots: set[str] = set(extra_roots or set())
    for name in bodies:
        if name in _LIFECYCLE_ROOT_NAMES or name in _CAPABILITY_EXEMPT_NAMES:
            roots.add(name)
        # Convenția handler-elor Android/UI: metodele `onXxx` sunt
        # callback-uri înregistrate (onClick, onItemClick, onTabSelected,
        # onSongClick...) — rădăcini prin convenție. Un handler mort fără
        # înregistrare poate scăpa aici, dar plasele de câmpuri fără
        # listener și de capacități prind ruperea vizibilă utilizatorului.
        if re.match(r"^on[A-Z]", name):
            roots.add(name)
    # Override-uri: chemate de framework.
    for idx, line in enumerate(lines):
        if "override" in line or "@Override" in line:
            m = re.search(r"\bfun\s+(\w+)\s*\(|[\w<>\[\]]+\s+(\w+)\s*\(", line)
            if m:
                roots.add(m.group(1) or m.group(2))
            if "@Override" in line and idx + 1 < len(lines):
                m2 = re.search(r"[\w<>\[\]]+\s+(\w+)\s*\(", lines[idx + 1])
                if m2:
                    roots.add(m2.group(1))
    # Referințe ::nume și nume în zonele de declanșatoare.
    for name in bodies:
        if re.search(rf"::{re.escape(name)}\b", scrubbed):
            roots.add(name)
    for pattern in _TRIGGER_PATTERNS:
        for m in re.finditer(re.escape(pattern), scrubbed):
            zone = scrubbed[m.start():m.start() + 700]
            for name in bodies:
                if re.search(rf"\b{re.escape(name)}\s*\(", zone):
                    roots.add(name)
    if suffix == ".py":
        for kw in _PY_CALLBACK_KWARGS:
            for m in re.finditer(re.escape(kw), scrubbed):
                zone = scrubbed[m.start():m.start() + 200]
                for name in bodies:
                    if re.search(rf"\b{re.escape(name)}\b", zone):
                        roots.add(name)
        # Cod de nivel superior (în afara funcțiilor) + blocul __main__:
        # apelurile de acolo sunt rădăcini. Liniile de declarație
        # (def/class) nu sunt apeluri — `def dead_action():` nu își
        # cheamă singură funcția.
        top_level = "\n".join(
            line for line in scrubbed.splitlines()
            if line and not line[0].isspace()
            and not re.match(r"(?:async\s+)?(?:def|class)\s+", line))
        for name in bodies:
            if re.search(rf"\b{re.escape(name)}\s*\(", top_level):
                roots.add(name)
    if suffix in (".js", ".ts"):
        # Apeluri la nivel superior (în afara corpurilor de funcție).
        body_text = "\n".join(bodies.values())
        top_level = scrubbed
        for name in bodies:
            if re.search(rf"\b{re.escape(name)}\s*\(", top_level) and \
                    len(re.findall(rf"\b{re.escape(name)}\s*\(", top_level)) > \
                    len(re.findall(rf"\b{re.escape(name)}\s*\(", body_text)):
                roots.add(name)
    reachable: set[str] = set(roots) & set(bodies) | (roots - set(bodies))
    changed = True
    while changed:
        changed = False
        for name in list(reachable):
            body = bodies.get(name, "")
            for callee in bodies:
                if callee not in reachable and re.search(
                        rf"\b{re.escape(callee)}\s*\(", body):
                    reachable.add(callee)
                    changed = True
    return reachable, bodies


def _reachability_findings(project_dir: str, project_type: str,
                           entry_file: str,
                           sources: dict[str, str]) -> list[dict]:
    """Drumuri de acțiune moarte: metode definite, dar neajungibile.

    Patru feluri de constatări (cazurile reale WizMusic 2026-12-21):
    (a) metodă de acțiune în fișierul de legătură, nechemată din niciun
        declanșator (performSearch, filterLibrary);
    (b) capacitate de furnizor chemată doar din cod neajungibil sau doar
        intern în fișierul furnizor (playSong);
    (c) TabLayout fără taburi (nici TabItem în XML, nici addTab în cod);
    (d) câmp de căutare/filtru fără listener (nici text watcher, nici IME,
        nici buton de lupă legat)."""
    findings: list[dict] = []
    if not sources:
        return findings
    glue_files = _glue_files(sources, entry_file)
    if not glue_files:
        return findings
    providers = _capability_provider_files(list(sources), project_type)

    # Handler-e numite din layout-uri (android:onClick) și HTML (onclick).
    xml_roots: set[str] = set()
    layout_texts: dict[str, str] = {}
    _layout_files, _ignored_layouts = _filter_convention_files(
        list_project_files(project_dir, limit=300), project_dir, project_type)
    for rel in _layout_files:
        suffix = Path(rel).suffix.lower()
        if suffix not in (".xml", ".html", ".htm"):
            continue
        try:
            path = safe_join(project_dir, rel)
            if not path.is_file() or path.stat().st_size > MAX_MAP_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        if suffix == ".xml" and "/layout" in rel.replace("\\", "/"):
            layout_texts[rel] = text
        for m in re.finditer(
                r'(?:android:onClick|onclick)\s*=\s*"(\w+)', text):
            xml_roots.add(m.group(1))
        for m in re.finditer(r"addEventListener\s*\([^)]*?(\w+)\s*\)", text):
            xml_roots.add(m.group(1))

    # PR #54: convenția Python-Android — butonul din ui.json e declanșator
    # real; acțiunile numite acolo (plus on_start/on_key/widget_text) sunt
    # rădăcini, altfel plasa semnalează fals toate acțiunile din main.py.
    try:
        ui_path = safe_join(project_dir, "ui.json")
        if ui_path.is_file():
            ui_data = json.loads(ui_path.read_text(encoding="utf-8"))
            if isinstance(ui_data, dict):
                for element in ui_data.get("elements") or []:
                    if isinstance(element, dict) and element.get("action"):
                        xml_roots.add(str(element["action"]).strip())
                for key in ("on_start", "on_key", "widget_text"):
                    if ui_data.get(key):
                        xml_roots.add(str(ui_data[key]).strip())
    except (OSError, ValueError):
        pass

    reachable_by_glue: dict[str, set[str]] = {}
    bodies_by_glue: dict[str, dict[str, str]] = {}
    for glue in glue_files:
        reachable, bodies = _reachable_methods(
            glue, sources[glue], extra_roots=xml_roots)
        reachable_by_glue[glue] = reachable
        bodies_by_glue[glue] = bodies

    # Corpusul referințelor din afara fișierului: un nume referit în alt
    # fișier nu se semnalează aici (coliziunile maschează — conservator).
    scrubbed_all = {r: _scrub_strings_comments(t) for r, t in sources.items()}

    # (a) Metode de acțiune neajungibile în fișierele de legătură.
    for glue in glue_files:
        reachable = reachable_by_glue[glue]
        bodies = bodies_by_glue[glue]
        others = "\n".join(t for r, t in scrubbed_all.items() if r != glue)
        for name in sorted(bodies):
            if name in reachable:
                continue
            if name in _CAPABILITY_EXEMPT_NAMES or name in _LIFECYCLE_ROOT_NAMES:
                continue
            if name.startswith("_") or name == "constructor":
                continue
            if re.search(rf"\b{re.escape(name)}\b", others):
                continue  # referită din alt fișier: nu judecăm aici
            findings.append({"kind": "dead_action", "rel": glue, "name": name})

    # (b) Capacități chemate doar din cod neajungibil sau doar intern.
    reachable_glue_text = ""
    for glue in glue_files:
        for name in reachable_by_glue[glue]:
            reachable_glue_text += bodies_by_glue[glue].get(name, "") + "\n"
    non_glue_text = "\n".join(
        t for r, t in scrubbed_all.items()
        if r not in glue_files and r not in providers)
    for rel in sorted(providers):
        for cap in _public_capabilities(rel, sources[rel]):
            name = cap["name"]
            call_re = re.compile(rf"\b{re.escape(name)}\s*\(")
            called_reachable = bool(call_re.search(reachable_glue_text)) or \
                bool(call_re.search(non_glue_text)) or \
                bool(re.search(rf"::{re.escape(name)}\b", reachable_glue_text))
            if called_reachable:
                continue
            # Chemtă undeva (altfel e treaba plasei de capacități nelegate)?
            # Apelul intern exclude linia de declarație însăși
            # (`fun playPrevious(...)` nu e o chemare).
            called_anywhere = any(
                call_re.search(t) for r, t in scrubbed_all.items() if r != rel)
            provider_text = "\n".join(
                line for line in scrubbed_all.get(rel, "").splitlines()
                if not re.search(
                    rf"\b(?:fun|def)\s+(?:[\w<>?,.\[\] ]+\.)?{re.escape(name)}\s*\(",
                    line))
            called_internal = bool(call_re.search(provider_text))
            if called_anywhere or called_internal:
                findings.append({
                    "kind": "capability_unreachable", "rel": rel,
                    "owner": cap["owner"], "name": name,
                    "signature": cap["signature"],
                })

    # (c) TabLayout fără taburi.
    glue_text = "\n".join(sources[g] for g in glue_files)
    for rel, text in sorted(layout_texts.items()):
        if "TabLayout" not in text:
            continue
        if "TabItem" in text or "addTab" in glue_text:
            continue
        findings.append({"kind": "tablayout_no_tabs", "rel": rel, "name": ""})

    # (d) Câmpuri de căutare/filtru fără listener.
    listener_present = any(p in glue_text for p in (
        "addTextChangedListener", "setOnEditorActionListener",
        "setOnQueryTextListener", "TextWatcher"))
    for rel, text in sorted(layout_texts.items()):
        for m in re.finditer(
                r"<(\w*EditText)\b[^>]*android:id\s*=\s*\"@\+?id/(\w+)\"",
                text):
            view_id = m.group(2)
            if "search" not in view_id and "filter" not in view_id:
                continue
            camel = _camel_from_id(view_id)
            referenced = camel in glue_text or f"R.id.{view_id}" in glue_text
            if referenced and listener_present:
                continue
            findings.append({
                "kind": "field_no_listener", "rel": rel, "name": view_id,
                "camel": camel,
            })
    return findings[:20]


def _net_tasks_fingerprint(tasks: list[dict]) -> frozenset:
    """Amprenta constatărilor plaselor: fișier + descriere, fără formulări."""
    return frozenset((str(t.get("path") or ""), str(t.get("description") or ""))
                     for t in tasks)


def _functional_net_tasks(project_dir: str, project_type: str,
                          entry_file: str) -> tuple[list[dict], list[str]]:
    """Task-urile plaselor funcționale + liniile de jurnal (română).

    Trei plase: capacități nelegate (task de legare pe fișierul de legătură),
    descărcare necinstită (task pe fișierul proprietar al operației),
    progres dublu (task pe fișierul UI consumator)."""
    tasks: list[dict] = []
    journal: list[str] = []
    # PR #55: legarea deterministă ui.json <-> main.py ÎNAINTE de plase.
    # Altfel plasa cere muncitorului legarea imposibilă în main.py pentru
    # acțiuni fără buton în ui.json și bucla audit->plase se învârte.
    if (Path(project_dir) / "ui.json").is_file() and \
            (Path(project_dir) / "main.py").is_file():
        journal += link_missing_actions(project_dir)
        journal += link_untriggered_actions(project_dir)
        journal += link_payload_keys(project_dir)
        journal += link_return_keys(project_dir)
    _all_files = list_project_files(project_dir, limit=300)
    _kept_files, _ignored_files = _filter_convention_files(
        _all_files, project_dir, project_type)
    if _ignored_files:
        journal.append(_ignored_convention_line(_ignored_files))
    sources = _read_project_sources(project_dir, project_type)
    if not sources:
        return tasks, journal

    # PR #65 (designul lui Liviu): harta de legături funcție↔funcție,
    # construită de fabrică după legările deterministe de mai sus, salvată
    # în .autodev/ și verificată înainte de compilare/declararea
    # proiectului terminat. Apelul spre funcție inexistentă e eroare
    # concretă (task pe fișierul apelant); restul legăturilor rupte/neclare
    # ajung semnale în verificarea completă Gemini, cu harta întreagă.
    _ui_path = Path(project_dir) / "ui.json"
    _ui_text = ""
    if _ui_path.is_file():
        try:
            _ui_text = _ui_path.read_text(encoding="utf-8",
                                          errors="replace")
        except OSError:
            _ui_text = ""
    _link_map, _map_journal = save_link_map(project_dir, sources, _ui_text)
    journal += _map_journal
    for _finding in _link_map["findings"]:
        if _finding["kind"] != "invented_call":
            continue
        tasks.append(_net_task_contract(
            project_dir, _finding["file"],
            f"Fix invented cross-file call in {_finding['function']}",
            [f"The link map proved a broken call: {_finding['detail']}. "
             "Call only functions that exist in the neighbor file (see "
             ".autodev/harta-legaturi.txt for the real function map), or "
             "implement the missing function in its owning file.",
             "Keep every existing behavior and contract export; the "
             "project must still build green."],
            []))

    # 1) Capacități nelegate → task de legare pe fișierul de legătură.
    unbound = _unbound_capability_findings(project_dir, project_type)
    if unbound:
        glue = entry_file if entry_file in sources else ""
        if not glue:
            activities = [r for r in sources
                          if Path(r).name.endswith(("Activity.kt", "Activity.java"))]
            glue = activities[0] if activities else ""
        if not glue:
            # Punctul de intrare, pe orice limbaj: main/app/index.
            entry_names = ("main.py", "app.py", "main.js", "index.js",
                           "app.js", "main.ts", "index.ts", "Main.java",
                           "main.cpp", "main.cc", "main.cxx")
            for cand in entry_names:
                hit = [r for r in sources if Path(r).name == cand]
                if hit:
                    glue = hit[0]
                    break
        if not glue:
            non_providers = [r for r in sorted(sources)
                             if r not in _capability_provider_files(
                                 list(sources), project_type)]
            glue = non_providers[0] if non_providers else ""
        if glue:
            reqs = [_wiring_requirement(f) for f in unbound]
            reqs.append("Keep every existing behavior and contract export; "
                        "the project must still build green.")
            deps = sorted({f["rel"] for f in unbound})
            names = ", ".join(f"{f['owner']}.{f['method']}" for f in unbound)
            tasks.append(_net_task_contract(
                project_dir, glue,
                f"Wire unbound capabilities ({names}) to their user actions",
                reqs, deps))
            journal.append(
                "⚠ Capacități nelegate (plasa locală): " + names
                + f" — le leg în {glue}.")

    # 2) Descărcare necinstită → task pe fișierul proprietar.
    for rel, text in sorted(sources.items()):
        if _is_test_file(rel):
            continue
        problem = dishonest_download_problem(text, rel)
        if not problem:
            continue
        tasks.append(_net_task_contract(
            project_dir, rel,
            "Make the download honest: explicit format + verified result file",
            ["Request the download format explicitly (e.g. -f "
             "bestaudio[ext=m4a]/bestaudio for audio) instead of assuming "
             "the output extension.",
             "After the download, verify the resulting file exists on disk "
             "and return/report the real file found (its real extension); "
             "report failure when it is missing. Never treat non-empty "
             "process output as proof of success."],
            []))
        journal.append(f"⚠ Descărcare necinstită (plasa locală): {problem}")

    # 3) Progres dublu → task pe fișierul UI consumator.
    for finding in _double_progress_findings(project_dir, project_type):
        rel = finding["rel"]
        if finding["kind"] == "percent_x100":
            reqs = [
                f"The progress value from {finding['producer_rel']} is "
                "already percent 0-100: remove the second multiplication "
                "by 100 and clamp the displayed value to 0-100 "
                "(coerceIn(0, 100)).",
                "Document the progress unit consistently as percent 0-100 "
                "wherever it is declared.",
            ]
            journal.append(
                f"⚠ Progres înmulțit de două ori (plasa locală): {rel} "
                f"înmulțește cu 100 un procent deja 0–100 din "
                f"{finding['producer_rel']}.")
        else:
            reqs = [
                f"The progress value from {finding['producer_rel']} is a "
                "fraction 0.0-1.0: convert it to percent exactly once at "
                "display time (multiply by 100 once) and clamp to 0-100.",
            ]
            journal.append(
                f"⚠ Progres fracție neconvertit (plasa locală): {rel} "
                f"trimite o fracție 0–1 într-un widget 0–100.")
        tasks.append(_net_task_contract(
            project_dir, rel,
            "Normalize progress exactly once (unit documented, UI clamps 0-100)",
            reqs, [finding["producer_rel"]]))

    # 4) Secțiuni Web suprapuse → task pe pagina HTML.
    for finding in _web_overlap_findings(project_dir, project_type):
        rel = finding["rel"]
        names = ", ".join(finding["visible"])
        tasks.append(_net_task_contract(
            project_dir, rel,
            "Fix overlapping web sections: exactly one visible at start",
            [f"Sections {names} are toggled from JS but all start "
             "visible in the HTML, so they overlap at launch. Keep "
             "exactly one visible; hide the others initially (hidden "
             "attribute or display:none) and let the JS set the initial "
             "visibility at startup."],
            []))
        journal.append(
            f"⚠ Secțiuni Web suprapuse (plasa locală): {rel} — "
            f"{names} pornesc toate vizibile, deși JS-ul le comută.")

    # 5) ViewBinding fără activare / include fără id (PR #35) → task pe
    #    configurație (etapa 1) și pe layout-ul cu include-ul.
    if is_native_android(project_type):
        vb_problems = viewbinding_problems(project_dir)
        gradle_rel = ("app/build.gradle.kts"
                      if "app/build.gradle.kts" in sources
                      or (Path(project_dir) / "app" / "build.gradle.kts").is_file()
                      else "app/build.gradle")
        for problem in vb_problems:
            if problem.startswith("ViewBinding folosit fără activare"):
                tasks.append(_net_task_contract(
                    project_dir, gradle_rel,
                    "Enable ViewBinding so the generated binding classes exist",
                    ["Add buildFeatures { viewBinding = true } inside the "
                     "android block (Groovy: buildFeatures { viewBinding "
                     "true }). The code uses *Binding classes (e.g. "
                     "ActivityMainBinding.inflate); without this, the "
                     "binding class is never generated and every "
                     "binding.* reference fails compilation.",
                     "Keep every existing plugin, dependency, namespace "
                     "and SDK setting unchanged."],
                    []))
                journal.append(
                    "⚠ ViewBinding folosit fără activare (plasa locală) — "
                    f"adaug viewBinding = true în {gradle_rel}.")
            else:
                layout_m = re.search(r"în ([\w./-]+\.xml)", problem)
                include_m = re.search(r"include @layout/(\w+)", problem)
                if layout_m:
                    layout_rel = layout_m.group(1)
                    inc_name = include_m.group(1) if include_m else "included"
                    tasks.append(_net_task_contract(
                        project_dir, layout_rel,
                        "Give the <include> an id so its views are reachable through binding",
                        [f"Add android:id=\"@+id/{inc_name}_root\" to the "
                         f"<include> of @layout/{inc_name} in this layout. "
                         "Without an id on the include, the included views "
                         "are NOT accessible through ViewBinding.",
                         "The glue code must then access the included "
                         f"views through binding.{_camel_from_id(inc_name + '_root')}.<view> "
                         "instead of binding.<view> directly."],
                        []))
                    journal.append(
                        f"⚠ Include fără id (plasa locală): {layout_rel} "
                        f"include @layout/{inc_name} fără android:id — "
                        "view-urile incluse nu sunt accesibile prin binding.")

    # 6) Ajungibilitatea drumurilor de acțiune (PR #35): metode definite
    #    dar nechemate din niciun declanșator, capacități chemate doar din
    #    cod neajungibil, TabLayout fără taburi, câmpuri fără listener.
    unbound_names = {f["method"] for f in unbound}
    glue_for_reach = entry_file if entry_file in sources else ""
    if not glue_for_reach:
        glue_candidates = _glue_files(sources, entry_file)
        glue_for_reach = glue_candidates[0] if glue_candidates else ""
    for finding in _reachability_findings(
            project_dir, project_type, entry_file, sources):
        kind = finding["kind"]
        if kind == "dead_action":
            rel = finding["rel"]
            name = finding["name"]
            low = name.lower()
            if "search" in low:
                trigger = ("the magnifier button next to the search field "
                           "and the IME search action (imeOptions "
                           "actionSearch + setOnEditorActionListener) must "
                           f"call {name}() with the typed query; show a "
                           "loading indicator while it runs and a visible "
                           "success/empty/error outcome")
            elif "filter" in low:
                trigger = ("a text watcher (addTextChangedListener) on "
                           f"the filter field must call {name}() on every "
                           "change and refresh the list")
            elif "download" in low:
                trigger = ("the download button/callback on a search "
                           f"result must call {name}(); progress updates "
                           "the result item while it runs")
            elif "delete" in low or "remove" in low:
                trigger = ("the delete action on a library item (button "
                           f"or long-press) must call {name}(), removing "
                           "the stored record and the file, then refresh "
                           "the list")
            elif "play" in low:
                trigger = ("tapping a song in the library must call "
                           f"{name}() (set the playlist and index first, "
                           "then start playback)")
            elif "update" in low:
                trigger = ("the update button must call "
                           f"{name}(), with the engine state shown while "
                           "it runs")
            else:
                trigger = (f"the user action {name} exists for must call "
                           f"{name}() from its click listener, tab "
                           "listener, item callback, or menu handler")
            tasks.append(_net_task_contract(
                project_dir, rel,
                f"Wire the {name} action to a real user trigger",
                [f"The method {name}() is defined but unreachable: no "
                 "user trigger calls it. Wire it now: " + trigger + ".",
                 "Keep every existing behavior and contract export; the "
                 "project must still build green."],
                []))
            journal.append(
                f"⚠ Acțiune neajungibilă (plasa locală): {rel}.{name}() "
                "e definită, dar niciun declanșator UI nu ajunge la ea — "
                "o leg de acțiunea ei.")
        elif kind == "capability_unreachable":
            if finding["name"] in unbound_names:
                continue  # deja task de legare din plasa de capacități
            if not glue_for_reach:
                continue
            owner, name = finding["owner"], finding["name"]
            tasks.append(_net_task_contract(
                project_dir, glue_for_reach,
                f"Reach {owner}.{name} from a user action",
                [f"{owner}.{name}() exists but is only called from "
                 "unreachable code or internally inside its own file, so "
                 "the user can never trigger it. Call it from the user "
                 "action it exists for, in a method reached from a real "
                 "trigger (click/IME/tab/item callback). For playback: "
                 "set the playlist first, then call the play method — "
                 "toggling pause on a player that never started does "
                 f"nothing. Capability: `{finding['signature']}`. Do not "
                 "delete the capability.",
                 "Keep every existing behavior and contract export; the "
                 "project must still build green."],
                [finding["rel"]]))
            journal.append(
                f"⚠ Capacitate neajungibilă (plasa locală): {owner}.{name} "
                "e chemată doar din cod neajungibil sau doar intern — "
                f"o leg de o acțiune de utilizator în {glue_for_reach}.")
        elif kind == "tablayout_no_tabs":
            rel = finding["rel"]
            tasks.append(_net_task_contract(
                project_dir, rel,
                "Give the TabLayout real tabs",
                ["The TabLayout has no tabs: no TabItem elements in this "
                 "layout and no addTab() calls in the glue code, so the "
                 "user cannot switch sections. Add TabItem elements "
                 "(using the existing tab string resources) or add the "
                 "tabs from code with addTab(), and keep the tab "
                 "selection listener switching section visibility.",
                 "Exactly one section stays visible at start; the "
                 "others start with android:visibility=\"gone\"."],
                []))
            journal.append(
                f"⚠ TabLayout fără taburi (plasa locală): {rel} — "
                "utilizatorul nu poate comuta secțiunile.")
        elif kind == "field_no_listener":
            if not glue_for_reach:
                continue
            view_id = finding["name"]
            is_search = "search" in view_id
            action = (
                "Wire the search field: the magnifier button next to it "
                "and the IME search action (imeOptions actionSearch + "
                "setOnEditorActionListener) start the search; a text "
                "watcher may stay only as a supplement."
                if is_search else
                "Wire the filter field with a text watcher "
                "(addTextChangedListener) that calls the filter "
                "capability and refreshes the list on every change.")
            tasks.append(_net_task_contract(
                project_dir, glue_for_reach,
                f"Wire a listener to the {view_id} field",
                [f"The field {view_id} (binding.{finding['camel']}) has "
                 "no listener, so typing in it does nothing. " + action,
                 "Show a visible loading state while the action runs and "
                 "a visible success/empty/error outcome; errors are "
                 "shown, never a crash."],
                [finding["rel"]]))
            journal.append(
                f"⚠ Câmp fără listener (plasa locală): {view_id} din "
                f"{finding['rel']} nu e legat de niciun declanșator — "
                f"îl leg în {glue_for_reach}.")

    # Task-urile pe același fișier se îmbină într-unul singur (cerințele se
    # adaugă, fără duplicate) — altfel contractul salvat al ultimului task
    # ar suprascrie cerințele celorlalte (PR #35: legare + ajungibilitate
    # + câmpuri fără listener pot ținti același fișier de legătură).
    merged_tasks: list[dict] = []
    by_path: dict[str, dict] = {}
    for task in tasks:
        existing = by_path.get(task["path"])
        if existing is None:
            by_path[task["path"]] = task
            merged_tasks.append(task)
            continue
        contract = existing["contract"]
        reqs = [dict(r) for r in contract.get("requirements") or []
                if isinstance(r, dict)]
        for r in task["contract"].get("requirements") or []:
            desc = str(r.get("desc", "")).strip()
            if desc:
                reqs.append({"id": "", "desc": desc})
        reqs, _removed = dedupe_requirements(reqs)
        contract["requirements"] = reqs
        deps = list(contract.get("depends_on") or [])
        for d in task["contract"].get("depends_on") or []:
            if d not in deps:
                deps.append(d)
        contract["depends_on"] = deps
        existing["requirements"] = "\n".join(
            f"{r['id']}: {r['desc']}" for r in reqs)
        existing["depends_on"] = deps
        existing["description"] = (
            existing["description"] + " + " + task["description"])
    return merged_tasks, journal


def _increment_progress(rel: str, code: str, contract: Optional[dict],
                        current_export: str) -> tuple[list[str], list[str]]:
    """(gata, rămas) din contract + metodele fișierului, pe starea reală a codului.

    „Gata" = export definit și fără corp placeholder, plus metodele deja
    implementate; „rămas" = exporturi lipsă/stub și metodele cu corp gol,
    în ordinea contractului, apoi ordinea din fișier. Simbolul curent e
    mereu în „rămas" (se scrie acum). Metodele contează pentru că un
    export de clasă poate fi „prezent" cu toate metodele goale (PR #32)."""
    exports = [str(e) for e in ((contract or {}).get("exports") or [])]
    member_stubs = _remaining_member_stubs(rel, code, contract)
    implemented_members = [
        name for name, _body, _line in _function_bodies(code, rel)
        if name not in member_stubs
    ]
    if not exports:
        remaining = list(member_stubs)
        if current_export and str(current_export) not in remaining:
            remaining = [str(current_export)] + remaining
        done = [m for m in implemented_members if m != str(current_export)]
        return done, remaining
    stubs = set(_find_remaining_stubs(rel, code, contract))
    missing = set(_missing_exports(rel, code, contract))
    done = [e for e in exports if e not in stubs and e not in missing]
    remaining = [e for e in exports if e in stubs or e in missing]
    export_symbols = {_symbol_name_from_export(e) for e in exports}
    for member in member_stubs:
        if member not in export_symbols and member not in remaining:
            remaining.append(member)
    for member in implemented_members:
        if member not in export_symbols and member not in done and member != str(current_export):
            done.append(member)
    if current_export and str(current_export) not in remaining:
        remaining = [str(current_export)] + remaining
        done = [e for e in done if e != str(current_export)]
    return done, remaining


# --------------------------------------------------------------------------- #
# Raportul final în română (Faza 3)
# --------------------------------------------------------------------------- #
def _read_journal(project_dir: str, rel: str) -> dict:
    try:
        jpath = Path(project_dir) / HISTORY_DIRNAME / rel / "journal.json"
        if jpath.is_file():
            data = json.loads(jpath.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def plan_missing_files(project_dir: str, steps: list[dict]) -> list[str]:
    """Fișierele din plan care nu există pe disc, în ordinea planului.

    Completitudinea planului se judecă independent de etapa de build: un build
    picat la configurare maschează referințele nerezolvate pe care fișierele
    lipsă le vor cauza după repararea configurării (cazul WizMusic: 4 fișiere
    din plan lipsă, trecute cu vederea de audit)."""
    missing: list[str] = []
    for step in steps or []:
        rel = str(step.get("path") or "").strip()
        if not rel:
            continue
        try:
            target = safe_join(project_dir, rel)
        except ValueError:
            continue
        if not target.is_file() and rel not in missing:
            missing.append(rel)
    return missing


def build_final_report(
    project_dir: str,
    project_type: str,
    steps: list[dict],
    failed: list[str],
    blocked: list[str],
    final_check: Optional[RunResult],
) -> str:
    """Raportul final în română: ce a mers, ce a picat și de ce, unde sunt detaliile pe disc."""
    failed_set = set(failed or [])
    blocked_set = set(blocked or [])
    succeeded = [s["path"] for s in steps if s["path"] not in failed_set and s["path"] not in blocked_set]
    if not failed_set and not blocked_set and (final_check is None or final_check.ok):
        overall = "SUCCES COMPLET"
    elif succeeded:
        overall = "FINALIZAT PARȚIAL"
    else:
        overall = "EȘEC"

    lines = [
        f"### Raport execuție AutoDev ({project_type}) — {overall}",
        "",
        f"**Ce a mers ({len(succeeded)}/{len(steps)} fișiere):**",
    ]
    if succeeded:
        for rel in succeeded:
            jdata = _read_journal(project_dir, rel)
            attempts_info = ""
            if jdata.get("best_attempt") is not None:
                attempts_info = f" (încercarea #{jdata.get('best_attempt')}, scor {jdata.get('best_score')})"
            lines.append(f"- ✔ `{rel}`{attempts_info}")
    else:
        lines.append("- (niciun fișier acceptat)")

    if failed_set or blocked_set:
        lines.append("")
        lines.append("**Ce a picat și de ce:**")
        for rel in failed or []:
            jdata = _read_journal(project_dir, rel)
            entries = jdata.get("entries") or []
            last_issues = entries[-1].get("unmet_issues", []) if entries else []
            if last_issues:
                detail = f"păstrată încercarea #{jdata.get('best_attempt')}; nerezolvat: {'; '.join(last_issues[:2])}"
            else:
                detail = "limita de încercări atinsă"
            lines.append(f"- ✘ `{rel}` — {detail}")
        for rel in blocked or []:
            lines.append(f"- ⏭ `{rel}` — omis deoarece o dependență directă a eșuat")

    missing = plan_missing_files(project_dir, steps)
    if missing:
        lines.append("")
        lines.append("**Fișiere din plan lipsă pe disc:**")
        for rel in missing:
            lines.append(f"- ✘ `{rel}` — în plan, dar nu există pe disc")

    if final_check is not None:
        lines.append("")
        lines.append(f"**Verificare finală cap-coadă:** {'✔' if final_check.ok else '✘'} {final_check.summary}")
        if not final_check.ok:
            lines.append("")
            lines.append("**Aplicația NU e gata.** Bucla de reparare s-a încheiat fără verificare finală reușită.")
            tail = (final_check.output or "").strip()
            if tail:
                lines.append(f"- Eroare rămasă: {tail[-600:]}")
            lines.append(
                "- Pasul următor: corectează cauza de mai sus (sau apasă «Verifică proiectul» "
                "pentru o nouă rundă de audit + reparație), apoi rulează din nou verificarea finală. "
                "Semnul de succes rămâne linia de build reușit, nu upload-ul pe GitHub.")
        lines.append("")
        lines.append("**Build vs upload:** raportul acesta judecă doar verificarea (build). "
                     "Upload-ul pe GitHub se raportează separat și nu înseamnă build reușit.")

    lines.extend([
        "",
        "**Unde găsești detaliile pe disc:**",
        f"- Jurnale și versiuni per fișier: `{project_dir}/.autodev/history/<fișier>/journal.json`",
        f"- Fișe-contract JSON: `{project_dir}/.autodev/contracts/`",
        f"- Checkpoint reluare: `{project_dir}/.autodev_state.json`",
        f"- Acest raport: `{project_dir}/.autodev/last_report.md`",
    ])

    report_text = "\n".join(lines)
    atomic_write_verified(Path(project_dir) / ".autodev" / "last_report.md", report_text)
    return report_text


# --------------------------------------------------------------------------- #
# Fișe-contract per fișier (Faza 2): salvate în .autodev/contracts/
# --------------------------------------------------------------------------- #
CONTRACTS_DIRNAME = ".autodev/contracts"


def _contract_path_for(project_dir: str, rel: str) -> Path:
    base = Path(project_dir).resolve()
    contracts_root = (base / CONTRACTS_DIRNAME).resolve()
    path = (contracts_root / f"{rel}.json").resolve()
    if contracts_root not in path.parents:
        raise ValueError(f"Cale contract nesigură: {rel}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def save_plan_contracts(project_dir: str, steps: list[dict]) -> None:
    """Salvează/actualizează fișele-contract la planificare, feedback și audit.

    Contractele sunt un strat de optimizare: o eroare de scriere la un fișier nu
    oprește pipeline-ul (la producție se cade pe contractul din pas)."""
    for step in steps or []:
        rel = str(step.get("path") or "").strip()
        if not rel:
            continue
        contract = step.get("contract")
        if not isinstance(contract, dict):
            continue
        try:
            atomic_write_verified(
                _contract_path_for(project_dir, rel),
                json.dumps(contract, ensure_ascii=False, indent=2),
            )
        except (OSError, ValueError, RuntimeError):
            continue


# --------------------------------------------------------------------------- #
# Memoria gândirii distilate (PR #34): planuri per fișier în .autodev/thinking/
# --------------------------------------------------------------------------- #
THINKING_DIRNAME = ".autodev/thinking"


def _thinking_plan_path(project_dir: str, rel: str) -> Path:
    base = Path(project_dir).resolve()
    thinking_root = (base / THINKING_DIRNAME).resolve()
    path = (thinking_root / f"{rel}.json").resolve()
    if thinking_root not in path.parents:
        raise ValueError(f"Cale plan de gândire nesigură: {rel}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def load_thinking_plan(project_dir: str, rel: str) -> Optional[dict]:
    """Planul de gândire salvat al fișierului (decizii distilate), dacă există."""
    try:
        path = _thinking_plan_path(project_dir, rel)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_thinking_plan(project_dir: str, rel: str, plan: dict) -> None:
    """Salvează planul de gândire al fișierului; o eroare de scriere nu oprește fabrica."""
    try:
        atomic_write_verified(
            _thinking_plan_path(project_dir, rel),
            json.dumps(plan, ensure_ascii=False, indent=2),
        )
    except (OSError, ValueError, RuntimeError):
        return


def load_step_contract(project_dir: str, rel: str) -> Optional[dict]:
    try:
        path = _contract_path_for(project_dir, rel)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def refresh_contract_from_code(project_dir: str, rel: str, code: str) -> bool:
    """Rescrie exports-urile contractului din semnăturile reale ale codului.

    Contractul scris la planificare poate numi metode pe care fișierul
    reparat nu le definește (cercul downloadSong, WizMusic 2026-12-19):
    după fiecare reparație acceptată, contractul de pe disc se
    reîmprospătează din codul real, ca generările următoare — mai ales
    fișierele de legătură — să lucreze după realitate, nu după harta
    veche. Scopul, cerințele și constrângerile contractului rămân."""
    contract = load_step_contract(project_dir, rel)
    if not isinstance(contract, dict):
        return False
    exports = [s for s in _extract_signatures(rel, code)
               if not s.startswith("ids:")][:20]
    if not exports or contract.get("exports") == exports:
        return False
    contract = dict(contract)
    contract["exports"] = exports
    contract["exports_from_code"] = True
    try:
        atomic_write_verified(
            _contract_path_for(project_dir, rel),
            json.dumps(contract, ensure_ascii=False, indent=2),
        )
        return True
    except (OSError, ValueError, RuntimeError):
        return False


COLORS = {
    "info": "#9aa7b8", "plan": "#c792ea", "task": "#e5c07b", "ok": "#7fd18b",
    "warn": "#f0a35e", "err": "#f07178", "user": "#61afef", "gemini": "#7fd18b", "sys": "#9aa7b8",
}

def read_cpu_temp() -> Optional[float]:
    """Citește temperatura CPU (°C) din /sys/class/hwmon (k10temp / coretemp / acpitz)."""
    hwmon = Path("/sys/class/hwmon")
    if not hwmon.is_dir():
        return None
    priority = ("k10temp", "coretemp", "zenpower", "acpitz")
    found: dict[str, float] = {}
    for entry in hwmon.iterdir():
        try:
            name = (entry / "name").read_text(encoding="utf-8").strip()
            if name in priority:
                raw = (entry / "temp1_input").read_text(encoding="utf-8").strip()
                found[name] = int(raw) / 1000.0
        except (OSError, ValueError):
            continue
    for key in priority:
        if key in found:
            return found[key]
    return None

_SIG_PY_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+[^\n:]+", re.M)
_SIG_KT_RE = re.compile(r"^\s*(?:(?:public|private|internal|protected|data|sealed|open|abstract|override|suspend)\s+)*(?:class|interface|object|enum\s+class|fun|val|var)\s+[^\n{=]+", re.M)
_SIG_CPP_RE = re.compile(r"^\s*(?:class|struct|enum)\s+\w+[^\n{;]*|^\s*[\w:<>\*&]+\s+\w+\s*\([^;{]*\)\s*[{;]", re.M)
_SIG_JS_RE = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:function\s+\w+\s*\([^)]*\)|class\s+\w+|const\s+\w+\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)", re.M)
_SIG_XML_ID_RE = re.compile(r'android:id="@\+id/([^"]+)"')
_SIG_XML_ANY_ID_RE = re.compile(r"@\+?id/([A-Za-z0-9_]+)")

MAX_MAP_FILE_BYTES = 500_000  # peste această mărime nu mai extragem semnături (fișier anormal de mare)


def _extract_signatures(rel: str, text: str) -> list[str]:
    """Semnături compacte (clase/funcții/ID-uri) dintr-un fișier — COMPLETE.

    PR #36: fără tăiere la un număr de metode. Cazul real (WizMusic,
    2026-12-21): plafonul de 40 tăia semnăturile lui MusicPlayerManager
    înainte de `getDuration` (linia 225), plasa între fișiere îl declara
    inexistent, iar cerința R6 îl cerea — modelul era prins între cerință
    și plasă, iar rundele nu convergeau. Bugetul se respectă tăind fișiere
    întregi din context (NEED_FILE), niciodată metode din același vecin."""
    suffix = Path(rel).suffix.lower()
    if suffix == ".py":
        return [m.group(0).strip() for m in _SIG_PY_RE.finditer(text)]
    if suffix in (".kt", ".java"):
        return [m.group(0).strip() for m in _SIG_KT_RE.finditer(text)]
    if suffix in (".cpp", ".cc", ".cxx", ".h", ".hpp"):
        return [m.group(0).strip() for m in _SIG_CPP_RE.finditer(text)]
    if suffix in (".js", ".ts"):
        return [m.group(0).strip() for m in _SIG_JS_RE.finditer(text)]
    if suffix == ".xml":
        ids = _SIG_XML_ID_RE.findall(text) or _SIG_XML_ANY_ID_RE.findall(text)
        return [f"ids: {', '.join(ids)}"] if ids else []
    return []


def _public_first(sigs: list[str]) -> list[str]:
    """Semnăturile publice întâi, cele private la urmă (ordine stabilă).

    Pentru afișare (rezumate, mesaje de plasă): metodele chemabile de
    vecini sunt primele; cele private rămân vizibile, nu tăiate (PR #36)."""
    public = [s for s in sigs if not re.search(r"\bprivate\b", s)]
    private = [s for s in sigs if re.search(r"\bprivate\b", s)]
    return public + private


_KT_TYPE_RE = re.compile(
    r"^\s*(?:(?:public|private|internal|protected|open|abstract|sealed|data|enum|annotation|value)\s+)*"
    r"(object|class|interface)\s+([A-Za-z_]\w*)")
_JAVA_TYPE_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|final|abstract|static|sealed)\s+)*"
    r"(class|interface|enum|record)\s+([A-Za-z_]\w*)")
_CPP_TYPE_RE = re.compile(r"^\s*(?:class|struct|enum(?:\s+class)?)\s+([A-Za-z_]\w*)")
_JS_TYPE_RE = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_]\w*)")


def _balanced_parens(text: str, open_idx: int, max_lines: int = 4) -> str:
    """Parametrii dintre paranteze echilibrate de la `open_idx`, pe cel mult `max_lines` linii."""
    depth = 0
    out: list[str] = []
    lines_seen = 0
    for ch in text[open_idx:]:
        if ch == "\n":
            lines_seen += 1
            if lines_seen > max_lines:
                return ""
            out.append(" ")
            continue
        out.append(ch)
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return "".join(out)[1:-1].strip()
    return ""


def _type_declarations(rel: str, text: str) -> list[dict]:
    """Tipurile declarate într-un fișier, cu felul lor (PR #33).

    Cazul real (WizMusic, 2026-12-21): semnăturile spuneau doar numele
    metodelor, nu că `YtdlManager` e un `object` Kotlin (singleton) — modelul
    l-a instanțiat cu `YtdlManager()`. Tipul se extrage determinist din cod:
    Kotlin object/class/data class/interface/enum, Java class/interface/enum/
    record, Python class + `__init__`, C++ class/struct, JS class. Fiecare
    intrare: {name, kind, ctor} — `ctor` e lista de parametri ai constructorului
    ("" când nu există constructor de apelat)."""
    suffix = Path(rel).suffix.lower()
    declarations: list[dict] = []
    lines = (text or "").splitlines()
    if suffix in (".kt", ".kts"):
        for idx, line in enumerate(lines):
            m = _KT_TYPE_RE.match(line)
            if not m:
                continue
            base_kind, name = m.group(1), m.group(2)
            modifiers = line[:m.start(1)]
            if base_kind == "class" and re.search(r"\bdata\b", modifiers):
                kind = "data class"
            elif base_kind == "class" and re.search(r"\benum\b", modifiers):
                kind = "enum class"
            elif base_kind == "class" and re.search(r"\bsealed\b", modifiers):
                kind = "sealed class"
            elif base_kind == "class" and re.search(r"\babstract\b", modifiers):
                kind = "abstract class"
            else:
                kind = base_kind
            ctor = ""
            if kind in ("class", "data class", "sealed class", "abstract class"):
                tail = "\n".join(lines[idx:idx + 5])
                name_pos = tail.find(name)
                paren_pos = tail.find("(", name_pos + len(name)) if name_pos >= 0 else -1
                brace_pos = tail.find("{", name_pos + len(name)) if name_pos >= 0 else -1
                if paren_pos >= 0 and (brace_pos < 0 or paren_pos < brace_pos):
                    ctor = _balanced_parens(tail, paren_pos)
            declarations.append({"name": name, "kind": kind, "ctor": ctor})
    elif suffix == ".java":
        for idx, line in enumerate(lines):
            m = _JAVA_TYPE_RE.match(line)
            if not m:
                continue
            kind, name = m.group(1), m.group(2)
            ctor = ""
            if kind == "record":
                tail = "\n".join(lines[idx:idx + 5])
                paren_pos = tail.find("(", tail.find(name) + len(name))
                if paren_pos >= 0:
                    ctor = _balanced_parens(tail, paren_pos)
            elif kind == "class":
                ctor_m = re.search(
                    rf"(?:public|private|protected)\s+{re.escape(name)}\s*\(([^)]*)\)", text or "")
                ctor = ctor_m.group(1).strip() if ctor_m else ""
            declarations.append({"name": name, "kind": kind, "ctor": ctor})
    elif suffix == ".py":
        for m in re.finditer(r"^class\s+([A-Za-z_]\w*)", text or "", re.MULTILINE):
            name = m.group(1)
            span = (text or "")[m.start():]
            next_class = re.search(r"^class\s+", span[len(name) + 6:], re.MULTILINE)
            if next_class:
                span = span[:len(name) + 6 + next_class.start()]
            init_m = re.search(r"def\s+__init__\s*\(self,?\s*([^)]*)\)", span)
            declarations.append({
                "name": name, "kind": "class",
                "ctor": init_m.group(1).strip() if init_m else ""})
    elif suffix in (".cpp", ".cc", ".cxx", ".h", ".hpp"):
        for line in lines:
            m = _CPP_TYPE_RE.match(line)
            if m and not line.rstrip().endswith(";"):
                head = line.split(m.group(1))[0]
                kind = "struct" if re.search(r"\bstruct\b", head) else (
                    "enum" if re.search(r"\benum\b", head) else "class")
                declarations.append({"name": m.group(1), "kind": kind, "ctor": ""})
    elif suffix in (".js", ".ts", ".jsx", ".tsx"):
        for m in _JS_TYPE_RE.finditer(text or ""):
            name = m.group(1)
            ctor_m = re.search(r"constructor\s*\(([^)]*)\)", text or "")
            declarations.append({"name": name, "kind": "class",
                                 "ctor": ctor_m.group(1).strip() if ctor_m else ""})
    return declarations


def _typed_signature_lines(rel: str, text: str) -> list[str]:
    """Liniile de tip pentru semnăturile unui vecin (PR #33): felul tipului +
    cum se construiește, spus explicit modelului — `object` = singleton fără
    constructor, interfață/enum = neinstanțiabile, clasă = constructorul ei."""
    lines_out: list[str] = []
    suffix = Path(rel).suffix.lower()
    for decl in _type_declarations(rel, text):
        name, kind, ctor = decl["name"], decl["kind"], decl["ctor"]
        params = ctor if len(ctor) <= 120 else ctor[:117].rstrip() + "…"
        if kind == "object":
            lines_out.append(
                f"object {name} — singleton, no constructor "
                f"(use {name}.method() directly; NEVER write {name}())")
        elif kind == "interface":
            lines_out.append(
                f"interface {name} — cannot be instantiated directly "
                "(use an existing implementation)")
        elif kind in ("enum", "enum class"):
            lines_out.append(f"{kind} {name} — cannot be instantiated")
        elif kind == "abstract class":
            lines_out.append(f"abstract class {name} — cannot be instantiated directly")
        elif suffix in (".js", ".ts", ".jsx", ".tsx"):
            lines_out.append(f"class {name} — constructor: new {name}({params})")
        elif suffix in (".cpp", ".cc", ".cxx", ".h", ".hpp"):
            lines_out.append(f"{kind} {name}")
        else:
            lines_out.append(f"{kind} {name} — constructor: {name}({params})")
    return lines_out


def _summarize_signatures(rel: str, text: str, max_sigs: Optional[int] = None) -> str:
    """Semnăturile reale rezumate ale unui vecin: clase + metode publice, fără corpuri.

    Pentru contextul fișierului de legătură (PR #32): modelul local citește
    semnăturile adevărate (nume, parametri, tipuri de întoarcere) în câteva
    linii, nu fișierul întreg. Metodele private sunt omise — legătura nu le
    poate chema oricum. PR #36: fără plafon de metode — rezumatul conține
    TOATE semnăturile publice ale vecinului; dacă blocul nu încape în
    buget, apelantul omite vecinul întreg (NEED_FILE), nu îi taie metodele.
    `max_sigs` rămâne doar pentru apelanți vechi care cer explicit o tăiere."""
    sigs = _extract_signatures(rel, text)
    kept: list[str] = []
    for sig in sigs:
        if re.search(r"\bprivate\b", sig):
            continue
        kept.append(sig)
        if max_sigs is not None and len(kept) >= max_sigs:
            break
    # PR #33: liniile de tip declarate merg primele — ele decid cum se
    # folosește tipul (singleton/clasă/interfață), nu doar ce metode are.
    typed = _typed_signature_lines(rel, text)
    if not kept and not typed:
        return ""
    return "[signatures]\n" + "\n".join(typed + kept)


def build_project_map(project_dir: str, exclude: Optional[set[str]] = None, budget: int = 5000) -> str:
    """Hartă compactă de semnături din restul fișierelor (context pentru modelul local și reviewer).

    PR #36: semnăturile fiecărui fișier sunt complete (publice întâi);
    bugetul taie fișiere întregi, niciodată metode dintr-un fișier —
    fișierele omise sunt numărate și numite în nota de final, ca modelul
    să le ceară cu NEED_FILE în loc să ghicească metodele lipsă."""
    exclude = exclude or set()
    parts: list[str] = []
    used = 0
    omitted: list[str] = []
    for rel in list_project_files(project_dir, limit=300):
        if rel in exclude:
            continue
        try:
            path = safe_join(project_dir, rel)
            if path.stat().st_size > MAX_MAP_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        sigs = _public_first(_extract_signatures(rel, text))
        typed = _typed_signature_lines(rel, text)  # PR #33: tipul declarat, înaintea metodelor
        if not sigs and not typed:
            continue
        block = f"{rel}:\n" + "\n".join(f"  {s}" for s in typed + sigs)
        if used + len(block) > budget:
            omitted.append(rel)
            continue
        parts.append(block)
        used += len(block) + 1
    if omitted:
        parts.append(
            f"({len(omitted)} file(s) omitted from this map for budget — "
            f"request them with NEED_FILE: {', '.join(omitted[:12])})")
    return "\n".join(parts)


def _module_candidates_for_import(project_dir: Path, module: str) -> list[str]:
    """Fișierele locale candidate pentru un import `a.b.C` (încearcă tulpinile descrescător).

    Pe lângă rădăcina proiectului, caută și în rădăcinile de surse
    Android/Java (`app/src/main/java`, `src/main/kotlin`, ...): un import
    `com.exemplu.data.YtdlManager` trăiește în
    `app/src/main/java/com/exemplu/data/YtdlManager.kt`, nu în rădăcină.
    Fără rădăcinile astea, dependența nu intra în context și modelul
    ghicea semnăturile fișierului vecin din contract."""
    parts = [p for p in module.split(".") if p]
    candidates: list[str] = []
    roots = ("", "app/src/main/java/", "app/src/main/kotlin/",
             "src/main/java/", "src/main/kotlin/", "src/")
    for end in range(len(parts), 0, -1):
        stem = "/".join(parts[:end])
        for root_prefix in roots:
            for cand in (f"{root_prefix}{stem}.py", f"{root_prefix}{stem}/__init__.py",
                         f"{root_prefix}{stem}.kt", f"{root_prefix}{stem}.java"):
                if (project_dir / cand).is_file() and cand not in candidates:
                    candidates.append(cand)
    if not candidates and parts:
        # Ultima plasă: fișier al cărui drum se termină cu tulpina pachetului
        # (ex. module cu rădăcină de surse nestandard).
        leaf = parts[-1]
        for path in project_dir.rglob(f"{leaf}.kt"):
            rel = path.relative_to(project_dir).as_posix()
            if any(part in IGNORED_DIRS for part in path.parts):
                continue
            if rel.endswith("/".join(parts) + ".kt") and rel not in candidates:
                candidates.append(rel)
        for path in project_dir.rglob(f"{leaf}.java"):
            rel = path.relative_to(project_dir).as_posix()
            if any(part in IGNORED_DIRS for part in path.parts):
                continue
            if rel.endswith("/".join(parts) + ".java") and rel not in candidates:
                candidates.append(rel)
    return candidates


def _detect_auto_dependencies(project_dir: str, rel: str, probe_text: str = "") -> list[str]:
    """Detectează automat dependențele locale ale unui fișier (importuri, include-uri, assets)."""
    root = Path(project_dir)
    target = root / rel
    try:
        text = probe_text or target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = probe_text
    deps: list[str] = []
    suffix = Path(rel).suffix.lower()

    if suffix == ".py" and text.strip():
        try:
            tree = ast.parse(text)
            parent_parts = [p for p in Path(rel).parent.as_posix().split("/") if p not in ("", ".")]
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        deps.extend(_module_candidates_for_import(root, alias.name))
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        base = parent_parts[: len(parent_parts) - (node.level - 1)] if node.level > 1 else parent_parts
                        module = ".".join(base + ([node.module] if node.module else []))
                    else:
                        module = node.module or ""
                    if module:
                        deps.extend(_module_candidates_for_import(root, module))
                        for alias in node.names:
                            deps.extend(_module_candidates_for_import(root, f"{module}.{alias.name}"))
        except SyntaxError:
            for mod in re.findall(r"^\s*(?:from|import)\s+([\w\.]+)", text, re.M):
                deps.extend(_module_candidates_for_import(root, mod))

    def _is_res_path(cand: str) -> bool:
        norm = cand.replace("\\", "/")
        return norm.startswith("res/") or "/res/" in norm

    if suffix == ".xml":
        # Referințele @color/@string/... aduc fișierele res/values corespunzătoare,
        # iar @layout/@menu/@drawable aduc fișierul legat (căi reale app/src/main/res/...).
        values_map = {
            "color": {"colors.xml"}, "string": {"strings.xml"}, "dimen": {"dimens.xml"},
            "style": {"styles.xml", "themes.xml"}, "attr": {"attrs.xml"},
            "bool": {"bools.xml"}, "integer": {"integers.xml"},
            "array": {"arrays.xml"}, "plurals": {"plurals.xml"},
        }
        project_files = list_project_files(project_dir)
        for rtype, rname in re.findall(
                r"@(?:\+)?(color|string|dimen|style|layout|drawable|menu|attr|bool|integer|array|plurals)/([\w.]+)", text):
            if rtype in values_map:
                for cand in project_files:
                    norm = cand.replace("\\", "/")
                    if _is_res_path(norm) and "/values" in norm and Path(norm).name in values_map[rtype]:
                        deps.append(cand)
            else:  # layout / menu / drawable: fișierul cu același nume
                stem = rname.split(".")[0]
                for cand in project_files:
                    norm = cand.replace("\\", "/")
                    if _is_res_path(norm) and f"/{rtype}" in norm and Path(norm).stem == stem:
                        deps.append(cand)

    if suffix in (".kt", ".java"):
        for imp in re.findall(r"^\s*import\s+([\w\.]+)", text, re.M):
            deps.extend(_module_candidates_for_import(root, imp))
        if re.search(r"\bR\.(layout|id|string|color|dimen|drawable|menu|style|attr)\.", text):
            project_files = list_project_files(project_dir)
            # Întâi fișierele referite explicit (layout/menu/drawable + layout-urile cu ID-urile folosite).
            for rtype in ("layout", "menu", "drawable"):
                for rname in re.findall(rf"\bR\.{rtype}\.(\w+)", text):
                    for cand in project_files:
                        norm = cand.replace("\\", "/")
                        if _is_res_path(norm) and f"/{rtype}" in norm and Path(norm).stem == rname:
                            deps.append(cand)
            for view_id in re.findall(r"\bR\.id\.(\w+)", text):
                for cand in project_files:
                    norm = cand.replace("\\", "/")
                    if _is_res_path(norm) and "/layout" in norm:
                        try:
                            if f"@+id/{view_id}" in (root / cand).read_text(encoding="utf-8", errors="replace"):
                                deps.append(cand)
                        except OSError:
                            continue
            for cand in project_files:
                if _is_res_path(cand) or cand.endswith("AndroidManifest.xml"):
                    deps.append(cand)

    if suffix in (".cpp", ".cc", ".cxx", ".h", ".hpp"):
        for inc in re.findall(r'#include\s+"([^"]+)"', text):
            inc_path = (target.parent / inc).resolve()
            try:
                rel_inc = str(inc_path.relative_to(root.resolve())).replace(os.sep, "/")
                if (root / rel_inc).is_file():
                    deps.append(rel_inc)
            except ValueError:
                pass

    if suffix in (".html", ".htm", ".js", ".ts", ".css"):
        for asset in re.findall(r'(?:src|href)\s*=\s*["\']([^"\']+)["\']', text):
            if asset.startswith(("http://", "https://", "data:", "//")):
                continue
            cand = (target.parent / asset.split("?")[0].split("#")[0]).resolve()
            try:
                rel_cand = str(cand.relative_to(root.resolve())).replace(os.sep, "/")
                if (root / rel_cand).is_file():
                    deps.append(rel_cand)
            except ValueError:
                pass
        if suffix in (".js", ".ts"):
            for html_path in root.rglob("*.html"):
                if any(part in IGNORED_DIRS for part in html_path.parts):
                    continue
                deps.append(str(html_path.relative_to(root)).replace(os.sep, "/"))

    if suffix in (".kts", ".gradle", ".toml", ".properties") or Path(rel).name in (
            "build.gradle", "settings.gradle"):
        # Fișierele Gradle se citesc împreună: catalogul de versiuni definește
        # aliasurile folosite în build.gradle.kts, deci intră automat în context
        # la producerea/repararea oricărui fișier Gradle (PR #6).
        gradle_files = (
            "gradle/libs.versions.toml", "settings.gradle.kts", "build.gradle.kts",
            "app/build.gradle.kts", "gradle.properties",
            "settings.gradle", "build.gradle", "app/build.gradle",
        )
        for cand in gradle_files:
            if (root / cand).is_file():
                deps.append(cand)
        for cand in list_project_files(project_dir):
            norm = cand.replace("\\", "/")
            if norm.endswith((".gradle.kts", ".gradle")) or Path(norm).name == "libs.versions.toml":
                deps.append(cand)

    seen: set[str] = set()
    out: list[str] = []
    for dep in deps:
        if dep != rel and dep not in seen:
            seen.add(dep)
            out.append(dep)
    return out


def _slice_symbol(rel: str, text: str, symbol: str) -> Optional[str]:
    """Extrage doar clasa/funcția `symbol` dintr-un fișier (Python: indentare; TOML: secțiune; restul: acolade)."""
    if not symbol:
        return None
    lines = text.splitlines()
    suffix = Path(rel).suffix.lower()
    if suffix == ".toml":
        # Simbolul e numele secțiunii: `[versions]` → textul până la următoarea secțiune.
        header_re = re.compile(r"^\s*\[\[?\s*[A-Za-z0-9_.\-\"']+\s*\]\]?\s*(?:#.*)?$")
        section_re = re.compile(rf"^\s*\[\s*{re.escape(symbol)}\s*\]\s*(?:#.*)?$")
        start = None
        for idx, line in enumerate(lines):
            if section_re.match(line):
                start = idx
                break
        if start is None:
            return None
        end = len(lines)
        for idx in range(start + 1, len(lines)):
            if header_re.match(lines[idx]):
                end = idx
                break
        return "\n".join(lines[start:end]).rstrip("\n")
    start = None
    for idx, line in enumerate(lines):
        if suffix == ".py" and re.match(rf"^\s*(?:async\s+)?(?:def|class)\s+{re.escape(symbol)}\b", line):
            start = idx
            break
        if suffix in (".kt", ".java", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".js", ".ts") and re.search(
            rf"\b(?:class|interface|object|fun|function|struct)\s+{re.escape(symbol)}\b", line
        ):
            start = idx
            break
    if start is None:
        return None
    if suffix == ".py":
        base_indent = len(lines[start]) - len(lines[start].lstrip(" "))
        end = len(lines)
        for idx in range(start + 1, len(lines)):
            if lines[idx].strip() and (len(lines[idx]) - len(lines[idx].lstrip(" "))) <= base_indent and re.match(
                r"^\s*(?:async\s+)?(?:def|class)\s+", lines[idx]
            ):
                end = idx
                break
        return "\n".join(lines[start:end])
    depth = 0
    started = False
    for idx in range(start, len(lines)):
        depth += lines[idx].count("{") - lines[idx].count("}")
        if "{" in lines[idx]:
            started = True
        if started and depth <= 0:
            return "\n".join(lines[start:idx + 1])
    return "\n".join(lines[start:])
# --------------------------------------------------------------------------- #
# Sesiune (rămâne între mesajele din panoul 1)
# --------------------------------------------------------------------------- #
@dataclass
class Session:
    architect: Optional[GeminiArchitect] = None
    api_key: str = ""
    gemini_model: str = ""
    project_dir: str = ""
    project_type: str = ""
    entry_file: str = ""
    built: bool = False

# --------------------------------------------------------------------------- #
# Worker — toată logica rulează aici, comunică doar prin semnale
# --------------------------------------------------------------------------- #
_CONCRETE_AUDIT_MARKERS = (
    "does not exist", "doesn't exist", "is not defined", "not defined",
    "undefined", "not implemented", "todo", "placeholder", "stub",
    "missing function", "missing method", "missing import", "missing export",
    "missing requirement", "unmet requirement", "not wired", "not connected",
    "no button", "no trigger", "never called", "not called", "unreachable",
    "dead code", "cannot find", "no such", "unresolved", "nameerror",
    "syntaxerror", "importerror", "attributeerror", "typeerror",
    "valueerror", "keyerror", "indexerror", "exception", "crash",
    "fails to", "fails", "broken", "invalid", "wrong argument", "empty body",
    "missing", "error", "incomplete", "does not call", "never updates",
)


def _audit_task_is_concrete(task: dict, project_files: list[str],
                            failed_contracts: list | None = None) -> bool:
    """PR #56+#57: un task de audit e concret doar dacă numește o eroare
    reală în descriere sau contractul fișierului a picat cu exporturi /
    cerințe lipsă numite. Descrierea fișierului («Pure-Python audio
    playback queue...», «Bridge module mapping...») NU e corecție, iar
    simpla pomenire a altui fișier în cerințe nu dovedește o eroare."""
    path = str(task.get("path") or "")
    for contract in failed_contracts or []:
        if not isinstance(contract, dict):
            continue
        cpath = str(contract.get("path") or contract.get("file") or "")
        if cpath and Path(cpath).name.lower() != Path(path).name.lower():
            continue
        if (contract.get("missing_exports")
                or contract.get("unmet_requirements")):
            return True
    description = str(task.get("description") or "").lower()
    return any(marker in description for marker in _CONCRETE_AUDIT_MARKERS)


def _gate_vague_audit_tasks(tasks: list[dict], project_files: list[str],
                            failed_contracts: list | None = None,
                            ) -> tuple[list[dict], list[dict]]:
    """PR #57: aceeași poartă pe TOATE căile de audit (total, final,
    clasic de rezervă). Fără eroare concretă numită, task-ul de audit nu
    deschide muncă; task-urile deterministe (plase, plan, siguranță) se
    adaugă separat și nu trec prin poarta asta."""
    kept, vague = [], []
    for task in tasks or []:
        if _audit_task_is_concrete(task, project_files, failed_contracts):
            kept.append(task)
        else:
            vague.append(task)
    return kept, vague


class PipelineWorker(QThread):
    chat_message = pyqtSignal(str, str)   # (autor, text) -> panoul 1
    agent_log = pyqtSignal(str, str)      # (text, tip) -> panoul 2
    code_set = pyqtSignal(str, str)       # (titlu, text) -> panoul 3 sus (înlocuiește)
    code_chunk = pyqtSignal(str)          # fragment live de la modelul local
    console = pyqtSignal(str)             # panoul 3 jos
    finished_run = pyqtSignal(bool, str)  # (reușit, rezumat)

    def __init__(self, settings: Settings, session: Session, mode: str, text: str,
                 auto_push: bool, cancel: threading.Event) -> None:
        super().__init__()
        self.settings = settings
        self.session = session
        self.mode = mode
        self.text = text
        self.auto_push = auto_push
        self.cancel = cancel
        self.project_dir = session.project_dir
        self.project_type = session.project_type
        self.qwen = QwenWorker(
            model=settings.ollama_model,
            num_thread=settings.ollama_threads,
            on_log=self.console.emit,
            hybrid_enabled=settings.hybrid_fast_model,
            model_overrides=settings.model_overrides,
        )
        # PR #34 — planurile de gândire distilate trăiesc per fișier în
        # .autodev/thinking/ (lângă contracte), ca reluarea să pornească de
        # la deciziile deja luate, nu de la zero.
        self.qwen.plan_load = lambda rel: load_thinking_plan(self.project_dir, rel)
        # PR #39 — ajutorul ușor în engleză: exemplu confirmat de același
        # tip + schelet preumplut + dicționarul de nume confirmat.
        self.qwen.easy_help_load = self._easy_help_for
        self.qwen.plan_save = lambda rel, plan: save_thinking_plan(self.project_dir, rel, plan)
        self._buffer: list[str] = []
        self._last_flush = 0.0
        # PR #32 — fișierele refuzate de modelul local în rularea curentă:
        # runda următoare nu le mai dă sarcina întreagă identică, ci o
        # ușurează (cerință cu cerință) sau escaladează direct.
        self._refused_files: set[str] = set()
        # PR #27 — starea live pentru telecomandă: o singură sursă de adevăr,
        # citită de interfață la fiecare sincronizare API. Telefonul distinge
        # generarea de audit și verificarea finală de Gradle, cu etapă, pas,
        # fișier și încercare — nu doar „5/6 pași".
        self._live_lock = threading.Lock()
        self._live: dict = {
            "phase": "pornire",
            "mode": mode,
            "step_index": 0,
            "step_total": 0,
            "stage": None,
            "stage_name": "",
            "current_file": "",
            "attempt": 0,
            "last_verdict": "",
            "build_ok": None,
            "build_summary": "",
            "repair_round": 0,
        }
        # Coada de feedback de pe telefon (PR #27): interfața o atașează după
        # construcție; workerul o golește la începutul fiecărei încercări și
        # feedbackul intră în promptul încercării curente — nu mai e ignorat
        # în tăcere în timpul rulării.
        self.feedback_queue: Optional[queue.Queue] = None

    def _set_live(self, **kwargs) -> None:
        # Defensiv: workerii construiți în teste cu __new__ nu au starea live.
        try:
            with self._live_lock:
                self._live.update(kwargs)
        except (AttributeError, TypeError):
            self._live_lock = threading.Lock()
            self._live = dict(kwargs)

    def live_snapshot(self) -> dict:
        try:
            with self._live_lock:
                return dict(self._live)
        except (AttributeError, TypeError):
            return {}

    def _drain_remote_feedback(self) -> str:
        """Feedbackul de pe telefon primit în timpul rulării, ca bloc de prompt.

        Se golește la începutul fiecărei încercări de producere și la fiecare
        reparație Gradle: mesajul ajunge în promptul curent, jurnalizat
        vizibil — niciodată ignorat în tăcere (defectul dovedit pe
        2026-12-17). Returnează blocul de adăugat la feedback, sau ""."""
        feedback_queue = getattr(self, "feedback_queue", None)
        if not isinstance(feedback_queue, queue.Queue):
            return ""
        messages: list[str] = []
        while True:
            try:
                messages.append(str(feedback_queue.get_nowait()))
            except queue.Empty:
                break
        if not messages:
            return ""
        block = (
            "\n\n--- Feedback de la utilizator (telefon, primit în timpul rulării) ---\n"
            + "\n".join(f"- {m}" for m in messages)
            + "\nȚine cont de acest feedback în codul scris acum."
        )
        self.agent_log.emit(
            "📩 Feedback de pe telefon aplicat în promptul curent:\n"
            + "\n".join(f"- {m}" for m in messages), "info")
        self.console.emit("📩 Feedback de pe telefon aplicat în promptul curent.")
        return block

    def _model_label(self) -> str:
        """Numele modelului local efectiv, pentru textele de jurnal (PR #20)."""
        try:
            worker = self.qwen
        except AttributeError:
            worker = None
        settings = getattr(self, "settings", None)
        return local_model_label(
            getattr(worker, "last_model_used", "")
            or getattr(worker, "model", "")
            or getattr(settings, "ollama_model", ""))
        # Harta numerotată curentă (PR #6): construită o dată per fișier produs,
        # ca numerotarea să fie identică la toate încercările aceluiași fișier.
        self._file_index: list[tuple[int, str, str]] = []

    def _refresh_file_index(self) -> list[str]:
        """Reconstruiește harta numerotată din fișierele curente; returnează căile în ordinea hărții."""
        self._file_index = build_file_index(
            self._convention_files(list_project_files(self.project_dir)),
            getattr(self, "project_type", ""))
        return [path for _, path, _ in self._file_index]

    def _index_paths(self) -> list[str]:
        """Căile din harta curentă (o construiește dacă lipsește)."""
        if not getattr(self, "_file_index", None):
            return self._refresh_file_index()
        return [path for _, path, _ in self._file_index]

    # ----- ciclu de viață -------------------------------------------------- #
    def _project_type_mismatch(self) -> Optional[str]:
        """Nepotrivirea tip selectat ↔ structură de pe disc, sau None.

        Tipul selectat de Liviu nu e schimbat niciodată pe tăcute: la
        nepotrivire clară rularea se oprește cu ambele tipuri numite,
        înainte să atingă vreun fișier (cazul WizMusic: verificare Python
        pe proiect Android)."""
        try:
            return project_type_mismatch_message(self.project_type, self.project_dir)
        except Exception:  # noqa: BLE001 — detecția nu trebuie să blocheze rularea la eroare proprie
            return None

    def run(self) -> None:
        try:
            self._set_live(phase={
                "build": "generare", "resume": "generare",
                "audit": "audit", "feedback": "feedback",
            }.get(self.mode, self.mode))
            mismatch = self._project_type_mismatch()
            if mismatch:
                self._set_live(phase="oprit (tip nepotrivit)",
                               last_verdict=mismatch.splitlines()[0] if mismatch else "")
                self.agent_log.emit(mismatch, "err")
                self.console.emit(mismatch)
                self.finished_run.emit(False, mismatch)
                return
            if self.session.architect is not None:
                self.session.architect.on_status = self.console.emit
                self.session.architect.on_quota_wait = self.qwen.unload
                # Prompturile către Gemini numesc muncitorul real selectat.
                self.session.architect.worker_model = self.settings.ollama_model
            problem = self.qwen.check_available()
            if problem:
                raise AgentError(problem)
            if self.mode == "build":
                ok, summary = self._build()
            elif self.mode == "resume":
                ok, summary = self._resume()
            elif self.mode == "audit":
                ok, summary = self._audit()
            else:
                ok, summary = self._feedback()
            self.finished_run.emit(ok, summary)
        except Cancelled:
            self.agent_log.emit("⛔ Oprit de utilizator.", "warn")
            self.console.emit("⛔ Oprit de utilizator.")
            self.finished_run.emit(False, "Procesul a fost oprit.")
        except AgentError as exc:
            self.agent_log.emit(f"✘ {exc}", "err")
            self.finished_run.emit(False, str(exc))
        except Exception as exc:  # noqa: BLE001
            self.console.emit("✘ Eroare neașteptată:\n" + traceback.format_exc())
            self.finished_run.emit(False, f"Eroare neașteptată: {exc}")
        finally:
            self._set_live(phase="încheiat")
            self.qwen.unload()
            self.console.emit("🧹 Modelul local a fost eliberat din RAM.")
            
    def _check(self) -> None:
        if self.cancel.is_set():
            raise Cancelled()

    # ----- streaming cod --------------------------------------------------- #
    def _on_token(self, piece: str) -> None:
        self._buffer.append(piece)
        if time.monotonic() - self._last_flush >= 0.05:
            self._flush()

    def _flush(self) -> None:
        if self._buffer:
            self.code_chunk.emit("".join(self._buffer))
            self._buffer.clear()
        self._last_flush = time.monotonic()

    # ----- citire fișiere -------------------------------------------------- #
    def _read_files(self, files: list[str], budget: int) -> dict[str, str]:
        out: dict[str, str] = {}
        used = 0
        for rel in files:
            if Path(rel).name == STATE_FILENAME or Path(rel).suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                path = safe_join(self.project_dir, rel)
                if path.stat().st_size > MAX_CONTEXT_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, ValueError):
                continue
            if used + len(text) > budget:
                break
            out[rel] = text
            used += len(text)
        return out
        
    def _context_for(self, rel: str, depends_on: list[str], probe_text: str = "") -> dict[str, str]:
        """Context: dependențe din plan + detectate automat; întregi dacă încap, altfel semnături + fragmente."""
        auto_deps = _detect_auto_dependencies(self.project_dir, rel, probe_text=probe_text)
        ordered: list[str] = []
        for dep in list(depends_on or []) + auto_deps:
            if dep and dep != rel and dep not in ordered:
                ordered.append(dep)

        context: dict[str, str] = {}
        budget_left = CONTEXT_CHAR_BUDGET
        for dep in ordered:
            if Path(dep).suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                path = safe_join(self.project_dir, dep)
                if not path.is_file():
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            if len(text) <= 6000 and len(text) <= budget_left:
                context[dep] = text
                budget_left -= len(text)
            else:
                sigs = _extract_signatures(dep, text)
                sig_text = "\n".join(sigs[:30])
                snippet = text[:2500]
                block = f"[signatures]\n{sig_text}\n\n[relevant start]\n{snippet}"
                context[dep] = block[: max(500, min(4000, budget_left))]
                budget_left -= len(context[dep])
            if budget_left <= 500:
                break
        return context

    def _refused_file_set(self) -> set[str]:
        """Setul fișierelor refuzate în rularea curentă, din starea workerului.

        Citește din __dict__ (nu prin getattr): workerii creați fără
        __init__ în teste nu au atributul, iar setul se creează la nevoie."""
        refused = self.__dict__.get("_refused_files")
        if isinstance(refused, set):
            return refused
        refused = set(refused) if isinstance(refused, (list, tuple)) else set()
        self._refused_files = refused
        return refused

    def _scaffold_was_refused(self) -> bool:
        """Asamblarea incrementală curentă s-a oprit la un refuz al modelului?"""
        return self.__dict__.get("_scaffold_refused", False) is True

    def _call_incremental_scaffold(self, step: dict, contract: Optional[dict],
                                   pmap: str,
                                   context_override: Optional[dict[str, str]] = None) -> Optional[str]:
        """Apelează asamblarea incrementală; contextul de legătură e opțional."""
        if context_override is None:
            return self._run_incremental_scaffold(step, contract, pmap)
        try:
            return self._run_incremental_scaffold(
                step, contract, pmap, context_override=context_override)
        except TypeError:
            return self._run_incremental_scaffold(step, contract, pmap)

    def _note_refusal(self, rel: str) -> None:
        """Notează refuzul modelului local pentru fișier, în starea rulării (PR #32).

        Runda următoare de reparație pentru același fișier nu mai primește
        sarcina întreagă identică: pornește ușurată (cerință cu cerință)
        sau direct cu escaladare."""
        self._refused_file_set().add(rel)

    # ----- bibliotecarul (PR #37): hartă per fișier, cere fără rușine ----- #
    def _librarian(self) -> Librarian:
        """Bibliotecarul proiectului (ChromaDB pe GPU, plasă deterministă).

        Creat leneș, o dată per rulare; workerii din teste fără __init__
        îl primesc la nevoie, ca setul fișierelor refuzate (PR #32)."""
        lib = self.__dict__.get("_librarian_obj")
        if lib is None:
            lib = Librarian(self.project_dir)
            self._librarian_obj = lib
        return lib

    def _update_file_card(self, rel: str, code: str, requirements: str = "",
                          confirmed: bool = False, source: str = "",
                          score: Optional[int] = None) -> None:
        """Actualizează registrul fișierului (PR #37 + #38).

        Fișa e registru al adevărului confirmat: doar funcțiile confirmate
        (Gemini OK / plase + cerință verificată / escaladare acceptată)
        intră în fișă ca adevăr și în indexul ChromaDB. Versiunile REFA
        (scor 50/80/90) rămân provizorii — vizibile în hartă marcate
        neconfirmate, neindexate semantic. O eroare a bibliotecarului nu
        oprește niciodată fabrica.
        """
        try:
            lib = self._librarian()
            lib.set_working_file(rel)
            cards = lib.update_file(rel, code, requirements,
                                    confirmed=confirmed, source=source,
                                    score=score)
            plan = load_thinking_plan(self.project_dir, rel)
            if plan:
                lib.index_text(f"plan::{rel}", render_thinking_plan(plan),
                               kind="plan de gândire")
            if confirmed and lib.last_confirmed:
                # PR #40 (școala lui Liviu): din ce face confirmat,
                # muncitorul învață și notează în notițele lui, indexate
                # în ChromaDB ca să le găsească ușor după sens.
                note = lesson_from_confirmed(rel, lib.last_confirmed, source)
                school = School(self.project_dir,
                                index_text=lambda doc_id, text: lib.index_text(
                                    doc_id, text, kind="notiță școală"))
                if note and school.learn(note, confirmed=True):
                    self.agent_log.emit(
                        f"🎓 Notiță nouă în școală: {note}", "info")
                self.agent_log.emit(
                    f"📚 Fișa lui {rel}: {', '.join(lib.last_confirmed[:8])} "
                    f"confirmate ({source or 'verificare'}) și indexate "
                    f"în bibliotecă ({lib.last_backend}).", "info")
            elif lib.last_provisional:
                scor = f" (scor {score})" if score is not None else ""
                self.agent_log.emit(
                    f"📚 {rel}: {', '.join(lib.last_provisional[:8])} rămân "
                    f"provizorii{scor} — nu intră în bibliotecă până la "
                    "confirmare.", "info")
            elif cards:
                self.agent_log.emit(
                    f"📚 Fișa lui {rel} actualizată ({len(cards)} funcții).",
                    "info")
        except Exception:
            return

    def _reject_contradicted_cards(self, rel: str, notes: str) -> None:
        """Igiena registrului: funcțiile contrazise ies din bibliotecă."""
        try:
            rejected = self._librarian().reject_contradicted(rel, notes)
        except Exception:
            return
        for name in rejected:
            self.agent_log.emit(
                f"📚 {name} scoasă din bibliotecă — review-ul o contrazice; "
                "fișa nu-l învață greșit pe muncitor.", "warn")

    def _easy_help_for(self, rel: str, requirements: str = "",
                       previous_code: Optional[str] = None) -> str:
        """Ajutorul ușor pentru prompt (PR #39), în engleză, plafonat.

        Exemplul vine doar din fișiere cu funcții confirmate (PR #38);
        dicționarul de nume din fișele confirmate; vecinii singletoni
        intră în schelet ca proprietăți gata scrise. Orice eșec întoarce
        text gol — ajutorul nu blochează niciodată generarea.
        """
        try:
            lib = self._librarian()
            lib.ensure_cards(self._index_paths())
            confirmed_files = {
                c["file"] for c in lib.all_cards()
                if c.get("status") == "confirmată"}
            candidates = []
            neighbors = []
            for other in sorted(confirmed_files):
                if other == rel:
                    continue
                try:
                    path = safe_join(self.project_dir, other)
                    code = path.read_text(encoding="utf-8", errors="replace")
                except (OSError, ValueError):
                    continue
                candidates.append({"file": other, "code": code,
                                   "confirmed": True})
            for other in self._index_paths():
                if other == rel:
                    continue
                try:
                    path = safe_join(self.project_dir, other)
                    if not path.is_file():
                        continue
                    text = path.read_text(encoding="utf-8", errors="replace")
                except (OSError, ValueError):
                    continue
                for line in _typed_signature_lines(other, text):
                    m = re.search(r"(object|class|interface)\s+(\w+)", line)
                    if m:
                        pkg_match = re.search(r"^package\s+([\w.]+)", text, re.M)
                        neighbors.append({
                            "name": m.group(2), "kind": m.group(1),
                            "package": pkg_match.group(1) if pkg_match else ""})
            block = easy_help_block(
                rel, requirements, previous_code, candidates, neighbors,
                name_dictionary(lib.all_cards()))
            # PR #40 (G11): cheile magice exacte + notițele școlii relevante.
            magic = []
            for cand in candidates:
                for key in extract_magic_keys(cand.get("code", "")):
                    if key not in magic:
                        magic.append(key)
            extras = [b for b in (magic_keys_block(magic),
                                  School(self.project_dir).recall_block(
                                      f"{rel} {requirements}")) if b]
            if extras:
                block = (block + "\n\n" + "\n\n".join(extras)).strip()
            if block:
                self.agent_log.emit(
                    f"🧩 {rel}: ajutor ușor în prompt (exemplu confirmat / "
                    "schelet / dicționar de nume, în engleză).", "info")
            return block
        except Exception:
            return ""

    def _serve_need_func(self, request: str) -> Optional[str]:
        """Răspunde unei cereri NEED_FUNC: doar esențialul, plafonat.

        Bibliotecarul semantic (ChromaDB pe GPU) aduce fișa funcției
        cerute pe nume sau găsite după sens („cum opresc melodia?" ->
        togglePlayPause). Jurnalul spune care drum a răspuns."""
        try:
            lib = self._librarian()
            lib.ensure_cards(self._index_paths())
            answer = lib.answer(request)
        except Exception:
            return None
        if answer:
            self.agent_log.emit(
                f"📚 Bibliotecarul a adus fișa cerută ({request}) "
                f"prin {lib.last_backend} — doar esențialul.", "info")
        return answer

    def _glue_context_for(self, rel: str, neighbors: list[str], probe_text: str = "",
                          requirements_text: str = "") -> dict[str, str]:
        """Context ușor de citit pentru fișierul de legătură (etapa 5, PR #32).

        Vecinii numiți de cerințe/contract (direct) intră întregi, dacă încap;
        vecinii folosiți în codul curent intră cu semnăturile reale rezumate
        (clase + metode publice, fără corpuri); vecinii nefolosiți sunt omiși
        (rămân disponibili prin NEED_FILE). Promptul rămâne scurt și lizibil
        pentru modelul local, fără pierderea adevărului între fișiere:
        semnăturile reale bat contractul (PR #18). Jurnalul numește fiecare
        vecin și motivul pentru care a intrat sau a fost omis."""
        req_text = requirements_text or ""
        context: dict[str, str] = {}
        budget_left = CONTEXT_CHAR_BUDGET
        included_full: list[str] = []
        included_sigs: list[str] = []
        omitted: list[str] = []
        for dep in neighbors or []:
            if not dep or dep == rel or Path(dep).suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                path = safe_join(self.project_dir, dep)
                if not path.is_file():
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            names = {Path(dep).stem}
            for sig in _extract_signatures(dep, text):
                m = re.search(r"(?:class|interface|object|struct|enum)\s+(\w+)", sig)
                if m:
                    names.add(m.group(1))
            direct = any(re.search(rf"\b{re.escape(n)}\b", req_text) for n in names if n)
            used = any(re.search(rf"\b{re.escape(n)}\b", probe_text or "") for n in names if n)
            if direct or used:
                # PR #37 (Liviu: „nu i da toate fisile odata, e prea mult"):
                # în prompt intră harta compactă a vecinului — numele
                # funcțiilor și ce fac pe scurt (cuprinsul) — plus liniile
                # de tip (singleton/clasă). Semnătura exactă se cere
                # bibliotecarului pe nume (NEED_FUNC), fișierul întreg cu
                # NEED_FILE. Niciodată 5–8 fișiere întregi: tokeni și
                # context pierdute.
                lib = self._librarian()
                cards = lib.update_file(dep, text, req_text)
                typed = _typed_signature_lines(dep, text)
                block = lib.compact_map_for([dep], budget=max(400, budget_left))
                if typed:
                    block = "\n".join(typed) + ("\n" + block if block else "")
                if block and len(block) <= budget_left:
                    context[dep] = block
                    budget_left -= len(block)
                    included_sigs.append(dep)
                    self.agent_log.emit(
                        f"📚 {dep}: harta compactă în context "
                        f"({len([c for c in cards if not c.get('private')])} funcții); "
                        "semnăturile exacte se cer cu NEED_FUNC.", "info")
                else:
                    omitted.append(dep)
            else:
                omitted.append(dep)
            if budget_left <= 400:
                break
        self.agent_log.emit(
            f"🧩 Context de legătură pentru {rel}: "
            f"{len(included_sigs)} cu harta compactă ({', '.join(included_sigs) or '—'}), "
            f"{len(omitted)} omiși (nefolosiți; disponibili prin NEED_FILE: {', '.join(omitted) or '—'}).",
            "info")
        return context

    def _read_requested_file(self, request: str) -> Optional[str]:
        """NEED_FILE: cifră (`3`), cifră:Simbol, cale sau cale:Simbol — rezolvate prin harta numerotată."""
        resolved = resolve_need_request(request, self._index_paths())
        if resolved is None:
            # Un fișier apărut după construirea hărții (ex. scris între timp):
            # reconstruim harta o dată și reîncercăm rezolvarea.
            resolved = resolve_need_request(request, self._refresh_file_index())
        if resolved is None:
            self.console.emit(
                f"⚠ Modelul a cerut {request}, dar nu poate fi citit. "
                "Cererile prin numărul din index (ex. NEED_FILE: 3) sunt cele sigure."
            )
            return None
        rel, symbol = resolved
        try:
            path = safe_join(self.project_dir, rel)
            if not path.is_file():
                self.console.emit(f"⚠ Modelul a cerut {request} (rezolvat: {rel}), dar fișierul lipsește.")
                return None
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return None
        self.agent_log.emit(f"📂 Modelul local a cerut fișierul: {request} → {rel}", "info")
        self.console.emit(f"📂 NEED_FILE satisfăcut: {request} → {rel}")
        if symbol:
            sliced = _slice_symbol(rel, text, symbol)
            if sliced:
                return f"# {rel}:{symbol}\n{sliced}"
        if len(text) <= 30000:
            return text
        sigs = _extract_signatures(rel, text)
        return (
            f"# {rel} (fișier mare: semnături + început; cere `{rel}:Symbol` pentru o clasă/funcție anume)\n"
            + "\n".join(sigs[:40])
            + "\n\n"
            + text[:8000]
        )

    def _ask_gemini_hint(self, rel: str, question: str, requirements: str) -> str:
        architect = self.session.architect
        if architect is None:
            return ""
        self._check()
        self.agent_log.emit(f"❓ {self._model_label()} întreabă pe Gemini ({rel}):\n{question}", "warn")
        hint = architect.answer_hint(rel, question, requirements, self.project_type, self.cancel)
        self.agent_log.emit(f"💡 Hint de la Gemini:\n{hint}", "info")
        return hint

    # ----- generare incrementală (Faza 3): schelet -> loturi -> asamblare -- #
    def _run_incremental_scaffold(self, step: dict, contract: Optional[dict],
                                  pmap: str,
                                  context_override: Optional[dict[str, str]] = None) -> Optional[str]:
        """Asamblează un fișier mare în pași mici: schelet verificat, apoi câte un simbol.

        Cod: fiecare increment recitește fișierul, scrie o singură piesă și e verificat
        de sintaxă imediat (respins + restaurat la eșec, max 3 reîncercări per simbol);
        la final, completitudinea exporturilor e verificată programatic. XML: secțiuni
        de câte 2 ID-uri, verificate de bună-formare (PR #3).
        Returnează codul asamblat (posibil parțial — bucla standard de review îl judecă
        mai departe) sau None la eșec total (fallback la fluxul normal de generare)."""
        rel = step["path"]
        target = safe_join(self.project_dir, rel)
        deps = step.get("depends_on", [])
        is_xml = _is_android_layout(rel)
        self._scaffold_refused = False
        self.agent_log.emit(
            f"🧩 Generare incrementală pentru {rel}: schelet + "
            f"{'secțiuni XML' if is_xml else 'loturi de simboluri'}…", "task")

        def _ask(q: str) -> str:
            return self._ask_gemini_hint(rel, q, step["requirements"])

        skeleton_requirements = step["requirements"]
        if is_xml:
            required_ids = _xml_required_ids(step, contract)
            if required_ids:
                skeleton_requirements += (
                    "\nRequired view IDs (create a <!-- SECTION: <id> --> marker + placeholder "
                    "element for each): " + ", ".join(required_ids)
                )

        try:
            code = self.qwen.write_skeleton(
                rel, step["description"], skeleton_requirements, self.project_type,
                project_files=self._index_paths(),
                context=context_override if context_override is not None else self._context_for(rel, deps, probe_text=""),
                project_map=pmap, contract=contract,
                on_need_file=self._read_requested_file, on_ask_gemini=_ask,
                    on_need_func=self._serve_need_func,
                on_token=self._on_token, cancel=self.cancel,
            )
        except ModelRefusalError as exc:
            self._flush()
            self._scaffold_refused = True
            self._note_refusal(rel)
            self.agent_log.emit(
                f"⛔ Modelul local a refuzat scheletul pentru {rel} — escaladez direct "
                "la Gemini, fără arderea încercărilor.", "warn")
            self.console.emit(f"⛔ Refuz al modelului local la scheletul {rel}: {exc}")
            return None
        except AgentError as exc:
            self._flush()
            self.console.emit(f"⚠ Scheletul pentru {rel} a eșuat ({exc}); trec la generarea normală.")
            return None
        self._flush()
        self.code_set.emit(f"{rel} — schelet", code)

        # Scheletul are voie să aibă placeholder-e (le înlocuiesc incrementurile);
        # verificarea normală, fără scutire, judecă asamblarea finală.
        prob = sanity_problem(code, rel, allow_placeholders=True)
        if prob:
            self.console.emit(f"⚠ Schelet respins la sanity check: {prob}")
            return None
        atomic_write_verified(target, code)
        _record_attempt_artifact(self.project_dir, rel, 0, code, "skeleton", "Schelet generat (Apelul 0).", 70)
        _update_attempt_journal(
            self.project_dir, rel,
            AttemptRecord(attempt=0, code=code, sanity_ok=True, syntax_ok=True, verdict="SKELETON", score=70),
            AttemptRecord(attempt=0, code=code, sanity_ok=True, syntax_ok=True, verdict="SKELETON", score=70),
        )

        # Verificarea scheletului: doar sintaxă/import (placeholder-ele nu trebuie rulate).
        result = check_syntax_only(self.project_dir, rel, self.console.emit, self.cancel)
        self.console.emit(f"{'✔' if result.ok else '✘'} Verificare schelet: {result.summary}")
        if not result.ok:
            self.agent_log.emit(f"🔧 Repar scheletul {rel} (o încercare)…", "task")
            try:
                code = self.qwen.write_file(
                    rel, step["description"], step["requirements"], self.project_type,
                    project_files=self._index_paths(),
                    context=context_override if context_override is not None else self._context_for(rel, deps, probe_text=code),
                    project_map=pmap,
                    on_need_file=self._read_requested_file, on_ask_gemini=_ask,
                    on_need_func=self._serve_need_func,
                    previous_code=code,
                    feedback=(
                        f"Skeleton verification failed:\n{result.as_log(2000)}\n"
                        "Fix the skeleton structure (imports, signatures, placeholder bodies). "
                        "Do NOT implement business logic yet."
                    ),
                    on_token=self._on_token, cancel=self.cancel, contract=contract,
                    attempt=2,  # reparare → modelul principal, nu cel rapid
                    force_full=is_xml,  # scheletul XML se rescrie complet, nu prin patch
                    on_log=lambda msg: self.agent_log.emit(msg, "warn"),
                )
            except ModelRefusalError as exc:
                self._flush()
                self._scaffold_refused = True
                self._note_refusal(rel)
                self.agent_log.emit(
                    f"⛔ Modelul local a refuzat repararea scheletului {rel} — escaladez "
                    "direct la Gemini, fără arderea încercărilor.", "warn")
                self.console.emit(f"⛔ Refuz al modelului local la scheletul {rel}: {exc}")
                return None
            except AgentError as exc:
                self._flush()
                self.console.emit(f"⚠ Repararea scheletului {rel} a eșuat ({exc}); trec la generarea normală.")
                return None
            self._flush()
            prob = sanity_problem(code, rel, allow_placeholders=True)
            if prob:
                self.console.emit(f"⚠ Schelet reparat respins la sanity check: {prob}")
                return None
            atomic_write_verified(target, code)
            _record_attempt_artifact(self.project_dir, rel, 0, code, "skeleton_repair", result.summary, 70)
            result = check_syntax_only(self.project_dir, rel, self.console.emit, self.cancel)
            self.console.emit(f"{'✔' if result.ok else '✘'} Reverificare schelet: {result.summary}")
            if not result.ok:
                self.console.emit(f"⚠ Scheletul {rel} tot nu trece verificarea; trec la generarea normală.")
                return None

        # Incrementuri: cod = simboluri din schelet (metodele stub, în ordinea
        # din schelet; la etapa 5 loturi de maxim 3, altfel câte unul), cu
        # recitire + verificare de sintaxă după fiecare; XML = secțiuni de
        # câte 2 ID-uri, verificate ca în PR #3. Planul din exporturile
        # contractului rămâne rezervă când scheletul nu numește metode.
        if is_xml:
            batches = _plan_xml_batches(step, contract)
        else:
            batches = _plan_member_batches(rel, code, contract, stage=step.get("stage"))
            if not batches:
                batches = _plan_increment_batches(contract)
            elif step.get("stage") == 5:
                self.agent_log.emit(
                    f"🧩 {rel}: fișier de legătură — {sum(len(b) for b in batches)} metode "
                    f"din schelet, în {len(batches)} loturi de maxim 2 simboluri.", "info")
        steps_done = 0

        def _accept_increment(batch: list[str], batch_no: int, new_code: str) -> None:
            nonlocal code
            code = new_code
            atomic_write_verified(target, code)
            # PR #37+#38: fișa se actualizează după fiecare funcție, dar
            # incrementul verificat doar sintactic rămâne provizoriu —
            # adevăr confirmat devine abia la verdictul OK / plase.
            self._update_file_card(rel, code, step.get("requirements", ""),
                                   score=70)
            self.code_set.emit(f"{rel} — lotul {batch_no}", code)
            _record_attempt_artifact(
                self.project_dir, rel, batch_no, code, "increment",
                "Lot implementat: " + ", ".join(batch), 70)
            _update_attempt_journal(
                self.project_dir, rel,
                AttemptRecord(attempt=batch_no, code=code, sanity_ok=True, syntax_ok=True,
                              verdict="INCREMENT", score=70),
                AttemptRecord(attempt=batch_no, code=code, sanity_ok=True, syntax_ok=True,
                              verdict="INCREMENT", score=70),
            )

        def _run_xml_batch(batch: list[str], batch_no: int) -> bool:
            batch_feedback: Optional[str] = None
            for _retry in range(2):
                self._check()
                try:
                    new_code = self.qwen.implement_xml_section(
                        rel, batch, code, self.project_type,
                        project_files=self._index_paths(),
                        context=context_override if context_override is not None else self._context_for(rel, deps, probe_text=code),
                        project_map=pmap, contract=contract,
                        feedback=batch_feedback,
                        on_token=self._on_token, cancel=self.cancel,
                        attempt=_retry + 1,
                    )
                except ModelRefusalError as exc:
                    self._flush()
                    self._scaffold_refused = True
                    self._note_refusal(rel)
                    self.agent_log.emit(
                        f"⛔ Modelul local a refuzat lotul XML {batch_no} pentru {rel} — "
                        "escaladez direct la Gemini, fără arderea încercărilor.", "warn")
                    self.console.emit(f"⛔ Refuz al modelului local la lotul XML {batch_no}: {exc}")
                    return False
                except (AgentError, PatchError) as exc:
                    self._flush()
                    self.console.emit(f"⚠ Lotul {batch_no} pentru {rel} a eșuat: {exc}")
                    batch_feedback = (
                        f"Previous increment attempt failed: {exc}. "
                        "Implement the batch symbols now with SEARCH/REPLACE blocks."
                    )
                    continue
                self._flush()
                prob = sanity_problem(new_code, rel)
                if prob:
                    batch_feedback = f"Sanity check failed: {prob}"
                    continue
                # Fiecare secțiune XML e verificată (bună-formare) imediat după umplere.
                try:
                    ET.fromstring(new_code)
                except ET.ParseError as exc:
                    batch_feedback = (
                        f"The XML is not well-formed after this section: {exc}. "
                        "Fix the XML structure (close every tag, quote every attribute) "
                        "for the assigned IDs only."
                    )
                    continue
                _accept_increment(batch, batch_no, new_code)
                return True
            return False

        def _run_code_increment(batch: list[str], batch_no: int,
                                extra_feedback: Optional[str] = None) -> bool:
            """Simbolurile lotului (1–3): recitește fișierul, scrie piesa, verifică, restaurează la eșec.

            Max 3 reîncercări per lot, fiecare cu feedback punctual (eroarea exactă).
            Niciodată nu se continuă pe cod stricat: candidatul respins nu rămâne pe disc.
            După increment, FIECARE simbol al lotului trebuie să existe și să aibă
            corpul implementat (nu gol, nu placeholder) — altfel lotul e respins."""
            nonlocal code
            batch_items = [str(b) for b in (batch or []) if str(b).strip()]
            symbols = [_symbol_name_from_export(b) for b in batch_items]
            symbol_label = ", ".join(symbols) if symbols else "?"
            batch_feedback = extra_feedback
            for retry in range(3):
                self._check()
                # Recitire: fișierul de pe disc e sursa de adevăr înainte de fiecare piesă.
                try:
                    disk_code = target.read_text(encoding="utf-8", errors="replace")
                    if disk_code.strip():
                        code = disk_code
                except OSError:
                    pass
                code_before = code
                done, remaining = _increment_progress(rel, code, contract, batch_items[0] if batch_items else "")
                try:
                    new_code = self.qwen.implement_increment(
                        rel, batch, code, self.project_type,
                        project_files=self._index_paths(),
                        context=context_override if context_override is not None else self._context_for(rel, deps, probe_text=code),
                        project_map=pmap, contract=contract,
                        feedback=batch_feedback,
                        on_token=self._on_token, cancel=self.cancel,
                        attempt=retry + 1,
                        done_symbols=done, remaining_symbols=remaining,
                        on_log=lambda msg: self.agent_log.emit(msg, "warn"),
                    )
                except ModelRefusalError as exc:
                    self._flush()
                    self._scaffold_refused = True
                    self._note_refusal(rel)
                    self.agent_log.emit(
                        f"⛔ Modelul local a refuzat incrementul pentru {symbol_label} ({rel}) — "
                        "escaladez direct la Gemini, fără arderea încercărilor.", "warn")
                    self.console.emit(f"⛔ Refuz al modelului local la incrementul {symbol_label}: {exc}")
                    return False
                except IdenticalCodeError:
                    self._flush()
                    self.console.emit(
                        f"⚠ Incrementul pentru {symbol_label} nu a modificat nimic "
                        f"(reîncercare {retry + 1}/3).")
                    batch_feedback = (
                        f"You did not modify anything. Replace the stub of `{symbol_label}` "
                        "with its complete implementation now, using SEARCH/REPLACE blocks."
                    )
                    continue
                except (AgentError, PatchError) as exc:
                    self._flush()
                    self.console.emit(f"⚠ Incrementul pentru {symbol_label} a eșuat: {exc}")
                    batch_feedback = (
                        f"Previous increment attempt failed: {exc}. "
                        f"Implement ONLY `{symbol_label}` now with SEARCH/REPLACE blocks."
                    )
                    continue
                self._flush()
                if sanitize_code_output(new_code, rel) == sanitize_code_output(code_before, rel):
                    self.console.emit(
                        f"⚠ Incrementul pentru {symbol_label} nu a modificat nimic "
                        f"(reîncercare {retry + 1}/3).")
                    batch_feedback = (
                        f"You did not modify anything. Replace the stub of `{symbol_label}` "
                        "with its complete implementation now, using SEARCH/REPLACE blocks."
                    )
                    continue
                prob = sanity_problem(new_code, rel)
                if prob:
                    self.console.emit(f"⚠ Increment respins pentru {symbol_label}: {prob}")
                    batch_feedback = f"Sanity check failed: {prob}"
                    continue
                # Verificare de sintaxă după fiecare increment: candidatul se scrie,
                # se verifică, iar la eșec se restaurează starea de dinainte.
                atomic_write_verified(target, new_code)
                result = check_syntax_only(self.project_dir, rel, self.console.emit, self.cancel)
                if not result.ok:
                    atomic_write_verified(target, code_before)
                    self.console.emit(
                        f"⚠ Increment respins pentru {symbol_label}: sintaxă invalidă; "
                        "am restaurat versiunea anterioară.")
                    batch_feedback = (
                        f"Your increment broke the file syntax:\n{result.as_log(1500)}\n"
                        f"Fix ONLY `{symbol_label}`; keep the rest of the file untouched. "
                        "Reply with complete blocks only: <<<<<<< SEARCH, the exact "
                        "placeholder lines copied from the file, =======, the complete "
                        "implementation, >>>>>>> REPLACE. Never start the reply with "
                        "'SEARCH:' or with the bare indented body.\n"
                        "Exact current placeholder text:\n```\n"
                        + "\n".join(
                            body for name, body, _s in _function_bodies(code_before, rel)
                            if name in symbols)[:3000]
                        + "\n```"
                    )
                    continue
                # Fiecare simbol al lotului trebuie să existe și să nu mai fie stub.
                defined_after = _defined_symbol_names(rel, new_code)
                stub_after = _stub_symbol_names(rel, new_code)
                failing = [s for s in symbols if s not in defined_after or s in stub_after]
                if failing:
                    atomic_write_verified(target, code_before)
                    failing_label = ", ".join(f"`{s}`" for s in failing)
                    batch_feedback = (
                        f"The symbol(s) {failing_label} are still missing or still have an "
                        "empty/placeholder body. Implement the COMPLETE working body now "
                        "with SEARCH/REPLACE blocks (no empty bodies, no stubs)."
                    )
                    self.console.emit(
                        f"⚠ Increment respins pentru {symbol_label}: "
                        f"{failing_label} încă neimplementat(e) (corp gol sau lipsă); "
                        "am restaurat versiunea anterioară.")
                    continue
                _accept_increment(batch, batch_no, new_code)
                return True
            self.console.emit(
                f"⚠ Simbolul {symbol_label} a eșuat după 3 reîncercări; trec mai departe "
                "(sweep-ul de completitudine + review decid).")
            return False

        if is_xml:
            for batch_no, batch in enumerate(batches, 1):
                steps_done += 1
                self.agent_log.emit(f"🧩 {rel}: lotul {batch_no}/{len(batches)} ({', '.join(batch)})", "task")
                if not _run_xml_batch(batch, batch_no):
                    self.console.emit(f"⚠ Asamblarea {rel} s-a oprit la lotul {batch_no}; codul parțial merge la review.")
                    return code

            stubs = _find_remaining_stubs(rel, code, contract, step)
            while stubs and steps_done < len(batches) + 2:
                steps_done += 1
                self.agent_log.emit(f"🧩 {rel}: lot suplimentar pentru stub-uri rămase ({', '.join(stubs[:2])})", "task")
                if not _run_xml_batch(stubs[:2], steps_done):
                    break
                stubs = _find_remaining_stubs(rel, code, contract, step)

            self.agent_log.emit(f"🧩 {rel}: asamblare incrementală terminată ({len(code.splitlines())} linii).", "ok")
            return code

        # Cod: loturile din schelet (metode stub, maxim 3 la etapa 5), în
        # ordinea din schelet. Un lot eșuat nu oprește asamblarea — sweep-ul
        # de completitudine îl reîncearcă țintit. Un refuz al modelului o
        # oprește: aceeași sarcină ar primi același refuz (PR #32).
        for batch_no, batch in enumerate(batches, 1):
            steps_done += 1
            self.agent_log.emit(f"🧩 {rel}: simbolul {batch_no}/{len(batches)} ({', '.join(batch)})", "task")
            _run_code_increment(batch, batch_no)
            if self._scaffold_was_refused():
                self.agent_log.emit(
                    f"⚠ {rel}: asamblare oprită la refuzul modelului local; "
                    "codul parțial merge la escaladarea Gemini.", "warn")
                return code

        # Verificare de completitudine: fiecare export din contract trebuie să existe
        # efectiv în fișier și să nu fie stub, iar fiecare metodă definită trebuie
        # să aibă corpul implementat. Lipsurile primesc incrementuri țintite.
        exports_order = [str(e) for e in ((contract or {}).get("exports") or [])]
        for sweep_round in range(3):
            missing = _missing_exports(rel, code, contract)
            stubs = _find_remaining_stubs(rel, code, contract, step)
            member_stubs = _remaining_member_stubs(rel, code, contract)
            export_symbols = {_symbol_name_from_export(e) for e in exports_order}
            todo = [e for e in exports_order if e in missing or e in stubs]
            todo += [m for m in member_stubs if m not in export_symbols]
            if not todo:
                break
            self.agent_log.emit(
                f"🧩 {rel}: completare țintită (runda {sweep_round + 1}): {', '.join(todo)}", "task")
            progressed = False
            for export in todo:
                steps_done += 1
                extra = None
                if export in missing:
                    extra = (
                        f"The symbol `{_symbol_name_from_export(export)}` is MISSING from the file. "
                        "Add it now with a SEARCH/REPLACE patch anchored on a neighboring line."
                    )
                else:
                    # PR #52: sweep-ul primeste excerptul exact al
                    # stub-ului, ca sa poata completa fara ghicit.
                    sym = _symbol_name_from_export(export)
                    stub = next((body for name, body, _s in
                                 _function_bodies(code, rel) if name == sym), "")
                    if stub:
                        extra = (
                            "Exact current placeholder text (copy SEARCH "
                            f"lines ONLY from here):\n```\n{stub}\n```")
                if _run_code_increment([export], steps_done, extra_feedback=extra):
                    progressed = True
                if self._scaffold_was_refused():
                    self.agent_log.emit(
                        f"⚠ {rel}: completare oprită la refuzul modelului local; "
                        "codul parțial merge la escaladarea Gemini.", "warn")
                    return code
            if not progressed:
                break

        missing = _missing_exports(rel, code, contract)
        stubs = _find_remaining_stubs(rel, code, contract, step)
        member_stubs = _remaining_member_stubs(rel, code, contract)
        if missing or stubs or member_stubs:
            incomplete_parts = [*missing, *[s for s in stubs if s not in missing]]
            export_symbols = {_symbol_name_from_export(e) for e in exports_order}
            incomplete_parts += [m for m in member_stubs if m not in export_symbols]
            incomplete = ", ".join(incomplete_parts)
            self.agent_log.emit(
                f"⚠ {rel}: asamblare terminată cu exporturi incomplete ({incomplete}); "
                "review-ul decide.", "warn")
        else:
            self.agent_log.emit(
                f"🧩 {rel}: asamblare incrementală terminată ({len(code.splitlines())} linii), "
                "toate exporturile prezente.", "ok")
        return code

    # ----- generare/reparație cerință cu cerință (PR #32) ---------------- #
    def _run_requirement_mode(self, step: dict, contract: Optional[dict], pmap: str,
                              peer_sigs: str, base_code: str,
                              glue_context: Optional[dict[str, str]] = None,
                              previously_refused: bool = False) -> tuple[bool, str, list[str]]:
        """Lucrează cerință cu cerință pe fișierele grele (etapa 5 / >8 cerințe).

        În loc de o sarcină cu R1–R26 deodată, fiecare grup mic de cerințe
        înrudite primește doar cerințele lui + vecinii relevanți + starea
        curentă a fișierului; patch-ul se verifică local (sintaxă + semnul
        cerinței în cod), progresul se salvează, apoi grupul următor.
        Bugetul de tokeni se resetează la fiecare grup. O cerință eșuată
        escaladează singură la Gemini, fără pierderea celor îndeplinite.
        Întoarce (toate_îndeplinite, cod_final, cerințe_neîndeplinite)."""
        rel = step["path"]
        target = safe_join(self.project_dir, rel)
        architect = self.session.architect
        reqs = [dict(r) for r in ((contract or {}).get("requirements") or [])
                if isinstance(r, dict) and str(r.get("desc", "")).strip()]
        if not reqs:
            for m in re.finditer(r"(?m)^\s*(R\d+)\s*[:.\-]\s*(.+)$", str(step.get("requirements") or "")):
                reqs.append({"id": m.group(1), "desc": m.group(2).strip()})
        if not reqs:
            return False, base_code, []
        groups = _requirement_groups(reqs)
        self.agent_log.emit(
            f"🧩 {rel}: lucru cerință cu cerință — {len(reqs)} cerințe în {len(groups)} grupuri"
            + (" (fișier refuzat anterior de modelul local: sarcina întreagă nu se repetă)" if previously_refused else "")
            + ".", "task")
        code = base_code
        atomic_write_verified(target, code)
        unmet: list[str] = []

        def _group_context(group_text: str) -> dict[str, str]:
            if glue_context:
                picked = {k: v for k, v in glue_context.items()
                          if re.search(rf"\b{re.escape(Path(k).stem)}\b", group_text)}
                return picked or dict(glue_context)
            return self._context_for(rel, list(step.get("depends_on") or []), probe_text=code)

        def _verify_group(candidate: str, group: list[dict]) -> tuple[bool, list[str], list[str]]:
            """(ok, dovezi_per_cerință, motive_neîndeplinite) pentru un candidat."""
            prob = sanity_problem(candidate, rel)
            if prob:
                return False, [], [f"Sanity check failed: {prob}"]
            atomic_write_verified(target, candidate)
            result = check_syntax_only(self.project_dir, rel, self.console.emit, self.cancel)
            if not result.ok:
                atomic_write_verified(target, code)
                return False, [], [f"Sintaxă invalidă după patch: {result.as_log(800)}"]
            changed = sanitize_code_output(candidate, rel) != sanitize_code_output(code, rel)
            # PR #41 (precizare, jurnalul 2026-12-23 14:18): plasa între
            # fișiere rulează ÎN verificarea de grup, nu doar după toate
            # grupurile — altfel R1 se bifa „patch aplicat, sintaxă OK"
            # cu MusicPlayerManager.play()/next() inventate, iar fișa
            # se confirma în bibliotecă. Doar problemele NOI față de
            # baza grupului blochează; cele preexistente nu pedepsesc
            # un grup nevinovat.
            cand_cross, _ = _cross_file_call_problems(
                self.project_dir, rel, candidate)
            base_cross, _ = _cross_file_call_problems(
                self.project_dir, rel, code) if code else ([], [])
            new_cross = [p for p in cand_cross if p not in base_cross]
            if new_cross:
                atomic_write_verified(target, code)
                group_ids = ", ".join(str(r["id"]) for r in group)
                return False, [], [
                    f"{group_ids}: invented cross-file call — fix it "
                    f"with a real method: {p}" for p in new_cross]
            evidences: list[str] = []
            reasons: list[str] = []
            already = getattr(self.qwen, "last_already_implemented", {}) or {}
            for req in group:
                rid = str(req.get("id", ""))
                proof = already.get(rid) or []
                if proof and evidence_lines_exist(candidate, proof):
                    # PR #44: dovada există în cod — cerința deja bună
                    # e recunoscută, codul identic corect nu e eșec.
                    evidences.append(f"{rid}: deja implementată, dovada verificată în cod")
                    continue
                ok_req, evidence = _requirement_satisfied(rel, str(req.get("desc", "")), candidate)
                if ok_req:
                    evidences.append(f"{req.get('id')}: {evidence}")
                elif evidence.startswith("niciun semn") and changed:
                    # Fără semn extractabil: patch aplicat + sintaxă OK e
                    # dovada locală disponibilă, numită cinstit în jurnal.
                    evidences.append(f"{req.get('id')}: patch aplicat, sintaxă OK")
                else:
                    reasons.append(f"{req.get('id')}: {evidence}")
            if reasons:
                atomic_write_verified(target, code)
                return False, evidences, reasons
            return True, evidences, []

        for group_idx, group in enumerate(groups, 1):
            self._check()
            group_text = "\n".join(f"{r['id']}: {r['desc']}" for r in group)
            group_ids = ", ".join(str(r["id"]) for r in group)
            self.agent_log.emit(
                f"🧩 {rel}: grupul {group_idx}/{len(groups)} — cerințele {group_ids}.", "task")
            group_done = False
            group_reasons: list[str] = []
            # PR #44: verificare înainte de grup — cerințele deja bune
            # în codul curent nu mai intră în sarcină (ipoteza lui
            # Liviu, confirmată: erau salvate din trecut).
            pre_ok = [str(r["id"]) for r in group
                      if _requirement_satisfied(rel, str(r.get("desc", "")), code)[0]]
            if len(pre_ok) == len(group):
                for rid in pre_ok:
                    self.agent_log.emit(
                        f"✔ Cerința {rid} îndeplinită (deja în cod, verificată înainte de grup)", "ok")
                continue
            for try_no in (1, 2):
                self._check()
                feedback = (
                    f"Implement ONLY these requirements in the current file: {group_ids}. "
                    "Keep everything else unchanged. Write complete working bodies (no empty "
                    "bodies, no stubs) and call the real neighbor methods named in the "
                    "requirements. If a requirement is already implemented "
                    "in the current file, answer ALREADY_IMPLEMENTED: R# | "
                    "<exact existing line> instead of changing correct code.\n"
                    + group_text
                )
                if group_reasons:
                    feedback += "\nPrevious try left these unmet:\n" + "\n".join(f"- {r}" for r in group_reasons)
                try:
                    candidate = self.qwen.write_file(
                        rel, step["description"], group_text, self.project_type,
                        project_files=self._index_paths(),
                        context=_group_context(group_text),
                        project_map=pmap,
                        on_need_file=self._read_requested_file,
                        on_need_func=self._serve_need_func,
                        on_ask_gemini=lambda q: self._ask_gemini_hint(rel, q, group_text),
                        previous_code=code,
                        feedback=feedback,
                        on_token=self._on_token, cancel=self.cancel,
                        contract=contract, attempt=try_no,
                        on_log=lambda msg: self.agent_log.emit(msg, "warn"),
                    )
                except ModelRefusalError as exc:
                    self._flush()
                    self._note_refusal(rel)
                    self.agent_log.emit(
                        f"⛔ Modelul local a refuzat cerințele {group_ids} ({rel}) — "
                        "escaladez doar acest grup la Gemini.", "warn")
                    self.console.emit(f"⛔ Refuz al modelului local la {group_ids}: {exc}")
                    group_reasons = ["Modelul local a refuzat acest grup de cerințe."]
                    break
                except (AgentError, PatchError, IdenticalCodeError) as exc:
                    self._flush()
                    group_reasons = [f"Generare eșuată: {exc}"]
                    self.agent_log.emit(
                        f"⚠ Cerințele {group_ids} încă neîndeplinite — reîncerc ({exc}).", "warn")
                    continue
                self._flush()
                ok_group, evidences, reasons = _verify_group(candidate, group)
                if ok_group:
                    code = candidate
                    group_done = True
                    for ev in evidences:
                        rid, _, ev_text = ev.partition(": ")
                        self.agent_log.emit(f"✔ Cerința {rid} îndeplinită ({ev_text})", "ok")
                    self._update_file_card(rel, code, group_text,
                                           confirmed=True, source="plase")
                    _record_attempt_artifact(
                        self.project_dir, rel, 300 + group_idx, code, "requirement_group",
                        f"Cerințe îndeplinite: {group_ids}", 80)
                    break
                group_reasons = reasons
                self.agent_log.emit(
                    f"⚠ Cerințele {group_ids} încă neîndeplinite — "
                    + ("reîncerc." if try_no == 1 else "escaladez grupul la Gemini."), "warn")
            if group_done:
                continue
            # Escaladare doar pentru grupul acesta, nu pentru tot fișierul.
            if architect is None:
                unmet.extend(group_reasons or [f"{group_ids}: neîndeplinite"])
                continue
            self.agent_log.emit(
                f"🆘 Escaladare la Gemini doar pentru cerințele {group_ids} ({rel})…", "warn")
            try:
                ref_fix = architect.escalate_fix(
                    rel, step["description"],
                    group_text + "\n\n" + format_contract_compact(contract),
                    code, "\n".join(group_reasons) or "Cerințele grupului nu sunt îndeplinite.",
                    self.project_type, self.cancel, peer_signatures=peer_sigs)
                candidate = parse_escalation_response(ref_fix, rel=rel, base_code=code)
            except (AgentError, PatchError) as exc:
                self.console.emit(f"⚠ Escaladarea pentru {group_ids} a eșuat: {exc}")
                unmet.extend(group_reasons or [f"{group_ids}: escaladare eșuată"])
                continue
            if not candidate.strip() or candidate == code:
                # PR #44: candidat identic + dovezi ALREADY_IMPLEMENTED
                # verificate în cod = cerințe deja bune, nu eșec.
                already = parse_already_implemented(ref_fix)
                proven = [str(r["id"]) for r in group
                          if evidence_lines_exist(code, already.get(str(r["id"]), []))]
                if len(proven) == len(group):
                    for rid in proven:
                        self.agent_log.emit(
                            f"✔ Cerința {rid} îndeplinită după escaladare (deja implementată, dovada verificată)", "ok")
                    continue
                unmet.extend(group_reasons or [f"{group_ids}: corecția Gemini nu a schimbat nimic"])
                continue
            ok_group, evidences, reasons = _verify_group(candidate, group)
            if ok_group:
                code = candidate
                for ev in evidences:
                    rid, _, ev_text = ev.partition(": ")
                    self.agent_log.emit(f"✔ Cerința {rid} îndeplinită după escaladare ({ev_text})", "ok")
                self._update_file_card(rel, code, group_text,
                                       confirmed=True, source="escaladare")
                _record_attempt_artifact(
                    self.project_dir, rel, 300 + group_idx, code, "requirement_group_escalated",
                    f"Cerințe îndeplinite prin escaladare: {group_ids}", 80)
            else:
                unmet.extend(reasons or group_reasons)
                self.agent_log.emit(
                    f"⚠ Cerințele {group_ids} rămân neîndeplinite și după escaladare; "
                    "progresul celorlalte grupuri rămâne salvat.", "warn")
        cross_problems, _peers = _cross_file_call_problems(self.project_dir, rel, code)
        # PR #39: numele nou pentru un concept confirmat e sarcină de
        # redenumire, nu libertate creativă (track vs song).
        try:
            cross_problems = cross_problems + name_problems(
                code, name_dictionary(self._librarian().all_cards()))
        except Exception:
            pass
        if cross_problems:
            unmet.extend(cross_problems)
            self.agent_log.emit(
                f"⚠ {rel}: verificarea între fișiere mai semnalează {len(cross_problems)} "
                "chemare(i) către metode vecine inexistente.", "warn")
        member_stubs = _remaining_member_stubs(rel, code, contract)
        if member_stubs:
            unmet.append(f"Metode încă stub după lucrul cerință cu cerință: {', '.join(member_stubs)}")
        return (not unmet), code, unmet

    # ----- un fișier: modelul local scrie -> salvare -> validare -> Gemini verifică -- #
    def _produce_file(self, step: dict) -> bool:
        rel = step["path"]
        try:
            self._librarian().set_working_file(rel)
        except Exception:
            pass
        target = safe_join(self.project_dir, rel)
        architect = self.session.architect
        assert architect is not None

        initial_code = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
        # Baza existentă e verificată înainte de a deveni „versiunea #0": un fișier
        # stricat (marcaje de conflict, trunchiat, XML malformat) nu e o bază de patch,
        # ci un artefact de diagnostic — generarea pornește de la zero, în mod complet.
        base_invalid_reason = _base_invalid_reason(rel, initial_code)
        base_invalid = base_invalid_reason is not None
        rejection_reasons: list[str] = []  # motivele respingerilor, pentru o eventuală escaladare finală
        feedback: Optional[str] = None
        if base_invalid:
            best_record: Optional[AttemptRecord] = None
            _record_attempt_artifact(
                self.project_dir, rel, 0, initial_code or "", "invalid_base",
                base_invalid_reason or "", -1000)
            _update_attempt_journal(
                self.project_dir, rel,
                AttemptRecord(attempt=0, code=initial_code or "", sanity_ok=False,
                              syntax_ok=False, verdict="INVALID_BASE", score=-1000,
                              unmet_issues=[base_invalid_reason or ""]),
                None)
            rejection_reasons.append(
                f"Existing file is invalid and must be rewritten from scratch: {base_invalid_reason}")
            feedback = _build_clean_retry_feedback(
                [f"The existing file is invalid ({base_invalid_reason}). "
                 "Write the COMPLETE file from scratch; do NOT output SEARCH/REPLACE blocks."], "")
            self.console.emit(
                f"⚠ {rel}: fișierul existent e invalid ({base_invalid_reason}); "
                "îl rescriu de la zero, fără patch peste baza stricată.")
        else:
            best_record = (
                AttemptRecord(
                    attempt=0,
                    code=initial_code,
                    sanity_ok=True,
                    syntax_ok=True,
                    verdict="INITIAL",
                    score=50,
                )
                if initial_code and initial_code.strip()
                else None
            )
        escalated = False
        force_full = False  # escaladare de mod: după 2 eșecuri de patch (buclă/trunchiere) → rescriere completă
        patch_loop_failures = 0
        contract = load_step_contract(self.project_dir, rel) or step.get("contract")
        deps = step.get("depends_on", [])
        # Vecini descoperiți de verificarea între fișiere: intră forțat în
        # context la încercarea următoare, cu semnăturile lor reale.
        extra_deps: list[str] = []
        glue_context: Optional[dict[str, str]] = None
        glue_omitted: list[str] = []
        glue_requirements = ""
        # Fișierul de legătură (etapa 5, schema PR #24) se generează ultimul,
        # cu realitatea în față: contractele vecinilor se reîmprospătează din
        # codul de pe disc, toți vecinii relevanți intră forțat în context cu
        # semnăturile lor reale, iar contractul lui numește vecinii reali —
        # nu harta veche de la planificare.
        if step.get("stage") == 5 and is_native_android(self.project_type):
            neighbor_set: list[str] = []
            probe = initial_code or ""
            for cand in (list(deps) + list((contract or {}).get("depends_on") or [])
                         + _detect_auto_dependencies(self.project_dir, rel, probe_text=probe)):
                if cand and cand != rel and cand not in neighbor_set:
                    neighbor_set.append(cand)
            refreshed: list[str] = []
            for neighbor in neighbor_set:
                try:
                    neighbor_path = safe_join(self.project_dir, neighbor)
                    if neighbor_path.is_file() and refresh_contract_from_code(
                            self.project_dir, neighbor,
                            neighbor_path.read_text(encoding="utf-8", errors="replace")):
                        refreshed.append(neighbor)
                except (OSError, ValueError):
                    continue
            extra_deps = neighbor_set
            if isinstance(contract, dict):
                contract = dict(contract)
                contract["depends_on"] = list(neighbor_set)
            # Context ușor de citit (PR #32): vecinii ceruți de cerințe intră
            # întregi, ceilalți folosiți cu semnături rezumate, restul omiși.
            glue_requirements = (
                f"{step.get('requirements', '')}\n{step.get('description', '')}\n"
                f"{format_contract_compact(contract)}"
            )
            glue_context = self._glue_context_for(
                rel, neighbor_set, probe_text=initial_code or "",
                requirements_text=glue_requirements)
            glue_omitted = [n for n in neighbor_set if n not in glue_context]
            self.agent_log.emit(
                f"🧩 {rel} e fișier de legătură (etapa 5): primește semnăturile reale ale vecinilor "
                f"({', '.join(neighbor_set) or 'niciun vecin pe disc încă'})"
                + (f"; contracte reîmprospătate din cod: {', '.join(refreshed)}." if refreshed else "."),
                "info")
        # Fișierele vecine nu se schimbă în timpul producerii acestui fișier: hărțile se calculează o dată.
        pmap = build_project_map(self.project_dir, exclude={rel, *deps})
        peer_sigs = build_project_map(self.project_dir, exclude={rel})
        # Harta numerotată (PR #6) se fixează tot aici: aceeași numerotare la
        # schelet, la toate încercările și la cererile NEED_FILE ale acestui fișier.
        self._refresh_file_index()

        # Deduplicarea cerințelor (PR #32): contractul + auditul + plasele
        # repetă aceleași cerințe cu formulări ușor diferite (R1≈R10...).
        # Sarcina dată modelului rămâne fără duplicate; cerințele distincte
        # (inclusiv precizările de legare a capacităților) rămân toate.
        if isinstance(contract, dict) and contract.get("requirements"):
            deduped_reqs, removed_reqs = dedupe_requirements(
                [dict(r) for r in contract["requirements"] if isinstance(r, dict)])
            if removed_reqs:
                contract = dict(contract)
                contract["requirements"] = deduped_reqs
                self.agent_log.emit(
                    f"🧹 {rel}: {removed_reqs} cerință(e) duplicate scoase din contract "
                    f"({len(deduped_reqs)} cerințe distincte rămân).", "info")
        deduped_text, removed_text = _dedupe_requirement_text(str(step.get("requirements") or ""))
        if removed_text:
            step = dict(step)
            step["requirements"] = deduped_text
            self.agent_log.emit(
                f"🧹 {rel}: {removed_text} cerință(e) duplicate scoase din sarcină.", "info")

        # Convergență (PR #36): cerințele se validează contra semnăturilor
        # complete ale vecinilor înainte de sarcină — o cerință care numește
        # o metodă inexistentă se rescrie pe echivalentul real sau dispare,
        # niciodată nu mai cere ce plasa interzice. Cerințele deja
        # îndeplinite în codul curent nu se mai re-adaugă între runde.
        if isinstance(contract, dict) and contract.get("requirements"):
            validated_reqs, validation_notes = _validate_requirements(
                self.project_dir, rel,
                [dict(r) for r in contract["requirements"] if isinstance(r, dict)])
            for note in validation_notes:
                self.agent_log.emit(f"{note} ({rel})", "warn")
            kept_reqs, satisfied_dropped = _drop_satisfied_requirements(
                rel, validated_reqs, initial_code or "")
            if satisfied_dropped:
                self.agent_log.emit(
                    f"🧹 {rel}: {satisfied_dropped} cerință(e) deja îndeplinite "
                    "nu se mai re-adaugă.", "info")
            if validation_notes or satisfied_dropped:
                contract = dict(contract)
                contract["requirements"] = kept_reqs
        cleaned_text, text_notes, text_dropped = _clean_requirement_text(
            self.project_dir, rel, str(step.get("requirements") or ""),
            initial_code or "")
        for note in text_notes:
            self.agent_log.emit(f"{note} ({rel})", "warn")
        if text_dropped:
            self.agent_log.emit(
                f"🧹 {rel}: {text_dropped} cerință(e) deja îndeplinite "
                "nu se mai re-adaugă.", "info")
        if text_notes or text_dropped:
            step = dict(step)
            step["requirements"] = cleaned_text

        # Reluare (PR #7): în modul resume, bugetul de încercări continuă din
        # jurnal (2/5, 3/5...), cu feedback-ul ultimei încercări — nu se
        # repornește de la 1/5 și modelul nu repetă aceleași greșeli. În celelalte
        # moduri (build/feedback/audit) producerea e nouă: buget proaspăt, ca acum.
        start_attempt = 1
        if getattr(self, "mode", "build") == "resume":
            attempts_done, last_unmet, j_best_attempt, j_best_score = _journal_resume_state(
                _load_attempt_journal(self.project_dir, rel))
            if attempts_done > 0:
                start_attempt = attempts_done + 1
                if last_unmet:
                    rejection_reasons.extend(last_unmet)
                    if feedback is None:
                        feedback = _build_clean_retry_feedback(last_unmet, "")
                # Cea mai bună versiune din jurnal rămâne protejată cu scorul ei
                # real (codul de pe disc sau, dacă fișierul lipsește, artefactul).
                if j_best_attempt and j_best_attempt >= 1 and not base_invalid:
                    best_code = initial_code
                    if not best_code or not best_code.strip():
                        best_code = _load_attempt_artifact_code(
                            self.project_dir, rel, j_best_attempt)
                    if best_code and best_code.strip():
                        best_record = AttemptRecord(
                            attempt=j_best_attempt,
                            code=best_code,
                            sanity_ok=True,
                            syntax_ok=(j_best_score or 0) >= 100,
                            verdict="RESUMED_BEST",
                            score=j_best_score if j_best_score is not None else 50,
                        )
                if start_attempt <= MAX_ATTEMPTS:
                    self.console.emit(
                        f"↻ Reluare: {rel} avea {attempts_done} încercări; "
                        f"continui de la {start_attempt}/{MAX_ATTEMPTS}.")
                else:
                    self.console.emit(
                        f"↻ Reluare: {rel} avea deja {attempts_done} încercări; "
                        "merg direct la escaladarea Gemini.")

        # Faza 3: fișierele noi mari se asamblează incremental (schelet + loturi),
        # apoi intră în bucla standard de validare + review ca versiune de pornire (scor 70).
        pending_scaffold_code: Optional[str] = None
        incremental_tried = False
        local_refused = False
        if start_attempt <= MAX_ATTEMPTS and _should_use_incremental(step, contract, initial_code, base_invalid=base_invalid):
            incremental_tried = True
            scaffold_code = self._call_incremental_scaffold(step, contract, pmap, context_override=glue_context)
            if scaffold_code:
                best_record = AttemptRecord(
                    attempt=0, code=scaffold_code, sanity_ok=True, syntax_ok=True,
                    verdict="SCAFFOLD", score=70,
                )
                pending_scaffold_code = scaffold_code
            if self._scaffold_was_refused():
                # Refuz la asamblare: încercările locale nu se ard pe aceeași
                # sarcină — escaladarea Gemini primește codul parțial ca bază.
                local_refused = True
                rejection_reasons.append(
                    "Modelul local a refuzat sarcina în timpul asamblării incrementale "
                    "(refuz de siguranță al modelului); escaladare directă la Gemini."
                )
                self.agent_log.emit(
                    f"⛔ {rel}: refuz al modelului local — trec direct la escaladarea Gemini, "
                    "fără arderea încercărilor.", "warn")

        # Lucru cerință cu cerință (PR #32): fișierele de legătură, sarcinile
        # cu multe cerințe și fișierele refuzate anterior nu mai primesc
        # sarcina întreagă deodată — fiecare grup de cerințe e scris,
        # verificat local și salvat separat; escaladarea e per grup.
        previously_refused = rel in self._refused_file_set()
        if not local_refused:
            base_for_req = (best_record.code if best_record else (initial_code or "")) or ""
            if base_for_req.strip() and _req_mode_applicable(step, contract, previously_refused):
                req_done, req_code, req_unmet = self._run_requirement_mode(
                    step, contract, pmap, peer_sigs, base_for_req,
                    glue_context=glue_context, previously_refused=previously_refused)
                if req_code and req_code.strip():
                    best_record = AttemptRecord(
                        attempt=0, code=req_code, sanity_ok=True, syntax_ok=True,
                        verdict="REQMODE", score=80 if req_done else 70,
                    )
                    pending_scaffold_code = None
                if req_done:
                    self.agent_log.emit(
                        f"✔ {rel}: toate cerințele îndeplinite cerință cu cerință.", "ok")
                    self._refresh_contract(rel)
                    return True
                if req_unmet:
                    rejection_reasons.extend(req_unmet)
                    feedback = _build_clean_retry_feedback(req_unmet[-5:], "")
                    self.agent_log.emit(
                        f"⚠ {rel}: cerință cu cerință a lăsat {len(req_unmet)} punct(e) "
                        "neîndeplinite; bucla standard continuă de la progresul salvat.", "warn")
            elif previously_refused and not base_for_req.strip():
                # Refuzat anterior și fără cod de pornire: direct escaladare,
                # fără repetarea sarcinii întregi la modelul local.
                local_refused = True
                rejection_reasons.append(
                    "Fișierul a fost refuzat de modelul local într-o rundă anterioară "
                    "a acestei rulări; escaladare directă la Gemini."
                )
                self.agent_log.emit(
                    f"⛔ {rel}: refuzat anterior în această rulare — escaladare directă "
                    "la Gemini, fără repetarea sarcinii întregi.", "warn")

        # Feedbackul de pe telefon (PR #27) se acumulează per fișier: odată
        # primit, rămâne în promptul încercărilor acestui fișier, chiar dacă
        # feedbackul de review se rescrie între încercări.
        remote_feedback_block = ""
        for attempt in range(start_attempt, MAX_ATTEMPTS + 1):
            if local_refused:
                break
            self._check()
            self._set_live(current_file=rel, attempt=attempt)
            remote_feedback_block += self._drain_remote_feedback()
            current_base = best_record.code if best_record else None

            if attempt == 1:
                self.agent_log.emit(f"📝 Sarcină pentru {self._model_label()} → {rel}\n{step['requirements']}", "task")
            else:
                self.agent_log.emit(
                    f"🔁 Refacere {rel} (încercarea {attempt}/{MAX_ATTEMPTS}) pe baza versiunii #{best_record.attempt if best_record else 0}.",
                    "task",
                )

            title = f"{rel} — încercarea {attempt}/{MAX_ATTEMPTS}"
            self.code_set.emit(title, "")

            code: Optional[str] = None
            if pending_scaffold_code is not None:
                # Codul asamblat incremental se validează și se review-uiește direct,
                # fără un apel write_file suplimentar.
                code = pending_scaffold_code
                pending_scaffold_code = None
                self.agent_log.emit(f"🧩 {rel}: cod asamblat incremental — trec la validare + review.", "task")

            attempt_patch_mode = use_patch_mode(current_base) and not force_full
            if code is None:
                try:
                    if glue_context is not None:
                        # Vecini noi descoperiți de verificarea între fișiere:
                        # contextul de legătură se recalculează o dată cu ei.
                        glue_neighbors = list(dict.fromkeys(list(deps) + extra_deps))
                        if set(glue_neighbors) != set(glue_context) | set(glue_omitted):
                            glue_context = self._glue_context_for(
                                rel, glue_neighbors, probe_text=current_base or "",
                                requirements_text=glue_requirements)
                            glue_omitted = [n for n in glue_neighbors if n not in glue_context]
                        attempt_context = glue_context
                    else:
                        attempt_context = self._context_for(
                            rel, list(deps) + extra_deps,
                            probe_text=current_base or (initial_code or ""))
                    code = self.qwen.write_file(
                        rel, step["description"], step["requirements"], self.project_type,
                        project_files=self._index_paths(),
                        # Sonda de dependențe folosește și baza invalidă (referințele @color etc.),
                        # chiar dacă generarea pornește de la zero.
                        context=attempt_context,
                        project_map=pmap,
                        on_need_file=self._read_requested_file,
                        on_need_func=self._serve_need_func,
                        on_ask_gemini=lambda q: self._ask_gemini_hint(rel, q, step["requirements"]),
                        previous_code=current_base,
                        feedback=(feedback or "") + remote_feedback_block if remote_feedback_block else feedback,
                        on_token=self._on_token, cancel=self.cancel,
                        contract=contract, attempt=attempt, force_full=force_full,
                        on_log=lambda msg: self.agent_log.emit(msg, "warn"),
                    )
                except ModelRefusalError as exc:
                    # Refuzul modelului nu arde încercarea: aceeași sarcină ar
                    # primi același refuz. Jurnalizăm, păstrăm cea mai bună
                    # versiune și escaladăm direct la Gemini (PR #32).
                    self._flush()
                    local_refused = True
                    self._note_refusal(rel)
                    self.agent_log.emit(
                        f"⛔ Modelul local a refuzat sarcina pentru {rel} — escaladez direct "
                        "la Gemini, fără arderea încercărilor.", "warn")
                    self.console.emit(f"⛔ Refuz al modelului local (încercarea {attempt}/{MAX_ATTEMPTS} nearsă): {exc}")
                    rejection_reasons.append(
                        "Modelul local a refuzat sarcina (refuz de siguranță al modelului); "
                        "escaladare directă la Gemini, fără arderea încercărilor."
                    )
                    _record_attempt_artifact(
                        self.project_dir, rel, 0, current_base or "", "model_refusal", str(exc), -1000)
                    break
                except IdenticalCodeError as exc:
                    self._flush()
                    self.console.emit(f"⚠ {exc}")
                    rejection_reasons.append(str(exc))
                    rec = AttemptRecord(
                        attempt=attempt,
                        code=current_base or "",
                        sanity_ok=False,
                        syntax_ok=False,
                        verdict="IDENTICAL",
                        score=-1000,
                        unmet_issues=[str(exc)],
                    )
                    _record_attempt_artifact(self.project_dir, rel, attempt, current_base or "", "identical_code", str(exc), -1000)
                    _update_attempt_journal(self.project_dir, rel, rec, best_record)

                    if not escalated and current_base:
                        escalated = True
                        self.agent_log.emit(f"🆘 Escaladare la Gemini pentru {rel} ({self._model_label()} a repetat cod identic)…", "warn")
                        ref_fix = architect.escalate_fix(
                            rel,
                            step["description"],
                            step["requirements"],
                            current_base,
                            feedback or "Previous attempt produced identical code.",
                            self.project_type,
                            self.cancel,
                            peer_signatures=peer_sigs,
                        )
                        # Gemini poate răspunde cu plic JSON (content complet) sau patch clasic.
                        # Doar plicul JSON se transformă în rescriere completă exactă; patch-ul
                        # clasic rămâne feedback SEARCH/REPLACE pentru modelul local, ca până acum.
                        parsed_fix = parse_escalation_response(ref_fix, rel=rel, base_code=current_base)
                        if (escalation_json_content(ref_fix)
                                and parsed_fix.strip() and parsed_fix != current_base
                                and sanity_problem(parsed_fix, rel) is None
                                and collapsed_candidate_problem(parsed_fix, rel, current_base) is None):
                            force_full = True
                            feedback = (
                                "MANDATORY: The architect provided the complete corrected file below. "
                                "Return it EXACTLY as the complete file content (no SEARCH/REPLACE blocks):\n"
                                f"```\n{parsed_fix}\n```"
                            )
                        else:
                            feedback = (
                                "MANDATORY REFERENCE FIX FROM ARCHITECT (apply these exact changes using SEARCH/REPLACE):\n"
                                f"{ref_fix}"
                            )
                        continue

                    report = (
                        f"Raport escaladare `{rel}`: {self._model_label()} a produs cod identic chiar și după intervenția Gemini. "
                        f"Se păstrează cea mai bună versiune (încercarea #{best_record.attempt if best_record else 'N/A'})."
                    )
                    self.agent_log.emit(f"🛑 {report}", "err")
                    self.chat_message.emit("AutoDev (Escaladare)", report)
                    break
                except AgentError as exc:
                    # Generare eșuată (trunchiată / buclă / Ollama): o tratăm ca încercare respinsă,
                    # nu ca oprire a întregului pipeline — mai avem încercări rămase.
                    self._flush()
                    self.console.emit(f"✘ Generare eșuată (încercarea {attempt}/{MAX_ATTEMPTS}): {exc}")
                    rejection_reasons.append(f"Generation failed: {exc}")
                    rec = AttemptRecord(
                        attempt=attempt,
                        code="",
                        sanity_ok=False,
                        syntax_ok=False,
                        verdict="GENERATION_FAILED",
                        score=-1000,
                        unmet_issues=[str(exc)],
                    )
                    _record_attempt_artifact(self.project_dir, rel, attempt, "", "generation_failed", str(exc), -1000)
                    _update_attempt_journal(self.project_dir, rel, rec, best_record)
                    feedback = _build_clean_retry_feedback(
                        [f"Previous generation failed: {exc}. Write a shorter, simpler, complete version."], ""
                    )
                    if attempt_patch_mode and _is_loop_or_truncation(str(exc)):
                        patch_loop_failures += 1
                        if patch_loop_failures >= 2 and not force_full:
                            force_full = True
                            self.console.emit(
                                "⚠ Patch eșuat de 2 ori (buclă/trunchiere); trec la rescriere completă.")
                            feedback += (
                                "\nRewrite the COMPLETE file from scratch; "
                                "do NOT output SEARCH/REPLACE blocks."
                            )
                    # Fallback incremental: o scriere completă eșuată pe buget
                    # (trunchiere sau răspuns gol, după scara din generate) nu
                    # se mai repetă ca scriere completă — următoarea încercare
                    # asamblează fișierul incremental (schelet + simboluri),
                    # unde fiecare apel e mic și bugetul se resetează per simbol.
                    if (not attempt_patch_mode and not incremental_tried
                            and _is_truncation_or_empty(str(exc))
                            and attempt < MAX_ATTEMPTS
                            and (Path(rel).suffix.lower() in INCREMENTAL_SUFFIXES
                                 or _is_android_layout(rel))):
                        incremental_tried = True
                        self.console.emit(
                            "⚠ Scriere completă trunchiată — trec la generare "
                            "incrementală pentru acest fișier.")
                        scaffold_code = self._call_incremental_scaffold(step, contract, pmap, context_override=glue_context)
                        if scaffold_code:
                            # O versiune mai bună deja existentă rămâne protejată:
                            # scaffold-ul (scor 70) o înlocuiește doar dacă nu e
                            # mai slab decât ea; codul scaffold intră oricum la
                            # validare + review în încercarea următoare.
                            if best_record is None or best_record.score <= 70:
                                best_record = AttemptRecord(
                                    attempt=0, code=scaffold_code, sanity_ok=True,
                                    syntax_ok=True, verdict="SCAFFOLD", score=70,
                                )
                            pending_scaffold_code = scaffold_code
                        if self._scaffold_was_refused():
                            local_refused = True
                            rejection_reasons.append(
                                "Modelul local a refuzat sarcina în timpul asamblării "
                                "incrementale de rezervă; escaladare directă la Gemini."
                            )
                            self.agent_log.emit(
                                f"⛔ {rel}: refuz al modelului local — trec direct la "
                                "escaladarea Gemini, fără arderea încercărilor rămase.", "warn")
                            break
                    continue

            self._flush()
            self.code_set.emit(title, code)

            prob = sanity_problem(code, rel)
            if not prob and best_record is not None:
                prob = collapsed_candidate_problem(code, rel, best_record.code)
            if self.qwen.last_truncated or self.qwen.last_looped:
                prob = prob or "răspunsul a fost tăiat sau blocat într-o buclă; scrie o versiune mai scurtă și simplă"

            if prob:
                self.console.emit(f"✘ Răspuns respins înainte de salvare: {prob}")
                rejection_reasons.append(f"Sanity check failed: {prob}")
                rec = AttemptRecord(
                    attempt=attempt,
                    code=code,
                    sanity_ok=False,
                    syntax_ok=False,
                    verdict="REJECTED_SANITY",
                    score=-1000,
                    unmet_issues=[prob],
                )
                _record_attempt_artifact(self.project_dir, rel, attempt, code, "rejected_sanity", prob, -1000)
                _update_attempt_journal(self.project_dir, rel, rec, best_record)
                feedback = _build_clean_retry_feedback([f"Sanity check failed: {prob}"], "")
                if attempt_patch_mode and (
                        getattr(self.qwen, "last_looped", False)
                        or getattr(self.qwen, "last_truncated", False)
                        or _is_loop_or_truncation(prob)):
                    patch_loop_failures += 1
                    if patch_loop_failures >= 2 and not force_full:
                        force_full = True
                        self.console.emit(
                            "⚠ Patch eșuat de 2 ori (buclă/trunchiere); trec la rescriere completă.")
                        feedback += (
                            "\nRewrite the COMPLETE file from scratch; "
                            "do NOT output SEARCH/REPLACE blocks."
                        )
                continue

            # Scriem candidatul atomic pentru a-l putea valida pe disc
            atomic_write_verified(target, code)
            self.console.emit(f"💾 Candidat scris atomic: {rel} ({len(code.splitlines())} linii)")

            result = validate_file(self.project_type, self.project_dir, rel,
                                   self.session.entry_file, self.console.emit, self.cancel)
            self.console.emit(f"{'✔' if result.ok else '✘'} {result.summary}")

            # Verificare între fișiere, deterministă, înainte de review:
            # chemările către metode vecine inexistente se prind din
            # semnăturile reale de pe disc, cu metodele reale numite în
            # feedback — fără o rundă Gemini și fără cercul contract↔realitate.
            cross_problems, cross_peers = _cross_file_call_problems(
                self.project_dir, rel, code)
            if cross_problems:
                for peer_rel in cross_peers:
                    if peer_rel not in extra_deps:
                        extra_deps.append(peer_rel)
                self.console.emit(
                    f"✘ Verificare între fișiere: {len(cross_problems)} chemare(i) "
                    "către metode vecine inexistente.")
                score = _compute_attempt_score(True, result.ok, "REFA", cross_problems)
                rec = AttemptRecord(
                    attempt=attempt, code=code, sanity_ok=True,
                    syntax_ok=result.ok, verdict="REFA", score=score,
                    unmet_issues=cross_problems,
                    raw_notes=_build_clean_retry_feedback(cross_problems, ""),
                )
                _record_attempt_artifact(
                    self.project_dir, rel, attempt, code, "crossfile_refa",
                    rec.raw_notes, score)
                if best_record is None or score >= best_record.score:
                    best_record = rec
                else:
                    atomic_write_verified(target, best_record.code)
                    self.console.emit(
                        f"↩ Versiunea #{attempt} (scor {score}) este mai slabă decât #{best_record.attempt} "
                        f"(scor {best_record.score}); am restaurat #{best_record.attempt}."
                    )
                _update_attempt_journal(self.project_dir, rel, rec, best_record)
                self._update_file_card(rel, code, step.get("requirements", ""),
                                       score=score)
                self._reject_contradicted_cards(rel, rec.raw_notes)
                self._set_live(last_verdict=f"{rel}: REFA (scor {score})")
                self.agent_log.emit(
                    f"Verdict {rel}: REFA (scor {score})\n{rec.raw_notes}", "warn")
                rejection_reasons.extend(cross_problems)
                feedback = _build_clean_retry_feedback(cross_problems, "")
                continue

            self._check()
            self.agent_log.emit(f"🔍 Gemini face review la {rel}…", "info")
            verdict, unmet, review_feedback = architect.review(
                rel, step["description"], step["requirements"], code, result.as_log(4000),
                self.project_type, attempt, self.cancel,
                contract=contract, peer_signatures=peer_sigs, run_ok=result.ok)
            if verdict == "OK" and not result.ok:
                # Plasă de siguranță: matricea forțează deja REFA la run_ok=False.
                verdict = "REFA"
                unmet = [f"[automated verification] Verification failed -> {result.as_log(1500)}"]
                review_feedback = _build_clean_retry_feedback(unmet, result.as_log(2500))

            notes = review_feedback if verdict != "OK" else ""
            unmet = [] if verdict == "OK" else unmet[:5]
            score = _compute_attempt_score(True, result.ok, verdict, unmet)
            rec = AttemptRecord(
                attempt=attempt,
                code=code,
                sanity_ok=True,
                syntax_ok=result.ok,
                verdict=verdict,
                score=score,
                unmet_issues=unmet,
                raw_notes=notes,
            )

            status_label = "accepted" if verdict == "OK" else ("review_refa" if result.ok else "validation_failed")
            _record_attempt_artifact(self.project_dir, rel, attempt, code, status_label, notes or result.summary, score)

            if best_record is None or score >= best_record.score:
                best_record = rec
            else:
                # Restaurăm imediat versiunea mai bună pe disc ca să nu păstrăm o regresie
                atomic_write_verified(target, best_record.code)
                self.console.emit(
                    f"↩ Versiunea #{attempt} (scor {score}) este mai slabă decât #{best_record.attempt} "
                    f"(scor {best_record.score}); am restaurat #{best_record.attempt}."
                )

            _update_attempt_journal(self.project_dir, rel, rec, best_record)
            self._set_live(last_verdict=f"{rel}: {verdict} (scor {score})")

            self.agent_log.emit(
                f"Verdict {rel}: {verdict} (scor {score})" + (f"\n{notes}" if notes else ""),
                "ok" if verdict == "OK" else "warn",
            )
            if verdict == "OK":
                # PR #38: abia verdictul OK confirmă funcțiile în registru.
                self._update_file_card(rel, code, step.get("requirements", ""),
                                       confirmed=True, source="Gemini",
                                       score=score)
                self._refresh_contract(rel)
                return True
            self._update_file_card(rel, code, step.get("requirements", ""),
                                   score=score)
            self._reject_contradicted_cards(rel, notes)
            rejection_reasons.extend(unmet)
            feedback = _build_clean_retry_feedback(unmet, result.as_log(2500))

        if start_attempt > MAX_ATTEMPTS:
            # Bugetul de încercări a fost consumat într-o rulare anterioară:
            # direct escaladarea Gemini, fără rescrierea fișierului de la zero.
            # Dacă nici escaladarea nu convinge, cea mai bună versiune din
            # jurnal rămâne pe disc (protejată ca până acum).
            if not escalated and self._escalate_no_valid_version(
                step, target, best_record, initial_code, rejection_reasons, contract, peer_sigs
            ):
                self._refresh_contract(rel)
                return True
            if best_record and best_record.code:
                atomic_write_verified(target, best_record.code)
                self.agent_log.emit(
                    f"⚠ {rel}: nici escaladarea nu a produs o versiune validă; "
                    f"păstrez cea mai bună versiune din jurnal "
                    f"(încercarea #{best_record.attempt}, scor {best_record.score}).",
                    "err",
                )
            else:
                self.agent_log.emit(f"⚠ {rel}: nicio versiune validă generată în {MAX_ATTEMPTS} încercări.", "err")
            return False

        # Escaladarea finală se încearcă o dată și când există o versiune
        # REFA bună (ex. scor 80, o nepotrivire între fișiere): corecția de
        # referință Gemini primește motivele + semnăturile reale ale
        # vecinilor și poate rupe cercul pe care încercările locale nu l-au
        # rupt. Dacă nici ea nu convinge review-ul, cea mai bună versiune
        # locală rămâne pe disc (nu starea inițială).
        if not escalated and self._escalate_no_valid_version(
            step, target, best_record, initial_code, rejection_reasons, contract, peer_sigs
        ):
            self._refresh_contract(rel)
            return True

        if best_record and best_record.attempt > 0:
            atomic_write_verified(target, best_record.code)
            self.agent_log.emit(
                f"⚠ {rel}: limita de {MAX_ATTEMPTS} încercări atinsă; păstrez cea mai bună versiune "
                f"(încercarea #{best_record.attempt}, scor {best_record.score}).",
                "err",
            )
        else:
            self.agent_log.emit(f"⚠ {rel}: nicio versiune validă generată în {MAX_ATTEMPTS} încercări.", "err")
        return False

    def _escalate_no_valid_version(self, step: dict, target: Path,
                                   best_record: Optional[AttemptRecord],
                                   initial_code: Optional[str],
                                   rejection_reasons: list[str],
                                   contract: Optional[dict], peer_sigs: str) -> bool:
        """Escaladare finală când încercările locale nu au produs o versiune OK.

        Cere lui Gemini o corecție de referință (contract + ultimele motive de respingere
        + semnăturile reale ale vecinilor), o aplică (patch peste codul de bază, altfel
        cod complet), o validează și o trece prin review ca pe o încercare normală.
        Întoarce True doar dacă verdictul e OK; altfel restaurează cea mai bună
        versiune existentă (nu se salvează gunoi).
        """
        rel = step["path"]
        architect = self.session.architect
        assert architect is not None
        self._check()

        base_code = best_record.code if best_record else ""
        # Motive unice, în ordinea apariției; feedback curat (max 5 corecții punctuale).
        unique_reasons = list(dict.fromkeys(r for r in rejection_reasons if r.strip()))
        issues = _build_clean_retry_feedback(unique_reasons[-5:], "")
        if not base_code:
            issues += (
                "\nThe local model produced NO valid code at all for this file. "
                "Return the COMPLETE file content (not a patch)."
            )
        requirements = step["requirements"]
        contract_text = format_contract_compact(contract)
        if contract_text:
            requirements = f"{requirements}\n\n{contract_text}"
        # PR #34: escaladarea primește și planul de gândire salvat al
        # modelului local — deciziile deja luate sunt context, nu se pierd.
        saved_plan = load_thinking_plan(self.project_dir, rel) or {}
        plan_text = render_thinking_plan(saved_plan, focus_text=requirements)
        if plan_text:
            requirements += (
                "\n\nLocal model's saved thinking plan (decisions already made; "
                "keep the sound ones, real signatures override the plan):\n"
                f"{plan_text}"
            )

        self.agent_log.emit(
            f"🆘 Escaladare la Gemini pentru {rel} (încercările locale nu au produs o versiune OK)…",
            "warn",
        )
        try:
            ref_fix = architect.escalate_fix(
                rel, step["description"], requirements, base_code, issues,
                self.project_type, self.cancel, peer_signatures=peer_sigs,
            )
        except Cancelled:
            raise
        except AgentError as exc:
            self.console.emit(f"⚠ Escaladarea la Gemini pentru {rel} a eșuat: {exc}")
            return False

        esc_attempt = MAX_ATTEMPTS + 1
        title = f"{rel} — escaladare Gemini"
        self.code_set.emit(title, "")

        # Răspunsul Gemini poate fi plic JSON cu `content` complet, JSON cu patch,
        # patch SEARCH/REPLACE clasic sau cod complet — parserul tolerant le acoperă pe toate.
        code = parse_escalation_response(ref_fix, rel=rel, base_code=base_code)

        prob = sanity_problem(code, rel) if code.strip() else "Corecția Gemini este goală."
        if not prob:
            reference = best_record.code if best_record is not None else (initial_code or "")
            if reference:
                prob = collapsed_candidate_problem(code, rel, reference)
        if prob:
            self.console.emit(f"✘ Corecția Gemini pentru {rel} respinsă înainte de salvare: {prob}")
            rec = AttemptRecord(
                attempt=esc_attempt, code=code, sanity_ok=False, syntax_ok=False,
                verdict="REJECTED_SANITY", score=-1000, unmet_issues=[prob],
            )
            _record_attempt_artifact(
                self.project_dir, rel, esc_attempt, code, "escalated",
                f"Escaladare Gemini respinsă la sanity check: {prob}", -1000)
            _update_attempt_journal(self.project_dir, rel, rec, best_record)
            return False

        self._flush()
        self.code_set.emit(title, code)
        atomic_write_verified(target, code)
        self.console.emit(f"💾 Candidat din escaladare scris atomic: {rel} ({len(code.splitlines())} linii)")

        result = validate_file(self.project_type, self.project_dir, rel,
                               self.session.entry_file, self.console.emit, self.cancel)
        self.console.emit(f"{'✔' if result.ok else '✘'} {result.summary}")

        self._check()
        self.agent_log.emit(f"🔍 Gemini face review la {rel} (escaladare)…", "info")
        verdict, unmet, review_feedback = architect.review(
            rel, step["description"], step["requirements"], code, result.as_log(4000),
            self.project_type, esc_attempt, self.cancel,
            contract=contract, peer_signatures=peer_sigs, run_ok=result.ok)
        if verdict == "OK" and not result.ok:
            verdict = "REFA"
            unmet = [f"[automated verification] Verification failed -> {result.as_log(1500)}"]
            review_feedback = _build_clean_retry_feedback(unmet, result.as_log(2500))

        notes = review_feedback if verdict != "OK" else ""
        unmet = [] if verdict == "OK" else unmet[:5]
        score = _compute_attempt_score(True, result.ok, verdict, unmet)
        rec = AttemptRecord(
            attempt=esc_attempt, code=code, sanity_ok=True, syntax_ok=result.ok,
            verdict=verdict, score=score, unmet_issues=unmet, raw_notes=notes,
        )
        _record_attempt_artifact(
            self.project_dir, rel, esc_attempt, code, "escalated",
            notes or result.summary, score)

        if verdict == "OK":
            _update_attempt_journal(self.project_dir, rel, rec, rec)
            # PR #34: deciziile din reparația Gemini acceptată intră în plan,
            # ca încercările viitoare să pornească de la ele.
            plan = merge_thinking_plan(
                saved_plan, decisions_from_code(code),
                source="gemini", attempt=esc_attempt, rel=rel)
            save_thinking_plan(self.project_dir, rel, plan)
            self._update_file_card(rel, code, step.get("requirements", ""),
                                   confirmed=True, source="escaladare",
                                   score=score)
            self.agent_log.emit(
                f"✔ {rel}: versiune validă obținută prin escaladare la Gemini (scor {score}).", "ok")
            return True

        # PR #34: deciziile contrazise de review-ul escaladării se marchează
        # respinse în plan — nu se mai reinjectează la încercările următoare.
        self._update_file_card(rel, code, step.get("requirements", ""),
                               score=score)
        self._reject_contradicted_cards(rel, review_feedback)
        contradicted = plan_contradicted_identifiers(review_feedback)
        if contradicted:
            save_thinking_plan(self.project_dir, rel, merge_thinking_plan(
                saved_plan, [], contradicted=contradicted, rel=rel))

        # Escaladarea nu a convins review-ul: restaurăm cea mai bună versiune
        # locală (sau starea inițială, dacă nu există niciuna), fără gunoi pe disc.
        _update_attempt_journal(self.project_dir, rel, rec, best_record)
        if best_record is not None and best_record.code:
            atomic_write_verified(target, best_record.code)
        elif initial_code is not None:
            atomic_write_verified(target, initial_code)
        else:
            try:
                target.unlink()
            except OSError:
                pass
        self.agent_log.emit(
            f"⚠ {rel}: nici escaladarea la Gemini nu a produs o versiune validă (scor {score}); "
            "am restaurat cea mai bună versiune existentă.", "err")
        return False

    def _save_progress(self, steps: list[dict], completed: list[str], done: bool = False,
                       failed: Optional[list[str]] = None,
                       in_progress: Optional[dict] = None,
                       blocked: Optional[list[str]] = None) -> None:
        try:
            save_state(self.project_dir, {
                "goal": self.text,
                "project_type": self.project_type,
                "entry_file": self.session.entry_file,
                "steps": steps,
                "completed": completed,
                "failed": list(failed or []),
                "blocked": list(blocked or []),
                "in_progress": in_progress or {},
                "done": done,
            })
        except OSError as exc:
            self.console.emit(f"⚠ Nu am putut salva checkpoint-ul: {exc}")

    def _close_checkpoint(self, steps: list[dict], failed: list[str],
                          blocked: list[str], ok: bool) -> None:
        """Închide checkpoint-ul la finalul unei rulări de audit/feedback.

        Regula lui Liviu (cazul WizMusic, 2026-12-20): după „Verifică
        proiectul" încheiat cu verificarea finală OK, proiectul e gata —
        checkpoint-ul se închide (progres complet, Continuă fără pași
        rămași) și urcarea pe GitHub urmează ca la generare. Fără această
        închidere, checkpoint-ul rămânea la starea generării (5/6), iar
        Continuă ar fi reluat lucrul pe o aplicație deja gata. La eșec,
        checkpoint-ul rămâne deschis (done=False), cu pașii reparați
        marcați terminați, ca reluarea să continue de unde trebuie.
        Scopul și fișierul de intrare din checkpoint-ul vechi se păstrează:
        auditul nu are voie să rescrie scopul proiectului."""
        state = load_state(self.project_dir) or {}
        seen: set[str] = set()
        unique_steps: list[dict] = []
        for step in steps:
            path = str(step.get("path") or "")
            if path and path not in seen:
                seen.add(path)
                unique_steps.append(step)
        completed = [s["path"] for s in unique_steps
                     if s["path"] not in failed and s["path"] not in blocked]
        try:
            save_state(self.project_dir, {
                "goal": state.get("goal") or self.text,
                "project_type": self.project_type,
                "entry_file": state.get("entry_file") or self.session.entry_file,
                "steps": unique_steps,
                "completed": completed,
                "failed": list(failed),
                "blocked": list(blocked),
                "in_progress": {},
                "done": bool(ok),
            })
        except OSError as exc:
            self.console.emit(f"⚠ Nu am putut salva checkpoint-ul: {exc}")
            return
        if ok:
            self.agent_log.emit(
                f"✔ Verificare finală OK — închid checkpoint-ul "
                f"({len(completed)}/{len(unique_steps)} pași); Continuă nu mai are pași rămași.",
                "ok")
        else:
            self.agent_log.emit(
                f"⚠ Verificare finală fără succes — checkpoint-ul rămâne deschis "
                f"pentru Continuă ({len(completed)}/{len(unique_steps)} pași).",
                "warn")

    def _completed_marker_problem(self, rel: str) -> Optional[str]:
        """Problema de marcaje a unui fișier marcat terminat în checkpoint.

        Checkpoint-ul spune „terminat", dar discul e adevărul: un fișier cu
        marcaje de diff/conflict e corupt (cazul LibraryManager, 2026-12-20)
        și trebuie readus în lucru, nu sărit ca terminat. None dacă fișierul
        lipsește (completitudinea planului îl generează) sau e curat."""
        try:
            target = safe_join(self.project_dir, rel)
            if not target.is_file():
                return None
            content = target.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return None
        return diff_marker_problem(content, rel)

    def _run_steps(self, steps: list[dict], completed: Optional[list[str]] = None,
                   save_checkpoint: bool = False) -> tuple[list[str], list[str]]:
        """Execută pașii; returnează (failed, blocked).

        Pașii ale căror dependențe directe au eșuat în această rulare sunt săriți
        (blocked_by_dependency) — modulele independente continuă. Checkpoint după fiecare pas.
        La Android pașii se ordonează pe schema de etape (PR #24): piesele
        ușoare întâi, fișierele de legătură la final, cu etapa numită în jurnal."""
        stages: dict[str, int] = {}
        if is_native_android(self.project_type):
            steps = order_steps_by_stage(steps, self.session.entry_file, self.project_type)
            stages = classify_android_stages(steps, self.session.entry_file)
            for step in steps:
                step["stage"] = stages[step["path"]]
        failed: list[str] = []
        blocked: list[str] = []
        done_list = list(completed or [])
        for index, step in enumerate(steps, 1):
            self._check()
            rel = step["path"]
            self._set_live(
                step_index=index, step_total=len(steps), current_file=rel,
                stage=stages.get(rel),
                stage_name=ANDROID_STAGE_NAMES[stages[rel]] if rel in stages else "",
                attempt=0)
            stage_suffix = (
                f" · etapa {stages[rel]} ({ANDROID_STAGE_NAMES[stages[rel]]})"
                if rel in stages else "")
            if rel in done_list:
                marker_prob = self._completed_marker_problem(rel)
                if marker_prob is None:
                    self.agent_log.emit(f"⏭ Pasul {index}/{len(steps)}: {rel} (deja terminat)", "info")
                    continue
                # „Terminat" în checkpoint, corupt pe disc: baza invalidă din
                # _produce_file îl rescrie de la zero, fără patch peste marcaje.
                done_list.remove(rel)
                self.agent_log.emit(
                    f"⚠ Pasul {index}/{len(steps)}: {rel} era marcat terminat în "
                    f"checkpoint, dar fișierul de pe disc e corupt: {marker_prob} "
                    "Îl readuc în lucru.", "warn")
            broken_deps = [d for d in step.get("depends_on", []) if d in failed or d in blocked]
            if broken_deps:
                blocked.append(rel)
                self.agent_log.emit(
                    f"⏭ Pasul {index}/{len(steps)}: {rel} omis (dependență eșuată: {', '.join(broken_deps)}){stage_suffix}",
                    "warn",
                )
                if save_checkpoint:
                    self._save_progress(steps, done_list, done=False, failed=failed, blocked=blocked)
                continue
            if save_checkpoint:
                self._save_progress(steps, done_list, done=False, failed=failed, blocked=blocked,
                                    in_progress={"file": rel})
            self.agent_log.emit(f"━━ Pasul {index}/{len(steps)}: {rel}{stage_suffix} ━━", "plan")
            if self._produce_file(step):
                done_list.append(rel)
            else:
                failed.append(rel)
            if save_checkpoint:
                self._save_progress(steps, done_list, done=False, failed=failed, blocked=blocked)
        return failed, blocked

    # ----- Android: build + reparație automată pe erorile Gradle (Faza 3) -- #
    def _repair_one_gradle_file(self, rel_err: str, err_lines: list[str],
                                android_spec: dict, round_idx: int) -> bool:
        """O reparație Gradle pe un fișier: model local, escaladare Gemini la blocaj.

        Returnează True dacă fișierul a fost rescris cu o corecție acceptată."""
        architect = self.session.architect
        assert architect is not None
        self._check()
        try:
            target = safe_join(self.project_dir, rel_err)
        except ValueError:
            return False
        if not target.is_file():
            return False
        current_code = target.read_text(encoding="utf-8", errors="replace")
        contract = load_step_contract(self.project_dir, rel_err)
        pmap = build_project_map(self.project_dir, exclude={rel_err})
        self._refresh_file_index()
        ctx = self._context_for(rel_err, (contract or {}).get("depends_on", []), current_code)

        self.agent_log.emit(f"🔧 Reparație Gradle → {rel_err} ({len(err_lines)} erori)", "task")
        # Feedbackul de pe telefon primit între timp intră și în reparația
        # Gradle curentă (PR #27), ca linie numită explicit pentru model.
        remote_fb = self._drain_remote_feedback()
        if remote_fb:
            err_lines = list(err_lines) + [remote_fb.strip()]
        fixed: Optional[str] = None
        try:
            fixed = self.qwen.fix_gradle_errors(
                rel_err, err_lines, current_code, android_spec,
                contract=contract, context=ctx, project_map=pmap,
                project_files=self._index_paths(),
                on_token=self._on_token, cancel=self.cancel,
                attempt=round_idx,
                on_log=lambda msg: self.agent_log.emit(msg, "warn"),
            )
            self._flush()
        except (PatchError, AgentError) as exc:
            self._flush()
            self.agent_log.emit(f"🆘 Escaladare Gradle la Gemini pentru {rel_err}: {exc}", "warn")
            try:
                ref_fix = architect.escalate_fix(
                    rel_err, "Android file failing Gradle compilation",
                    json.dumps(android_spec, ensure_ascii=False),
                    current_code, "\n".join(err_lines), "Android",
                    self.cancel, peer_signatures=pmap,
                )
                fixed = apply_patches(current_code, ref_fix, rel=rel_err)
            except (PatchError, AgentError) as esc_exc:
                self.console.emit(f"⚠ Escaladarea Gradle pentru {rel_err} a eșuat: {esc_exc}")
                fixed = None
        if fixed is None:
            return False
        prob = sanity_problem(fixed, rel_err)
        if prob:
            self.console.emit(f"⚠ Corecția Gradle pentru {rel_err} respinsă la sanity check: {prob}")
            return False
        atomic_write_verified(target, fixed)
        self._refresh_contract(rel_err)
        _record_attempt_artifact(
            self.project_dir, rel_err, 100 + round_idx, fixed, "gradle_fix",
            "\n".join(err_lines), 90)
        _update_attempt_journal(
            self.project_dir, rel_err,
            AttemptRecord(attempt=100 + round_idx, code=fixed, sanity_ok=True, syntax_ok=True,
                          verdict="GRADLE_FIX", score=90,
                          unmet_issues=list(err_lines)),
            AttemptRecord(attempt=100 + round_idx, code=fixed, sanity_ok=True, syntax_ok=True,
                          verdict="GRADLE_FIX", score=90),
        )
        return True

    def _run_android_build_and_repair(self) -> tuple[bool, str]:
        """Rulează assembleDebug și repară automat fișierele cu erori (max 3 runde de reparație)."""
        self._set_live(phase="Gradle")
        proj_path = Path(self.project_dir)
        architect = self.session.architect
        assert architect is not None
        android_spec = load_android_spec(self.project_dir)
        last_out = ""

        # Runda locală (înainte de Gradle): capcanele de configurare cunoscute
        # (ex. android.useAndroidX=true lipsă) se repară fără o rundă de build arsă.
        local_problems = android_local_config_problems(proj_path)
        if local_problems:
            self.agent_log.emit(
                "⚠ Verificare locală Android (înainte de Gradle):\n"
                + "\n".join(f"• {p}" for p in local_problems),
                "warn",
            )
            if not (proj_path / "gradle.properties").is_file():
                atomic_write_verified(proj_path / "gradle.properties", "")
            self._repair_one_gradle_file("gradle.properties", local_problems, android_spec, 0)
            remaining = android_local_config_problems(proj_path)
            if remaining:
                self.console.emit(
                    "⚠ Problemele locale Android rămân după reparație; "
                    "build-ul va arăta eroarea reală.")

        for round_idx in range(1, MAX_GRADLE_REPAIR_ROUNDS + 1):
            self._check()
            ok_build, build_out, gradle_errors = run_gradle_build(
                proj_path, log=self.console.emit, cancel=self.cancel)
            last_out = build_out
            if ok_build:
                self.console.emit("✔ Gradle build reușit!")
                return True, build_out

            self.agent_log.emit(
                f"✘ Gradle build eșuat (runda {round_idx}/{MAX_GRADLE_REPAIR_ROUNDS}). "
                f"Fișiere cu erori: {len(gradle_errors)}",
                "warn",
            )
            if not gradle_errors:
                # Nicio eroare atribuită: fișierul de reparat urmează task-ul
                # eșuat (resurse -> tema sursă, manifest -> AndroidManifest,
                # dependențe -> app/build.gradle.kts), cu extrasul de eroare
                # real, nu coada jurnalului.
                fallback_file = gradle_fallback_file(proj_path, build_out)
                if (proj_path / fallback_file).is_file():
                    gradle_errors = {fallback_file: [gradle_error_excerpt(build_out)]}
                else:
                    break
            for rel_err, err_lines in gradle_errors.items():
                self._repair_one_gradle_file(rel_err, err_lines, android_spec, round_idx)
        # Verificare finală după ultima rundă de reparații
        ok_final, final_out, _ = run_gradle_build(proj_path, log=self.console.emit, cancel=self.cancel)
        if ok_final:
            self.console.emit("✔ Gradle build reușit!")
        else:
            self.agent_log.emit(
                f"✘ Bucla de reparare Gradle s-a încheiat după {MAX_GRADLE_REPAIR_ROUNDS} runde "
                "fără build reușit — aplicația NU e gata.", "warn")
        return ok_final, final_out or last_out

    def _android_build_repair_and_deploy(self) -> bool:
        """Build cu reparație automată; la succes, instalare pe telefon + review vizual Gemini."""
        architect = self.session.architect
        assert architect is not None
        proj_path = Path(self.project_dir)
        pkg = resolve_android_package(proj_path)
        ok_build, build_out = self._run_android_build_and_repair()
        if not ok_build:
            self.console.emit(f"✘ Gradle build eșuat:\n{build_out}")
            return False
        # PR #39: probă pe emulator după build reușit — degradare
        # grațioasă, nu blochează niciodată fluxul; crash-ul devine
        # sarcină de reparație cu logcat-ul tradus simplu.
        smoke_state, smoke_msg = emulator_smoke(self.project_dir, pkg)
        if smoke_state == "ok":
            self.console.emit(f"✔ Probă emulator: {smoke_msg}")
        elif smoke_state == "crash":
            self.agent_log.emit(
                f"⚠ Probă emulator: {smoke_msg}", "warn")
        else:
            self.console.emit(f"ℹ Probă emulator: {smoke_msg}")
        ok_adb, shot, msg = deploy_and_capture_android(proj_path, pkg, log=self.console.emit)
        if ok_adb and shot:
            self.agent_log.emit("👁 Gemini Vision analizează captura de pe telefon…", "info")
            verdict, notes = architect.review_screenshot(shot, self.text, self.cancel)
            self.agent_log.emit(f"Verdict UI telefon: {verdict}\n{notes}",
                                "ok" if verdict == "OK" else "warn")
            self.chat_message.emit("Gemini (Vision)", f"Verdict UI: {verdict}\n{notes}")
        else:
            self.console.emit(f"⚠ ADB: {msg}")
        return True

    # ----- verificare finală + raport (Faza 3) ------------------------------ #
    def _load_contracts_map(self) -> dict[str, dict]:
        contracts: dict[str, dict] = {}
        for rel in list_project_files(self.project_dir):
            contract = load_step_contract(self.project_dir, rel)
            if contract:
                contracts[rel] = contract
        return contracts

    def _refresh_contract(self, rel: str) -> None:
        """După o reparație acceptată, contractul fișierului se rescrie din codul real."""
        try:
            target = safe_join(self.project_dir, rel)
            if target.is_file() and refresh_contract_from_code(
                    self.project_dir, rel,
                    target.read_text(encoding="utf-8", errors="replace")):
                self.console.emit(f"📄 Contract reîmprospătat din codul real: {rel}")
        except (OSError, ValueError):
            pass

    def _inject_android_constraints_if_needed(self, steps: list[dict]) -> list[dict]:
        """La Android, constrângerile din fișa salvată intră în contractele task-urilor noi."""
        if not is_native_android(self.project_type):
            return steps
        spec = load_android_spec(self.project_dir)
        if spec:
            return inject_android_constraints(steps, spec)
        return steps

    def _missing_plan_steps(self, known_paths: Optional[set] = None) -> list[dict]:
        """Pașii din planul salvat (checkpoint) ale căror fișiere lipsesc de pe disc.

        Auditul repară fișierele existente; fără completarea asta, fișierele din
        plan niciodată generate rămân lipsă și build-ul pică pe referințe
        nerezolvate (cazul WizMusic: oprit la 12/18, 4 fișiere lipsă)."""
        state = load_state(self.project_dir)
        plan_steps = (state or {}).get("steps") or []
        missing = plan_missing_files(self.project_dir, plan_steps)
        if not missing:
            return []
        known = known_paths or set()
        return self._drop_foreign_tasks(
            [s for s in plan_steps
             if s.get("path") in missing and s.get("path") not in known])

    def _merge_runtime_safety_tasks(self, tasks: list[dict],
                                    files: list[str]) -> list[dict]:
        """Task-uri de reparație din plasa anti-crash, îmbinate cu auditul.

        Scanează fișierele existente pe toate limbajele (runtime_
        safety_problems dispecerizează pe sufix: Kotlin, Python, Java,
        C++, JS/TS, HTML; .xml prin layout_overlap_problems). Un fișier
        semnalat devine task de reparație prin fluxul normal (pasul din
        plan dacă există, cu problemele adăugate la cerințe); dacă
        auditul Gemini are deja un task pe fișier, problemele se adaugă
        la cerințele lui."""
        files = self._convention_files(files)
        tasks = self._drop_foreign_tasks(tasks)
        state = load_state(self.project_dir)
        plan_by_path = {s.get("path"): s for s in (state or {}).get("steps") or []}
        by_path = {t["path"]: t for t in tasks}
        added: list[str] = []
        for rel in files:
            if not rel.endswith((".kt", ".xml", ".py", ".java", ".cpp",
                                 ".cc", ".cxx", ".h", ".hpp", ".js",
                                 ".ts", ".html", ".htm")):
                continue
            if _is_test_file(rel):
                continue
            try:
                code = safe_join(self.project_dir, rel).read_text(
                    encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            problems = (runtime_safety_problems(code, rel)
                        + layout_overlap_problems(code, rel))
            if not problems:
                continue
            self._check()
            fix_text = (
                "\n\nRuntime-safety fixes (mandatory, from the local "
                "anti-crash net — fix EVERY item, keep all contract "
                "exports exact):\n"
                + "\n".join(f"- {p}" for p in problems)
                + "\n- Wrap failing calls (network, external processes, "
                "IO, library execute) in the language's error handling "
                "returning Result/error state (try/catch, try/except, "
                "checked return codes and stream state, fetch .catch); "
                "async work catches errors and SHOWS them; "
                "user-triggered async actions show loading plus a visible "
                "success/empty/error outcome; external engines are "
                "initialized AND updated on first start before dependent "
                "actions activate (preparation state visible, actions "
                "gated until ready); search has a visible magnifier "
                "button next to the field (plus the IME search action on "
                "Android or a form submit on Web) as the main trigger; "
                "mutually exclusive sections start with exactly one "
                "visible (FrameLayout: the others "
                "android:visibility=\"gone\" in XML; Web: JS-toggled "
                "sections hidden in HTML/CSS except the first), initial "
                "visibility set at startup; file-producing operations "
                "verify the real file exists before reporting success."
            )
            if rel in by_path:
                by_path[rel]["requirements"] = (
                    str(by_path[rel].get("requirements") or "") + fix_text)
            else:
                step = dict(plan_by_path.get(rel) or {})
                step["path"] = rel
                step.setdefault("description",
                                "Runtime-safety repair (anti-crash net)")
                step["requirements"] = (
                    str(step.get("requirements") or "") + fix_text)
                step.setdefault("depends_on", [])
                tasks.append(step)
                by_path[rel] = step
            added.append(rel)
        if added:
            self.agent_log.emit(
                "🛡 Plasa anti-crash a semnalat fișiere de reparat "
                "(siguranță la rulare / feedback vizibil):\n"
                + "\n".join(f"• {r}" for r in added), "warn")
        return tasks

    def _complete_missing_plan_files(
        self, steps: list[dict], failed: list[str], blocked: list[str],
    ) -> tuple[list[dict], list[str], list[str]]:
        """Generează fișierele din plan lipsă de pe disc, prin fluxul normal.

        Completitudinea se judecă independent de build: raportăm și generăm
        fișierele lipsă chiar dacă build-ul ar pica mai devreme la configurare."""
        missing = plan_missing_files(self.project_dir, steps)
        if not missing:
            return steps, failed, blocked
        self.agent_log.emit(
            "⚠ Fișiere din plan lipsă pe disc — le generez acum:\n"
            + "\n".join(f"• {rel}" for rel in missing),
            "warn",
        )
        missing_steps = [s for s in steps if s.get("path") in missing]
        save_plan_contracts(self.project_dir, missing_steps)
        f2, b2 = self._run_steps(missing_steps)
        failed = failed + [f for f in f2 if f not in failed]
        blocked = blocked + [b for b in b2 if b not in blocked]
        still_missing = plan_missing_files(self.project_dir, steps)
        if still_missing:
            self.agent_log.emit(
                "✘ Fișiere din plan încă lipsă după generare: "
                + ", ".join(still_missing), "warn")
        else:
            self.agent_log.emit("✔ Planul e complet pe disc: toate fișierele din plan există.", "ok")
        return steps, failed, blocked

    def _reverify_glue_files(self, steps: list[dict], failed: list[str],
                             blocked: list[str]) -> tuple[list[str], list[str]]:
        """Reverifică local fișierele de legătură înainte de verificarea finală.

        Un vecin reparat după ce fișierul de legătură a trecut poate rupe o
        chemare (metoda redenumită sau ștearsă): verificarea între fișiere
        (PR #18) prinde ruptura local, iar fișierul de legătură reintră în
        lucru cu semnăturile reale — înainte ca Gradle să ardă o rundă pe o
        legătură cunoscut ruptă."""
        if not is_native_android(self.project_type):
            return failed, blocked
        stages = classify_android_stages(steps, self.session.entry_file)
        for step in steps:
            rel = step["path"]
            if stages.get(rel) != 5 or rel in failed or rel in blocked:
                continue
            try:
                target = safe_join(self.project_dir, rel)
                if not target.is_file():
                    continue
                code = target.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            problems, _peers = _cross_file_call_problems(self.project_dir, rel, code)
            if not problems:
                continue
            self._check()
            self.agent_log.emit(
                f"⚠ Reverificare legătură: {rel} cheamă metode vecine inexistente "
                f"({len(problems)} chemare(i)) — îl readuc în lucru înainte de Gradle.",
                "warn")
            repair_step = dict(step)
            repair_step["stage"] = 5
            repair_step["requirements"] = (
                str(step.get("requirements") or "")
                + "\n\nFix ONLY these exact cross-file issues:\n"
                + "\n".join(f"- {p}" for p in problems))
            if not self._produce_file(repair_step) and rel not in failed:
                failed.append(rel)
        return failed, blocked

    def _merge_functional_net_tasks(self, tasks: list[dict]) -> list[dict]:
        """Adaugă task-urile plaselor funcționale locale peste cele ale auditului.

        Plasele (PR #30) prind determinist, fără Gemini: capacități publice
        nechemate, descărcări care raportează succes pe fișiere presupuse,
        progres înmulțit de două ori. Task-urile pe același fișier se îmbină
        (cerințele se adaugă, fără duplicate), nu se dublează."""
        net_tasks, journal = _functional_net_tasks(
            self.project_dir, self.project_type, self.session.entry_file)
        self._emit_net_journal(journal)
        if net_tasks:
            # PR #55: aceleași constatări a doua oară = fără progres; frâna
            # oprește învârtirea audit->plase cu cauza numită.
            fp = _net_tasks_fingerprint(net_tasks)
            seen = getattr(self, "_net_fingerprints_seen", None)
            if seen is None:
                seen = self._net_fingerprints_seen = set()
            if fp in seen:
                self.agent_log.emit(
                    "⛔ Plase funcționale: aceleași constatări de două ori, "
                    "fără progres — opresc bucla de legare și raportez "
                    "cauza, nu mă învârt. Progresul salvat rămâne; "
                    "Continuă reia de la el.", "err")
                return tasks
            seen.add(fp)
        if not net_tasks:
            return tasks
        by_path = {t["path"]: t for t in tasks}
        for net_task in net_tasks:
            existing = by_path.get(net_task["path"])
            if existing is None:
                tasks.append(net_task)
                by_path[net_task["path"]] = net_task
                continue
            contract = existing.get("contract")
            if not isinstance(contract, dict):
                existing["contract"] = net_task["contract"]
                existing["requirements"] = net_task["requirements"]
                continue
            reqs = [dict(r) for r in contract.get("requirements") or []
                    if isinstance(r, dict)]
            for r in net_task["contract"].get("requirements") or []:
                desc = str(r.get("desc", "")).strip()
                if desc:
                    reqs.append({"id": "", "desc": desc})
            # Deduplicare pe similaritate (PR #32): auditul + plasele nu mai
            # repetă aceleași cerințe cu formulări ușor diferite.
            reqs, removed = dedupe_requirements(reqs)
            if removed:
                self.agent_log.emit(
                    f"🧹 {net_task['path']}: {removed} cerință(e) duplicate scoase "
                    "la îmbinarea audit + plase.", "info")
            contract["requirements"] = reqs
            deps = list(contract.get("depends_on") or [])
            for d in net_task["contract"].get("depends_on") or []:
                if d not in deps:
                    deps.append(d)
            contract["depends_on"] = deps
            existing["requirements"] = "\n".join(
                f"{r['id']}: {r['desc']}" for r in reqs)
            existing["depends_on"] = deps
        return tasks

    def _repair_functional_nets(self, steps: list[dict], failed: list[str],
                                blocked: list[str]) -> tuple[list[dict], list[str], list[str]]:
        """Repară constatările plaselor funcționale înainte de verificarea finală.

        Un build verde nu dovedește funcționalitatea (WizMusic: BUILD
        SUCCESSFUL cu next/prev moarte). Plasele rulează pe codul de pe
        disc; constatările devin task-uri de legare/reparație prin fluxul
        normal, ca fișierele lipsă din plan."""
        net_tasks, journal = _functional_net_tasks(
            self.project_dir, self.project_type, self.session.entry_file)
        self._emit_net_journal(journal)
        if not net_tasks:
            return steps, failed, blocked
        fp = _net_tasks_fingerprint(net_tasks)
        seen = getattr(self, "_net_fingerprints_seen", None)
        if seen is None:
            seen = self._net_fingerprints_seen = set()
        if fp in seen:
            self.agent_log.emit(
                "⛔ Plase funcționale: aceleași constatări de două ori, "
                "fără progres — opresc bucla de legare și raportez cauza, "
                "nu mă învârt. Progresul salvat rămâne; Continuă reia "
                "de la el.", "err")
            return steps, failed, blocked
        seen.add(fp)
        self.agent_log.emit(
            "🛠 Plasele funcționale au găsit "
            + str(len(net_tasks)) + " fișier(e) de legat/reparat:\n"
            + "\n".join(f"• {t['path']} — {t['description']}" for t in net_tasks),
            "warn")
        save_plan_contracts(self.project_dir, net_tasks)
        f2, b2 = self._run_steps(net_tasks)
        failed = failed + [f for f in f2 if f not in failed]
        blocked = blocked + [b for b in b2 if b not in blocked]
        known = {s["path"] for s in steps}
        steps = steps + [t for t in net_tasks if t["path"] not in known]
        # Raportare cinstită: reparația „reușită" pe fișier nu dovedește
        # legarea — reverificăm plasele pe codul rezultat.
        remaining, _journal = _functional_net_tasks(
            self.project_dir, self.project_type, self.session.entry_file)
        if remaining:
            self.agent_log.emit(
                "⚠ Plase funcționale încă nerezolvate după reparație: "
                + ", ".join(t["path"] for t in remaining), "warn")
        else:
            self.agent_log.emit(
                "✔ Plasele funcționale sunt curate după reparație.", "ok")
        return steps, failed, blocked

    def _run_final_check_and_report(
        self, steps: list[dict], failed: list[str], blocked: list[str],
    ) -> tuple[RunResult, list[dict], list[str], list[str]]:
        """Completitudinea planului, apoi verificarea cap-coadă cu buclă de reparație.

        Bucla rulează până la verificare reușită sau epuizarea rundelor
        (MAX_FINAL_REPAIR_ROUNDS): eșecurile vin în straturi, deci o singură
        rundă urmată de upload e o finalizare falsă. Returnează
        (rezultat_final, steps_actualizate, failed, blocked)."""
        mismatch = self._project_type_mismatch()
        if mismatch:
            # Verificarea pe tipul greșit nu poate trece niciodată, iar
            # rundele de reparație ar alerga după o eroare fantomă: oprim
            # aici, cu cauza numită în raport, fără nicio rundă.
            self.agent_log.emit(mismatch, "err")
            self.console.emit(mismatch)
            final = RunResult(False, mismatch)
            report = build_final_report(self.project_dir, self.project_type, steps, failed, blocked, final)
            self.chat_message.emit("AutoDev (Raport)", report)
            return final, steps, failed, blocked
        steps, failed, blocked = self._complete_missing_plan_files(steps, failed, blocked)
        failed, blocked = self._reverify_glue_files(steps, failed, blocked)
        steps, failed, blocked = self._repair_functional_nets(steps, failed, blocked)

        self._set_live(phase="verificare finală")
        final = run_final_project_check(
            self.project_type, self.project_dir, self.session.entry_file,
            self.console.emit, self.cancel)
        self._set_live(build_ok=final.ok, build_summary=final.summary,
                       last_verdict=f"Verificare finală: {final.summary}")
        self.console.emit(f"{'✔' if final.ok else '✘'} Verificare finală: {final.summary}")

        round_idx = 0
        # Frâna de buclă (PR #36): amprenta constatărilor per fișier, rundă
        # de rundă. Un fișier care pică de două ori cu aceleași constatări
        # (nicio constatare închisă) iese din buclă cu cauza raportată —
        # rundele identice nu mai ard încercări la nesfârșit.
        prev_findings: dict[str, frozenset] = {}
        no_progress_counts: dict[str, int] = {}
        braked_files: set[str] = set()
        brake_notes: list[str] = []
        if not final.ok and getattr(final, "template_failure", False):
            # PR #55: eșecul e în șablonul fabricii, nu în codul
            # proiectului — auditul pe main.py ar repara cod bun.
            self.agent_log.emit(
                "⛔ Eșec de șablon al fabricii: opresc curat, fără rundă "
                "de reparație pe main.py. Codul Python rămâne cum e; "
                "cauza e în jurnalul Gradle de mai sus.", "err")
        # PR #63 (designul lui Liviu): verificarea deterministă rămâne
        # prima, dar proiectul nu se mai declară curat doar pe plase.
        # Bucla rulează și când compilarea e verde, până când verificarea
        # completă Gemini (toate fișierele + semnalele fabricii) dă
        # verdict curat pe codul curent; pașii R intră în aceeași buclă
        # de aplicare + reverificare + recompilare, plafon ca până acum.
        while not getattr(final, "template_failure", False) \
                and round_idx < MAX_FINAL_REPAIR_ROUNDS:
            if final.ok and self._full_verification_is_current():
                self.agent_log.emit(
                    "✔ Verificare completă deja curată pe codul curent — "
                    "nu repet apelul Gemini.", "ok")
                break
            architect = self.session.architect
            if architect is None:
                break
            round_idx += 1
            self._check()
            self._set_live(phase="verificare completă",
                           repair_round=round_idx)
            if not final.ok:
                self.agent_log.emit(
                    f"🛠 Verificarea finală a picat — runda {round_idx}/"
                    f"{MAX_FINAL_REPAIR_ROUNDS} de verificare completă…",
                    "warn")
            tasks, _summary = self._full_verification_tasks(
                "" if final.ok else final.as_log(4000))
            known = {s["path"] for s in steps}
            tasks = tasks + [t for t in self._missing_plan_steps(known) if t["path"] not in {x["path"] for x in tasks}]
            tasks = self._merge_functional_net_tasks(tasks)
            cur_findings = _round_findings(tasks)
            for braked_rel, brake_info in _loop_brake(prev_findings, cur_findings).items():
                # A doua rundă cu aceeași amprentă = fișierul a picat de
                # două ori cu aceleași constatări: frâna acționează acum,
                # înaintea plafonului de runde.
                no_progress_counts[braked_rel] = no_progress_counts.get(braked_rel, 0) + 1
                if braked_rel not in braked_files:
                    braked_files.add(braked_rel)
                    remaining = "; ".join(brake_info["remaining"][:6])
                    note = (
                        f"⛔ Buclă fără progres pe {braked_rel}: aceleași constatări de "
                        f"{no_progress_counts[braked_rel] + 1} ori — opresc și raportez cauza. "
                        f"Cauză probabilă: {brake_info['cause']}. "
                        f"Constatări rămase: {remaining}. "
                        "Progresul salvat rămâne; Continuă reia de la el.")
                    brake_notes.append(note)
                    self.agent_log.emit(note, "err")
                    self.console.emit(note)
            prev_findings = cur_findings
            if braked_files:
                tasks = [t for t in tasks if t["path"] not in braked_files]
            if not tasks:
                if brake_notes:
                    self.agent_log.emit(
                        "⛔ Bucla de reparație s-a oprit pe frâna de progres: "
                        "fișierele rămase au aceleași constatări, fără progres măsurabil.",
                        "warn")
                elif final.ok:
                    self.agent_log.emit(
                        "✔ Verificare completă curată și compilare verde — "
                        "proiectul e legat cap-coadă.", "ok")
                else:
                    self.agent_log.emit(
                        "⚠ Verificarea completă nu a produs pași concreți "
                        "de reparație; opresc bucla.", "warn")
                break
            save_plan_contracts(self.project_dir, tasks)
            f2, b2 = self._run_steps(tasks)
            failed = failed + [f for f in f2 if f not in failed]
            blocked = blocked + [b for b in b2 if b not in blocked]
            steps = steps + [t for t in tasks if t["path"] not in known]
            steps, failed, blocked = self._complete_missing_plan_files(steps, failed, blocked)
            failed, blocked = self._reverify_glue_files(steps, failed, blocked)
            steps, failed, blocked = self._repair_functional_nets(steps, failed, blocked)
            self._set_live(phase="verificare finală")
            final = run_final_project_check(
                self.project_type, self.project_dir, self.session.entry_file,
                self.console.emit, self.cancel)
            self._set_live(build_ok=final.ok, build_summary=final.summary,
                           last_verdict=f"Reverificare finală (runda {round_idx}/{MAX_FINAL_REPAIR_ROUNDS}): {final.summary}")
            self.console.emit(
                f"{'✔' if final.ok else '✘'} Reverificare finală (runda {round_idx}/{MAX_FINAL_REPAIR_ROUNDS}): {final.summary}")

        if not final.ok and brake_notes:
            final = RunResult(
                False,
                final.summary + " Frână de buclă: " + " ".join(brake_notes),
                final.output)
        if not final.ok:
            self.agent_log.emit(
                f"✘ Bucla de reparație s-a încheiat după {round_idx} rundă/runde fără verificare "
                "finală reușită — aplicația NU e gata. "
                f"Eroare rămasă: {final.summary} "
                "Pasul următor: corectează cauza din raportul final sau apasă «Verifică proiectul» "
                "pentru o nouă rundă de audit + reparație.",
                "warn",
            )

        report = build_final_report(self.project_dir, self.project_type, steps, failed, blocked, final)
        self.chat_message.emit("AutoDev (Raport)", report)
        return final, steps, failed, blocked

    def _maybe_push(self, commit_message: str, publish_apk: bool = False) -> str:
        if not self.auto_push:
            return ""
        self._check()
        self.console.emit("🚀 Upload pe GitHub…")
        result = push_project(self.project_dir, self.settings, self.console.emit, self.cancel, commit_message)
        self.console.emit(f"{'✔' if result.ok else '✘'} {result.summary}")
        summary = f" GitHub: {result.summary}"
        # PR #59 (cererea lui Liviu): după compilarea reușită și urcarea
        # codului, APK-ul se publică descărcabil pe GitHub Releases, cu
        # linkul în jurnal și în rezumatul din interfață. Eșecul
        # publicării nu strică compilarea/urcarea codului.
        if publish_apk and result.ok:
            find_apk = getattr(github_manager, "find_project_apk", None)
            apk = find_apk(self.project_dir) if find_apk else None
            if apk is None:
                self.console.emit(
                    "ℹ Niciun APK compilat în proiect; nu public nimic pe "
                    "GitHub Releases.")
            else:
                rel = github_manager.publish_apk_release(
                    self.project_dir, self.settings, self.console.emit,
                    apk_path=apk)
                summary += f" {rel.summary}"
        return summary

    def _gate_audit_tasks(self, tasks: list[dict], files: list[str],
                          audit: dict) -> list[dict]:
        """PR #57: poarta unică a auditului vag, jurnalizată."""
        tasks = self._drop_foreign_tasks(tasks)
        kept, vague = _gate_vague_audit_tasks(
            tasks, files, (audit or {}).get("failed_contracts"))
        if vague:
            self.agent_log.emit(
                "⚠ Audit fără eroare concretă — ignorat, verificările "
                "fabricii sunt curate: "
                + "; ".join(f"{t['path']} — {t['description']}" for t in vague),
                "warn")
        return kept

    # ----- PR #63: verificarea completă (designul lui Liviu) ------------- #
    def _read_all_convention_files(
            self, files: list[str]) -> tuple[dict[str, str], list[str]]:
        """Conținutul INTEGRAL al tuturor fișierelor convenției.

        Spre deosebire de `_read_files` (buget, taie pe tăcute), aici niciun
        fișier text nu cade din pachet: gruparea pe apeluri o face
        verificarea completă. Returnează (conținuturi, sărite_numite)."""
        contents: dict[str, str] = {}
        skipped: list[str] = []
        for rel in files:
            if Path(rel).name == STATE_FILENAME:
                continue
            if Path(rel).suffix.lower() not in TEXT_SUFFIXES:
                skipped.append(rel)
                continue
            try:
                contents[rel] = safe_join(
                    self.project_dir, rel).read_text(
                        encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                skipped.append(rel)
        return contents, skipped

    def _factory_signals(self, files: list[str],
                         extra_errors: str = "") -> str:
        """Erorile/semnalele fabricii pentru pachetul de verificare (PR #63).

        Verificarea deterministă rămâne prima: legarea ui.json↔main.py,
        plasele funcționale, siguranța la rulare, convenția și planul își
        spun verdictul aici, ca Gemini să le primească odată cu codul —
        «si cu ce erori spune fabrica ca are», în cuvintele lui Liviu."""
        lines: list[str] = []
        if extra_errors.strip():
            lines.append("Verificarea finală/compilarea a arătat:\n"
                         + extra_errors.strip())
        net_tasks, journal = _functional_net_tasks(
            self.project_dir, self.project_type, self.session.entry_file)
        self._emit_net_journal(journal)
        lines.extend(journal)
        for task in net_tasks:
            lines.append(f"Plasă funcțională pe {task['path']}: "
                         f"{task.get('description', '')}")
        if (Path(self.project_dir) / "ui.json").is_file() and \
                (Path(self.project_dir) / "main.py").is_file():
            convention = validate_convention(self.project_dir)
            if convention.ok:
                lines.append("Convenția Python-Android: bună (acțiuni "
                             "legate, chei verificate determinist).")
            else:
                lines.extend(f"Convenție: {p}"
                             for p in convention.problems)
        for rel in files:
            if not rel.endswith((".kt", ".xml", ".py", ".java", ".cpp",
                                 ".cc", ".cxx", ".h", ".hpp", ".js",
                                 ".ts", ".html", ".htm")):
                continue
            if _is_test_file(rel):
                continue
            try:
                code = safe_join(self.project_dir, rel).read_text(
                    encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            for problem in (runtime_safety_problems(code, rel)
                            + layout_overlap_problems(code, rel)):
                lines.append(f"Siguranță la rulare {rel}: {problem}")
        # PR #65: harta de legături ajunge întreagă la Gemini, ca pașii R
        # să fie judecați cu legăturile funcție↔funcție în față.
        _map_text = link_map_signals(self.project_dir)
        if _map_text:
            lines.append(_map_text)
        missing = [t["path"] for t in self._missing_plan_steps()]
        if missing:
            lines.append("Fișiere din plan lipsă pe disc: "
                         + ", ".join(missing))
        # Deduplicare păstrând ordinea; jurnalul rămâne lizibil.
        seen: set[str] = set()
        unique = [ln for ln in lines
                  if ln.strip() and not (ln in seen or seen.add(ln))]
        return "\n".join(unique)

    def _full_verification_tasks(
            self, extra_errors: str = "") -> tuple[list[dict], str]:
        """O rundă de verificare completă Gemini (PR #63).

        Trimite TOATE fișierele convenției (integral) + semnalele fabricii;
        întoarce (task-uri din pașii R, rezumat). Verdictul curat se
        memorează pe amprenta conținutului, ca verificarea finală să nu
        repete același apel pe cod neschimbat."""
        architect = self.session.architect
        files = self._convention_files(list_project_files(self.project_dir))
        contents, skipped = self._read_all_convention_files(files)
        signals = self._factory_signals(files, extra_errors)
        self._set_live(phase="verificare completă")
        self.agent_log.emit(
            f"📦 Verificare completă: trimit la Gemini toate cele "
            f"{len(contents)} fișiere ale convenției (conținut integral)"
            + (f", sărite numite: {', '.join(skipped)}" if skipped else "")
            + ", împreună cu erorile/semnalele fabricii, ca legăturile "
              "dintre fișiere să fie verificate cap-coadă.", "info")
        if hasattr(architect, "full_verification"):
            result = architect.full_verification(
                self.text or "Verifică integritatea și funcționalitatea "
                             "proiectului.",
                self.project_type, files, contents,
                factory_signals=signals, cancel=self.cancel,
                contracts=self._load_contracts_map())
            steps_r = result.get("steps") or []
            if result.get("calls", 1) > 1:
                self.agent_log.emit(
                    f"📦 Fișierele au depășit bugetul unui apel: "
                    f"{result['calls']} apeluri legate, harta completă în "
                    "fiecare, niciun rezumat în loc de cod.", "info")
            self.agent_log.emit(
                f"🔎 Gemini a verificat toate fișierele și legăturile "
                f"dintre ele: {len(steps_r)} pași (R1..R{len(steps_r)})"
                if steps_r else
                "🔎 Gemini a verificat toate fișierele și legăturile "
                "dintre ele: niciun pas de reparație — legături corecte.",
                "info")
            for step_r in steps_r:
                where = (f" ({step_r['location']})"
                         if step_r.get("location") else "")
                self.agent_log.emit(
                    f"• {step_r['id']}: {step_r['file']}{where} — "
                    f"{step_r['change'][:140]}", "info")
            self.chat_message.emit("Gemini (Verificare completă)",
                                   result.get("summary", ""))
            tasks = result.get("tasks") or []
        elif not hasattr(architect, "audit"):
            self.agent_log.emit(
                "⚠ Arhitectul nu oferă verificare completă; sar peste ea "
                "numit, nu declar legăturile verificate.", "warn")
            return [], ""
        else:
            # Arhitect vechi/mock fără verificarea completă: auditul clasic
            # primește tot pachetul integral + semnalele, nu bugetul tăiat.
            audit = architect.audit(
                (self.text or "Verifică proiectul.")
                + "\n\nErorile/semnalele fabricii:\n" + signals,
                self.project_type, files, contents, self.cancel,
                contracts=self._load_contracts_map())
            self.chat_message.emit("Gemini (Audit)", audit["summary"])
            tasks = self._gate_audit_tasks(
                audit.get("tasks", []), files, audit)
            result = {"summary": audit.get("summary", "")}
        tasks = self._drop_foreign_tasks(
            self._inject_android_constraints_if_needed(tasks))
        if not tasks:
            digest = hashlib.sha256()
            for rel in sorted(contents):
                digest.update(rel.encode())
                digest.update(contents[rel].encode())
            self._full_verified_fingerprint = digest.hexdigest()
        return tasks, str(result.get("summary", ""))

    def _full_verification_is_current(self) -> bool:
        """Codul e neschimbat de la ultima verificare completă curată?"""
        fingerprint = getattr(self, "_full_verified_fingerprint", "")
        if not fingerprint:
            return False
        files = self._convention_files(list_project_files(self.project_dir))
        contents, _skipped = self._read_all_convention_files(files)
        digest = hashlib.sha256()
        for rel in sorted(contents):
            digest.update(rel.encode())
            digest.update(contents[rel].encode())
        return digest.hexdigest() == fingerprint

    def _convention_files(self, files: list[str]) -> list[str]:
        """PR #60: doar fișierele convenției; vechile sunt ignorate o dată."""
        kept, ignored = _filter_convention_files(
            files, self.project_dir, getattr(self, "project_type", ""))
        if ignored and not getattr(self, "_convention_ignored_logged", False):
            self._convention_ignored_logged = True
            self.agent_log.emit(_ignored_convention_line(ignored), "info")
        return kept

    def _drop_foreign_tasks(self, tasks: list[dict]) -> list[dict]:
        """PR #60: auditul nu deschide muncă pe fișiere din afara convenției."""
        kind = _convention_kind(
            self.project_dir, getattr(self, "project_type", ""))
        if not kind:
            return tasks
        kept = [t for t in tasks
                if not _is_foreign_convention_file(str(t.get("path") or ""), kind)]
        dropped = len(tasks) - len(kept)
        if dropped and not getattr(self, "_convention_ignored_logged", False):
            self._convention_ignored_logged = True
            self.agent_log.emit(
                f"ℹ Fișiere vechi în afara convenției ignorate: {dropped} "
                "(nu deschid muncă pe ele).", "info")
        return kept

    def _emit_net_journal(self, journal: list[str]) -> None:
        """Jurnalul plaselor; linia de ignorare a convenției, o singură dată."""
        for line in journal:
            if "în afara convenției ignorate" in line:
                if getattr(self, "_convention_ignored_logged", False):
                    continue
                self._convention_ignored_logged = True
            self.agent_log.emit(line, "warn" if line.startswith("⚠") else "info")

    def _final_audit(self) -> tuple[list[str], list[str], list[dict]]:
        """Verificarea completă pe tot proiectul; aplică pașii R.

        PR #63 (designul lui Liviu): toate fișierele convenției ajung la
        Gemini integral, cu semnalele fabricii, ca legăturile dintre ele
        să fie verificate cap-coadă — nu doar fișele-contract.
        Returnează (failed, blocked, tasks)."""
        architect = self.session.architect
        assert architect is not None
        self._check()
        tasks, summary = self._full_verification_tasks()
        # Verificarea repară fișierele existente; fișierele din plan
        # niciodată generate se adaugă aici, ca planul să se completeze
        # singur.
        task_paths = {t["path"] for t in tasks}
        missing_steps = [t for t in self._missing_plan_steps() if t["path"] not in task_paths]
        if missing_steps:
            self.agent_log.emit(
                "⚠ Fișiere din plan lipsă pe disc (le adaug la reparații):\n"
                + "\n".join(f"• {t['path']}" for t in missing_steps), "warn")
            tasks = tasks + missing_steps
        tasks = self._merge_functional_net_tasks(tasks)
        save_plan_contracts(self.project_dir, tasks)
        if not tasks:
            self.agent_log.emit(
                f"✔ Verificare completă OK: {summary}", "ok")
            return [], [], []
        self.agent_log.emit(
            "🛠 Verificarea completă a găsit corecții de integrare:\n"
            + "\n".join(f"• {t['path']} — {t['description']}" for t in tasks),
            "warn",
        )
        failed, blocked = self._run_steps(tasks)
        return failed, blocked, tasks

    # ----- moduri ---------------------------------------------------------- #
    def _build(self) -> tuple[bool, str]:
        architect = self.session.architect
        assert architect is not None

        if is_native_android(self.project_type):
            proj_path = Path(self.project_dir)
            prepare_android_project(proj_path, proj_path.name, log=self.console.emit)
            if self.settings.open_android_studio:
                open_android_studio(proj_path, log=self.console.emit)
            else:
                self.console.emit("ℹ Android Studio nu e deschis (bifa e oprită, ca să nu consume RAM); compilarea merge prin Gradle.")

        if is_python_android(self.project_type):
            self.console.emit("🤖🐍 Android (drumul nou): muncitorul scrie doar Python + ui.json + app.json; "
                              "fabrica împachetează în APK prin Chaquopy, fără Kotlin. "
                              "Ruta veche e doar «Android (Kotlin vechi)», aleasă explicit.")
        files = list_project_files(self.project_dir)
        self.agent_log.emit("📐 Gemini planifică proiectul…", "info")
        plan = architect.plan(self.text, self.project_type, files,
                              self._read_files(files, 60000), self.cancel)
        if is_native_android(self.project_type):
            # Fișa Android a planului se împacă cu pachetul matriței deja pregătite
            # (prepare_android_project a fixat pachetul), apoi constrângerile intră în contracte.
            proj_path = Path(self.project_dir)
            spec = normalize_android_spec(plan.get("android_spec"), fallback_name=proj_path.name)
            pkg = resolve_android_package(proj_path)
            spec["package_name"] = pkg
            spec["application_id"] = pkg
            spec["namespace"] = pkg
            save_android_spec(proj_path, spec)
            plan["files"] = inject_android_constraints(plan["files"], spec)
            self.console.emit(f"🤖 Fișă Android fixată: pachet {pkg}, UI {spec['ui_mode']}.")
        save_plan_contracts(self.project_dir, plan["files"])
        self.session.entry_file = plan["entry_file"]
        self.chat_message.emit("Gemini", plan["message"])

        lines = [f"Plan: {plan['message']}", f"Fișier de intrare: {plan['entry_file'] or '—'}"]
        if is_native_android(self.project_type):
            plan_stages = classify_android_stages(plan["files"], plan["entry_file"])
            lines += [
                f"{i}. {s['path']} — etapa {plan_stages[s['path']]} "
                f"({ANDROID_STAGE_NAMES[plan_stages[s['path']]]}): {s['description']}"
                for i, s in enumerate(plan["files"], 1)]
        else:
            lines += [f"{i}. {s['path']} — {s['description']}" for i, s in enumerate(plan["files"], 1)]
        self.agent_log.emit("\n".join(lines), "plan")

        self._save_progress(plan["files"], [], done=False)
        steps_all = list(plan["files"])
        failed, blocked = self._run_steps(plan["files"], completed=[], save_checkpoint=True)
        if not failed and not blocked:
            f2, b2, audit_tasks = self._final_audit()
            failed += f2
            blocked += b2
            known = {s["path"] for s in steps_all}
            steps_all += [t for t in audit_tasks if t["path"] not in known]
        if is_native_android(self.project_type):
            self._android_build_repair_and_deploy()
        final, steps_all, failed, blocked = self._run_final_check_and_report(steps_all, failed, blocked)
        self.session.built = True
        ok = not failed and not blocked and final.ok
        done_paths = [s["path"] for s in plan["files"] if s["path"] not in failed and s["path"] not in blocked]
        self._save_progress(plan["files"], done_paths, done=ok, failed=failed, blocked=blocked)
        total = len(plan["files"])
        summary = f"Proiect generat: {total - len(failed) - len(blocked)}/{total} fișiere acceptate."
        if failed:
            summary += " Neacceptate: " + ", ".join(failed) + "."
        if blocked:
            summary += " Omise (dependențe eșuate): " + ", ".join(blocked) + "."
        summary += f" Verificare finală: {'✔' if final.ok else '✘'} {final.summary}"
        summary += self._maybe_push("AutoDev Studio: proiect generat", publish_apk=final.ok)
        return ok, summary

    def _resume(self) -> tuple[bool, str]:
        architect = self.session.architect
        assert architect is not None
        state = load_state(self.project_dir)
        if not state or not state.get("steps"):
            return False, "Nu există un checkpoint valid de reluat."

        self.text = state.get("goal", "")
        self.session.entry_file = state.get("entry_file", "")
        # Tipul din checkpoint nu suprascrie selecția curentă pe tăcute:
        # reluarea folosește tipul selectat acum, iar diferența e numită.
        checkpoint_type = str(state.get("project_type") or "").strip()
        if checkpoint_type and checkpoint_type.lower() != (self.project_type or "").strip().lower():
            self.agent_log.emit(
                f"↻ Checkpoint-ul spunea «{checkpoint_type}»; folosesc tipul selectat acum: "
                f"«{self.project_type}».", "warn")
        steps = self._inject_android_constraints_if_needed(state["steps"])
        save_plan_contracts(self.project_dir, steps)
        # Revalidare pe disc: un „terminat" cu marcaje de diff/conflict nu e
        # terminat — iese din lista de terminate și reintră în lucru.
        completed = [rel for rel in state.get("completed", [])
                     if self._completed_marker_problem(rel) is None]
        if self.text and not architect.history:
            architect._remember(self.text, "Plan restaurat din checkpoint.")

        self.agent_log.emit(
            f"▶ Reluare din checkpoint: {len(completed)}/{len(steps)} fișiere deja terminate.", "plan"
        )
        steps_all = list(steps)
        failed, blocked = self._run_steps(steps, completed=completed, save_checkpoint=True)
        if not failed and not blocked:
            f2, b2, audit_tasks = self._final_audit()
            failed += f2
            blocked += b2
            known = {s["path"] for s in steps_all}
            steps_all += [t for t in audit_tasks if t["path"] not in known]

        if is_native_android(self.project_type):
            self._android_build_repair_and_deploy()

        final, steps_all, failed, blocked = self._run_final_check_and_report(steps_all, failed, blocked)
        self.session.built = True
        ok = not failed and not blocked and final.ok
        done_paths = [s["path"] for s in steps if s["path"] not in failed and s["path"] not in blocked]
        self._save_progress(steps, done_paths, done=ok, failed=failed, blocked=blocked)
        total = len(steps)
        summary = f"Proiect reluat și finalizat: {total - len(failed) - len(blocked)}/{total} fișiere acceptate."
        if failed:
            summary += " Neacceptate: " + ", ".join(failed) + "."
        if blocked:
            summary += " Omise (dependențe eșuate): " + ", ".join(blocked) + "."
        summary += f" Verificare finală: {'✔' if final.ok else '✘'} {final.summary}"
        summary += self._maybe_push("AutoDev Studio: proiect finalizat din checkpoint", publish_apk=final.ok)
        return ok, summary

    def _feedback(self) -> tuple[bool, str]:
        architect = self.session.architect
        assert architect is not None
        files = self._convention_files(list_project_files(self.project_dir))
        self.agent_log.emit("💬 Gemini analizează feedback-ul…", "info")
        result = architect.chat(self.text, self.project_type, files,
                                self._read_files(files, 60000), self.cancel)
        self.chat_message.emit("Gemini", result["reply"])
        if result["entry_file"]:
            self.session.entry_file = result["entry_file"]
        tasks = self._inject_android_constraints_if_needed(result["tasks"])
        save_plan_contracts(self.project_dir, tasks)
        if not tasks:
            self.agent_log.emit("Gemini nu cere modificări de cod.", "info")
            return True, "Fără modificări de cod."
        self.agent_log.emit("Modificări planificate:\n" + "\n".join(f"• {t['path']} — {t['description']}" for t in tasks), "plan")
        failed, blocked = self._run_steps(tasks)
        if is_native_android(self.project_type) and not failed and not blocked:
            self._android_build_repair_and_deploy()
        state = load_state(self.project_dir)
        plan_steps = list((state or {}).get("steps") or [])
        known_paths = {s.get("path") for s in plan_steps}
        steps_all = plan_steps + [t for t in tasks if t["path"] not in known_paths]
        final, steps_done, failed, blocked = self._run_final_check_and_report(steps_all, failed, blocked)
        ok = not failed and not blocked and final.ok
        # Aceeași închidere ca la audit: feedbackul reușit nu lasă
        # checkpoint-ul vechi deschis peste o aplicație verificată OK.
        self._close_checkpoint(steps_done, failed, blocked, ok)
        summary = f"Modificări aplicate: {len(tasks) - len(failed) - len(blocked)}/{len(tasks)} fișiere acceptate."
        if failed:
            summary += " Neacceptate: " + ", ".join(failed) + "."
        if blocked:
            summary += " Omise (dependențe eșuate): " + ", ".join(blocked) + "."
        summary += f" Verificare finală: {'✔' if final.ok else '✘'} {final.summary}"
        summary += self._maybe_push("AutoDev Studio: modificări după feedback", publish_apk=final.ok)
        return ok, summary

    def _audit(self) -> tuple[bool, str]:
        """Butonul «Verifică proiect»: verificarea completă a lui Liviu.

        PR #63: TOATE fișierele convenției ajung la Gemini cu conținut
        integral, împreună cu erorile/semnalele fabricii, ca legăturile
        dintre ele să fie verificate cap-coadă. Proiectul terminat cu
        plase curate nu mai sare verificarea — exact cazul aplicației de
        muzică instalate, care compila dar nu căuta."""
        architect = self.session.architect
        assert architect is not None
        files = self._convention_files(list_project_files(self.project_dir))
        if not files:
            return False, "Folderul proiectului este gol, nu există ce audita."
        self.agent_log.emit(
            "🔎 Verificare completă: toate fișierele proiectului ajung la "
            "Gemini, cu erorile fabricii, pentru legăturile dintre ele…",
            "info")
        tasks, summary = self._full_verification_tasks()
        # Plasele funcționale locale (capacități nelegate, descărcare
        # necinstită, progres dublu) se îmbină peste task-urile auditului:
        # un audit „curat" nu mai trece peste funcționalitatea moartă.
        tasks = self._merge_functional_net_tasks(tasks)
        # Completitudinea planului, independent de verdictul auditului: fișierele
        # din plan lipsă de pe disc devin task-uri de generare, nu sunt trecute
        # cu vederea (cazul WizMusic: auditul a reparat 2 fișiere, 4 lipseau).
        task_paths = {t["path"] for t in tasks}
        missing_steps = [t for t in self._missing_plan_steps() if t["path"] not in task_paths]
        if missing_steps:
            self.agent_log.emit(
                "⚠ Fișiere din plan lipsă pe disc (le generez în audit):\n"
                + "\n".join(f"• {t['path']}" for t in missing_steps), "warn")
            tasks = tasks + missing_steps
        # Plasa anti-crash + feedback vizibil (PR #29): scanarea locală a
        # fișierelor existente prinde cazul WizMusic (excepție neprinsă spre
        # UI, căutare fără declanșator explicit, secțiuni suprapuse) chiar
        # dacă auditul Gemini le-ar trece cu vederea — devin task-uri de
        # reparație prin fluxul normal, cu problemele numite.
        tasks = self._merge_runtime_safety_tasks(tasks, files)
        save_plan_contracts(self.project_dir, tasks)
        if not tasks:
            self.agent_log.emit(f"✔ Audit finalizat: {summary}", "ok")
            state = load_state(self.project_dir)
            steps = list((state or {}).get("steps") or [{"path": f} for f in files])
            final, steps_done, failed, blocked = self._run_final_check_and_report(steps, [], [])
            ok = final.ok and not failed and not blocked
            # Audit curat + verificare finală OK = proiect gata: checkpoint-ul
            # se închide și urcarea urmează ca la generare (regula lui Liviu).
            self._close_checkpoint(steps_done, failed, blocked, ok)
            summary = "Auditul nu a găsit probleme de integrare sau fișiere greșite."
            summary += f" Verificare finală: {'✔' if final.ok else '✘'} {final.summary}"
            summary += self._maybe_push("AutoDev Studio: verificare prin audit încheiată", publish_apk=final.ok)
            return ok, summary

        self.agent_log.emit(
            "🛠 Auditul a identificat " + str(len(tasks)) + " fișier(e) de corectat/completat:\n"
            + "\n".join(f"• {t['path']} — {t['description']}" for t in tasks),
            "warn",
        )
        failed, blocked = self._run_steps(tasks)
        if is_native_android(self.project_type) and not failed and not blocked:
            self._android_build_repair_and_deploy()
        state = load_state(self.project_dir)
        plan_steps = list((state or {}).get("steps") or [])
        known_paths = {s.get("path") for s in plan_steps}
        steps_all = plan_steps + [t for t in tasks if t["path"] not in known_paths]
        final, steps_done, failed, blocked = self._run_final_check_and_report(steps_all, failed, blocked)
        ok = not failed and not blocked and final.ok
        self._close_checkpoint(steps_done, failed, blocked, ok)
        summary = f"Audit & Reparații: {len(tasks) - len(failed) - len(blocked)}/{len(tasks)} fișiere corectate cu succes."
        if failed:
            summary += " Eșuate: " + ", ".join(failed) + "."
        if blocked:
            summary += " Omise (dependențe eșuate): " + ", ".join(blocked) + "."
        summary += f" Verificare finală: {'✔' if final.ok else '✘'} {final.summary}"
        summary += self._maybe_push("AutoDev Studio: reparații după auditul global", publish_apk=final.ok)
        return ok, summary

# --------------------------------------------------------------------------- #
# Worker + Dialog Chestionar de clarificare
# --------------------------------------------------------------------------- #
class ClarifyWorker(QThread):
    ready = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, architect: GeminiArchitect, requirements: str, project_type: str,
                 cancel: threading.Event) -> None:
        super().__init__()
        self.architect = architect
        self.requirements = requirements
        self.project_type = project_type
        self.cancel = cancel

    def run(self) -> None:
        try:
            data = self.architect.clarify(self.requirements, self.project_type, self.cancel)
            self.ready.emit(data)
        except Cancelled:
            self.failed.emit("Chestionar anulat.")
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))

class ExportWorker(QThread):
    console = pyqtSignal(str)
    done = pyqtSignal(bool, str)

    def __init__(self, project_type: str, project_dir: str, entry_file: str,
                 cancel: threading.Event) -> None:
        super().__init__()
        self.project_type = project_type
        self.project_dir = project_dir
        self.entry_file = entry_file
        self.cancel = cancel

    def run(self) -> None:
        try:
            res = export_windows_exe(
                self.project_type, self.project_dir, self.entry_file,
                self.console.emit, self.cancel,
            )
            self.done.emit(res.ok, res.summary)
        except Cancelled:
            self.done.emit(False, "Export oprit de utilizator.")
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, f"Eroare la export: {exc}")

def _theme_preview_pixmap(theme: dict, width: int = 150, height: int = 267) -> QPixmap:
    """Poza de previzualizare a unui design: aplicație mică de exemplu,
    desenată determinist cu Qt din valorile temei (fără dependențe noi)."""
    # Import local: testele cu stub-uri Qt nu cunosc QFont/QPainter/QPixmap,
    # iar dialogul e singurul loc care le folosește.
    from PyQt6.QtGui import QFont, QPainter, QPixmap
    pixmap = QPixmap(width, height)
    pixmap.fill(QColor(theme["background"]))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    scale = width / 360.0
    pad = max(8, int(theme["padding_dp"] * 2 * scale))
    radius = max(4, int(theme["corner_dp"] * 2 * scale))
    painter.setPen(QColor(theme["border"]))
    painter.setBrush(QColor(theme["surface"]))
    painter.drawRoundedRect(pad, pad, width - 2 * pad, height - 2 * pad,
                            radius, radius)
    x = pad + int(24 * scale)
    inner_w = width - 2 * pad - int(48 * scale)
    painter.setPen(QColor(theme["text"]))
    painter.setFont(QFont(theme["font"], max(10, int(15 * scale) + 4), QFont.Weight.Bold))
    painter.drawText(x, pad + int(52 * scale), "Aplicația mea")
    painter.setPen(QColor(theme["muted"]))
    painter.setFont(QFont(theme["font"], max(8, int(11 * scale) + 3)))
    painter.drawText(x, pad + int(92 * scale), "Un exemplu mic, în designul")
    painter.drawText(x, pad + int(118 * scale), theme["label"])
    painter.setPen(QColor(theme["border"]))
    painter.setBrush(QColor(theme["surface"]))
    painter.drawRoundedRect(x, pad + int(150 * scale), inner_w,
                            int(56 * scale), radius, radius)
    painter.setPen(QColor(theme["muted"]))
    painter.drawText(x + int(14 * scale), pad + int(186 * scale), "Scrie aici…")
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(theme["accent"]))
    painter.drawRoundedRect(x, pad + int(226 * scale), inner_w,
                            int(64 * scale), radius, radius)
    painter.setPen(QColor(theme["on_accent"]))
    painter.setFont(QFont(theme["font"], max(9, int(12 * scale) + 3), QFont.Weight.Bold))
    painter.drawText(x + int(14 * scale), pad + int(266 * scale), "Apasă aici")
    painter.setPen(QColor(theme["text"]))
    painter.setFont(QFont(theme["font"], max(8, int(10 * scale) + 3)))
    painter.drawText(x, pad + int(330 * scale), "Rezultatul apare aici.")
    painter.end()
    return pixmap


class AndroidChoiceDialog(QDialog):
    """Întrebarea de la pornire pentru alegerea «Android» (designul lui Liviu):
    cum vrea aplicația (normală / bulă / tastatură / widget) și ce design
    din cinci, cu poze de previzualizare. Muncitorul scrie tot doar Python."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Aplicația Android — tip și design")
        self.resize(980, 720)
        self._type_group = QButtonGroup(self)
        self._theme_group = QButtonGroup(self)

        root = QVBoxLayout(self)
        intro = QLabel(
            "Cum vrei să fie aplicația? Muncitorul scrie Python, fabrica o "
            "împachetează în APK și face interfața după alegerea ta.")
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #8ab4f8; font-weight: bold; padding: 4px 0 8px 0;")
        root.addWidget(intro)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setSpacing(12)

        type_title = QLabel("1. Tipul aplicației")
        type_title.setStyleSheet("font-weight: bold; color: #dfe1e5;")
        layout.addWidget(type_title)
        for key, info in APP_TYPES.items():
            card = QFrame()
            card.setStyleSheet(
                "QFrame { background-color: #25272a; border: 1px solid #3c3f41; "
                "border-radius: 8px; padding: 8px; }")
            card_layout = QVBoxLayout(card)
            radio = QRadioButton(info["label"])
            radio.setStyleSheet("border: none; font-weight: bold;")
            radio.setProperty("choice_key", key)
            if key == DEFAULT_APP_TYPE:
                radio.setChecked(True)
            self._type_group.addButton(radio)
            card_layout.addWidget(radio)
            desc = QLabel(f"{info['description']}\n{info['permission']}")
            desc.setWordWrap(True)
            desc.setStyleSheet("border: none; color: #b8bec7;")
            card_layout.addWidget(desc)
            layout.addWidget(card)

        theme_title = QLabel("2. Designul (alege după poză)")
        theme_title.setStyleSheet("font-weight: bold; color: #dfe1e5;")
        layout.addWidget(theme_title)
        themes_row = QHBoxLayout()
        themes_row.setSpacing(10)
        for key, theme in THEMES.items():
            card = QFrame()
            card.setStyleSheet(
                "QFrame { background-color: #25272a; border: 1px solid #3c3f41; "
                "border-radius: 8px; padding: 8px; }")
            card_layout = QVBoxLayout(card)
            picture = QLabel()
            picture.setPixmap(_theme_preview_pixmap(theme))
            picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
            picture.setStyleSheet("border: none;")
            card_layout.addWidget(picture)
            radio = QRadioButton(theme["label"])
            radio.setStyleSheet("border: none; font-weight: bold;")
            radio.setProperty("choice_key", key)
            if key == DEFAULT_THEME:
                radio.setChecked(True)
            self._theme_group.addButton(radio)
            card_layout.addWidget(radio)
            desc = QLabel(theme["description"])
            desc.setWordWrap(True)
            desc.setStyleSheet("border: none; color: #b8bec7;")
            card_layout.addWidget(desc)
            themes_row.addWidget(card)
        layout.addLayout(themes_row)
        layout.addStretch(1)
        scroll.setWidget(container)
        root.addWidget(scroll, 1)

        buttons = QDialogButtonBox()
        ok_btn = buttons.addButton("Așa o vreau", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_btn = buttons.addButton("Anulează", QDialogButtonBox.ButtonRole.RejectRole)
        ok_btn.clicked.connect(self.accept)
        cancel_btn.clicked.connect(self.reject)
        root.addWidget(buttons)

    def choice(self) -> tuple[str, str]:
        app_type = DEFAULT_APP_TYPE
        theme = DEFAULT_THEME
        checked_type = self._type_group.checkedButton()
        if checked_type is not None:
            app_type = str(checked_type.property("choice_key") or DEFAULT_APP_TYPE)
        checked_theme = self._theme_group.checkedButton()
        if checked_theme is not None:
            theme = str(checked_theme.property("choice_key") or DEFAULT_THEME)
        return app_type, theme


class QuestionnaireDialog(QDialog):
    def __init__(self, data: dict, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Chestionar de clarificare — Gemini")
        self.resize(760, 680)
        self._entries: list[tuple[str, bool, list, QLineEdit]] = []
        self._groups: list[QButtonGroup] = []

        root = QVBoxLayout(self)
        intro = QLabel(data.get("intro", ""))
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #8ab4f8; font-weight: bold; padding: 4px 0 8px 0;")
        root.addWidget(intro)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget()
        form_layout = QVBoxLayout(container)
        form_layout.setSpacing(12)

        for idx, q in enumerate(data.get("questions", []), 1):
            card = QFrame()
            card.setStyleSheet(
                "QFrame { background-color: #25272a; border: 1px solid #3c3f41; border-radius: 8px; padding: 8px; }"
            )
            c_layout = QVBoxLayout(card)
            c_layout.setSpacing(6)

            q_label = QLabel(f"{idx}. {q['question']}")
            q_label.setWordWrap(True)
            q_label.setStyleSheet("font-weight: bold; color: #dfe1e5; border: none; padding: 0;")
            c_layout.addWidget(q_label)

            multiple = bool(q.get("multiple", False))
            widgets: list = []
            if multiple:
                for opt in q["options"]:
                    cb = QCheckBox(opt)
                    cb.setStyleSheet("border: none;")
                    c_layout.addWidget(cb)
                    widgets.append(cb)
            else:
                group = QButtonGroup(self)
                self._groups.append(group)
                for opt in q["options"]:
                    rb = QRadioButton(opt)
                    rb.setStyleSheet("border: none;")
                    group.addButton(rb)
                    c_layout.addWidget(rb)
                    widgets.append(rb)

            custom = QLineEdit()
            custom.setPlaceholderText("Altă variantă sau detalii suplimentare (opțional)…")
            c_layout.addWidget(custom)

            self._entries.append((q["question"], multiple, widgets, custom))
            form_layout.addWidget(card)

        form_layout.addStretch(1)
        scroll.setWidget(container)
        root.addWidget(scroll, 1)

        buttons = QDialogButtonBox()
        ok_btn = buttons.addButton("Generează planul", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_btn = buttons.addButton("Anulează", QDialogButtonBox.ButtonRole.RejectRole)
        ok_btn.clicked.connect(self.accept)
        cancel_btn.clicked.connect(self.reject)
        root.addWidget(buttons)

    def format_answers(self) -> str:
        lines: list[str] = []
        for idx, (question, _multiple, widgets, custom) in enumerate(self._entries, 1):
            chosen = [w.text() for w in widgets if w.isChecked()]
            extra = custom.text().strip()
            if extra:
                chosen.append(f"Altă variantă: {extra}")
            if chosen:
                lines.append(f"{idx}. {question}\n   Răspuns: {'; '.join(chosen)}")
        if not lines:
            return ""
        return "\n\n--- Răspunsuri la chestionarul de clarificare ---\n" + "\n".join(lines)

# --------------------------------------------------------------------------- #
# Dialog Setări
# --------------------------------------------------------------------------- #
class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Setări")
        self.setMinimumWidth(520)

        self._keys: list[str] = list(settings.gemini_api_keys)

        # --- Secțiune Chei API Gemini (una câte una) ---
        self.new_key_edit = QLineEdit()
        self.new_key_edit.setPlaceholderText("Lipește o cheie Gemini API (AIza...) și apasă Adaugă")
        self.new_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.add_key_btn = QPushButton("+ Adaugă")
        self.add_key_btn.clicked.connect(self._add_key)
        self.new_key_edit.returnPressed.connect(self._add_key)

        add_row = QHBoxLayout()
        add_row.addWidget(self.new_key_edit, 1)
        add_row.addWidget(self.add_key_btn)

        self.keys_list = QListWidget()
        self.keys_list.setMaximumHeight(110)

        self.remove_key_btn = QPushButton("Șterge cheia selectată")
        self.remove_key_btn.clicked.connect(self._remove_selected_key)

        keys_box = QVBoxLayout()
        keys_box.addLayout(add_row)
        keys_box.addWidget(self.keys_list)
        keys_box.addWidget(self.remove_key_btn)

        # --- Restul setărilor ---
        self.token_edit = QLineEdit(settings.github_token)
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.user_edit = QLineEdit(settings.github_username)
        self.private_check = QCheckBox("Repo privat pe GitHub")
        self.private_check.setChecked(settings.github_private)
        self.show_check = QCheckBox("Arată cheile")
        self.show_check.toggled.connect(self._toggle_echo)

        form = QFormLayout()
        form.addRow("Chei Gemini API:", keys_box)
        form.addRow("GitHub token:", self.token_edit)
        form.addRow("GitHub username:", self.user_edit)
        form.addRow("", self.private_check)
        form.addRow("", self.show_check)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save_and_accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

        self._refresh_keys_list()

    def _mask_key(self, key: str) -> str:
        if self.show_check.isChecked():
            return key
        if len(key) <= 10:
            return "•" * len(key)
        return f"{key[:6]}••••••••{key[-4:]}"

    def _refresh_keys_list(self) -> None:
        self.keys_list.clear()
        for idx, k in enumerate(self._keys, 1):
            self.keys_list.addItem(f"Cheia {idx}: {self._mask_key(k)}")

    def _add_key(self) -> None:
        key = self.new_key_edit.text().strip()
        if not key:
            return
        if key in self._keys:
            QMessageBox.information(self, "Duplicat", "Această cheie este deja în listă.")
            return
        self._keys.append(key)
        self.new_key_edit.clear()
        self._refresh_keys_list()

    def _remove_selected_key(self) -> None:
        row = self.keys_list.currentRow()
        if 0 <= row < len(self._keys):
            self._keys.pop(row)
            self._refresh_keys_list()

    def _toggle_echo(self, checked: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        self.new_key_edit.setEchoMode(mode)
        self.token_edit.setEchoMode(mode)
        self._refresh_keys_list()

    def _save_and_accept(self) -> None:
        # Dacă ai lipit o cheie în câmp dar ai uitat să apeși "+ Adaugă", o adăugăm automat
        pending = self.new_key_edit.text().strip()
        if pending and pending not in self._keys:
            self._keys.append(pending)
        self.settings.gemini_api_keys = list(self._keys)
        self.settings.gemini_api_key = self._keys[0] if self._keys else ""
        self.settings.github_token = self.token_edit.text().strip()
        self.settings.github_username = self.user_edit.text().strip()
        self.settings.github_private = self.private_check.isChecked()
        self.settings.save()
        self.accept()


# --------------------------------------------------------------------------- #
# Fereastra principală
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    chroma_health_ready = pyqtSignal(dict)  # PR #41: bulina ChromaDB

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("AutoDev Studio")
        self.resize(1600, 900)
        self.settings = Settings.load()
        self.qsettings = QSettings("AutoDevStudio", "AutoDevStudio")
        self.session = Session()
        self.worker: Optional[PipelineWorker] = None
        self._resume_when_idle = False  # reluare cerută în timpul opririi; pornește la idle
        self.cancel = threading.Event()
        self.attached_files: list[str] = []
        self.remote_api = RemoteAPIServer(port=8765, parent=self)
        self.remote_api.stop_requested.connect(self._stop)
        self.remote_api.resume_requested.connect(self._resume)
        self.remote_api.feedback_requested.connect(self._on_remote_feedback)
        # PR #27 — telecomanda completă: control + oglindire.
        self.remote_api.select_requested.connect(self._on_remote_select)
        self.remote_api.set_type_requested.connect(self._on_remote_set_type)
        self.remote_api.start_requested.connect(self._on_remote_start)
        self.remote_api.audit_requested.connect(self._audit_project)
        self.remote_api.clarify_answered.connect(self._on_remote_clarify)
        self.remote_api.projects_provider = self._remote_projects
        self.remote_api.report_provider = self._remote_report
        self.remote_api.apk_provider = self._remote_apk_path
        # Coada de feedback de pe telefon: workerul o golește la fiecare
        # încercare; cât rularea e activă, mesajele nu se mai pierd în tăcere.
        self._remote_feedback_queue: queue.Queue = queue.Queue()
        # Chestionarul de clarificare pornit de pe telefon: întrebările se
        # expun prin API în loc de dialogul modal de pe laptop.
        self._remote_clarify = False
        self._clarify_data: Optional[dict] = None
        # Ultimul verdict de rulare, pentru raportul structurat de pe telefon.
        self._last_run_ok: Optional[bool] = None
        self._last_run_summary = ""
        self._build_ui()
        self.chroma_health_ready.connect(self._on_chroma_health)
        self._restore()
        self._check_chroma_health()  # PR #41: bulina + jurnal la pornire
        # PR #20: serverul API pornește automat la fiecare lansare, fără
        # bifare manuală. Debifarea îl oprește doar pentru sesiunea curentă.
        self._start_api_at_launch()
        self.clarify_worker: Optional[ClarifyWorker] = None
        self._pending_build: Optional[tuple[str, str, str, str]] = None

    # ----- UI -------------------------------------------------------------- #
    def _panel(self, title: str, body: QWidget) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(6, 6, 6, 6)
        label = QLabel(title)
        label.setObjectName("panelTitle")
        box._title_label = label  # titlul poate fi actualizat dinamic (modelul activ)
        layout.addWidget(label)
        layout.addWidget(body, 1)
        return box

    def _log_widget(self, mono: bool = False) -> QTextEdit:
        widget = QTextEdit()
        widget.setReadOnly(True)
        widget.document().setMaximumBlockCount(6000)
        if mono:
            widget.setObjectName("mono")
        return widget

    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)

        # Bara de sus
        top = QHBoxLayout()
        self.type_combo = QComboBox()
        self.type_combo.addItems(PROJECT_TYPES)
        self.dir_edit = QLineEdit()
        self.dir_edit.setReadOnly(True)
        self.dir_edit.setPlaceholderText("Alege folderul proiectului…")
        self.dir_button = QPushButton("Alege folder…")
        self.push_check = QCheckBox("Auto GitHub Push")
        self.settings_button = QPushButton("Setări")
        self.resume_button = QPushButton("▶ Continuă")
        self.resume_button.setEnabled(False)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setObjectName("stopBtn")
        self.stop_button.setEnabled(False)
        top.addWidget(QLabel("Tip proiect:"))
        top.addWidget(self.type_combo)
        top.addSpacing(12)
        top.addWidget(QLabel("Folder:"))
        top.addWidget(self.dir_edit, 1)
        top.addWidget(self.dir_button)
        top.addSpacing(12)
        top.addWidget(self.push_check)
        top.addWidget(self.settings_button)
        self.export_button = QPushButton("📦 Export .exe")
        self.export_button.setToolTip("Generează executabil Windows (.exe) pentru C++, Java sau Python")
        # --- NOUL BUTON DE AUDIT / VERIFICARE TOTALĂ ---
        self.audit_button = QPushButton("🔍 Verifică proiect")
        self.audit_button.setToolTip("Rundează un audit global Gemini pe tot folderul și pune modelul local să repare fișierele cu probleme")
        top.addWidget(self.export_button)
        top.addWidget(self.audit_button)
        top.addWidget(self.resume_button)
        top.addWidget(self.stop_button)
        root.addLayout(top)
        # Bara 2: Modele AI, thread-uri și temperatură CPU
        bar2 = QHBoxLayout()
        self.ollama_combo = QComboBox()
        self.ollama_combo.setMinimumWidth(220)
        self.refresh_ollama_btn = QPushButton("↻")
        self.refresh_ollama_btn.setToolTip("Reîncarcă lista de modele din Ollama")
        self.refresh_ollama_btn.setFixedWidth(34)

        self.hybrid_check = QCheckBox("⚡ Model rapid (7B) pentru sarcini simple")
        self.hybrid_check.setToolTip(
            "Debifat: modelul local selectat mai sus e folosit întotdeauna, exact cum l-ai ales. "
            "Bifat: sarcinile simple (prima încercare, fișiere mici) pot fi preluate de modelul rapid 7B, dacă e instalat."
        )

        self.gemini_combo = QComboBox()
        self.gemini_combo.addItems(GEMINI_MODELS)
        self.gemini_combo.setMinimumWidth(180)

        self.threads_spin = QSpinBox()
        self.threads_spin.setRange(0, 32)
        self.threads_spin.setSpecialValueText("Auto")
        self.threads_spin.setToolTip("Thread-uri CPU folosite de Ollama (0 = Auto, 4-6 = mai rece)")

        self.temp_label = QLabel("🌡️ --°C")
        self.temp_label.setToolTip("Temperatura CPU în timp real (k10temp)")

        self.api_check = QCheckBox("📡 API :8765")
        self.api_check.setToolTip(
            "Serverul API pornește automat la lansarea AutoDev (telecomanda Android prin Tailscale); "
            "debifează ca să-l oprești pentru sesiunea curentă")

        self.studio_check = QCheckBox("🛠 Deschide Android Studio")
        self.studio_check.setToolTip(
            "Debifat (implicit): la proiectele Android, Android Studio NU se deschide — compilarea merge prin Gradle, fără RAM consumat de Studio lângă modelul local. "
            "Bifat: Android Studio se deschide automat pe folderul proiectului, ca înainte."
        )

        bar2.addWidget(QLabel("Model local (Ollama):"))
        bar2.addWidget(self.ollama_combo)
        bar2.addWidget(self.refresh_ollama_btn)
        bar2.addWidget(self.hybrid_check)
        bar2.addSpacing(14)
        bar2.addWidget(QLabel("Model Gemini:"))
        bar2.addWidget(self.gemini_combo)
        bar2.addSpacing(14)
        bar2.addWidget(QLabel("Thread-uri:"))
        bar2.addWidget(self.threads_spin)
        bar2.addSpacing(14)
        bar2.addWidget(self.api_check)
        bar2.addWidget(self.studio_check)
        # PR #40 (regula lui Liviu): VRAM doar dacă există și cu bifă.
        self.vram_check = QCheckBox("🎮 Folosește VRAM (dacă există)")
        self.vram_check.setToolTip(
            "Modelul și embeddings-ul bibliotecarului trec pe placa "
            "grafică doar dacă există VRAM liber ȘI bifa e pusă de tine. "
            "Fără bifă, totul rămâne pe RAM/CPU.")
        bar2.addWidget(self.vram_check)
        # PR #41 (cerința lui Liviu): bulina ChromaDB — verde doar când
        # aplicația vede ChromaDB și embeddings răspunde, gri cu motivul
        # când bibliotecarul merge pe plasa deterministă.
        self.chroma_label = QLabel("● ChromaDB")
        self.chroma_label.setToolTip("Se verifică bibliotecarul ChromaDB…")
        self.chroma_label.setStyleSheet("color: #9aa7b8; font-weight: bold;")
        self._chroma_health: dict = {"active": False, "backend": "determinist",
                                     "reason": "neverificat încă"}
        bar2.addWidget(self.chroma_label)
        bar2.addStretch(1)
        bar2.addWidget(self.temp_label)
        root.addLayout(bar2)

        # Panoul „Setări model": profilul familiei e punctul de plecare,
        # modificările utilizatorului se salvează per model și bat profilul.
        self.model_panel = QGroupBox("Setări model")
        panel_row = QHBoxLayout()

        def _labeled(key: str, label_text: str, widget: QWidget) -> None:
            tip = f"<qt>{SETTING_HELP[key]}</qt>"
            label = QLabel(label_text)
            label.setToolTip(tip)
            widget.setToolTip(tip)
            panel_row.addWidget(label)
            panel_row.addWidget(widget)
            panel_row.addSpacing(10)

        self.think_check = QCheckBox("Gândire internă")
        _labeled("think", "", self.think_check)

        self.effort_combo = QComboBox()
        self.effort_combo.addItems(["low", "medium", "high"])
        _labeled("reasoning_effort", "Efort de gândire:", self.effort_combo)

        self.patch_spin = QSpinBox()
        self.patch_spin.setRange(200, 8000)
        self.patch_spin.setSingleStep(100)
        self.patch_spin.setSuffix(" tok")
        _labeled("patch_num_predict", "Patch:", self.patch_spin)

        self.ctx_spin = QSpinBox()
        self.ctx_spin.setRange(2048, 65536)
        self.ctx_spin.setSingleStep(1024)
        self.ctx_spin.setSuffix(" tok")
        _labeled("num_ctx", "Context:", self.ctx_spin)

        self.full_spin = QSpinBox()
        self.full_spin.setRange(512, 16384)
        self.full_spin.setSingleStep(256)
        self.full_spin.setSuffix(" tok")
        _labeled("num_predict", "Scriere completă:", self.full_spin)

        self.temp_full_spin = QDoubleSpinBox()
        self.temp_full_spin.setRange(0.0, 1.5)
        self.temp_full_spin.setSingleStep(0.05)
        self.temp_full_spin.setDecimals(2)
        _labeled("temp_full", "Temp. scriere:", self.temp_full_spin)

        self.temp_patch_spin = QDoubleSpinBox()
        self.temp_patch_spin.setRange(0.0, 1.5)
        self.temp_patch_spin.setSingleStep(0.05)
        self.temp_patch_spin.setDecimals(2)
        _labeled("temp_patch", "Temp. patch:", self.temp_patch_spin)

        self.reset_profile_btn = QPushButton("Revino la profil")
        self.reset_profile_btn.setToolTip(
            "<qt>Șterge setările tale pentru modelul curent și revine la "
            "valorile profilului familiei lui.</qt>")
        panel_row.addWidget(self.reset_profile_btn)
        panel_row.addStretch(1)

        self.model_info_label = QLabel("")
        self.model_info_label.setWordWrap(True)
        self.model_info_label.setStyleSheet("color: #9aa7b8; font-size: 9.5pt;")

        panel_layout = QVBoxLayout(self.model_panel)
        panel_layout.addLayout(panel_row)
        panel_layout.addWidget(self.model_info_label)
        root.addWidget(self.model_panel)

        # Panoul 1: Tu <-> Gemini
        self.chat = self._log_widget()
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText("Scrie cerințele sau feedback-ul… (Ctrl+Enter trimite)")
        self.input.setFixedHeight(110)

        attach_bar = QHBoxLayout()
        self.attach_button = QPushButton("📎 Atașează fișiere…")
        self.attach_label = QLabel("Niciun fișier atașat")
        self.attach_label.setStyleSheet("color: #9aa7b8; font-size: 9.5pt;")
        self.clear_attach_btn = QPushButton("✕")
        self.clear_attach_btn.setToolTip("Șterge fișierele atașate")
        self.clear_attach_btn.setFixedWidth(30)
        self.clear_attach_btn.setEnabled(False)
        attach_bar.addWidget(self.attach_button)
        attach_bar.addWidget(self.attach_label, 1)
        attach_bar.addWidget(self.clear_attach_btn)

        self.clarify_check = QCheckBox("📋 Chestionar de clarificare (înainte de plan)")
        self.clarify_check.setToolTip("Gemini îți pune 8-15 întrebări cu variante înainte să facă planul")
        self.send_button = QPushButton("Trimite către Gemini")
        
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(self.chat, 1)
        left_layout.addWidget(self.input)
        left_layout.addLayout(attach_bar)
        left_layout.addWidget(self.clarify_check)
        left_layout.addWidget(self.send_button)

        # Panoul 2: Gemini <-> modelul local
        self.agent_view = self._log_widget()

        # Panoul 3: cod (sus) + consolă (jos)
        self.code_title = QLabel("Cod generat de modelul local")
        self.code_view = QPlainTextEdit()
        self.code_view.setObjectName("mono")
        self.code_view.setReadOnly(True)
        self.code_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        code_box = QWidget()
        code_layout = QVBoxLayout(code_box)
        code_layout.setContentsMargins(0, 0, 0, 0)
        code_layout.addWidget(self.code_title)
        code_layout.addWidget(self.code_view, 1)
        self.console_view = self._log_widget(mono=True)
        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(code_box)
        right.addWidget(self._panel("Consolă (salvare, validare, GitHub)", self.console_view))
        right.setSizes([520, 340])

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._panel("1 · Tu ↔ Gemini", left))
        self.agent_panel = self._panel("2 · Gemini ↔ modelul local", self.agent_view)
        splitter.addWidget(self.agent_panel)
        splitter.addWidget(self._panel("3 · Rezultat", right))
        splitter.setSizes([420, 480, 700])
        root.addWidget(splitter, 1)
        self.setCentralWidget(central)

        # Conexiuni
        self.dir_button.clicked.connect(self._choose_dir)
        self.settings_button.clicked.connect(self._open_settings)
        self.resume_button.clicked.connect(self._resume)
        self.stop_button.clicked.connect(self._stop)
        self.send_button.clicked.connect(self._send)
        self.type_combo.currentTextChanged.connect(self._on_type_changed)
        for key in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(QKeySequence(key), self.input).activated.connect(self._send)
        self.refresh_ollama_btn.clicked.connect(self._refresh_ollama_models)
        self.ollama_combo.currentTextChanged.connect(self._persist_choice)
        self.ollama_combo.currentTextChanged.connect(self._load_model_panel)
        self.think_check.toggled.connect(lambda _v: self._on_model_setting_changed("think"))
        self.effort_combo.currentTextChanged.connect(
            lambda _v: self._on_model_setting_changed("reasoning_effort"))
        self.patch_spin.valueChanged.connect(
            lambda _v: self._on_model_setting_changed("patch_num_predict"))
        self.ctx_spin.valueChanged.connect(
            lambda _v: self._on_model_setting_changed("num_ctx"))
        self.full_spin.valueChanged.connect(
            lambda _v: self._on_model_setting_changed("num_predict"))
        self.temp_full_spin.valueChanged.connect(
            lambda _v: self._on_model_setting_changed("temp_full"))
        self.temp_patch_spin.valueChanged.connect(
            lambda _v: self._on_model_setting_changed("temp_patch"))
        self.reset_profile_btn.clicked.connect(self._reset_model_panel)
        self.hybrid_check.toggled.connect(self._persist_choice)
        self.studio_check.toggled.connect(self._persist_choice)
        self.vram_check.toggled.connect(self._persist_choice)
        self.gemini_combo.currentTextChanged.connect(self._persist_choice)
        self.threads_spin.valueChanged.connect(self._persist_choice)
        self.api_check.toggled.connect(self._toggle_api)

        self.temp_timer = QTimer(self)
        self.temp_timer.timeout.connect(self._update_temp)
        self.temp_timer.start(3000)
        self._update_temp()
        # Sincronizare periodică pentru telecomandă: butonul Continuă și
        # statusul serverului (can_resume, progres) rămân proaspete pe telefon
        # fără acțiuni manuale. update_status e un simplu dict sub lock, sigur
        # și cu serverul oprit.
        self.api_status_timer = QTimer(self)
        self.api_status_timer.timeout.connect(self._tick_api_status)
        self.api_status_timer.start(2000)
        # Sănătatea serverului API: bifa arată intenția utilizatorului, iar
        # tick-ul verifică adevărul serverului și repornește vizibil dacă a
        # căzut (ex. după trezirea laptopului din repaus). Fără debifări tăcute.
        self._api_wanted = False
        self._api_last_restart_try = 0.0
        self._api_down = False
        self.attach_button.clicked.connect(self._attach_files)
        self.clear_attach_btn.clicked.connect(self._clear_attachments)
        self.export_button.clicked.connect(self._export_exe)
        self.audit_button.clicked.connect(self._audit_project)

    def _restore(self) -> None:
        self._refresh_ollama_models()
        self._load_model_panel()
        self.hybrid_check.blockSignals(True)
        self.hybrid_check.setChecked(self.settings.hybrid_fast_model)
        self.hybrid_check.blockSignals(False)
        self.studio_check.blockSignals(True)
        self.studio_check.setChecked(self.settings.open_android_studio)
        self.studio_check.blockSignals(False)
        if getattr(self, "vram_check", None) is not None:
            self.vram_check.blockSignals(True)
            self.vram_check.setChecked(self.settings.use_vram)
            self.vram_check.blockSignals(False)
        self.gemini_combo.setCurrentText(self.settings.gemini_model)
        self.threads_spin.setValue(self.settings.ollama_threads)
        last_type = self.settings.last_type
        if (last_type or "").strip().lower() == "python-android":
            last_type = "Android"  # alias vechi -> alegerea Android (drumul nou)
        self.type_combo.setCurrentText(last_type)
        if self.settings.last_dir and Path(self.settings.last_dir).is_dir():
            self.dir_edit.setText(self.settings.last_dir)
            # Dacă proiectul restaurat era deja finalizat, sesiunea pornește în modul feedback.
            state = load_state(self.settings.last_dir)
            if state and state.get("done"):
                self.session.project_dir = self.settings.last_dir
                # Tipul din checkpoint nu suprascrie selecția curentă pe
                # tăcute: sesiunea păstrează tipul din selector, iar
                # diferența e numită în chat.
                self.session.project_type = self.type_combo.currentText()
                state_type = str(state.get("project_type") or "").strip()
                if state_type and state_type.lower() != self.session.project_type.lower():
                    self._chat_add(
                        "Sistem",
                        f"Checkpoint-ul proiectului spunea tipul «{state_type}»; păstrez tipul "
                        f"selectat acum: «{self.session.project_type}». Dacă nu e cel bun, "
                        "schimbă selectorul de tip înainte de pornire.")
                self.session.entry_file = str(state.get("entry_file", "") or "")
                self.session.built = True
        self.push_check.setChecked(self.qsettings.value("auto_push", False, type=bool))
        self.push_check.toggled.connect(lambda v: self.qsettings.setValue("auto_push", v))
        self._on_type_changed(self.type_combo.currentText())
        self._chat_add("Sistem", "Alege tipul și folderul proiectului, apoi descrie ce vrei să construim.")
        self._update_resume_button()

    # ----- afișare --------------------------------------------------------- #
    @staticmethod
    def _append(widget: QTextEdit, text: str, color: str) -> None:
        safe = html.escape(text)
        widget.append(f'<span style="color:{color}; white-space:pre-wrap">{safe}</span>')

    def _chat_add(self, author: str, text: str) -> None:
        key = {"Tu": "user", "Gemini": "gemini"}.get(author, "sys")
        self.chat.append(f'<span style="color:{COLORS[key]}"><b>{html.escape(author)}</b></span>')
        self._append(self.chat, text, "#dfe1e5")
        self.chat.append("")

    def _on_agent_log(self, text: str, kind: str) -> None:
        self._append(self.agent_view, text, COLORS.get(kind, COLORS["info"]))
        self.agent_view.append("")
        self.remote_api.push_agent_log(text, kind)

    def _on_console(self, text: str) -> None:
        for line in text.splitlines() or [""]:
            if line.startswith("$ "):
                color = "#56b6c2"
            elif line.startswith(("✔", "[OK]")):
                color = COLORS["ok"]
            elif line.startswith(("✘", "[EȘEC]", "Traceback")) or "Error" in line[:40]:
                color = COLORS["err"]
            elif line.startswith(("⚠", "⛔")):
                color = COLORS["warn"]
            elif line.startswith(("▶", "🚀", "💾")):
                color = COLORS["user"]
            else:
                color = "#c9ccd1"
            self._append(self.console_view, line, color)
        self.remote_api.push_console_log(text)

    def _on_code_set(self, title: str, text: str) -> None:
        self.code_title.setText(f"Cod generat de {self._active_model_label()} — {title}")
        self.code_view.setPlainText(text)
        self.code_view.moveCursor(QTextCursor.MoveOperation.End)
        self.remote_api.update_status(current_file=title)
        # Oglinda pentru telefon (PR #27): titlul „<fișier> — încercarea A/5"
        # se desface în fișier + încercare, ca telefonul să le arate structurat.
        file_part, _, attempt_part = title.partition(" — încercarea ")
        attempt_no = 0
        if attempt_part:
            try:
                attempt_no = int(attempt_part.split("/")[0].strip())
            except ValueError:
                attempt_no = 0
        self.remote_api.set_code(file_part.strip(), attempt_no, title, text)

    def _on_code_chunk(self, chunk: str) -> None:
        self.code_view.moveCursor(QTextCursor.MoveOperation.End)
        self.code_view.insertPlainText(chunk)
        self.code_view.ensureCursorVisible()
        self.remote_api.append_code(chunk)

    # ----- acțiuni --------------------------------------------------------- #
    def _choose_dir(self) -> None:
        start = self.dir_edit.text() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Alege folderul proiectului", start)
        if chosen:
            self.dir_edit.setText(chosen)
            self._persist_choice()
            self._update_resume_button()

    def _on_type_changed(self, project_type: str) -> None:
        self.push_check.setEnabled(project_type in PROJECT_TYPES)
        self.export_button.setEnabled(project_type in {"Python", "C++", "Java"})
        self._persist_choice()

    def _active_model_label(self) -> str:
        """Numele modelului local selectat, pentru etichetele din interfață."""
        return local_model_label(
            self.ollama_combo.currentText().strip() or self.settings.ollama_model)

    def _refresh_model_labels(self) -> None:
        """Etichetele care numesc modelul local urmează selecția curentă (PR #20)."""
        label = self._active_model_label()
        panel_label = getattr(getattr(self, "agent_panel", None), "_title_label", None)
        if panel_label is not None:
            panel_label.setText(f"2 · Gemini ↔ {label}")
        audit_button = getattr(self, "audit_button", None)
        if audit_button is not None:
            audit_button.setToolTip(
                f"Rundează un audit global Gemini pe tot folderul și pune {label} "
                "să repare fișierele cu probleme")
        code_title = getattr(self, "code_title", None)
        if code_title is not None and " — " not in code_title.text():
            code_title.setText(f"Cod generat de {label}")

    def _refresh_ollama_models(self) -> None:
        current = self.ollama_combo.currentText() or self.settings.ollama_model
        models = list_ollama_models()
        if not models:
            models = [current]
        elif current and current not in models:
            models.insert(0, current)
        self.ollama_combo.blockSignals(True)
        self.ollama_combo.clear()
        self.ollama_combo.addItems(models)
        self.ollama_combo.setCurrentText(current)
        self.ollama_combo.blockSignals(False)

    def _update_temp(self) -> None:
        temp = read_cpu_temp()
        if temp is None:
            self.temp_label.setText("🌡️ N/A")
            return
        if temp >= 85:
            color = COLORS["err"]
        elif temp >= 75:
            color = COLORS["warn"]
        else:
            color = COLORS["ok"]
        self.temp_label.setText(f'<span style="color:{color}; font-weight:bold;">🌡️ {temp:.1f}°C</span>')

    def _persist_choice(self) -> None:
        self.settings.last_dir = self.dir_edit.text().strip()
        self.settings.last_type = self.type_combo.currentText()
        if self.ollama_combo.currentText():
            self.settings.ollama_model = self.ollama_combo.currentText()
        self.settings.hybrid_fast_model = self.hybrid_check.isChecked()
        self.settings.open_android_studio = self.studio_check.isChecked()
        if getattr(self, "vram_check", None) is not None:
            self.settings.use_vram = self.vram_check.isChecked()
        if self.gemini_combo.currentText():
            self.settings.gemini_model = self.gemini_combo.currentText()
        self.settings.ollama_threads = self.threads_spin.value()
        try:
            self.settings.save()
        except OSError:
            pass
        self._sync_api_status()

    # ----- panoul „Setări model" ---------------------------------------- #
    def _panel_controls(self) -> list:
        return [self.think_check, self.effort_combo, self.patch_spin, self.ctx_spin,
                self.full_spin, self.temp_full_spin, self.temp_patch_spin]

    def _load_model_panel(self) -> None:
        """Reîncarcă panoul din profil + setările salvate ale modelului curent."""
        self._refresh_model_labels()
        model = self.ollama_combo.currentText().strip()
        if not model:
            self.model_panel.setEnabled(False)
            return
        self.model_panel.setEnabled(True)
        base = profile_for(model)
        overrides = self.settings.overrides_for(model)
        eff = base.with_overrides(overrides)
        for widget in self._panel_controls():
            widget.blockSignals(True)
        try:
            self.think_check.setEnabled(supports_thinking(model))
            self.think_check.setChecked(bool(eff.think))
            if supports_thinking(model):
                self.think_check.setToolTip(f"<qt>{SETTING_HELP['think']}</qt>")
            else:
                self.think_check.setToolTip(
                    f"<qt>{SETTING_HELP['think']} Modelul curent nu are "
                    "gândire internă, deci bifa e dezactivată.</qt>")
            self.effort_combo.setEnabled(supports_thinking(model))
            self.effort_combo.setCurrentText(eff.reasoning_effort or "medium")
            if supports_thinking(model):
                self.effort_combo.setToolTip(f"<qt>{SETTING_HELP['reasoning_effort']}</qt>")
            else:
                self.effort_combo.setToolTip(
                    f"<qt>{SETTING_HELP['reasoning_effort']} Modelul curent nu are "
                    "gândire internă, deci selectorul e dezactivat.</qt>")
            self.patch_spin.setValue(eff.patch_num_predict)
            self.ctx_spin.setValue(eff.num_ctx)
            self.full_spin.setValue(eff.num_predict)
            self.temp_full_spin.setValue(eff.temp_full)
            self.temp_patch_spin.setValue(eff.temp_patch)
        finally:
            for widget in self._panel_controls():
                widget.blockSignals(False)
        custom = " Ai setări proprii active pentru acest model." if overrides else ""
        active = (f" Acum activ: patch {eff.patch_num_predict}, "
                  f"context {eff.num_ctx}, "
                  f"scriere completă {eff.num_predict} tokeni.")
        self.model_info_label.setText(
            f"{eff.note} Valorile din profil sunt punctul de plecare; "
            f"modificările tale se salvează per model și se aplică de la "
            f"următorul apel.{custom}{active}")

    def _on_model_setting_changed(self, key: str) -> None:
        """Salvează imediat setările panoului ca suprascrieri per model."""
        model = self.ollama_combo.currentText().strip()
        if not model:
            return
        base = profile_for(model)
        values = {
            "patch_num_predict": self.patch_spin.value(),
            "num_ctx": self.ctx_spin.value(),
            "num_predict": self.full_spin.value(),
            "temp_full": round(self.temp_full_spin.value(), 2),
            "temp_patch": round(self.temp_patch_spin.value(), 2),
        }
        overrides = {k: v for k, v in values.items() if v != getattr(base, k)}
        if supports_thinking(model) and self.think_check.isChecked() != bool(base.think):
            overrides["think"] = self.think_check.isChecked()
        if (supports_thinking(model)
                and self.effort_combo.currentText() != (base.reasoning_effort or "medium")):
            overrides["reasoning_effort"] = self.effort_combo.currentText()
        self.settings.set_overrides(model, overrides)
        try:
            self.settings.save()
        except OSError:
            pass
        self.model_info_label.setText(SETTING_HELP[key])

    def _reset_model_panel(self) -> None:
        """Șterge setările utilizatorului pentru modelul curent (revino la profil)."""
        model = self.ollama_combo.currentText().strip()
        if not model:
            return
        self.settings.set_overrides(model, {})
        try:
            self.settings.save()
        except OSError:
            pass
        self._load_model_panel()
        self.model_info_label.setText(
            f"Ai revenit la valorile profilului pentru {model}.")

    def _open_settings(self) -> None:
        SettingsDialog(self.settings, self).exec()

    def _stop(self) -> None:
        self.cancel.set()
        if self._clarify_data is not None:
            # Chestionarul remote în așteptare se anulează curat la Stop.
            self._clarify_data = None
            self._remote_clarify = False
            self._pending_build = None
            self.remote_api.set_clarify(None)
            self._on_console("📋 Chestionarul de pe telefon a fost anulat prin Stop.")
        self.stop_button.setEnabled(False)
        self._on_console("⛔ Stop cerut… aștept oprirea proceselor.")

    def _set_running(self, running: bool) -> None:
        self.send_button.setEnabled(not running)
        self.type_combo.setEnabled(not running)
        self.dir_button.setEnabled(not running)
        self.settings_button.setEnabled(not running)
        self.ollama_combo.setEnabled(not running)
        self.refresh_ollama_btn.setEnabled(not running)
        self.hybrid_check.setEnabled(not running)
        self.studio_check.setEnabled(not running)
        self.gemini_combo.setEnabled(not running)
        self.threads_spin.setEnabled(not running)
        self.export_button.setEnabled((not running) and self.type_combo.currentText() in {"Python", "C++", "Java"})
        self.audit_button.setEnabled(not running)
        self.attach_button.setEnabled(not running)
        self.clear_attach_btn.setEnabled((not running) and bool(self.attached_files))
        self.clarify_check.setEnabled(not running)
        self.stop_button.setEnabled(running)
        if running:
            self.resume_button.setEnabled(False)
        else:
            self._update_resume_button()
        self._sync_api_status()
        
    def _ensure_session(self, project_dir: str, project_type: str) -> bool:
        keys = list(self.settings.gemini_api_keys)
        keys_sig = ",".join(keys)
        gmodel = self.settings.gemini_model
        s = self.session
        if (s.architect is not None and s.project_dir == project_dir
                and s.project_type == project_type and s.api_key == keys_sig
                and s.gemini_model == gmodel):
            s.architect.worker_model = self.settings.ollama_model
            return True
        try:
            architect = GeminiArchitect(keys, model=gmodel)
            architect.worker_model = self.settings.ollama_model
        except AgentError as exc:
            QMessageBox.warning(self, "Gemini", str(exc))
            return False
        self.session = Session(architect=architect, api_key=keys_sig, gemini_model=gmodel,
                               project_dir=project_dir, project_type=project_type)
        # Proiect deja finalizat într-o sesiune anterioară: următorul mesaj e feedback, nu build nou.
        state = load_state(project_dir)
        if state and state.get("done"):
            self.session.built = True
            self.session.entry_file = str(state.get("entry_file", "") or "")
        return True

    def _attach_files(self) -> None:
        start = self.dir_edit.text() or str(Path.home())
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Alege fișiere de referință pentru Gemini",
            start,
            "Fișiere text/cod și ZIP (*.py *.kt *.java *.xml *.json *.md *.txt *.gradle *.kts *.yml *.yaml *.ini *.cfg *.pro *.zip);;Toate fișierele (*)",
        )
        if not paths:
            return
        for p in paths:
            if p not in self.attached_files:
                self.attached_files.append(p)
        self._update_attach_ui()

    def _clear_attachments(self) -> None:
        self.attached_files.clear()
        self._update_attach_ui()

    def _update_attach_ui(self) -> None:
        if not self.attached_files:
            self.attach_label.setText("Niciun fișier atașat")
            self.clear_attach_btn.setEnabled(False)
            return
        names = [Path(p).name for p in self.attached_files]
        preview = ", ".join(names[:3]) + (f" (+{len(names) - 3})" if len(names) > 3 else "")
        self.attach_label.setText(f"{len(names)} atașate: {preview}")
        self.clear_attach_btn.setEnabled(True)

    def _format_attachments(self) -> str:
        if not self.attached_files:
            return ""
        blocks: list[str] = []
        total_chars = 0
        max_total = 150000  # limită totală de siguranță (~40k tokeni)
        skip_parts = {".git", ".venv", "venv", "__pycache__", "node_modules", "build", ".gradle", ".idea"}

        for raw_path in self.attached_files:
            if total_chars >= max_total:
                break
            p = Path(raw_path)
            if p.suffix.lower() == ".zip":
                try:
                    with zipfile.ZipFile(p, "r") as zf:
                        for info in zf.infolist():
                            if info.is_dir() or total_chars >= max_total:
                                continue
                            inner = Path(info.filename)
                            if any(part in skip_parts for part in inner.parts):
                                continue
                            if inner.suffix.lower() not in TEXT_SUFFIXES or info.file_size > 100000:
                                continue
                            content = zf.read(info).decode("utf-8", errors="replace")
                            if len(content) > 25000:
                                content = content[:25000] + "\n… [tăiat]"
                            blocks.append(f"### {p.name} :: {info.filename}\n```\n{content}\n```")
                            total_chars += len(content)
                except (OSError, zipfile.BadZipFile) as exc:
                    self._on_console(f"⚠ Nu am putut citi arhiva {p.name}: {exc}")
            else:
                try:
                    content = p.read_text(encoding="utf-8", errors="replace")
                    if len(content) > 25000:
                        content = content[:25000] + "\n… [tăiat]"
                    blocks.append(f"### {p.name}\n```\n{content}\n```")
                    total_chars += len(content)
                except OSError as exc:
                    self._on_console(f"⚠ Nu am putut citi fișierul atașat {p.name}: {exc}")

        if not blocks:
            return ""
        return "\n\n--- Fișiere atașate de utilizator ca referință ---\n" + "\n\n".join(blocks)

    def _send(self) -> None:
        text = self.input.toPlainText().strip()
        if not text:
            return
        if (self.worker is not None and self.worker.isRunning()) or (
            self.clarify_worker is not None and self.clarify_worker.isRunning()
        ):
            return
        if not self.settings.gemini_api_key:
            QMessageBox.information(self, "Setări", "Adaugă mai întâi cheia Gemini API.")
            self._open_settings()
            if not self.settings.gemini_api_key:
                return
        project_dir = self.dir_edit.text().strip()
        if not project_dir or not Path(project_dir).is_dir():
            QMessageBox.warning(self, "Folder", "Alege un folder de proiect valid.")
            return
        project_type = self.type_combo.currentText()
        if not self._ensure_session(project_dir, project_type):
            return

        mode = "feedback" if self.session.built else "build"
        attached_names = [Path(p).name for p in self.attached_files]
        attachments_block = self._format_attachments()
        full_prompt = text + attachments_block
        display_msg = text + (f"\n\n📎 Atașate: {', '.join(attached_names)}" if attached_names else "")

        if mode == "build" and is_python_android(project_type):
            # Alegerea «Android» = drumul nou Python -> APK: întrebăm întâi
            # cum vrea Liviu aplicația (tip) și ce design, cu poze. Alegerea
            # se salvează în proiect și bate ce scrie modelul; anularea nu
            # pornește nimic și nu atinge fișiere.
            dialog = AndroidChoiceDialog(self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self._chat_add(
                    "Sistem",
                    "Pornire anulată la alegerea tipului/designului Android. "
                    "Nimic nu a pornit; poți trimite din nou când ești gata.")
                return
            app_type, theme = dialog.choice()
            save_choice(project_dir, app_type, theme)
            full_prompt += choice_prompt_block(app_type, theme)
            self._on_console(
                f"🎨 Alegerea ta: {APP_TYPES[app_type]['label']} · design "
                f"{THEMES[theme]['label']}. {APP_TYPES[app_type]['permission']}")

        if mode == "build" and self.clarify_check.isChecked():
            assert self.session.architect is not None
            self._pending_build = (text, full_prompt, display_msg, project_type)
            self.input.clear()
            self._clear_attachments()
            self._chat_add("Tu", display_msg)
            self._on_agent_log("📋 Gemini pregătește chestionarul de clarificare…", "info")
            self.cancel = threading.Event()
            cw = ClarifyWorker(self.session.architect, full_prompt, project_type, self.cancel)
            cw.ready.connect(self._on_clarify_ready)
            cw.failed.connect(self._on_clarify_failed)
            self.clarify_worker = cw
            self._set_running(True)
            cw.start()
            return

        self.input.clear()
        self._clear_attachments()
        self._chat_add("Tu", display_msg)
        self._start_pipeline(mode, full_prompt, project_type)

    def _on_clarify_ready(self, data: dict) -> None:
        self._set_running(False)
        if self._remote_clarify:
            # Pornire de pe telefon: întrebările se expun prin API în loc de
            # dialogul modal; rularea pornește la răspunsurile de pe telefon
            # (POST /api/clarify) sau la skip, cu presupuneri jurnalizate.
            self._clarify_data = data
            self.remote_api.set_clarify(data)
            self._on_console(
                "📋 Chestionarul e pe telefon: răspunde prin telecomandă sau sari peste el (skip).")
            self._sync_api_status()
            return
        pending = self._pending_build
        self._pending_build = None
        if not pending:
            return
        raw_text, full_prompt, _display_msg, project_type = pending
        dialog = QuestionnaireDialog(data, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            answers = dialog.format_answers()
            if answers:
                self._chat_add("Tu (Chestionar)", answers.replace("\n\n--- Răspunsuri la chestionarul de clarificare ---\n", ""))
            self._start_pipeline("build", full_prompt + answers, project_type)
        else:
            self._chat_add("Sistem", "Chestionar anulat. Îți poți edita cerința și trimite din nou.")
            self.input.setPlainText(raw_text)

    def _on_clarify_failed(self, msg: str) -> None:
        self._set_running(False)
        self._remote_clarify = False
        self._clarify_data = None
        self.remote_api.set_clarify(None)
        pending = self._pending_build
        self._pending_build = None
        self._on_agent_log(f"✘ Chestionar: {msg}", "err")
        self._chat_add("Sistem", f"⚠ {msg}")
        if pending:
            self.input.setPlainText(pending[0])

    def _start_pipeline(self, mode: str, full_prompt: str, project_type: str) -> None:
        self._resume_when_idle = False  # o rulare nouă anulează reluarea pusă în coadă
        self.cancel = threading.Event()
        worker = PipelineWorker(self.settings, self.session, mode, full_prompt,
                                self.push_check.isChecked(), self.cancel)
        worker.chat_message.connect(self._chat_add)
        worker.agent_log.connect(self._on_agent_log)
        worker.code_set.connect(self._on_code_set)
        worker.code_chunk.connect(self._on_code_chunk)
        worker.console.connect(self._on_console)
        worker.finished_run.connect(self._on_finished)
        worker.feedback_queue = getattr(self, "_remote_feedback_queue", None)
        self.worker = worker
        self._set_running(True)
        self._on_agent_log(f"━━ {'Proiect nou' if mode == 'build' else 'Feedback'} ━━", "plan")
        worker.start()

    def _on_finished(self, ok: bool, summary: str) -> None:
        self._last_run_ok = ok
        self._last_run_summary = summary
        self._set_running(False)
        self._chat_add("Sistem", ("✅ " if ok else "⚠ ") + summary)
        self._update_resume_button()
        self._maybe_consume_queued_resume()

    def _tick_api_status(self) -> None:
        """Tick la 2 s: butonul Continuă + statusul serverului rămân proaspete."""
        self._chroma_tick = getattr(self, "_chroma_tick", 0) + 1
        if self._chroma_tick % 30 == 0:  # ~60 s: bulina rămâne adevărată
            self._check_chroma_health()
        self._update_resume_button()
        self._maybe_consume_queued_resume()
        self._sync_api_health()

    def _maybe_consume_queued_resume(self) -> None:
        """Pornește reluarea pusă în coadă, o singură dată, când workerul e liber."""
        if not getattr(self, "_resume_when_idle", False):
            return
        if self.worker is not None and self.worker.isRunning():
            return
        self._resume_when_idle = False
        self._resume()

    def _update_resume_button(self) -> None:
        running = self.worker is not None and self.worker.isRunning()
        state = load_state(self.dir_edit.text().strip())
        if not running and state and not state.get("done") and state.get("steps"):
            done_cnt = len(state.get("completed", []))
            total_cnt = len(state["steps"])
            self.resume_button.setText(f"▶ Continuă ({done_cnt}/{total_cnt})")
            self.resume_button.setEnabled(True)
        else:
            self.resume_button.setText("▶ Continuă")
            self.resume_button.setEnabled(False)
        # Sincronizarea se face pe AMBELE ramuri: altfel, când butonul devine
        # activ, can_resume rămâne false pentru telefon la nesfârșit.
        self._sync_api_status()

    def _export_exe(self) -> None:
        if self.worker is not None and self.worker.isRunning():
            return
        project_dir = self.dir_edit.text().strip()
        if not project_dir or not Path(project_dir).is_dir():
            QMessageBox.warning(self, "Folder", "Alege un folder de proiect valid.")
            return
        project_type = self.type_combo.currentText()
        self.cancel = threading.Event()
        ew = ExportWorker(project_type, project_dir, self.session.entry_file, self.cancel)
        ew.console.connect(self._on_console)
        ew.done.connect(lambda ok, msg: (self._set_running(False), self._chat_add("Sistem", ("✅ " if ok else "⚠ ") + msg)))
        self._export_worker = ew
        self._set_running(True)
        self._on_console(f"📦 Pornesc exportul Windows .exe ({project_type})…")
        ew.start()

    def _resume(self) -> None:
        if self.worker is not None and self.worker.isRunning():
            # Reluarea cerută în timpul opririi nu mai e un no-op tăcut (serverul
            # răspundea ok, dar nu se întâmpla nimic): se pune în coadă și
            # pornește automat când workerul se oprește.
            self._resume_when_idle = True
            self._on_console("⏳ Reluare cerută; pornește automat când workerul se oprește.")
            return
        if not self.settings.gemini_api_key:
            QMessageBox.information(self, "Setări", "Adaugă mai întâi cheia Gemini API.")
            self._open_settings()
            if not self.settings.gemini_api_key:
                return
        project_dir = self.dir_edit.text().strip()
        state = load_state(project_dir)
        if not state or not state.get("steps"):
            self._update_resume_button()
            return
        # Selectorului îi aparține tipul: checkpoint-ul nu suprascrie
        # selecția curentă (altfel Continuă ar întoarce selectorul pe
        # tipul vechi, iar garda de tip ar opri reluarea). Diferența e
        # numită în jurnal, ca la restaurarea sesiunii.
        project_type = self.type_combo.currentText()
        checkpoint_type = str(state.get("project_type") or "").strip()
        if checkpoint_type and checkpoint_type.lower() != project_type.lower():
            self._on_console(
                f"↻ Checkpoint-ul spunea «{checkpoint_type}»; folosesc tipul selectat acum: "
                f"«{project_type}».")
        if not self._ensure_session(project_dir, project_type):
            return

        self.cancel = threading.Event()
        worker = PipelineWorker(self.settings, self.session, "resume", "",
                                self.push_check.isChecked(), self.cancel)
        worker.chat_message.connect(self._chat_add)
        worker.agent_log.connect(self._on_agent_log)
        worker.code_set.connect(self._on_code_set)
        worker.code_chunk.connect(self._on_code_chunk)
        worker.console.connect(self._on_console)
        worker.finished_run.connect(self._on_finished)
        worker.feedback_queue = getattr(self, "_remote_feedback_queue", None)
        self.worker = worker
        self._resume_when_idle = False
        self._set_running(True)
        self._on_agent_log("━━ Reluare proiect din checkpoint ━━", "plan")
        worker.start()

    def _audit_project(self) -> None:
        if (self.worker is not None and self.worker.isRunning()) or (
            self.clarify_worker is not None and self.clarify_worker.isRunning()
        ):
            return
        if not self.settings.gemini_api_key:
            QMessageBox.information(self, "Setări", "Adaugă mai întâi cheia Gemini API.")
            self._open_settings()
            if not self.settings.gemini_api_key:
                return
        project_dir = self.dir_edit.text().strip()
        if not project_dir or not Path(project_dir).is_dir():
            QMessageBox.warning(self, "Folder", "Alege un folder de proiect valid.")
            return

        project_type = self.type_combo.currentText()
        if not self._ensure_session(project_dir, project_type):
            return

        self.input.clear()
        self._clear_attachments()
        self._chat_add("Tu", "🔍 Am cerut verificarea și repararea totală a proiectului.")
        self._start_pipeline("audit", "Audit complet al tuturor fișierelor din proiect.", project_type)

    def _start_api_at_launch(self) -> None:
        """Pornește serverul API la lansarea aplicației, întotdeauna (PR #20).

        Bifa arată starea dorită pentru sesiunea curentă: la lansare e
        bifată și serverul pornește; debifarea manuală îl oprește doar
        pentru sesiunea curentă, iar la următoarea lansare pornește din
        nou. Sănătatea (PR #11) rămâne: tick-ul repornește vizibil un
        server căzut cât timp bifa e bifată.
        """
        self.api_check.blockSignals(True)
        self.api_check.setChecked(True)
        self.api_check.blockSignals(False)
        self._toggle_api(True)

    def _toggle_api(self, enabled: bool) -> None:
        self._api_wanted = enabled
        if enabled:
            if self.remote_api.start():
                self._api_down = False
                self._on_console("📡 Server API pornit pe portul 8765 (accesibil prin Tailscale).")
                self._sync_api_status()
            else:
                # Bifa rămâne bifată: arată intenția, iar eroarea se vede în
                # consolă. Tick-ul reîncearcă automat la fiecare 30 s până
                # reușește sau până debifezi tu.
                self._api_down = True
                self._api_last_restart_try = time.monotonic()
                reason = getattr(self.remote_api, "last_error", "") or "port ocupat?"
                self._on_console(
                    f"✘ Nu am putut porni serverul API pe portul 8765 ({reason}). "
                    "Reîncerc automat la fiecare 30 s; debifează API ca să oprești reîncercările."
                )
        else:
            self._api_down = False
            self.remote_api.stop()
            self._on_console("📡 Server API oprit pentru sesiunea curentă (la următoarea lansare pornește din nou).")
        self._refresh_api_tooltip()

    def _refresh_api_tooltip(self) -> None:
        if not self._api_wanted:
            self.api_check.setToolTip(
                "Server API oprit pentru sesiunea curentă — la următoarea lansare pornește din nou automat")
        elif self.remote_api.is_running():
            self.api_check.setToolTip("Server API pornit pe portul 8765 — telecomanda răspunde")
        else:
            self.api_check.setToolTip("Server API căzut — reîncerc automat la fiecare 30 s")

    def _sync_api_health(self) -> None:
        """Tick 2 s: dacă API e dorit dar serverul a căzut, repornește vizibil.

        Repornirile sunt limitate la una la 30 s, fiecare cu linie în consolă,
        ca trezirea din repaus sau o cădere de rețea să nu lase telecomanda
        moartă în tăcere și nici să nu umple consola.
        """
        if not self._api_wanted:
            return
        if self.remote_api.is_running():
            if self._api_down:
                self._api_down = False
                self._on_console("📡 Server API repornit — telecomanda răspunde din nou.")
                self._sync_api_status()
                self._refresh_api_tooltip()
            return
        now = time.monotonic()
        if now - self._api_last_restart_try < 30:
            return
        self._api_last_restart_try = now
        if not self._api_down:
            self._api_down = True
            self._on_console("⚠ Serverul API nu mai răspunde — încerc repornirea.")
        if self.remote_api.start():
            self._api_down = False
            self._on_console("📡 Server API repornit — telecomanda răspunde din nou.")
            self._sync_api_status()
        else:
            reason = getattr(self.remote_api, "last_error", "") or "port ocupat?"
            self._on_console(f"✘ Repornirea API a eșuat ({reason}). Reîncerc peste 30 s.")
        self._refresh_api_tooltip()

    # ----- bulina ChromaDB (PR #41) --------------------------------------- #
    def _check_chroma_health(self) -> None:
        """Verifică bibliotecarul în fundal; bulina nu blochează interfața."""
        project_dir = self.dir_edit.text().strip() or str(Path.home())

        def probe() -> None:
            try:
                health = Librarian(project_dir).health(force=True)
            except Exception as exc:  # noqa: BLE001
                health = {"active": False, "backend": "determinist",
                          "reason": f"verificare eșuată: {exc}"}
            self.chroma_health_ready.emit(health)

        threading.Thread(target=probe, daemon=True).start()

    def _on_chroma_health(self, health: dict) -> None:
        """Bulina verde/gri + jurnal la schimbare + status pentru telefon."""
        previous = getattr(self, "_chroma_health", {}) or {}
        self._chroma_health = dict(health or {})
        active = bool(self._chroma_health.get("active"))
        reason = str(self._chroma_health.get("reason") or "")
        if getattr(self, "chroma_label", None) is not None:
            self.chroma_label.setStyleSheet(
                "color: #3fb950; font-weight: bold;" if active
                else "color: #9aa7b8; font-weight: bold;")
            self.chroma_label.setToolTip(
                "Bibliotecar activ: ChromaDB + embeddings răspunde."
                if active else
                f"Bibliotecar pe plasa deterministă: {reason or 'ChromaDB inactiv'}.")
        if previous.get("active") != active or not previous:
            self._on_console(
                "📚 Bibliotecar: ChromaDB activ (embeddings răspunde)."
                if active else
                f"📚 Bibliotecar: plasă deterministă ({reason or 'ChromaDB inactiv'}).")
        self._sync_api_status()

    def _sync_api_status(self) -> None:
        project_dir = self.dir_edit.text().strip()
        state = load_state(project_dir)
        done_cnt = len(state.get("completed", [])) if state else 0
        total_cnt = len(state.get("steps", [])) if state else 0
        running = (self.worker is not None and self.worker.isRunning())
        # PR #27 — status bogat: tipul detectat din structură + starea live a
        # workerului (etapă/pas/fișier/încercare/verdict/build), ca telefonul
        # să distingă auditul de generare și să vadă unde e rularea.
        detected = detect_project_type(project_dir) if project_dir else None
        live: dict = {}
        if self.worker is not None and hasattr(self.worker, "live_snapshot"):
            live = self.worker.live_snapshot()
        self.remote_api.update_status(
            running=running,
            project_dir=project_dir,
            project_type=self.type_combo.currentText(),
            ollama_model=self.ollama_combo.currentText(),
            gemini_model=self.gemini_combo.currentText(),
            can_resume=self.resume_button.isEnabled(),
            progress_done=done_cnt,
            progress_total=total_cnt,
            detected_type=detected[0] if detected else "",
            mode=live.get("mode", ""),
            phase=live.get("phase", "oprit" if not running else ""),
            step_index=live.get("step_index", 0),
            step_total=live.get("step_total", 0),
            stage=live.get("stage"),
            stage_name=live.get("stage_name", ""),
            attempt=live.get("attempt", 0),
            last_verdict=live.get("last_verdict", ""),
            build_ok=live.get("build_ok"),
            build_summary=live.get("build_summary", ""),
            repair_round=live.get("repair_round", 0),
            chroma_active=bool((getattr(self, "_chroma_health", {}) or {}).get("active")),
            chroma_backend=str((getattr(self, "_chroma_health", {}) or {}).get("backend", "determinist")),
            chroma_reason=str((getattr(self, "_chroma_health", {}) or {}).get("reason", "")),
            pending_feedback=(self._remote_feedback_queue.qsize()
                              if getattr(self, "_remote_feedback_queue", None) is not None else 0),
        )
        if live.get("current_file"):
            self.remote_api.update_status(current_file=live["current_file"])

    # ----- telecomandă (PR #27): control de pe telefon ---------------------- #
    def _remote_projects(self) -> list[dict]:
        """Proiectele din folderul de proiecte, cu tipul detectat fiecare."""
        current = self.dir_edit.text().strip()
        root = Path(current).parent if current else Path.home() / "Proiecte"
        if not root.is_dir():
            root = Path.home()
        projects: list[dict] = []
        try:
            entries = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            return projects
        for entry in entries[:50]:
            detected = detect_project_type(entry)
            state = load_state(str(entry))
            if detected is None and not state and not (entry / ".git").exists():
                continue
            projects.append({
                "name": entry.name,
                "path": str(entry),
                "detected_type": detected[0] if detected else "",
                "has_checkpoint": bool(state and state.get("steps")),
                "done": bool(state and state.get("done")),
                "selected": str(entry) == current,
            })
        return projects

    def _remote_report(self) -> dict:
        """Raportul final + verdictul structurat, pentru telefon."""
        project_dir = self.dir_edit.text().strip()
        report_path = Path(project_dir) / ".autodev" / "last_report.md" if project_dir else None
        report_text = ""
        if report_path is not None and report_path.is_file():
            try:
                report_text = report_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                report_text = ""
        state = load_state(project_dir) if project_dir else None
        failed_files = list(state.get("failed", [])) if state else []
        blocked_files = list(state.get("blocked", [])) if state else []
        build_ok = getattr(self, "_last_run_ok", None)
        if build_ok is None and report_text:
            if "Verificare finală cap-coadă:** ✔" in report_text:
                build_ok = True
            elif "Verificare finală cap-coadă:** ✘" in report_text:
                build_ok = False
        return {
            "project_dir": project_dir,
            "project_type": self.type_combo.currentText(),
            "build_ok": build_ok,
            "summary": getattr(self, "_last_run_summary", ""),
            "failed_files": failed_files,
            "blocked_files": blocked_files,
            "report_exists": bool(report_text),
            "report_markdown": report_text[:20000],
        }

    def _remote_apk_path(self) -> Optional[Path]:
        """APK-ul debug al proiectului curent, dacă build-ul l-a produs."""
        project_dir = self.dir_edit.text().strip()
        if not project_dir:
            return None
        outputs = Path(project_dir) / "app" / "build" / "outputs" / "apk"
        preferred = outputs / "debug" / "app-debug.apk"
        if preferred.is_file():
            return preferred
        if outputs.is_dir():
            apks = sorted(outputs.rglob("*.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
            if apks:
                return apks[0]
        return None

    def _on_remote_select(self, project_dir: str) -> None:
        if self.worker is not None and self.worker.isRunning():
            self._on_console("📱 Selectare de pe telefon respinsă: o rulare e activă.")
            return
        self.dir_edit.setText(project_dir)
        self._persist_choice()
        self._update_resume_button()
        self._on_console(f"📱 Proiect ales de pe telefon: {project_dir}")

    def _on_remote_set_type(self, project_type: str) -> None:
        if self.worker is not None and self.worker.isRunning():
            self._on_console("📱 Schimbare de tip de pe telefon respinsă: o rulare e activă.")
            return
        # Alegerea de pe telefon e selecția lui Liviu: intră în selector și
        # se persistă ca orice alegere din interfață; garda de tip o respectă.
        self.type_combo.setCurrentText(project_type)
        self._on_console(f"📱 Tip setat de pe telefon: «{project_type}».")
        self._sync_api_status()

    def _on_remote_start(self, prompt: str, project_dir: str, project_type: str) -> None:
        if (self.worker is not None and self.worker.isRunning()) or (
            self.clarify_worker is not None and self.clarify_worker.isRunning()
        ) or self._clarify_data is not None:
            self._on_console("📱 Pornire de pe telefon respinsă: o rulare sau un chestionar e deja activ.")
            return
        if not self.settings.gemini_api_key:
            self._on_console("📱 Pornire de pe telefon respinsă: lipsește cheia Gemini API (adaug-o din Setări, pe laptop).")
            return
        if project_dir:
            self.dir_edit.setText(project_dir)
        if project_type:
            self.type_combo.setCurrentText(project_type)
        self._persist_choice()
        target_dir = self.dir_edit.text().strip()
        if not target_dir or not Path(target_dir).is_dir():
            self._on_console("📱 Pornire de pe telefon respinsă: folder de proiect invalid.")
            return
        chosen_type = self.type_combo.currentText()
        if not self._ensure_session(target_dir, chosen_type):
            self._on_console("📱 Pornire de pe telefon respinsă: sesiunea Gemini nu a putut fi creată.")
            return
        mode = "feedback" if self.session.built else "build"
        if mode == "build" and is_python_android(chosen_type):
            # De pe telefon nu se poate arăta dialogul cu poze: merg tipul
            # normal + designul luminos, spuse cinstit în jurnal. Alegerea
            # cu poze se face din interfața de pe laptop.
            prompt = prompt + choice_prompt_block(DEFAULT_APP_TYPE, DEFAULT_THEME)
            self._on_console(
                "🎨 Pornire Android de pe telefon: tip normal + design luminos "
                "(implicite). Tipul și designul cu poze se aleg de pe laptop.")
        self._chat_add("Tu (telefon)", prompt)
        if mode == "build" and self.clarify_check.isChecked():
            # Chestionarul nu blochează pornirea remote: întrebările se expun
            # prin API, iar răspunsurile vin tot de pe telefon (sau skip).
            assert self.session.architect is not None
            self._pending_build = (prompt, prompt, prompt, chosen_type)
            self._remote_clarify = True
            self._on_agent_log("📋 Gemini pregătește chestionarul de clarificare (răspunsurile vin de pe telefon)…", "info")
            self.cancel = threading.Event()
            cw = ClarifyWorker(self.session.architect, prompt, chosen_type, self.cancel)
            cw.ready.connect(self._on_clarify_ready)
            cw.failed.connect(self._on_clarify_failed)
            self.clarify_worker = cw
            self._set_running(True)
            cw.start()
            return
        self._start_pipeline(mode, prompt, chosen_type)

    def _on_remote_clarify(self, payload: dict) -> None:
        pending = self._pending_build
        data = self._clarify_data
        if not pending or not data:
            self._on_console("📱 Răspunsuri de chestionar primite fără chestionar activ — le ignor.")
            return
        _raw_text, full_prompt, _display_msg, project_type = pending
        self._pending_build = None
        self._clarify_data = None
        self._remote_clarify = False
        self.remote_api.set_clarify(None)
        if payload.get("skip"):
            self._on_console("📋 Chestionar sărit de pe telefon: planul merge pe presupunerile jurnalizate de Gemini.")
            self._start_pipeline("build", full_prompt, project_type)
            return
        answers = payload.get("answers") or {}
        lines: list[str] = []
        for idx, q in enumerate(data.get("questions", []), 1):
            raw = answers.get(str(q.get("id", ""))) or answers.get(str(idx))
            if raw is None:
                continue
            chosen = [str(v).strip() for v in (raw if isinstance(raw, list) else [raw]) if str(v).strip()]
            if chosen:
                lines.append(f"{idx}. {q.get('question', '')}\n   Răspuns: {'; '.join(chosen)}")
        block = ("\n\n--- Răspunsuri la chestionarul de clarificare ---\n" + "\n".join(lines)) if lines else ""
        if block:
            self._chat_add("Tu (Chestionar, telefon)", block.replace("\n\n--- Răspunsuri la chestionarul de clarificare ---\n", ""))
        self._start_pipeline("build", full_prompt + block, project_type)

    def _on_remote_feedback(self, message: str) -> None:
        if self.worker is not None and self.worker.isRunning():
            # PR #27: feedbackul din timpul rulării nu mai e ignorat în
            # tăcere — intră în coadă, se jurnalizează vizibil și ajunge în
            # promptul următoarei încercări (sau al reparației Gradle curente).
            self._remote_feedback_queue.put(message)
            self._on_console(
                f"📩 Feedback primit de pe telefon — intră la următoarea încercare: {message[:160]}")
            self._sync_api_status()
            return
        current = self.input.toPlainText().strip()
        if current:
            # Nu pierdem draft-ul local: adăugăm mesajul remote după textul existent.
            self.input.setPlainText(current + "\n\n" + message)
        else:
            self.input.setPlainText(message)
        self._send()

    def closeEvent(self, event) -> None:  # noqa: N802 - convenția Qt
        self.cancel.set()
        if self.worker is not None and self.worker.isRunning():
            self.worker.wait(4000)
        clarify_worker = getattr(self, "clarify_worker", None)
        if clarify_worker is not None and clarify_worker.isRunning():
            clarify_worker.wait(4000)
        export_worker = getattr(self, "_export_worker", None)
        if export_worker is not None and export_worker.isRunning():
            export_worker.wait(4000)
        self.remote_api.stop()
        super().closeEvent(event)


# --------------------------------------------------------------------------- #
# Temă dark
# --------------------------------------------------------------------------- #
STYLESHEET = """
QWidget { background-color: #1e1f22; color: #dfe1e5; font-size: 10.5pt; }
QLabel#panelTitle { color: #8ab4f8; font-weight: bold; padding: 2px 0; }
QTextEdit, QPlainTextEdit, QLineEdit, QComboBox {
    background-color: #2b2d30; border: 1px solid #3c3f41; border-radius: 6px; padding: 4px;
    selection-background-color: #2f65ca;
}
QTextEdit#mono, QPlainTextEdit#mono {
    font-family: "JetBrains Mono", "Fira Code", "DejaVu Sans Mono", monospace; font-size: 10pt;
}
QPushButton { background-color: #3574f0; border: none; border-radius: 6px; padding: 6px 14px; color: white; }
QPushButton:hover { background-color: #4a88ff; }
QPushButton:disabled { background-color: #3c3f41; color: #7a7e85; }
QPushButton#stopBtn { background-color: #c0392b; }
QPushButton#stopBtn:hover { background-color: #e04a3a; }
QPushButton#stopBtn:disabled { background-color: #3c3f41; color: #7a7e85; }
QComboBox QAbstractItemView { background-color: #2b2d30; selection-background-color: #2f65ca; }
QCheckBox::indicator { width: 16px; height: 16px; }
QSplitter::handle { background-color: #3c3f41; }
QToolTip { background-color: #2b2d30; color: #dfe1e5; border: 1px solid #3c3f41; }
"""


def apply_dark_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: "#1e1f22", QPalette.ColorRole.WindowText: "#dfe1e5",
        QPalette.ColorRole.Base: "#2b2d30", QPalette.ColorRole.AlternateBase: "#25272a",
        QPalette.ColorRole.Text: "#dfe1e5", QPalette.ColorRole.Button: "#2b2d30",
        QPalette.ColorRole.ButtonText: "#dfe1e5", QPalette.ColorRole.ToolTipBase: "#2b2d30",
        QPalette.ColorRole.ToolTipText: "#dfe1e5", QPalette.ColorRole.Highlight: "#2f65ca",
        QPalette.ColorRole.HighlightedText: "#ffffff", QPalette.ColorRole.PlaceholderText: "#7a7e85",
    }
    for role, color in roles.items():
        palette.setColor(role, QColor(color))
    app.setPalette(palette)
    app.setStyleSheet(STYLESHEET)


def main() -> None:
    app = QApplication(sys.argv)
    apply_dark_theme(app)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
