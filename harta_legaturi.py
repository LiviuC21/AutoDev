#!/usr/bin/env python3
"""Harta de legături funcție↔funcție (PR #65, designul lui Liviu).

«Construieste legatura dintre functii sa o faca aplicatia in sine, adica
fabrica» (Liviu, 2026-12-26). Fabrica citește fiecare fișier al convenției
mecanic — fără să ghicească — face fișă per funcție (semnătură, ce primește,
ce întoarce, pe cine cheamă, cine o cheamă, chei payload citite, chei de
return scrise) și construiește harta legăturilor funcție↔funcție,
fișier↔fișier, plus elementele ui.json (butoane→acțiuni, liste, câmpuri,
statusuri). Harta se salvează în .autodev/harta-legaturi.json + rezumat
text lizibil, actualizată la fiecare verificare.

Verificarea hărții e deterministă: funcție nelegată de nimeni, apel spre
funcție inexistentă, buton fără funcție, funcție fără buton, cheie citită
netrimisă, return spre element inexistent, funcție care nu face ce spune
eticheta butonului (semnal pentru Gemini). Legăturile evidente le fac
legările deterministe existente (chei/acțiuni, PR #54-#64) înaintea hărții;
legăturile neclare devin semnale în verificarea completă Gemini (PR #63),
unde harta ajunge întreagă, ca pașii R să fie judecați cu legăturile în față.

Python e citit cu AST (exact); celelalte limbaje ale fabricii primesc fișe
conservatoare pe regex (nume + apeluri), aceeași structură de hartă.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

MAP_JSON_NAME = "harta-legaturi.json"
MAP_TEXT_NAME = "harta-legaturi.txt"

# Chei trimise mereu de șablonul Android în payload (PR #62), chiar fără
# element cu id-ul ăsta în ui.json.
CANONICAL_PAYLOAD_KEYS = {
    "selected_id", "selected_item", "selected_text", "selected_index",
    "selected_list",
}
_ENTRY_NAMES = {"main", "on_start", "on_key", "widget_text"}
_LABEL_HINTS = (
    # (cuvinte în etichetă, indicii că funcția chiar face lucrul)
    (("search", "caut", "căut"), ("search", "query", "set_list")),
    (("download", "descarc"), ("download",)),
    (("play", "red"), ("play", "pause", "toggle")),
    (("delete", "șterg", "sterg", "remove"), ("delete", "remove")),
    (("save", "salv"), ("save", "store", "write")),
)


def _py_cards(rel: str, text: str) -> list[dict]:
    """Fișe exacte per funcție/metodă Python, din AST."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    cards: list[dict] = []

    def signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        args = []
        for a in node.args.args:
            ann = f": {ast.unparse(a.annotation)}" if a.annotation else ""
            args.append(a.arg + ann)
        ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        return f"{node.name}({', '.join(args)}){ret}"

    def visit(node: ast.AST, owner: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, child.name)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                calls: list[str] = []
                payload_keys: list[str] = []
                return_keys: list[str] = []
                # Variabilele payload reale: parametrul + ce se încarcă
                # din el cu json.loads — doar cheile citite de pe ele sunt
                # chei de ecran; entry.get("title") e dicționar intern.
                payload_vars = {a.arg for a in child.args.args
                                if a.arg in ("payload", "data")}
                for sub in ast.walk(child):
                    if isinstance(sub, ast.Assign) and any(
                            isinstance(n, ast.Call) and
                            isinstance(n.func, ast.Attribute) and
                            n.func.attr == "loads"
                            for n in ast.walk(sub.value)):
                        for tgt in sub.targets:
                            if isinstance(tgt, ast.Name):
                                payload_vars.add(tgt.id)
                for sub in ast.walk(child):
                    if isinstance(sub, ast.Call):
                        func = sub.func
                        if isinstance(func, ast.Attribute):
                            base = func.value
                            if isinstance(base, ast.Name):
                                calls.append(f"{base.id}.{func.attr}")
                            elif isinstance(base, ast.Attribute):
                                calls.append(f"{base.attr}.{func.attr}")
                            else:
                                calls.append(func.attr)
                            # data.get("cheie") doar pe variabila payload
                            if func.attr == "get" and sub.args and \
                                    isinstance(base, ast.Name) and \
                                    base.id in payload_vars and \
                                    isinstance(sub.args[0], ast.Constant) \
                                    and isinstance(sub.args[0].value, str):
                                payload_keys.append(sub.args[0].value)
                        elif isinstance(func, ast.Name):
                            calls.append(func.id)
                    elif isinstance(sub, ast.Subscript) and \
                            isinstance(sub.value, ast.Name) and \
                            sub.value.id in payload_vars and \
                            isinstance(sub.slice, ast.Constant) and \
                            isinstance(sub.slice.value, str):
                        payload_keys.append(sub.slice.value)
                    elif isinstance(sub, ast.keyword) and \
                            sub.arg in ("set_text", "set_list",
                                        "set_progress") and \
                            isinstance(sub.value, ast.Dict):
                        # _to_json(..., set_list={"results": items})
                        for k2 in sub.value.keys:
                            if isinstance(k2, ast.Constant) and \
                                    isinstance(k2.value, str):
                                return_keys.append(f"{sub.arg}:{k2.value}")
                    elif isinstance(sub, ast.Dict):
                        for key, value in zip(sub.keys, sub.values):
                            if isinstance(key, ast.Constant) and \
                                    key.value in ("set_text", "set_list",
                                                  "set_progress") and \
                                    isinstance(value, ast.Dict):
                                for k2 in value.keys:
                                    if isinstance(k2, ast.Constant) and \
                                            isinstance(k2.value, str):
                                        return_keys.append(
                                            f"{key.value}:{k2.value}")
                cards.append({
                    "file": rel,
                    "name": child.name,
                    "owner": owner,
                    "qualname": f"{owner}.{child.name}" if owner
                                 else child.name,
                    "signature": signature(child),
                    "params": [a.arg for a in child.args.args],
                    "returns": ast.unparse(child.returns)
                               if child.returns else "",
                    "calls": sorted(set(calls)),
                    "called_by": [],
                    "payload_keys": sorted(set(payload_keys)),
                    "return_keys": sorted(set(return_keys)),
                    "line": child.lineno,
                })
                visit(child, owner)
            else:
                visit(child, owner)

    visit(tree)
    return cards


