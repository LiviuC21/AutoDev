#!/usr/bin/env python3
"""benchmark_models.py — Benchmark offline 7B vs 14B pentru AutoDev Studio (fără apeluri Gemini)."""
from __future__ import annotations

import ast
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
MODELS = ["qwen2.5-coder:7b", "qwen2.5-coder:14b"]
MAX_ATTEMPTS = 3
REPORT_PATH = Path(__file__).resolve().parent / ".autodev_benchmark_report.json"

SYSTEM_FULL = """You are an expert software engineer implementing ONE file strictly according to its FILE CONTRACT.
- Satisfy every requirement R1, R2, ... in order.
- Provide EXACTLY the exports/signatures listed.
- Use ONLY names from the contract and provided context.
- Output ONLY the complete file code in one fenced code block. No explanations."""

SYSTEM_PATCH = """You are an expert software engineer EDITING one existing file.
- Apply ONLY the listed fixes.
- Output ONLY SEARCH/REPLACE blocks in this exact format:
<<<<<<< SEARCH
<exact existing lines, starting at line start>
=======
<replacement lines>
>>>>>>> REPLACE
- SEARCH blocks must be unique and copied exactly from the current file.
- No explanations, no full-file rewrite."""


@dataclass
class Task:
    name: str
    rel: str
    contract: dict
    context: dict[str, str] = field(default_factory=dict)
    checks: list[str] = field(default_factory=list)


TASKS: list[Task] = [
    Task(
        name="Python mic (validare URL)",
        rel="validators.py",
        contract={
            "file_path": "validators.py",
            "purpose": "Validează URL-uri și extrage domeniul.",
            "exports": ["def is_valid_url(url: str) -> bool", "def extract_domain(url: str) -> str"],
            "requirements": [
                {"id": "R1", "desc": "is_valid_url acceptă doar schemele http și https și cere un domeniu cu punct."},
                {"id": "R2", "desc": "extract_domain returnează domeniul cu litere mici, fără port și fără prefixul www."},
                {"id": "R3", "desc": "Funcțiile nu aruncă excepții pentru string gol sau None."},
            ],
            "depends_on": [],
            "constraints": ["Doar biblioteca standard Python."],
        },
        checks=["is_valid_url", "extract_domain"],
    ),
    Task(
        name="Python cu dependență (serviciu coadă)",
        rel="queue_service.py",
        contract={
            "file_path": "queue_service.py",
            "purpose": "Gestionează o coadă de joburi de descărcare.",
            "exports": [
                "class DownloadQueue",
                "def add(self, job: DownloadJob) -> None",
                "def pending(self) -> list[DownloadJob]",
                "def mark_done(self, job_id: str) -> bool",
            ],
            "requirements": [
                {"id": "R1", "desc": "add() respinge joburile cu URL invalid folosind is_valid_url din models."},
                {"id": "R2", "desc": "pending() returnează doar joburile cu status 'pending', în ordinea adăugării."},
                {"id": "R3", "desc": "mark_done() setează statusul 'done' și returnează False dacă id-ul nu există."},
                {"id": "R4", "desc": "Clasa nu execută cod la import (fără efecte secundare la nivel de modul)."},
            ],
            "depends_on": ["models.py"],
            "constraints": ["Importă DownloadJob și is_valid_url din models."],
        },
        context={
            "models.py": (
                "from dataclasses import dataclass\n\n"
                "@dataclass\nclass DownloadJob:\n"
                "    id: str\n    url: str\n    status: str = 'pending'\n\n"
                "def is_valid_url(url: str) -> bool:\n"
                "    return isinstance(url, str) and url.startswith(('http://', 'https://')) and '.' in url\n"
            )
        },
        checks=["DownloadQueue", "def add", "def pending", "def mark_done"],
    ),
    Task(
        name="Kotlin simplu (ViewModel)",
        rel="MainViewModel.kt",
        contract={
            "file_path": "MainViewModel.kt",
            "purpose": "Gestionează lista de task-uri pentru ecranul principal.",
            "exports": [
                "class MainViewModel : ViewModel",
                "val uiState: StateFlow<MainUiState>",
                "fun loadTasks()",
                "fun toggleTask(id: String)",
            ],
            "requirements": [
                {"id": "R1", "desc": "uiState pornește din starea Loading și este expus ca StateFlow imutabil."},
                {"id": "R2", "desc": "loadTasks() tratează excepțiile și trece în starea Error cu mesaj."},
                {"id": "R3", "desc": "toggleTask(id: String) actualizează doar task-ul cu id-ul primit."},
            ],
            "depends_on": [],
            "constraints": ["UI_MODE=COMPOSE: fără XML, findViewById sau ViewBinding."],
        },
        checks=["class MainViewModel", "fun loadTasks", "fun toggleTask"],
    ),
    Task(
        name="C++ cu header (contor)",
        rel="counter.cpp",
        contract={
            "file_path": "counter.cpp",
            "purpose": "Implementează contorul thread-safe declarat în counter.h.",
            "exports": ["Counter::Counter()", "void Counter::increment()", "int Counter::value() const"],
            "requirements": [
                {"id": "R1", "desc": "Include counter.h și folosește std::mutex pentru increment()."},
                {"id": "R2", "desc": "value() const returnează valoarea curentă fără a o modifica."},
                {"id": "R3", "desc": "Nu redefinește clasa Counter; implementează doar metodele declarate."},
            ],
            "depends_on": ["counter.h"],
            "constraints": ["C++17, fără variabile globale mutabile."],
        },
        context={
            "counter.h": (
                "#pragma once\n#include <mutex>\n\n"
                "class Counter {\npublic:\n    Counter();\n    void increment();\n    int value() const;\n"
                "private:\n    int count_;\n    mutable std::mutex mutex_;\n};\n"
            )
        },
        checks=["Counter::increment", "Counter::value"],
    ),
    Task(
        name="Web mic (pagină Kanban)",
        rel="app.js",
        contract={
            "file_path": "app.js",
            "purpose": "Logica de task-uri pentru pagina Kanban din index.html.",
            "exports": ["function addTask(title)", "function moveTask(id, columnId)", "function renderTasks()"],
            "requirements": [
                {"id": "R1", "desc": "addTask(title) ignoră titlurile goale și salvează task-urile în localStorage."},
                {"id": "R2", "desc": "moveTask(id, columnId) mută task-ul doar dacă ambele id-uri există în DOM."},
                {"id": "R3", "desc": "renderTasks() folosește getElementById('todoList') și getElementById('doneList')."},
            ],
            "depends_on": ["index.html"],
            "constraints": ["Fără framework-uri externe; doar DOM API standard."],
        },
        context={
            "index.html": (
                "<!doctype html><html><body>"
                "<ul id=\"todoList\"></ul><ul id=\"doneList\"></ul>"
                "<script src=\"app.js\"></script></body></html>\n"
            )
        },
        checks=["function addTask", "function moveTask", "function renderTasks", "localStorage"],
    ),
]


