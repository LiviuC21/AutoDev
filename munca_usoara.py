"""munca_usoara.py — munca și mai ușoară pentru modelul local (PR #39).

Designul lui Liviu (2026-12-22): „Da, ii punem si astea, dar ii scri in
engleza, ca modelele sunt invatate pe engleza nu română."

Tot ce primește modelul din modulul ăsta e în ENGLEZĂ (exemple, schelet,
dicționar de nume, sarcini de reparație). Jurnalul pentru Liviu rămâne
în română — modulul întoarce fapte, jurnalul le spune românește.

Mecanismele, fiecare ia ceva de pe spatele muncitorului:
1. Exemplu confirmat de același tip de fișier (adaptor/manager/layout),
   din fișele confirmate (PR #38), niciodată din versiuni REFA.
2. Schelet preumplut determinist: pachet, importuri, declarația tipului
   — modelul scrie doar corpurile funcțiilor.
3. Erori traduse în sarcini simple, câte una, în engleză, cu linia
   exactă și reparația numită — nu zidul de erori.
4. Dicționarul de nume confirmat al proiectului + plasa care semnalează
   numele nou pentru același concept (track vs song).
5. Probă pe emulator după build reușit, cu degradare grațioasă: fără
   emulator, pasul se sare cu jurnal cinstit; nu blochează niciodată.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

EXAMPLE_BUDGET = 3500      # exemplul confirmat, plafonat
SKELETON_BUDGET = 2000
DICTIONARY_BUDGET = 900

# --------------------------------------------------------------------------- #
# 1. Exemplu confirmat de același tip
# --------------------------------------------------------------------------- #

_KIND_HINTS = (
    ("adapter", ("adapter",)),
    ("manager", ("manager", "service", "repository", "store")),
    ("layout", (".xml",)),
    ("model", ("model/", "data class", "dataclass")),
    ("activity", ("activity", "fragment", "screen")),
    ("player", ("player",)),
)


def file_kind(rel: str, code: str = "") -> str:
    """Tipul fișierului pentru potrivirea exemplului confirmat."""
    low = (rel or "").lower()
    if low.endswith(".xml"):
        return "layout"
    for kind, hints in _KIND_HINTS:
        if any(h in low for h in hints):
            return kind
    suffix = Path(low).suffix
    return suffix.lstrip(".") or "file"


def example_block(rel: str, candidates: list[dict],
                  budget: int = EXAMPLE_BUDGET) -> str:
    """UN exemplu confirmat de același tip, în engleză, plafonat.

    `candidates`: [{file, code, confirmed}] — doar confirmatul intră;
    versiunile REFA nu ajung niciodată exemplu (biblioteca nu-l învață
    greșit, PR #38).
    """
    kind = file_kind(rel)
    for cand in candidates or []:
        if not cand.get("confirmed"):
            continue
        if cand.get("file") == rel:
            continue
        if file_kind(cand.get("file", ""), cand.get("code", "")) != kind:
            continue
        code = (cand.get("code") or "").strip()
        if not code:
            continue
        if len(code) > budget:
            code = code[:budget] + "\n// ... (example clipped by the factory)"
        return (
            f"Confirmed example from this project ({cand['file']}, same "
            f"kind: {kind}). Here is a confirmed example from this "
            "project. Follow the same pattern — same structure, same "
            "naming style, same wiring style:\n"
            f"```\n{code}\n```\n")
    return ""


# --------------------------------------------------------------------------- #
# 2. Schelet preumplut
# --------------------------------------------------------------------------- #

def _package_from_path(rel: str) -> str:
    parts = Path(rel).parts
    for marker in ("java", "kotlin"):
        if marker in parts:
            idx = parts.index(marker)
            pkg = parts[idx + 1:-1]
            if pkg:
                return ".".join(pkg)
    return ""


def skeleton_for(rel: str, requirements: str = "",
                 neighbors: Optional[list[dict]] = None,
                 budget: int = SKELETON_BUDGET) -> str:
    """Schelet determinist pentru un fișier nou: pachet, importuri, tip.

    `neighbors`: [{name, package, kind}] — managerii singletoni intră ca
    proprietăți gata scrise, ca modelul să nu-i mai instanțieze greșit.
    Comentariile scheletului sunt în engleză (limba modelului).
    """
    suffix = Path(rel).suffix.lower()
    stem = Path(rel).stem
    neighbors = neighbors or []
    if suffix in (".kt", ".java"):
        lines: list[str] = []
        pkg = _package_from_path(rel)
        if pkg:
            lines.append(f"package {pkg}")
            lines.append("")
        imports = []
        for nb in neighbors:
            if nb.get("package") and nb.get("name") and nb["package"] != pkg:
                imports.append(f"import {nb['package']}.{nb['name']}")
        if "Activity" in stem:
            imports.append("import android.os.Bundle")
            imports.append("import androidx.appcompat.app.AppCompatActivity")
        lines.extend(sorted(set(imports)))
        if imports:
            lines.append("")
        if "Activity" in stem:
            lines.append(f"class {stem} : AppCompatActivity() {{")
            for nb in neighbors:
                if nb.get("kind") == "object" and nb.get("name"):
                    var = nb["name"][0].lower() + nb["name"][1:]
                    lines.append(f"    private val {var} = {nb['name']}")
            lines.append("")
            lines.append("    override fun onCreate(savedInstanceState: Bundle?) {")
            lines.append("        super.onCreate(savedInstanceState)")
            lines.append("        // TODO: wire the views and listeners here")
            lines.append("    }")
            lines.append("}")
        elif "Manager" in stem or "Service" in stem:
            lines.append(f"object {stem} {{")
            lines.append("    // TODO: implement the contract functions here")
            lines.append("}")
        else:
            lines.append(f"class {stem} {{")
            lines.append("    // TODO: implement the contract functions here")
            lines.append("}")
        body = "\n".join(lines)
    elif suffix == ".py":
        body = (f'"""{stem} — implement the contract functions here."""\n'
                "from __future__ import annotations\n")
    elif suffix in (".js", ".ts"):
        body = f"// {stem}: implement the contract functions here.\n"
    elif suffix == ".xml":
        body = ('<?xml version="1.0" encoding="utf-8"?>\n'
                '<LinearLayout xmlns:android="http://schemas.android.com/apk/res/android"\n'
                '    android:layout_width="match_parent"\n'
                '    android:layout_height="match_parent"\n'
                '    android:orientation="vertical">\n'
                "    <!-- TODO: add the required views with their exact ids -->\n"
                "</LinearLayout>\n")
    else:
        return ""
    if len(body) > budget:
        body = body[:budget]
    return (
        "Prefilled skeleton prepared by the factory (package, imports, "
        "type declaration are already correct — keep them, write only "
        "the function bodies):\n"
        f"```\n{body}\n```\n")


# --------------------------------------------------------------------------- #
# 3. Erori traduse în sarcini simple, una câte una
# --------------------------------------------------------------------------- #

_ERROR_PATTERNS = (
    (re.compile(r"Unresolved reference '(\w+)'"),
     "Line {line}: '{name}' does not exist here. Ask the librarian "
     "(NEED_FUNC) or use the real name from the compact map."),
    (re.compile(r"No value passed for parameter '(\w+)'"),
     "Line {line}: the call is missing the '{name}' argument. Pass it, "
     "exactly as the real signature requires."),
    (re.compile(r"No parameter with name '(\w+)'"),
     "Line {line}: the named parameter '{name}' does not exist in this "
     "library API. Use only the call from the library fact sheet."),
    (re.compile(r"Argument type mismatch: actual type is '([^']+)', but '([^']+)' was expected"),
     "Line {line}: wrong type — got '{name}', expected '{extra}'. "
     "Convert the value to the expected type."),
    (re.compile(r"Cannot infer type"),
     "Line {line}: the type cannot be inferred. Write the type explicitly."),
)


def simple_repair_tasks(errors: list[str]) -> list[str]:
    """Fiecare eroare devine O sarcină simplă în engleză, cu linia exactă."""
    tasks: list[str] = []
    for err in errors or []:
        text = str(err)
        line_match = re.search(r":(\d+):\d+", text) or re.search(r"line (\d+)", text, re.I)
        line = line_match.group(1) if line_match else "?"
        task = ""
        for pattern, template in _ERROR_PATTERNS:
            m = pattern.search(text)
            if m:
                task = template.format(
                    line=line, name=m.group(1),
                    extra=m.group(2) if m.lastindex and m.lastindex > 1 else "")
                break
        if not task:
            cleaned = re.sub(r"^e:\s*file://\S+:\d+:\d+\s*", "", text).strip()
            task = f"Line {line}: fix this compiler error: {cleaned[:220]}"
        if task not in tasks:
            tasks.append(task)
    return tasks


def repair_tasks_block(errors: list[str]) -> str:
    """Blocul de prompt: sarcinile una câte una, nu zidul de erori."""
    tasks = simple_repair_tasks(errors)
    if not tasks:
        return ""
    numbered = "\n".join(f"{i}. {t}" for i, t in enumerate(tasks, 1))
    return (
        "Repair tasks, one at a time, in simple English. Apply each "
        "named fix exactly; do not change anything else:\n"
        f"{numbered}\n")


# --------------------------------------------------------------------------- #
# 4. Dicționarul de nume al proiectului
# --------------------------------------------------------------------------- #

# Concepe cunoscute și sinonimele care NU trebuie să apară când conceptul
# confirmat există deja în proiect.
_SYNONYMS = {
    "song": ("track", "tune"),
    "playlist": ("queue", "playqueue"),
    "library": ("collection", "catalog"),
    "download": ("fetchfile", "grabfile"),
}


def name_dictionary(cards: list[dict]) -> list[str]:
    """Numele confirmate ale proiectului, din fișele confirmate."""
    names: list[str] = []
    for card in cards or []:
        if card.get("status") not in ("confirmată", "confirmed"):
            continue
        for word in re.findall(r"[a-z]+", re.sub(
                r"(?<=[a-z])(?=[A-Z])", " ", card.get("name", "")).lower()):
            if len(word) >= 3 and word not in names:
                names.append(word)
    return names[:40]


def dictionary_block(names: list[str], budget: int = DICTIONARY_BUDGET) -> str:
    if not names:
        return ""
    text = ("Project name dictionary — use exactly these names for "
            "these concepts, do not invent synonyms: "
            + ", ".join(names) + ".\n")
    return text[:budget]


def name_problems(code: str, names: list[str]) -> list[str]:
    """Numele nou pentru un concept confirmat = sarcină de redenumire."""
    problems: list[str] = []
    known = {n.lower() for n in names or []}
    for concept, synonyms in _SYNONYMS.items():
        if concept not in known:
            continue
        for syn in synonyms:
            if re.search(rf"\b{syn}\b", code or "", re.I):
                problems.append(
                    f"[name-dictionary] '{syn}' renames the confirmed "
                    f"concept '{concept}'. Rename it to '{concept}' "
                    "everywhere in this file.")
    return problems


# --------------------------------------------------------------------------- #
# 5. Probă pe emulator (degradare grațioasă)
# --------------------------------------------------------------------------- #

def emulator_serial(adb: str = "adb") -> Optional[str]:
    """Serialul emulatorului pornit, sau None (pasul se sare cinstit)."""
    if not shutil.which(adb):
        return None
    try:
        out = subprocess.run([adb, "devices"], capture_output=True,
                             text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (out.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("emulator-") \
                and parts[1] == "device":
            return parts[0]
    return None


def emulator_smoke(project_dir: str, package: str,
                   adb: str = "adb") -> tuple[str, str]:
    """Instalează APK-ul pe emulator, pornește aplicația, caută crash.

    Întoarce (stare, mesaj): "sar" fără emulator/APK, "ok" la pornire
    curată, "crash" cu extrasul logcat tradus simplu. Nu aruncă niciodată
    și nu blochează fluxul — proba e ajutor, nu poartă.
    """
    serial = emulator_serial(adb)
    if not serial:
        return "sar", "Niciun emulator pornit — proba pe emulator se sare."
    apk = (Path(project_dir) / "app" / "build" / "outputs" / "apk"
           / "debug" / "app-debug.apk")
    if not apk.is_file():
        return "sar", "APK-ul debug nu există — proba pe emulator se sare."
    try:
        inst = subprocess.run(
            [adb, "-s", serial, "install", "-r", str(apk)],
            capture_output=True, text=True, timeout=120)
        if inst.returncode != 0:
            return "crash", ("Instalarea pe emulator a eșuat: "
                             + (inst.stderr or inst.stdout or "")[:300])
        subprocess.run([adb, "-s", serial, "logcat", "-c"],
                       capture_output=True, timeout=15)
        subprocess.run(
            [adb, "-s", serial, "shell", "monkey", "-p", package,
             "-c", "android.intent.category.LAUNCHER", "1"],
            capture_output=True, text=True, timeout=60)
        log = subprocess.run(
            [adb, "-s", serial, "logcat", "-d", "-t", "300"],
            capture_output=True, text=True, timeout=30)
        text = log.stdout or ""
        crash_lines = [ln for ln in text.splitlines()
                       if "FATAL EXCEPTION" in ln or "AndroidRuntime" in ln]
        if crash_lines:
            excerpt = "\n".join(crash_lines[:12])
            return "crash", ("Aplicația a crăpat la deschidere pe emulator. "
                             "Repair task: fix the startup crash below.\n"
                             + excerpt[:1200])
        return "ok", f"Aplicația a pornit curat pe emulator ({serial})."
    except (OSError, subprocess.SubprocessError) as exc:
        return "sar", f"Proba pe emulator nu a putut rula ({exc}) — se sare."


# --------------------------------------------------------------------------- #
# Blocul de ajutor ușor pentru prompt (engleză, plafonat)
# --------------------------------------------------------------------------- #

def easy_help_block(rel: str, requirements: str = "",
                    previous_code: Optional[str] = None,
                    candidates: Optional[list[dict]] = None,
                    neighbors: Optional[list[dict]] = None,
                    dictionary_names: Optional[list[str]] = None) -> str:
    """Exemplu + schelet (doar fișier nou) + dicționar, în engleză."""
    parts: list[str] = []
    example = example_block(rel, candidates or [])
    if example:
        parts.append(example)
    if not previous_code:
        skeleton = skeleton_for(rel, requirements, neighbors)
        if skeleton:
            parts.append(skeleton)
    dictionary = dictionary_block(dictionary_names or [])
    if dictionary:
        parts.append(dictionary)
    return "\n".join(parts)