_FUNC_RE = re.compile(
    r"(?:fun|func|function|void|int|long|double|float|boolean|bool|"
    r"String|string|auto|public|private|protected|static|override|suspend|"
    r"async|export|const|let|var)\s+(?:[\w<>\[\], ]+\s+)?(\w+)\s*\(")
_CALL_RE = re.compile(r"\b(\w+)(?:\.(\w+))?\s*\(")
_KEYWORDS = {"if", "for", "while", "when", "switch", "catch", "return",
             "sizeof", "new", "super", "this", "println", "print", "log"}


def _regex_cards(rel: str, text: str) -> list[dict]:
    """Fișe conservatoare pentru limbajele non-Python ale fabricii."""
    cards: list[dict] = []
    seen: set[str] = set()
    for m in _FUNC_RE.finditer(text or ""):
        name = m.group(1)
        if name in _KEYWORDS or name in seen:
            continue
        seen.add(name)
        cards.append({
            "file": rel, "name": name, "owner": "", "qualname": name,
            "signature": f"{name}(...)", "params": [], "returns": "",
            "calls": [], "called_by": [], "payload_keys": [],
            "return_keys": [], "line": text[:m.start()].count("\n") + 1,
        })
    # Apelurile se atribuie fișierului întreg (conservator): fiecare fișă
    # primește apelurile din fișier, rezolvate mai târziu între module.
    file_calls = sorted({
        (f"{a}.{b}" if b else a)
        for a, b in _CALL_RE.findall(text or "")
        if a not in _KEYWORDS and a not in seen
    })
    for card in cards:
        card["calls"] = list(file_calls)
    return cards