def format_contract(contract: dict) -> str:
    lines = ["FILE CONTRACT (authoritative; implement exactly):", f"Path: {contract.get('file_path', '')}"]
    if contract.get("purpose"):
        lines.append(f"Purpose: {contract['purpose']}")
    if contract.get("exports"):
        lines.append("Exports (exact signatures/names):")
        lines.extend(f"  - {e}" for e in contract["exports"])
    if contract.get("requirements"):
        lines.append("Requirements (satisfy in order):")
        for r in contract["requirements"]:
            lines.append(f"  {r.get('id', 'R?')}: {r.get('desc', '')}")
    if contract.get("depends_on"):
        lines.append("Depends on: " + ", ".join(contract["depends_on"]))
    if contract.get("constraints"):
        lines.append("Constraints: " + "; ".join(contract["constraints"]))
    return "\n".join(lines)


def extract_code(text: str) -> str:
    text = text.replace("\r\n", "\n").strip("\n")
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.split("\n")[1:]
        while lines and lines[-1].strip() == "":
            lines.pop()
        if lines and lines[-1].strip().startswith("```"):
            lines.pop()
        return "\n".join(lines).strip() + "\n"
    blocks = re.findall(r"```[^\n]*\n(.*?)```", text, re.S)
    if blocks:
        return max(blocks, key=len).strip() + "\n"
    return text.strip() + "\n"


def apply_patches(original: str, raw: str) -> tuple[Optional[str], str]:
    pattern = re.compile(r"<<<<<<< SEARCH\n(.*?)\n=======\n(.*?)\n>>>>>>> REPLACE", re.S)
    patches = pattern.findall(raw.replace("\r\n", "\n"))
    if not patches:
        return None, "Nu au fost găsite blocuri SEARCH/REPLACE valide."
    updated = original
    for search, replace in patches:
        if not search.strip():
            return None, "Bloc SEARCH gol."
        if updated.count(search) != 1:
            return None, "Blocul SEARCH nu se potrivește unic cu fișierul."
        updated = updated.replace(search, replace, 1)
    return updated, ""