def _ui_elements(ui_text: str) -> list[dict]:
    try:
        data = json.loads(ui_text or "{}")
    except (ValueError, TypeError):
        return []
    elements = data.get("elements") if isinstance(data, dict) else None
    out = []
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        out.append({
            "id": str(el.get("id") or ""),
            "type": str(el.get("type") or ""),
            "label": str(el.get("label") or el.get("text") or ""),
            "action": str(el.get("action") or ""),
        })
    return out


def build_link_map(sources: dict[str, str],
                   ui_text: str = "") -> dict:
    """Harta legăturilor din sursele convenției {rel: text}.

    Întoarce {functions, elements, edges, findings, summary}. Nu modifică
    nimic: legările deterministe existente rulează înainte, harta le arată
    rezultatul și numește legăturile rupte/neclare rămase."""
    cards: list[dict] = []
    for rel in sorted(sources):
        suffix = Path(rel).suffix.lower()
        if suffix == ".py":
            cards.extend(_py_cards(rel, sources[rel]))
        elif suffix in (".kt", ".java", ".js", ".ts", ".cpp", ".cc",
                        ".cxx", ".c", ".h", ".hpp"):
            cards.extend(_regex_cards(rel, sources[rel]))

    # Modulele proiectului: stem -> fișier; funcții/metode definite per modul.
    modules: dict[str, str] = {}
    defined: dict[str, set[str]] = {}
    for card in cards:
        stem = Path(card["file"]).stem
        modules.setdefault(stem, card["file"])
        defined.setdefault(stem, set()).add(card["name"])
        if card["owner"]:
            defined[stem].add(card["owner"])
    by_name: dict[str, list[dict]] = {}
    for card in cards:
        by_name.setdefault(card["name"], []).append(card)

    edges: list[dict] = []
    findings: list[dict] = []

    # Muchii apelant -> apelat, rezolvate între module; apeluri inventate.
    for card in cards:
        caller_stem = Path(card["file"]).stem
        for call in card["calls"]:
            if "." in call:
                base, _, attr = call.partition(".")
                if base in modules and base != caller_stem:
                    if attr in defined.get(base, set()):
                        edges.append({
                            "kind": "call",
                            "from": f"{card['file']}:{card['qualname']}",
                            "to": f"{modules[base]}:{attr}",
                        })
                        for target in by_name.get(attr, []):
                            if Path(target["file"]).stem == base:
                                target["called_by"].append(
                                    f"{card['file']}:{card['qualname']}")
                    elif attr not in ("get",):
                        findings.append({
                            "kind": "invented_call",
                            "file": card["file"],
                            "function": card["qualname"],
                            "detail": f"{card['qualname']}() cheamă "
                                      f"{base}.{attr}(), care nu există "
                                      f"în {modules[base]}",
                        })
                elif base in defined.get(caller_stem, set()):
                    # Clasă din același modul: metodă verificată pe fișe.
                    methods = {c["name"] for c in cards
                               if c["owner"] == base}
                    if methods and attr not in methods:
                        findings.append({
                            "kind": "invented_call",
                            "file": card["file"],
                            "function": card["qualname"],
                            "detail": f"{card['qualname']}() cheamă "
                                      f"{base}.{attr}(), metodă "
                                      "inexistentă pe clasă",
                        })
                    else:
                        edges.append({
                            "kind": "call",
                            "from": f"{card['file']}:{card['qualname']}",
                            "to": f"{card['file']}:{base}.{attr}",
                        })
            else:
                for target in by_name.get(call, []):
                    if target is card:
                        continue
                    edges.append({
                        "kind": "call",
                        "from": f"{card['file']}:{card['qualname']}",
                        "to": f"{target['file']}:{target['qualname']}",
                    })
                    target["called_by"].append(
                        f"{card['file']}:{card['qualname']}")

    # Elementele ecranului: butoane->acțiuni, chei trimise, returnuri.
    elements = _ui_elements(ui_text)
    element_ids = {el["id"] for el in elements if el["id"]}
    sent_keys = element_ids | CANONICAL_PAYLOAD_KEYS
    actions_on_screen: set[str] = set()
    for el in elements:
        if not el["action"]:
            continue
        actions_on_screen.add(el["action"])
        if el["action"] in by_name:
            edges.append({
                "kind": "button",
                "from": f"ui.json:{el['id'] or el['label']}",
                "to": f"{by_name[el['action']][0]['file']}:"
                      f"{el['action']}",
            })
            for target in by_name[el["action"]]:
                target["called_by"].append(
                    f"ui.json:{el['id'] or el['label']}")
            # Eticheta promite, funcția trebuie să facă (semnal Gemini).
            label_low = el["label"].lower()
            for words, hints in _LABEL_HINTS:
                if any(w in label_low for w in words):
                    body_hint = " ".join(
                        by_name[el["action"]][0]["calls"]
                        + by_name[el["action"]][0]["return_keys"]).lower()
                    if not any(h in body_hint for h in hints) and \
                            el["action"].split("_")[-1] not in body_hint:
                        findings.append({
                            "kind": "label_mismatch",
                            "file": by_name[el["action"]][0]["file"],
                            "function": el["action"],
                            "detail": f"Butonul «{el['label']}» cheamă "
                                      f"{el['action']}(), dar funcția nu "
                                      "arată că face ce spune eticheta",
                        })
                    break
        else:
            findings.append({
                "kind": "button_without_function",
                "file": "ui.json",
                "function": el["action"],
                "detail": f"Butonul «{el['label'] or el['id']}» numește "
                          f"acțiunea {el['action']}, fără funcție "
                          "corespunzătoare",
            })

    for card in cards:
        # Funcție-acțiune fără buton pe ecran.
        if card["name"].startswith("action_") and elements and \
                card["name"] not in actions_on_screen:
            findings.append({
                "kind": "action_without_button",
                "file": card["file"],
                "function": card["qualname"],
                "detail": f"{card['name']}() există, dar niciun buton "
                          "de pe ecran nu o cheamă",
            })
        # Chei payload citite dar netrimise de ecran/șablon.
        if elements:
            for key in card["payload_keys"]:
                if key not in sent_keys:
                    findings.append({
                        "kind": "payload_key_unsent",
                        "file": card["file"],
                        "function": card["qualname"],
                        "detail": f"{card['qualname']}() citește cheia "
                                  f"«{key}», pe care ecranul nu o trimite",
                    })
            # Returnuri spre elemente inexistente.
            for rk in card["return_keys"]:
                kind, _, el_id = rk.partition(":")
                if el_id not in element_ids:
                    findings.append({
                        "kind": "return_element_missing",
                        "file": card["file"],
                        "function": card["qualname"],
                        "detail": f"{card['qualname']}() scrie {kind} spre "
                                  f"«{el_id}», element inexistent în "
                                  "ui.json",
                    })
        # Funcție nelegată de nimeni: nici apel, nici buton, nici intrare.
        if not card["called_by"] and not card["owner"] and \
                not card["name"].startswith(("action_", "_", "test_")) and \
                card["name"] not in _ENTRY_NAMES:
            findings.append({
                "kind": "orphan_function",
                "file": card["file"],
                "function": card["qualname"],
                "detail": f"{card['qualname']}() din {card['file']} nu e "
                          "chemată de nimeni: nici funcție, nici buton",
            })

    for card in cards:
        card["called_by"] = sorted(set(card["called_by"]))
    # Deduplicare constatări, ordine stabilă.
    seen_f: set[tuple] = set()
    unique_findings = []
    for f in findings:
        key = (f["kind"], f["file"], f["function"], f["detail"])
        if key not in seen_f:
            seen_f.add(key)
            unique_findings.append(f)

    return {
        "functions": cards,
        "elements": elements,
        "edges": edges,
        "findings": unique_findings,
        "summary": {
            "functions": len(cards),
            "elements": len(elements),
            "edges": len(edges),
            "findings": len(unique_findings),
        },
    }


def render_link_map_text(link_map: dict) -> str:
    """Rezumat lizibil al hărții, în română, pentru Liviu și pentru Gemini."""
    s = link_map["summary"]
    lines = [
        "Harta de legături funcție↔funcție (fabrica, PR #65)",
        f"Funcții: {s['functions']} · Elemente ecran: {s['elements']} · "
        f"Legături: {s['edges']} · Legături rupte/neclare: {s['findings']}",
        "",
        "Funcții și legăturile lor:",
    ]
    for card in link_map["functions"]:
        lines.append(f"- {card['file']}: {card['signature']}")
        if card["calls"]:
            lines.append(f"    cheamă: {', '.join(card['calls'][:12])}")
        if card["called_by"]:
            lines.append(
                f"    chemată de: {', '.join(card['called_by'][:8])}")
        if card["payload_keys"]:
            lines.append(
                f"    citește din payload: {', '.join(card['payload_keys'])}")
        if card["return_keys"]:
            lines.append(
                f"    scrie spre ecran: {', '.join(card['return_keys'])}")
    if link_map["elements"]:
        lines += ["", "Elemente ecran (ui.json):"]
        for el in link_map["elements"]:
            act = f" → {el['action']}" if el["action"] else ""
            lines.append(f"- {el['type']} {el['id']} "
                         f"«{el['label']}»{act}")
    if link_map["findings"]:
        lines += ["", "Legături rupte/neclare (de judecat ca pași R):"]
        for i, f in enumerate(link_map["findings"], 1):
            lines.append(f"R{i}: [{f['kind']}] {f['detail']}")
    else:
        lines += ["", "Nicio legătură ruptă găsită de hartă."]
    return "\n".join(lines) + "\n"