def check_task(task: Task, code: str) -> tuple[bool, list[str], int]:
    issues: list[str] = []
    syntax_errors = 0
    suffix = Path(task.rel).suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(code)
        except SyntaxError as exc:
            syntax_errors += 1
            issues.append(f"Eroare de sintaxă Python: {exc.msg} (linia {exc.lineno})")
        if re.search(r"(^|\n)\s*(input\s*\(|while\s+True\s*:)", code) and "if __name__" not in code:
            issues.append("Cod executabil la nivel de modul (input/buclă) fără protecție __main__.")
    if suffix in (".kt", ".cpp", ".js"):
        if code.count("{") != code.count("}"):
            syntax_errors += 1
            issues.append("Acoladele { } nu sunt echilibrate.")
    if suffix == ".js":
        if "getElementById" in code and "todoList" not in code and "doneList" not in code:
            issues.append("Lipsesc referințele DOM todoList/doneList din index.html.")
        if "localStorage" not in code:
            issues.append("R1 nesatisfăcută: lipsește persistarea în localStorage.")
    for token in task.checks:
        if token not in code:
            issues.append(f"Lipsește semnătura/simbolul obligatoriu: {token}")
    for bad in ("TODO", "NotImplementedError", "..."):
        if bad in code:
            issues.append(f"Cod incomplet: conține {bad}")
            break
    return (not issues), issues, syntax_errors


def ollama_generate(model: str, system: str, prompt: str, temperature: float, num_ctx: int, num_predict: int) -> str:
    payload = {
        "model": model,
        "stream": False,
        "keep_alive": "20m",
        "system": system,
        "prompt": prompt,
        "options": {
            "temperature": temperature,
            "num_ctx": num_ctx,
            "num_predict": num_predict,
            "num_thread": 6,
            "repeat_penalty": 1.1,
        },
    }
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=900) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("response") or "")