def save_link_map(project_dir: str | Path, sources: dict[str, str],
                  ui_text: str = "") -> tuple[dict, list[str]]:
    """Construiește harta, o salvează în .autodev/, întoarce (harta, jurnal)."""
    link_map = build_link_map(sources, ui_text)
    journal: list[str] = []
    try:
        folder = Path(project_dir) / ".autodev"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / MAP_JSON_NAME).write_text(
            json.dumps(link_map, ensure_ascii=False, indent=1),
            encoding="utf-8")
        (folder / MAP_TEXT_NAME).write_text(
            render_link_map_text(link_map), encoding="utf-8")
    except OSError:
        pass
    s = link_map["summary"]
    journal.append(
        f"🗺 Hartă de legături: {s['functions']} funcții, "
        f"{s['edges']} legături, {s['findings']} legături rupte/neclare "
        f"— salvată în .autodev/{MAP_TEXT_NAME}.")
    for f in link_map["findings"][:10]:
        journal.append(f"⚠ Hartă: {f['detail']}.")
    if s["findings"] > 10:
        journal.append(
            f"⚠ Hartă: încă {s['findings'] - 10} legături rupte/neclare "
            "în fișierul hărții.")
    return link_map, journal


def link_map_signals(project_dir: str | Path) -> str:
    """Textul hărții pentru pachetul de verificare completă Gemini.

    Citește harta salvată la verificarea curentă; gol dacă nu există încă."""
    try:
        text = (Path(project_dir) / ".autodev" / MAP_TEXT_NAME).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return ("Harta de legături funcție↔funcție construită de fabrică "
            "(fapt mecanic, nu părere):\n" + text.strip())