def unload_model(model: str) -> None:
    try:
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/generate",
            data=json.dumps({"model": model, "prompt": "", "keep_alive": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=60).read()
    except Exception:
        pass


def installed_models() -> list[str]:
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [str(m.get("name") or "") for m in data.get("models", [])]
    except Exception:
        return []


def run_task(model: str, task: Task) -> dict:
    started = time.perf_counter()
    attempts = 0
    syntax_errors_total = 0
    patch_success = 0
    rewrites = 0
    code = ""
    issues: list[str] = []
    ok = False
    contract_text = format_contract(task.contract)
    context_text = "\n\n".join(f"--- {name} ---\n```\n{content}\n```" for name, content in task.context.items())

    for attempt in range(1, MAX_ATTEMPTS + 1):
        attempts = attempt
        if attempt == 1 or not code.strip():
            rewrites += 1
            prompt = f"Implement `{task.rel}`.\n\n{contract_text}\n\nContext files:\n{context_text or '(none)'}\n\nReturn ONLY the complete file code."
            raw = ollama_generate(model, SYSTEM_FULL, prompt, temperature=0.1, num_ctx=8192, num_predict=4096)
            code = extract_code(raw)
        else:
            fixes = "\n".join(f"- {i}" for i in issues[:5])
            prompt = (
                f"Fix `{task.rel}`.\n\n{contract_text}\n\nFixes to apply:\n{fixes}\n\n"
                f"Context files:\n{context_text or '(none)'}\n\nCurrent file:\n```\n{code}\n```\n\n"
                "Return ONLY SEARCH/REPLACE blocks."
            )
            raw = ollama_generate(model, SYSTEM_PATCH, prompt, temperature=0.05, num_ctx=4096, num_predict=1200)
            patched, patch_error = apply_patches(code, raw)
            if patched is None:
                rewrites += 1
                prompt = (
                    f"Rewrite `{task.rel}` completely.\n\n{contract_text}\n\n"
                    f"Fixes to apply:\n{fixes}\nPatch failed: {patch_error}\n\n"
                    f"Context files:\n{context_text or '(none)'}\n\nReturn ONLY the complete file code."
                )
                raw = ollama_generate(model, SYSTEM_FULL, prompt, temperature=0.1, num_ctx=8192, num_predict=4096)
                code = extract_code(raw)
            else:
                patch_success += 1
                code = patched
        ok, issues, syntax_errors = check_task(task, code)
        syntax_errors_total += syntax_errors
        if ok:
            break

    elapsed = time.perf_counter() - started
    return {
        "task": task.name,
        "file": task.rel,
        "ok": ok,
        "attempts": attempts,
        "elapsed_seconds": round(elapsed, 1),
        "syntax_errors": syntax_errors_total,
        "patch_success": patch_success,
        "rewrites": rewrites,
        "issues": issues,
        "lines": len(code.splitlines()),
    }


def summarize(model_results: dict[str, list[dict]]) -> dict:
    summary: dict[str, dict] = {}
    for model, rows in model_results.items():
        passed = [r for r in rows if r["ok"]]
        summary[model] = {
            "passed": len(passed),
            "total": len(rows),
            "total_seconds": round(sum(r["elapsed_seconds"] for r in rows), 1),
            "avg_attempts_passed": round(sum(r["attempts"] for r in passed) / len(passed), 2) if passed else None,
            "syntax_errors": sum(r["syntax_errors"] for r in rows),
            "patch_success": sum(r["patch_success"] for r in rows),
            "rewrites": sum(r["rewrites"] for r in rows),
        }
    return summary


def recommendation(summary: dict[str, dict]) -> str:
    m7 = summary.get("qwen2.5-coder:7b", {})
    m14 = summary.get("qwen2.5-coder:14b", {})
    if not m7 or not m14:
        return "Recomandare: benchmark incomplet — rulează ambele modele pentru o concluzie validă."
    if m14["passed"] > m7["passed"]:
        return (
            f"Recomandare: păstrează qwen2.5-coder:14b ca model principal. "
            f"14B a trecut {m14['passed']}/{m14['total']} sarcini, 7B doar {m7['passed']}/{m7['total']}; "
            "corectitudinea bate viteza."
        )
    if m7["passed"] == m14["passed"] and m7["syntax_errors"] <= m14["syntax_errors"]:
        speedup = round(m14["total_seconds"] / max(1.0, m7["total_seconds"]), 2)
        return (
            f"Recomandare: mod hibrid. 7B a trecut aceleași {m7['passed']}/{m7['total']} sarcini "
            f"și a fost de ~{speedup}x mai rapid în total; folosește 7B doar pentru patch-uri mici și fișiere ≤60 de linii, "
            "14B pentru fișiere noi, schelete și orice încercare >= 2."
        )
    return (
        f"Recomandare: păstrează qwen2.5-coder:14b ca model principal. "
        f"Deși 7B a trecut {m7['passed']}/{m7['total']} sarcini, a produs mai multe erori "
        f"({m7['syntax_errors']} erori de sintaxă vs {m14['syntax_errors']} la 14B)."
    )


def main() -> int:
    print("AutoDev Studio — Benchmark offline 7B vs 14B")
    print(f"Ollama: {OLLAMA_URL}")
    installed = installed_models()
    if not installed:
        print("EROARE: nu pot contacta Ollama. Pornește Ollama și rulează din nou.")
        return 1
    print("Modele instalate:", ", ".join(installed))
    models = [m for m in MODELS if m in installed]
    missing = [m for m in MODELS if m not in installed]
    if missing:
        print("Modele lipsă (le sar):", ", ".join(missing))
        print("Instalează cu: " + " && ".join(f"ollama pull {m}" for m in missing))
    if not models:
        return 1

    results: dict[str, list[dict]] = {}
    for model in models:
        print(f"\n=== Model: {model} ===")
        rows: list[dict] = []
        for task in TASKS:
            print(f"- {task.name} ({task.rel}) …", flush=True)
            try:
                row = run_task(model, task)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                row = {
                    "task": task.name,
                    "file": task.rel,
                    "ok": False,
                    "attempts": 0,
                    "elapsed_seconds": 0,
                    "syntax_errors": 0,
                    "patch_success": 0,
                    "rewrites": 0,
                    "issues": [f"Eroare Ollama: {exc}"],
                    "lines": 0,
                }
            status = "OK" if row["ok"] else "PICAT"
            print(f"  {status} | încercări: {row['attempts']} | timp: {row['elapsed_seconds']}s | patch-uri: {row['patch_success']} | rescrieri: {row['rewrites']}")
            if row["issues"]:
                print("  Probleme:", "; ".join(row["issues"][:3]))
            rows.append(row)
        results[model] = rows
        unload_model(model)

    summary = summarize(results)
    rec = recommendation(summary)
    print("\n=== Rezumat ===")
    for model, data in summary.items():
        print(
            f"{model}: {data['passed']}/{data['total']} trecute | timp total {data['total_seconds']}s | "
            f"erori sintaxă {data['syntax_errors']} | patch-uri reușite {data['patch_success']} | rescrieri {data['rewrites']}"
        )
    print("\n" + rec)

    report = {
        "ollama_url": OLLAMA_URL,
        "models": results,
        "summary": summary,
        "recommendation_ro": rec,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nRaport salvat în: {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
