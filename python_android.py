"""python_android.py — robotul de împachetare Python -> APK (PR #48).

Designul lui Liviu (2026-12-25): muncitorul local nu mai scrie Android/Kotlin.
El scrie doar Python + o descriere simplă a ecranului, iar fabrica împachetează
determinist, ca un robot, într-un APK prin Chaquopy (motor Python adevărat în
aplicație). Interfața e descrisă în ui.json (listă de elemente), iar un șablon
Android fix, scris o dată aici și verificat, o desenează pe telefon.

Convenția proiectului (fișiere în rădăcina proiectului):
- main.py          punctul de intrare; funcțiile de acțiune ale butoanelor
- ui.json          descrierea ecranului: {"title": ..., "elements": [...]}
- app.json         {"name", "package", "version_name", "version_code"}
- requirements.txt opțional, biblioteci Python (pip, prin Chaquopy)
- alte fișiere .py module ajutătoare, copiate ca atare

O acțiune din ui.json numește o funcție din main.py. Funcția primește un șir
JSON cu valorile câmpurilor de pe ecran și întoarce un șir JSON cu ce trebuie
schimbat pe ecran: {"set_text": {"id": "text"}, "set_list": {"id": ["a"]},
"toast": "mesaj"}. Niciun Kotlin, niciun XML de layout scris de model.

Designul și tipul aplicației (cererea lui Liviu, 2026-12-25): la pornire
fabrica îl întreabă ce tip vrea — normală pe tot ecranul, bulă plutitoare
mutabilă, tastatură sau widget — și ce design din cinci teme fixe, cu poze
de previzualizare. Alegerea lui se salvează în .autodev/python-android-
choice.json și bate ce scrie modelul în app.json/ui.json; fără alegere,
tipul implicit e «normal», tema implicită «luminos». Tema e un singur cuvânt
în ui.json ("theme"), tipul un singur cuvânt în app.json ("app_type").

Bula generică mutabilă NU folosește API-ul oficial Bubbles: acela e doar
pentru conversații (notificare MessagingStyle + sharing shortcut, Android
11+). Varianta corectă pentru orice aplicație e overlay-ul cu permisiunea
specială SYSTEM_ALERT_WINDOW, acordată de utilizator din Setări
(Settings.canDrawOverlays / ACTION_MANAGE_OVERLAY_PERMISSION), fereastră
TYPE_APPLICATION_OVERLAY (API 26+) dintr-un foreground service specialUse
(Android 14 cere tipul + permisiunea FOREGROUND_SERVICE_SPECIAL_USE).
Tastatura e un InputMethodService declarat cu BIND_INPUT_METHOD +
android.view.InputMethod + meta-data android.view.im (@xml/method).
Widgetul e un AppWidgetProvider declarat ca receiver cu
APPWIDGET_UPDATE + meta-data android.appwidget.provider. Toate verificate
în documentația oficială Android (2026-12-25).

Coordonate verificate în sursa oficială Chaquopy 16.0 (2026-12-25):
plugin com.chaquo.python 16.0.0 din mavenCentral, AGP între 7.0.x și 8.8.x,
minSdk cel puțin 24, Python 3.11 disponibil, pip install("-r", ...),
PyApplication în manifest, surse Python în src/main/python.
AGP 8.5.2 + Gradle 8.7 + JDK 17 + compileSdk 34 (notele oficiale AGP 8.5).
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

Emit = Callable[[str], None]

# Alegerea «Android» din selector = drumul nou Python -> APK (decizia lui
# Liviu, 2026-12-25). «Python-Android» rămâne alias acceptat pentru
# checkpointurile/setările vechi, ca nimic să nu se rupă tăcut.
PROJECT_TYPE = "Android"
LEGACY_ALIAS = "Python-Android"
REQUIRED_FILES = ("main.py", "ui.json", "app.json")
ELEMENT_TYPES = ("title", "text", "input", "button", "list", "checkbox",
                 "progress", "spacer")
CHAQUOPY_VERSION = "16.0.0"
AGP_VERSION = "8.5.2"
GRADLE_VERSION = "8.7"
PYTHON_VERSION = "3.11"
COMPILE_SDK = 34
MIN_SDK = 24
TARGET_SDK = 34
GENERATED_REL = ".autodev/python-android"
CHOICE_REL = ".autodev/python-android-choice.json"

# Cele cinci designuri fixe (alegerea lui Liviu la pornire, cu poze).
# Culorile/colțurile/spațierea le aplică șablonul; muncitorul scrie un cuvânt.
THEMES: dict[str, dict] = {
    "luminos": {
        "label": "Luminos curat",
        "description": "Alb și albastru, simplu și clar, ca aplicațiile de zi cu zi.",
        "background": "#F7F9FC", "surface": "#FFFFFF", "text": "#17202B",
        "muted": "#5B6B7C", "accent": "#1E6FDB", "on_accent": "#FFFFFF",
        "border": "#D7E0EA", "corner_dp": 10, "padding_dp": 16,
        "spacing_dp": 6, "title_sp": 24, "text_sp": 16, "button_sp": 16,
        "font": "sans",
    },
    "intunecat": {
        "label": "Întunecat",
        "description": "Fundal închis, text deschis, accent turcoaz — odihnitor seara.",
        "background": "#12161C", "surface": "#1D242E", "text": "#EDF2F7",
        "muted": "#9FB0C1", "accent": "#2DD4BF", "on_accent": "#06231E",
        "border": "#33404F", "corner_dp": 12, "padding_dp": 16,
        "spacing_dp": 6, "title_sp": 24, "text_sp": 16, "button_sp": 16,
        "font": "sans",
    },
    "colorat": {
        "label": "Colorat jucăuș",
        "description": "Culori vii și colțuri foarte rotunde, vesel și prietenos.",
        "background": "#FFF6E9", "surface": "#FFFFFF", "text": "#33241A",
        "muted": "#8A6D5C", "accent": "#F0512E", "on_accent": "#FFFFFF",
        "border": "#FFD9B8", "corner_dp": 22, "padding_dp": 18,
        "spacing_dp": 9, "title_sp": 26, "text_sp": 17, "button_sp": 17,
        "font": "sans-serif-medium",
    },
    "elegant": {
        "label": "Elegant minimal",
        "description": "Mult spațiu, linii fine, gri cald și auriu discret.",
        "background": "#FAF8F5", "surface": "#FFFFFF", "text": "#26221E",
        "muted": "#8C8378", "accent": "#9A7B2D", "on_accent": "#FFFFFF",
        "border": "#E7DFD3", "corner_dp": 4, "padding_dp": 22,
        "spacing_dp": 10, "title_sp": 25, "text_sp": 16, "button_sp": 15,
        "font": "serif",
    },
    "cald": {
        "label": "Cald natural",
        "description": "Crem, verde frunză și maro pământ — liniștit și natural.",
        "background": "#F6F1E7", "surface": "#FFFDF8", "text": "#2E2A20",
        "muted": "#7A7260", "accent": "#4C7A45", "on_accent": "#FFFFFF",
        "border": "#DED3BC", "corner_dp": 14, "padding_dp": 18,
        "spacing_dp": 8, "title_sp": 24, "text_sp": 16, "button_sp": 16,
        "font": "sans-serif-light",
    },
}
DEFAULT_THEME = "luminos"

# Tipurile de aplicație Android (întrebarea de la pornire, pe limba lui Liviu).
APP_TYPES: dict[str, dict] = {
    "normal": {
        "label": "Normală, pe tot ecranul",
        "description": "Aplicație obișnuită: o deschizi și ocupă tot ecranul.",
        "permission": "Nu cere permisiuni speciale.",
    },
    "bula": {
        "label": "Bulă plutitoare",
        "description": "O bulă mică pe care o muți pe ecran peste alte aplicații; "
                       "apeși pe ea și se deschide aplicația în miniatură.",
        "permission": "Cere permisiunea specială «Afișare peste alte aplicații», "
                      "acordată de tine din Setările telefonului la prima pornire.",
    },
    "tastatura": {
        "label": "Tastatură",
        "description": "Aplicația devine tastatura telefonului; logica Python "
                       "poate schimba ce se scrie la fiecare tastă.",
        "permission": "Se activează din Setări → Tastatură, ca orice tastatură nouă.",
    },
    "widget": {
        "label": "Widget pe ecranul principal",
        "description": "Cartonaș viu pe ecranul principal; apeși pe el și se "
                       "deschide aplicația întreagă.",
        "permission": "Îl adaugi tu pe ecranul principal, cu apăsare lungă → Widgeturi.",
    },
}
DEFAULT_APP_TYPE = "normal"

_PACKAGE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ACTION_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def is_python_android(project_type: str) -> bool:
    """True pentru alegerea «Android» (drumul nou Python -> APK) și pentru
    aliasul vechi «Python-Android» din checkpointuri. Ruta veche Kotlin e
    doar «Android (Kotlin vechi)», explicită, și nu trece pe aici."""
    return (project_type or "").strip().lower() in (
        PROJECT_TYPE.lower(), LEGACY_ALIAS.lower())


def normalize_theme(value: object) -> str:
    theme = str(value or "").strip().lower()
    return theme if theme in THEMES else DEFAULT_THEME


def normalize_app_type(value: object) -> str:
    app_type = str(value or "").strip().lower()
    return app_type if app_type in APP_TYPES else DEFAULT_APP_TYPE


def theme_values(theme: str) -> dict:
    """Valorile temei pentru șablon (fără etichetele pentru om)."""
    data = THEMES[normalize_theme(theme)]
    return {k: v for k, v in data.items() if k not in ("label", "description")}


def save_choice(project_dir: str | Path, app_type: str, theme: str) -> Path:
    """Salvează alegerea explicită a lui Liviu (tip + design).

    Alegerea lui bate ce scrie modelul în app.json/ui.json: robotul o citește
    la validare și la împachetare, inclusiv la Continuă după repornire.
    """
    path = Path(project_dir) / CHOICE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"app_type": normalize_app_type(app_type),
         "theme": normalize_theme(theme)}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    return path


def load_choice(project_dir: str | Path) -> dict:
    """Alegerea salvată a lui Liviu; {} dacă nu a ales (merg implicitele)."""
    path = Path(project_dir) / CHOICE_REL
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    choice: dict = {}
    if str(data.get("app_type") or "").strip().lower() in APP_TYPES:
        choice["app_type"] = str(data["app_type"]).strip().lower()
    if str(data.get("theme") or "").strip().lower() in THEMES:
        choice["theme"] = str(data["theme"]).strip().lower()
    return choice


def choice_prompt_block(app_type: str, theme: str) -> str:
    """Alegerea lui Liviu, pentru promptul arhitectului/muncitorului.

    Română pentru om, valorile exacte în engleză pentru fișiere: modelul
    scrie app_type/theme exact așa, robotul verifică și oricum impune
    alegerea salvată.
    """
    app_type = normalize_app_type(app_type)
    theme = normalize_theme(theme)
    return (
        "\n\n--- Alegerea lui Liviu pentru aplicația Android ---\n"
        f"Tipul aplicației: {APP_TYPES[app_type]['label']} "
        f"(app.json: \"app_type\": \"{app_type}\"). "
        f"{APP_TYPES[app_type]['permission']}\n"
        f"Designul: {THEMES[theme]['label']} "
        f"(ui.json: \"theme\": \"{theme}\").\n"
        "Write exactly those app_type and theme values; the factory robot "
        "builds the matching fixed Android template and applies the theme. "
        "Do not write Android/Kotlin code for the type or the design."
    )


def generate_preview_images(dest_dir: str | Path) -> dict[str, Path]:
    """Poze de previzualizare pentru cele cinci designuri (determinist).

    Desenează o aplicație mică de exemplu în fiecare temă cu PIL, dacă e
    disponibil. Fără PIL întoarce {} — dialogul fabricii desenează atunci
    previzualizările cu Qt, din aceleași valori THEMES.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return {}
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for name, theme in THEMES.items():
        img = Image.new("RGB", (360, 640), theme["background"])
        draw = ImageDraw.Draw(img)
        try:
            font_title = ImageFont.load_default(size=30)
            font_text = ImageFont.load_default(size=20)
            font_small = ImageFont.load_default(size=17)
        except TypeError:  # PIL vechi, fără size
            font_title = font_text = font_small = ImageFont.load_default()
        pad = int(theme["padding_dp"]) * 2
        radius = int(theme["corner_dp"]) * 2
        draw.rounded_rectangle([pad, pad, 360 - pad, 640 - pad],
                               radius=radius, fill=theme["surface"],
                               outline=theme["border"], width=2)
        x = pad + 24
        draw.text((x, pad + 28), "Aplicația mea", fill=theme["text"],
                  font=font_title)
        draw.text((x, pad + 82), "Un exemplu mic, în designul",
                  fill=theme["muted"], font=font_text)
        draw.text((x, pad + 110), theme["label"], fill=theme["muted"],
                  font=font_text)
        draw.rounded_rectangle([x, pad + 160, 360 - pad - 24, pad + 224],
                               radius=radius, outline=theme["border"], width=2)
        draw.text((x + 16, pad + 180), "Scrie aici…", fill=theme["muted"],
                  font=font_text)
        draw.rounded_rectangle([x, pad + 248, 360 - pad - 24, pad + 320],
                               radius=radius, fill=theme["accent"])
        draw.text((x + 16, pad + 272), "Apasă aici", fill=theme["on_accent"],
                  font=font_text)
        draw.text((x, pad + 352), "Rezultatul apare aici.",
                  fill=theme["text"], font=font_small)
        path = dest / f"design-{name}.png"
        img.save(path)
        paths[name] = path
    return paths


def worker_instructions() -> str:
    """Regulile convenției pentru muncitor, în engleză (modelul știe engleză)."""
    return (
        "PYTHON-ANDROID PROJECT RULES (the factory packages your Python into "
        "an APK with Chaquopy; you never write Android code):\n"
        "- Write ONLY Python files, ui.json, app.json and optionally "
        "requirements.txt. NEVER write Kotlin, Java, XML layouts or Gradle "
        "files; the factory generates the fixed Android template itself.\n"
        "- main.py holds the action functions. Each action takes ONE argument, "
        "a JSON string with the current screen values, and returns a JSON "
        "string, e.g. def on_search(values_json): values = json.loads("
        "values_json); return json.dumps({\"set_text\": {\"result\": \"...\"}, "
        "\"toast\": \"done\"}).\n"
        "- ui.json describes the screen: {\"title\": \"App name\", \"theme\": "
        "\"luminos\", \"elements\": "
        "[{\"id\": \"query\", \"type\": \"input\", \"hint\": \"Search\"}, "
        "{\"id\": \"go\", \"type\": \"button\", \"text\": \"Search\", \"action\": "
        "\"on_search\"}, {\"id\": \"result\", \"type\": \"text\", \"text\": \"\"}]}. "
        "Element types: title, text, input, button, list, checkbox, "
        "progress, spacer. PAYLOAD KEYS ARE THE ELEMENT IDS, EXACTLY: the "
        "template sends every input and checkbox value under its ui.json "
        "id, e.g. for ids search_input and mp3_checkbox "
        "the payload is {\"search_input\": \"sweet dreams\", "
        "\"mp3_checkbox\": true}. When the screen has a list, tapping a "
        "row also sends the canonical selection keys: selected_id and "
        "selected_item/selected_text (the tapped row text), "
        "selected_index and selected_list (the list element id), e.g. "
        "{\"selected_id\": \"Sweet Dreams\", \"selected_index\": 0, "
        "\"selected_list\": \"results\"}. Read the tapped row ONLY via "
        "selected_id; internal state (playlist, tracks, shuffle, "
        "repeat_mode) lives in module variables, never in the payload. "
        "A list element may name an \"action\" that runs on row tap. "
        "Read values ONLY by those exact ids "
        "(values.get(\"search_input\")); NEVER guess keys like \"query\", "
        "\"text\" or \"is_audio_only\" unless an element really has that "
        "id — a guessed key is always empty on the phone. Every "
        "RETURN KEYS ARE ELEMENT IDS, EXACTLY: set_text keys must be "
        "ids of text/title/input elements, set_list keys ids of list "
        "elements, set_progress keys ids of progress elements, e.g. "
        "return json.dumps({\"set_list\": {\"search_results\": rows}, "
        "\"set_text\": {\"search_status\": \"Done\"}}) only when "
        "search_results is a list element and search_status a text "
        "element in ui.json. A return key with no matching element is "
        "silently lost on the phone: results written to 'results' never "
        "appear when the list id is 'search_results'. If you need a "
        "status line, declare a text element for it in ui.json first. "
        "Every "
        "button/checkbox action MUST name a function "
        "that exists in main.py. Optional \"on_start\": \"function_name\" runs "
        "once when the app opens. \"theme\" is ONE word chosen by the user "
        "from: luminos, intunecat, colorat, elegant, cald — the factory "
        "template applies the design; never write colors or layouts yourself.\n"
        "- app.json: {\"name\": \"App Name\", \"package\": \"com.autodev.appname\", "
        "\"version_name\": \"1.0\", \"version_code\": 1, \"app_type\": \"normal\"}. "
        "\"app_type\" is ONE word chosen by the user: normal (full screen), "
        "bula (floating bubble), tastatura (keyboard), widget (home-screen "
        "widget). The factory builds the matching fixed template; you still "
        "write only Python + ui.json. For tastatura, an optional "
        "on_key(values_json) function receives {\"key\": \"a\"} and may return "
        "{\"insert\": \"text\"} or {\"delete\": true}; without it keys type "
        "normally. For widget, an optional widget_text(values_json) function "
        "returns {\"set_text\": {\"widget_text\": \"...\"}}. Add \"internet\": true "
        "only if the app really uses the network.\n"
        "- Pure-Python pip packages go in requirements.txt. Native packages "
        "may not exist for Android; prefer the standard library.\n"
        "- Guard long or risky work with try/except and return the error in "
        "set_text or toast instead of crashing."
    )


def architect_instructions() -> str:
    """Regulile convenției pentru arhitect (Gemini), în română."""
    return (
        "TIP SPECIAL Android (drumul nou Python -> APK, alegerea «Android»): "
        "muncitorul scrie DOAR Python, ui.json, "
        "app.json și opțional requirements.txt. Fabrica împachetează "
        "determinist în APK prin Chaquopy, cu șablon Android fix. Planul NU "
        "conține fișiere Kotlin/Java/XML/Gradle. Planul conține obligatoriu "
        "main.py (funcțiile de acțiune), ui.json (elemente: title, text, "
        "input, button, list, checkbox, progress, spacer; fiecare buton are "
        "\"action\" = numele unei funcții din main.py; \"theme\" = un cuvânt "
        "din luminos/intunecat/colorat/elegant/cald, ales de Liviu) și "
        "app.json (name, package com.autodev.<nume>, version_name, "
        "version_code, \"app_type\" = un cuvânt din "
        "normal/bula/tastatura/widget, ales de Liviu). Tipul și designul le "
        "face șablonul fix al robotului, nu muncitorul. Pentru tastatura, "
        "main.py poate avea on_key; pentru widget, widget_text. Acțiunile "
        "primesc un șir JSON cu valorile ecranului, cheile fiind EXACT "
        "id-urile elementelor input/checkbox din ui.json (ex. "
        "{\"search_input\": \"sweet dreams\", \"mp3_checkbox\": true}; "
        "niciodată chei ghicite ca \"query\" dacă id-ul e altul; la liste, "
        "atingerea unui rând trimite cheile canonice selected_id, "
        "selected_item/selected_text, selected_index, selected_list, iar "
        "starea internă playlist/tracks/shuffle/repeat_mode stă în "
        "variabile de modul, nu în payload) și "
        "întorc un șir JSON "
        "{\"set_text\": {...}, \"set_list\": {...}, \"toast\": \"...\"}, "
        "unde cheile set_text sunt id-uri de elemente text/title/input, "
        "cheile set_list id-uri de liste și cheile set_progress id-uri de "
        "progress din ui.json, exact (ex. set_list spre search_results, "
        "nu spre results; statusul cere element text declarat în ui.json). "
        "entry_file este main.py."
    )


# --------------------------------------------------------------------------- #
# Validarea convenției
# --------------------------------------------------------------------------- #
@dataclass
class ConventionResult:
    ok: bool
    problems: list[str] = field(default_factory=list)
    app: dict = field(default_factory=dict)
    ui: dict = field(default_factory=dict)
    actions: list[str] = field(default_factory=list)
    app_type: str = DEFAULT_APP_TYPE
    theme: str = DEFAULT_THEME


def _read_json(path: Path, label: str, problems: list[str]) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"{label} nu e JSON valid: {exc}")
        return {}
    if not isinstance(data, dict):
        problems.append(f"{label} trebuie să fie un obiect JSON {{...}}, nu o listă sau un număr.")
        return {}
    return data


def _main_functions(project_dir: Path, problems: list[str]) -> set[str]:
    main_py = project_dir / "main.py"
    try:
        tree = ast.parse(main_py.read_text(encoding="utf-8"), filename="main.py")
    except SyntaxError as exc:
        problems.append(f"main.py are eroare de sintaxă la linia {exc.lineno}: {exc.msg}")
        return set()
    except OSError as exc:
        problems.append(f"main.py nu poate fi citit: {exc}")
        return set()
    return {node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def ui_action_names(ui: dict) -> list[str]:
    """Acțiunile numite de ui.json (butoane/bife + on_start/on_key/widget_text)."""
    names: list[str] = []
    for element in ui.get("elements") or []:
        if isinstance(element, dict):
            action = str(element.get("action") or "").strip()
            if action and _ACTION_RE.match(action) and action not in names:
                names.append(action)
    for key in ("on_start", "on_key", "widget_text"):
        named = str(ui.get(key) or "").strip()
        if named and _ACTION_RE.match(named) and named not in names:
            names.append(named)
    return names


def _alias_target(missing: str, functions: set[str]) -> str:
    """Alias evident: action_forward -> action_forward_10 (unic), altfel ''."""
    cands = sorted(f for f in functions
                   if f.startswith(missing + "_")
                   and f[len(missing) + 1:].isdigit())
    if len(cands) == 1:
        return cands[0]
    # action_shuffle -> toggle_shuffle: sufix unic după prefixul action_
    if missing.startswith("action_"):
        suffix = "_" + missing[len("action_"):]
        cands = sorted(f for f in functions if f.endswith(suffix))
        if len(cands) == 1:
            return cands[0]
    return ""


def link_missing_actions(project_dir: str | Path,
                         emit: Optional[Callable[[str], None]] = None) -> list[str]:
    """PR #54: leagă determinist acțiunile din ui.json fără funcție în main.py.

    Cazul real (2026-12-26): main.py scor 1000, dar ui.json numea
    action_forward/action_mp3_toggle/... inexistente, iar verificarea
    finală doar oprea rularea. Acum: nume apropiat evident -> alias
    jurnalizat; altfel stub funcțional care întoarce JSON valid și spune
    cinstit ce lipsește. Niciodată buton care apasă în gol la APK.
    Întoarce liniile de jurnal (română)."""
    base = Path(project_dir)
    journal: list[str] = []
    problems: list[str] = []
    ui = _read_json(base / "ui.json", "ui.json", problems)
    if problems or not (base / "main.py").is_file():
        return journal
    functions = _main_functions(base, problems)
    if problems:
        return journal
    missing = [a for a in ui_action_names(ui) if a not in functions]
    if not missing:
        return journal
    try:
        code = (base / "main.py").read_text(encoding="utf-8")
    except OSError:
        return journal
    blocks = ["", "", "# --- Legare deterministă PR #54: acțiuni din ui.json ---",
              "import json as _autodev_json"]
    for action in missing:
        target = _alias_target(action, functions)
        if target:
            blocks += ["", f"def {action}(payload: str) -> str:",
                       f"    return {target}(payload)"]
            journal.append(
                f"🔗 Acțiunea «{action}» din ui.json legată prin alias de "
                f"funcția existentă {target}() din main.py.")
        else:
            blocks += ["", f"def {action}(payload: str) -> str:",
                       "    return _autodev_json.dumps({\"toast\": "
                       f"\"Funcția {action} nu e încă implementată.\"}})"]
            journal.append(
                f"🔗 Acțiunea «{action}» din ui.json nu avea funcție în "
                "main.py — am generat un stub funcțional care arată un "
                "mesaj cinstit, nu un buton în gol.")
    new_code = code.rstrip() + "\n" + "\n".join(blocks) + "\n"
    try:
        ast.parse(new_code, filename="main.py")
    except SyntaxError:
        return []
    (base / "main.py").write_text(new_code, encoding="utf-8")
    if emit is not None:
        for line in journal:
            emit(line)
    return journal


def _action_label(action: str) -> str:
    words = action[len("action_"):] if action.startswith("action_") else action
    return words.replace("_", " ").strip().capitalize() or action


def link_untriggered_actions(project_dir: str | Path,
                             emit: Optional[Callable[[str], None]] = None) -> list[str]:
    """PR #55: acțiune definită în main.py, dar fără declanșator în ui.json.

    Cazul real (2026-12-26 11:13, după PR #54): 5 acțiuni (download_selected,
    forward_10, refresh_library, rewind_10, toggle_favorite) semnalate
    neajungibile — corect, butonul lipsea din ui.json, deci muncitorul nu
    avea cum să le lege din main.py și bucla audit->plase se învârtea.
    Fabrica adaugă determinist butonul la finalul ecranului, jurnalizat.
    Aliasul deja legat (action_forward -> action_forward_10) și acțiunile
    chemate din alte acțiuni declanșate contează ca declanșator: fără
    buton dublu. Idempotent."""
    base = Path(project_dir)
    journal: list[str] = []
    problems: list[str] = []
    ui = _read_json(base / "ui.json", "ui.json", problems)
    if problems or not (base / "main.py").is_file():
        return journal
    elements = ui.get("elements")
    if not isinstance(elements, list):
        return journal
    try:
        tree = ast.parse((base / "main.py").read_text(encoding="utf-8"),
                         filename="main.py")
    except (OSError, SyntaxError):
        return journal
    funcs = {n.name: n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    triggered = set(ui_action_names(ui))
    # Aliasurile din ui.json acoperă ținta lor (action_forward_10 etc.).
    for action in list(triggered):
        if action not in funcs:
            target = _alias_target(action, set(funcs))
            if target:
                triggered.add(target)
    # Acțiuni chemate din acțiuni declanșate sunt ajungibile deja.
    reachable = set(triggered) & set(funcs)
    changed = True
    while changed:
        changed = False
        for name in list(reachable):
            for node in ast.walk(funcs[name]):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    callee = node.func.id
                    if callee in funcs and callee not in reachable:
                        reachable.add(callee)
                        changed = True
    missing = [name for name in sorted(funcs)
               if name.startswith("action_") and name not in reachable
               and len(funcs[name].args.args) <= 1]
    if not missing:
        return journal
    seen_ids = {str(e.get("id") or "") for e in elements if isinstance(e, dict)}
    for action in missing:
        eid = action + "_button"
        n = 2
        while eid in seen_ids:
            eid = f"{action}_button{n}"; n += 1
        seen_ids.add(eid)
        elements.append({"type": "button", "id": eid,
                         "text": _action_label(action), "action": action})
        journal.append(
            f"🔗 Buton adăugat în ui.json pentru acțiunea {action} — "
            "funcția exista în main.py, dar niciun declanșator nu ajungea la ea.")
    ui["elements"] = elements
    try:
        (base / "ui.json").write_text(
            json.dumps(ui, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return []
    if emit is not None:
        for line in journal:
            emit(line)
    return journal



# --------------------------------------------------------------------------- #
# Cheile payload-ului = id-urile din ui.json (PR #61)
# --------------------------------------------------------------------------- #
SELECTION_KEYS = ("selected_id", "selected_item", "selected_text",
                  "selected_index", "selected_list")
# Chei de stare internă citite greșit din payload (cazul real 2026-12-26):
# playlistul/coada/modurile trăiesc în variabile de modul, nu pe ecran.
_INTERNAL_STATE_KEYS = {"playlist", "tracks", "shuffle", "repeat_mode",
                        "toggle_shuffle", "queue", "current_track",
                        "is_playing", "position", "duration"}


def ui_list_ids(ui: dict) -> list[str]:
    """Id-urile listelor din ui.json (selecția lor intră în payload)."""
    ids: list[str] = []
    for element in ui.get("elements") or []:
        if isinstance(element, dict) and \
                str(element.get("type") or "").strip().lower() == "list":
            eid = str(element.get("id") or "").strip()
            if eid and eid not in ids:
                ids.append(eid)
    return ids


def ui_payload_keys(ui: dict) -> list[str]:
    """Toate cheile pe care șablonul le trimite: id-uri + selecția listei."""
    keys = ui_value_ids(ui)
    if ui_list_ids(ui):
        keys += [k for k in SELECTION_KEYS if k not in keys]
    return keys


def ui_value_ids(ui: dict) -> list[str]:
    """Id-urile ale căror valori șablonul le trimite în payload (input+bifă)."""
    ids: list[str] = []
    for element in ui.get("elements") or []:
        if isinstance(element, dict) and \
                str(element.get("type") or "").strip().lower() in ("input", "checkbox"):
            eid = str(element.get("id") or "").strip()
            if eid and eid not in ids:
                ids.append(eid)
    return ids


def _payload_reads(tree: ast.Module) -> dict[str, list[tuple[str, ast.Constant, bool]]]:
    """Per funcție: citirile literale din dict-ul payload (cheie, nod, are_default).

    Dict-ul payload = variabila din json.loads(<parametru>) plus aliasurile ei.
    """
    out: dict[str, list[tuple[str, ast.Constant, bool]]] = {}
    for func in tree.body:
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = {a.arg for a in func.args.args}
        dict_vars: set[str] = set()
        for node in ast.walk(func):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and \
                    isinstance(node.targets[0], ast.Name):
                value = node.value
                # data = json.loads(payload) / json.loads(payload) if payload else {}
                call = value.body if isinstance(value, ast.IfExp) else value
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) \
                        and call.func.attr == "loads" and call.args and \
                        isinstance(call.args[0], ast.Name) and \
                        call.args[0].id in params:
                    dict_vars.add(node.targets[0].id)
                elif isinstance(value, ast.Name) and value.id in dict_vars:
                    dict_vars.add(node.targets[0].id)
        reads: list[tuple[str, ast.Constant, bool]] = []
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "get" and \
                    isinstance(node.func.value, ast.Name) and \
                    node.func.value.id in dict_vars and node.args and \
                    isinstance(node.args[0], ast.Constant) and \
                    isinstance(node.args[0].value, str):
                reads.append((node.args[0].value, node.args[0],
                              len(node.args) > 1 or bool(node.keywords)))
            elif isinstance(node, ast.Subscript) and \
                    isinstance(node.value, ast.Name) and \
                    node.value.id in dict_vars and \
                    isinstance(node.slice, ast.Constant) and \
                    isinstance(node.slice.value, str):
                reads.append((node.slice.value, node.slice, False))
        if reads:
            out[func.name] = reads
    return out


_SYNONYMS = {
    "query": {"search", "input", "text", "field"},
    "search_query": {"search", "input", "text", "field"},
    "text": {"search", "input", "field"},
    "is_audio_only": {"mp3", "audio"},
    "audio_only": {"mp3", "audio"},
    "is_mp3": {"mp3"},
    "is_mp4": {"mp4"},
    "high_quality": {"quality"},
}


def _key_target(key: str, value_ids: list[str], ui: dict) -> str:
    """Id-ul real pentru o cheie ghicită, doar când potrivirea e unică."""
    if key in value_ids or key in SELECTION_KEYS:
        return ""
    # PR #62: melodia selectată se citește prin cheia canonică selected_id,
    # trimisă de șablon la atingerea rândului — track_id/id ghicite se
    # leagă determinist de ea, dar numai când proiectul are o listă.
    if key.lower() in ("track_id", "id", "song_id", "item_id",
                       "selected_track", "current_id",
                       "url", "track_url", "selected_url", "song_url",
                       "video_url", "link") and ui_list_ids(ui):
        return "selected_id"
    key_tokens = set(key.lower().split("_"))
    scored: list[tuple[int, str]] = []
    for eid in value_ids:
        id_tokens = set(eid.lower().split("_"))
        score = len(key_tokens & id_tokens) * 2
        score += len(_SYNONYMS.get(key.lower(), set()) & id_tokens)
        if key.lower() in eid.lower() or eid.lower() in key.lower():
            score += 2
        if score:
            scored.append((score, eid))
    if scored:
        scored.sort(reverse=True)
        if len(scored) == 1 or scored[0][0] > scored[1][0]:
            return scored[0][1]
        return ""
    # Cheie de căutare + un singur câmp de text: acela e câmpul, sigur.
    inputs = [str(e.get("id")) for e in ui.get("elements") or []
              if isinstance(e, dict)
              and str(e.get("type") or "").lower() == "input"]
    if key.lower() in ("query", "search_query", "text", "search", "input") \
            and len(inputs) == 1:
        return inputs[0]
    return ""


def link_payload_keys(project_dir: str | Path,
                      emit: Optional[Callable[[str], None]] = None) -> list[str]:
    """PR #61: leagă determinist cheile ghicite din main.py la id-urile reale.

    Cazul real (2026-12-26, pe telefon): câmpul avea id-ul search_input,
    șablonul trimitea {"search_input": "sweet dreams"}, dar action_search
    citea data.get("query") — toast «No search query provided». Cheia
    ghicită cu potrivire unică se rescrie la id-ul exact, jurnalizat;
    ce nu se poate lega sigur rămâne pentru validare (pas R), nu ghicim.
    Idempotent."""
    base = Path(project_dir)
    journal: list[str] = []
    problems: list[str] = []
    ui = _read_json(base / "ui.json", "ui.json", problems)
    if problems or not (base / "main.py").is_file():
        return journal
    value_ids = ui_value_ids(ui)
    if not value_ids and not ui_list_ids(ui):
        return journal
    try:
        code = (base / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(code, filename="main.py")
    except (OSError, SyntaxError):
        return journal
    actions = set(ui_action_names(ui))
    edits: list[tuple[int, int, int, int, str, str, str]] = []
    for func_name, reads in _payload_reads(tree).items():
        if func_name not in actions:
            continue
        for key, node, _has_default in reads:
            target = _key_target(key, value_ids, ui)
            if target:
                edits.append((node.lineno, node.col_offset, node.end_lineno,
                              node.end_col_offset, key, target, func_name))
    if not edits:
        return journal
    lines = code.splitlines(keepends=True)
    seen: set[tuple[str, str, str]] = set()
    for lineno, col, end_lineno, end_col, key, target, func_name in \
            sorted(edits, reverse=True):
        if lineno != end_lineno:
            continue
        line = lines[lineno - 1]
        lines[lineno - 1] = line[:col] + json.dumps(target) + line[end_col:]
        if (func_name, key, target) not in seen:
            seen.add((func_name, key, target))
            journal.append(
                f"🔗 Cheia «{key}» citită de {func_name}() nu există în "
                f"ui.json — legată de cheia reală «{target}», cum o trimite "
                "șablonul în payload.")
    new_code = "".join(lines)
    try:
        ast.parse(new_code, filename="main.py")
    except SyntaxError:
        return []
    (base / "main.py").write_text(new_code, encoding="utf-8")
    journal.reverse()
    if emit is not None:
        for line in journal:
            emit(line)
    return journal



# --------------------------------------------------------------------------- #
# Cheile de return = id-urile elementelor (PR #64)
# --------------------------------------------------------------------------- #
_RETURN_KINDS = ("set_text", "set_list", "set_progress")
_RETURN_TYPES = {"set_text": ("text", "title", "input"),
                 "set_list": ("list",),
                 "set_progress": ("progress",)}


def ui_return_ids(ui: dict, kind: str) -> list[str]:
    """Id-urile spre care șablonul poate aplica un return de tipul kind."""
    types = _RETURN_TYPES.get(kind, ())
    ids: list[str] = []
    for element in ui.get("elements") or []:
        if isinstance(element, dict) and \
                str(element.get("type") or "").strip().lower() in types:
            eid = str(element.get("id") or "").strip()
            if eid and eid not in ids:
                ids.append(eid)
    return ids


def _return_writes(tree: ast.Module) -> list[tuple[str, str, ast.Constant, str]]:
    """Scrierile literale set_text/set_list/set_progress din main.py.

    Forme recunoscute: dict de return {"set_list": {"results": rows}} și
    apel ajutător _to_json(..., set_list={"results": rows}). Întoarce
    (kind, cheie, nod, funcție)."""
    out: list[tuple[str, str, ast.Constant, str]] = []
    for func in tree.body:
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if func.name == "widget_text":
            continue  # cheia widget_text e canonică, fără element
        for node in ast.walk(func):
            inner = None
            kind = ""
            if isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if isinstance(k, ast.Constant) and k.value in _RETURN_KINDS \
                            and isinstance(v, ast.Dict):
                        kind, inner = str(k.value), v
                        for kk in inner.keys:
                            if isinstance(kk, ast.Constant) and \
                                    isinstance(kk.value, str):
                                out.append((kind, kk.value, kk, func.name))
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg in _RETURN_KINDS and isinstance(kw.value, ast.Dict):
                        for kk in kw.value.keys:
                            if isinstance(kk, ast.Constant) and \
                                    isinstance(kk.value, str):
                                out.append((kw.arg, kk.value, kk, func.name))
    return out


def _return_target(key: str, ids: list[str]) -> str:
    """Id-ul real pentru o cheie de return ghicită, doar potrivire unică."""
    if key in ids:
        return ""
    key_tokens = set(key.lower().split("_"))
    scored: list[tuple[int, str]] = []
    for eid in ids:
        id_tokens = set(eid.lower().split("_"))
        score = len(key_tokens & id_tokens) * 2
        if key.lower() in eid.lower() or eid.lower() in key.lower():
            score += 2
        if score:
            scored.append((score, eid))
    if scored:
        scored.sort(reverse=True)
        if len(scored) == 1 or scored[0][0] > scored[1][0]:
            return scored[0][1]
    return ""


def link_return_keys(project_dir: str | Path,
                     emit: Optional[Callable[[str], None]] = None) -> list[str]:
    """PR #64: leagă determinist cheile de return la elementele reale.

    Cazul real (2026-12-26, pe telefon): action_search întorcea
    set_list={"results": items}, dar lista din ui.json avea id-ul
    search_results — rezultatele se pierdeau tăcut, iar set_text spre
    search_status/player_status/... nu avea niciun element. Cheia cu
    potrivire unică evidentă se rescrie la id-ul real, jurnalizat 🔗;
    statusul fără element primește determinist un element text în
    ui.json; lista/progresul fără potrivire rămâne eroare R în
    validate_convention. Nicio pierdere tăcută. Idempotent."""
    base = Path(project_dir)
    journal: list[str] = []
    problems: list[str] = []
    ui = _read_json(base / "ui.json", "ui.json", problems)
    if problems or not (base / "main.py").is_file():
        return journal
    try:
        code = (base / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(code, filename="main.py")
    except (OSError, SyntaxError):
        return journal
    writes = _return_writes(tree)
    if not writes or not isinstance(ui.get("elements"), list) \
            or not ui["elements"]:
        # ui.json fără elemente e convenție stricată, nu o reparăm în validă.
        return journal
    edits: list[tuple[int, int, int, int, str, str, str, str]] = []
    added: list[str] = []
    # Potrivirea se face doar spre elementele originale din ui.json:
    # statusurile adăugate de noi nu atrag alte statusuri spre ele.
    original_text_ids = [str(e.get("id")) for e in ui.get("elements") or []
                         if isinstance(e, dict)
                         and str(e.get("type") or "").lower() in ("text", "title")
                         and str(e.get("id") or "").strip()]
    elements = ui.get("elements")
    if not isinstance(elements, list):
        elements = []
        ui["elements"] = elements
    for kind, key, node, func_name in writes:
        ids = ui_return_ids(ui, kind)
        if key in ids or key in added:
            continue
        # set_text se leagă doar spre text/title: un status nu se scrie
        # peste câmpul de căutare (search_status != search_input).
        match_ids = ids if kind != "set_text" else original_text_ids
        target = _return_target(key, match_ids)
        if target:
            edits.append((node.lineno, node.col_offset, node.end_lineno,
                          node.end_col_offset, kind, key, target, func_name))
        elif kind == "set_text" and _ID_RE.match(key):
            elements.append({"id": key, "type": "text", "text": ""})
            added.append(key)
            journal.append(
                f"🔗 Statusul «{key}» scris de {func_name}() nu avea element "
                "în ui.json — adăugat determinist ca element text, ca "
                "mesajul să se vadă pe telefon.")
    if edits:
        lines = code.splitlines(keepends=True)
        seen: set[tuple[str, str, str]] = set()
        for lineno, col, end_lineno, end_col, kind, key, target, func_name in \
                sorted(edits, reverse=True):
            if lineno != end_lineno:
                continue
            line = lines[lineno - 1]
            lines[lineno - 1] = line[:col] + json.dumps(target) + line[end_col:]
            if (kind, key, target) not in seen:
                seen.add((kind, key, target))
                journal.append(
                    f"🔗 Cheia de return «{key}» ({kind}) scrisă de "
                    f"{func_name}() nu există în ui.json — legată de "
                    f"elementul real «{target}».")
        new_code = "".join(lines)
        try:
            ast.parse(new_code, filename="main.py")
        except SyntaxError:
            return []
        (base / "main.py").write_text(new_code, encoding="utf-8")
    if added:
        try:
            (base / "ui.json").write_text(
                json.dumps(ui, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            return []
    if emit is not None:
        for line in journal:
            emit(line)
    return journal


def validate_convention(project_dir: str | Path) -> ConventionResult:
    """Verifică determinist convenția; problemele sunt în română, pentru jurnal."""
    base = Path(project_dir)
    problems: list[str] = []
    for rel in REQUIRED_FILES:
        if not (base / rel).is_file():
            problems.append(
                f"Lipsește {rel} — convenția Android (Python) cere main.py, "
                "ui.json și app.json în rădăcina proiectului.")
    if problems:
        return ConventionResult(False, problems)

    app = _read_json(base / "app.json", "app.json", problems)
    ui = _read_json(base / "ui.json", "ui.json", problems)
    functions = _main_functions(base, problems)

    # Alegerea explicită a lui Liviu (tip + design, de la pornire) bate ce a
    # scris modelul în app.json/ui.json; fără alegere merg valorile din
    # fișiere, iar fără ele implicitele (normal + luminos).
    choice = load_choice(base)
    if "app_type" in choice:
        app["app_type"] = choice["app_type"]
    if "theme" in choice:
        ui["theme"] = choice["theme"]
    raw_app_type = str(app.get("app_type") or DEFAULT_APP_TYPE).strip().lower()
    if raw_app_type not in APP_TYPES:
        problems.append(
            f'app.json: "app_type" necunoscut «{raw_app_type}»; tipurile sunt: '
            f"{', '.join(APP_TYPES)}.")
        raw_app_type = DEFAULT_APP_TYPE
    raw_theme = str(ui.get("theme") or DEFAULT_THEME).strip().lower()
    if raw_theme not in THEMES:
        problems.append(
            f'ui.json: "theme" necunoscut «{raw_theme}»; designurile sunt: '
            f"{', '.join(THEMES)}.")
        raw_theme = DEFAULT_THEME
    app["app_type"] = raw_app_type
    ui["theme"] = raw_theme

    name = str(app.get("name") or "").strip()
    if not name:
        problems.append('app.json: lipsește "name" (numele aplicației, cum apare pe telefon).')
    package = str(app.get("package") or "").strip()
    if not _PACKAGE_RE.match(package):
        problems.append(
            'app.json: "package" trebuie să arate ca com.autodev.numeaplicatie '
            f"(litere mici, puncte între părți); am primit «{package or 'gol'}».")
    version_code = app.get("version_code", 1)
    if not isinstance(version_code, int) or version_code < 1:
        problems.append('app.json: "version_code" trebuie să fie un număr întreg de la 1 în sus.')

    elements = ui.get("elements")
    if not isinstance(elements, list) or not elements:
        problems.append('ui.json: "elements" trebuie să fie o listă cu cel puțin un element de ecran.')
        elements = []
    seen_ids: set[str] = set()
    actions: list[str] = []
    for idx, element in enumerate(elements, 1):
        if not isinstance(element, dict):
            problems.append(f"ui.json: elementul {idx} nu e un obiect {{...}}.")
            continue
        etype = str(element.get("type") or "").strip().lower()
        eid = str(element.get("id") or "").strip()
        if etype not in ELEMENT_TYPES:
            problems.append(
                f"ui.json: elementul {idx} are tipul necunoscut «{etype or 'gol'}»; "
                f"tipurile știute de șablon sunt: {', '.join(ELEMENT_TYPES)}.")
            continue
        if etype != "spacer":
            if not _ID_RE.match(eid):
                problems.append(
                    f"ui.json: elementul {idx} ({etype}) are nevoie de un \"id\" simplu, "
                    "ca result sau search_button (litere, cifre, underscore).")
            elif eid in seen_ids:
                problems.append(f"ui.json: id-ul «{eid}» apare de două ori; fiecare element are id unic.")
            seen_ids.add(eid)
        if etype in ("button", "checkbox", "list"):
            action = str(element.get("action") or "").strip()
            if etype == "button" and not action:
                problems.append(
                    f"ui.json: butonul «{eid or idx}» nu are \"action\" — numele funcției "
                    "din main.py care rulează la apăsare.")
            elif action:
                if not _ACTION_RE.match(action):
                    problems.append(f"ui.json: acțiunea «{action}» nu e un nume de funcție valid.")
                elif action not in functions:
                    problems.append(
                        f"ui.json: acțiunea «{action}» nu există ca funcție în main.py — "
                        "butonul ar apăsa în gol.")
                else:
                    actions.append(action)
    on_start = str(ui.get("on_start") or "").strip()
    if on_start:
        if on_start not in functions:
            problems.append(
                f"ui.json: \"on_start\" numește funcția «{on_start}», care nu există în main.py.")
        else:
            actions.append(on_start)
    # PR #61: acțiunea care citește doar chei absente din ui.json primește
    # mereu gol pe telefon (cazul «No search query provided» cu câmpul
    # search_input plin). Eroare concretă cu pas de reparare, înainte de
    # compilare — nu ajunge pe telefon. Citirile cu default sunt opționale.
    value_ids = ui_payload_keys(ui)
    if value_ids and not problems:
        try:
            tree = ast.parse((base / "main.py").read_text(encoding="utf-8"),
                             filename="main.py")
        except (OSError, SyntaxError):
            tree = None
        if tree is not None:
            reads_by_func = _payload_reads(tree)
            step = 0
            for action in dict.fromkeys(actions):
                if action in ("on_key", "widget_text"):
                    continue
                reads = reads_by_func.get(action) or []
                present = [k for k, _n, _d in reads if k in value_ids]
                absent = list(dict.fromkeys(
                    k for k, _n, has_default in reads
                    if k not in value_ids and not has_default))
                if absent and not present:
                    step += 1
                    state = [k for k in absent
                             if k.lower() in _INTERNAL_STATE_KEYS]
                    hint = ""
                    if state:
                        hint = (f" Cheile {', '.join(repr(k) for k in state)} "
                                "sunt stare internă, nu payload: mută-le în "
                                "variabile de modul.")
                    if ui_list_ids(ui):
                        hint += (" Rândul selectat din listă se citește prin "
                                 "cheia canonică selected_id (plus "
                                 "selected_item/selected_text/selected_index/"
                                 "selected_list).")
                    problems.append(
                        f"R{step}: main.py {action}() citește din payload "
                        f"cheile {', '.join(repr(k) for k in absent)}, care "
                        f"nu există în ui.json — șablonul trimite doar "
                        f"cheile {', '.join(value_ids)}. Modifică "
                        f"{action}() să citească cheia exactă din ui.json."
                        + hint)
    # PR #64: cheia de return fără element se pierde tăcut pe telefon
    # (set_list spre «results» când lista e «search_results»). După
    # legarea deterministă rămâne doar ce nu s-a putut lega sigur:
    # eroare concretă cu pas R, înainte de compilare.
    try:
        rtree = ast.parse((base / "main.py").read_text(encoding="utf-8"),
                          filename="main.py")
    except (OSError, SyntaxError):
        rtree = None
    if rtree is not None:
        seen_writes: set[tuple[str, str]] = set()
        rstep = 0
        for kind, key, _node, func_name in _return_writes(rtree):
            ids = ui_return_ids(ui, kind)
            if key in ids or (kind, key) in seen_writes:
                continue
            seen_writes.add((kind, key))
            rstep += 1
            problems.append(
                f"R{rstep}: main.py {func_name}() scrie {kind} spre "
                f"cheia «{key}», care nu e id-ul niciunui element "
                f"potrivit din ui.json — șablonul aplică {kind} doar "
                f"spre {', '.join(ids) or 'niciun element de tipul cerut'}. "
                f"Modifică {func_name}() să scrie spre id-ul exact din "
                "ui.json sau adaugă elementul în ui.json.")
    # Funcțiile opționale ale tipurilor: dacă ui.json le numește, trebuie să
    # existe; dacă tipul le folosește și există în main.py, sunt legate.
    for key in ("on_key", "widget_text"):
        named = str(ui.get(key) or "").strip()
        if named and named not in functions:
            problems.append(
                f"ui.json: \"{key}\" numește funcția «{named}», care nu există în main.py.")
        elif named:
            actions.append(named)
    return ConventionResult(not problems, problems, app, ui, actions,
                            app_type=raw_app_type, theme=raw_theme)


def normalize_plan_steps(steps: list[dict]) -> tuple[list[dict], list[str]]:
    """Robotul de plan: păstrează doar fișierele convenției, adaugă obligatoriile.

    Întoarce (pași, căi scoase). Un plan cu Kotlin/XML/Gradle e corectat
    determinist, nu lăsat să chinuie muncitorul.
    """
    kept: list[dict] = []
    dropped: list[str] = []
    for step in steps or []:
        rel = str(step.get("path") or "")
        if rel.endswith(".py") or rel in ("ui.json", "app.json", "requirements.txt"):
            kept.append(step)
        elif rel:
            dropped.append(rel)
    have = {str(s.get("path")) for s in kept}
    defaults = {
        "app.json": ("App identity for the factory robot",
                     "Write app.json with name, package com.autodev.<appname>, "
                     "version_name, version_code and the user-chosen "
                     "app_type word. No Android code."),
        "ui.json": ("Screen description for the fixed Android template",
                    "Write ui.json: title, the user-chosen theme word, plus "
                    "elements (title, text, input, button, list, checkbox, "
                    "progress, spacer). Every button action names a "
                    "function in main.py."),
        "main.py": ("Python entry point with the action functions",
                    "Write main.py with one function per ui.json action. Each "
                    "action takes a JSON string of screen values whose keys "
                    "are EXACTLY the input/checkbox element ids from ui.json "
                    "plus, when a list exists, the canonical selection keys "
                    "selected_id/selected_item/selected_text/selected_index/"
                    "selected_list for the tapped row (read those ids, never "
                    "guess keys like 'query' or 'track_id'; internal state "
                    "stays in module variables) and "
                    "returns a JSON string with set_text/set_list/toast "
                    "whose keys are EXACTLY element ids from ui.json "
                    "(set_text -> text/title/input id, set_list -> list "
                    "id, e.g. search_results not results; a status line "
                    "needs a declared text element)."),
    }
    for rel in ("app.json", "ui.json", "main.py"):
        if rel not in have:
            description, requirements = defaults[rel]
            kept.append({
                "path": rel,
                "description": description,
                "requirements": requirements,
                "depends_on": [],
                "contract": {"file_path": rel, "purpose": description,
                             "depends_on": [], "exports": [],
                             "requirements": [], "constraints": []},
                "estimated_lines": 0,
            })
    return kept, dropped


# --------------------------------------------------------------------------- #
# Șablonul Android fix (scris o dată, randat de robot la fiecare împachetare)
# --------------------------------------------------------------------------- #
def _settings_gradle(app_name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_ -]", "", app_name).strip() or "PythonAndroidApp"
    return f'''pluginManagement {{
    repositories {{
        google()
        mavenCentral()
        gradlePluginPortal()
    }}
}}
dependencyResolutionManagement {{
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories {{
        google()
        mavenCentral()
    }}
}}
rootProject.name = "{safe}"
include(":app")
'''


def _root_build_gradle() -> str:
    return f'''plugins {{
    id("com.android.application") version "{AGP_VERSION}" apply false
    id("com.chaquo.python") version "{CHAQUOPY_VERSION}" apply false
}}
'''


def _app_build_gradle(app: dict, has_requirements: bool) -> str:
    package = str(app.get("package"))
    version_code = int(app.get("version_code") or 1)
    version_name = str(app.get("version_name") or "1.0").replace('"', "")
    pip_block = ""
    if has_requirements:
        pip_block = '''
        pip {
            install("-r", "requirements.txt")
        }'''
    return f'''plugins {{
    id("com.android.application")
    id("com.chaquo.python")
}}

android {{
    namespace = "{package}"
    compileSdk = {COMPILE_SDK}

    defaultConfig {{
        applicationId = "{package}"
        minSdk = {MIN_SDK}
        targetSdk = {TARGET_SDK}
        versionCode = {version_code}
        versionName = "{version_name}"

        ndk {{
            abiFilters += listOf("arm64-v8a", "x86_64")
        }}
    }}

    compileOptions {{
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }}
}}

chaquopy {{
    defaultConfig {{
        version = "{PYTHON_VERSION}"{pip_block}
        pyc {{
            src = false
        }}
    }}
}}
'''


def _xml_escape(value: object) -> str:
    return (str(value or "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _manifest(app: dict) -> str:
    """Manifestul șablonului, per tipul ales de Liviu.

    normal: doar activitatea. bula: permisiunea specială overlay +
    foreground service specialUse. tastatura: serviciul IME cu
    BIND_INPUT_METHOD. widget: receiver-ul AppWidgetProvider.
    """
    name = _xml_escape(app.get("name") or "Aplicație")
    app_type = normalize_app_type(app.get("app_type"))
    permissions = ""
    if app.get("internet") is True:
        permissions += '\n    <uses-permission android:name="android.permission.INTERNET" />'
    components = ""
    if app_type == "bula":
        permissions += (
            '\n    <!-- Bula plutitoare: permisiune specială, acordată de utilizator din Setări -->'
            '\n    <uses-permission android:name="android.permission.SYSTEM_ALERT_WINDOW" />'
            '\n    <uses-permission android:name="android.permission.FOREGROUND_SERVICE" />'
            '\n    <uses-permission android:name="android.permission.FOREGROUND_SERVICE_SPECIAL_USE" />'
            '\n    <uses-permission android:name="android.permission.POST_NOTIFICATIONS" />')
        components = """
        <service
            android:name=".BubbleService"
            android:exported="false"
            android:foregroundServiceType="specialUse">
            <property
                android:name="android.app.PROPERTY_SPECIAL_USE_FGS_SUBTYPE"
                android:value="Floating bubble that opens the app in miniature" />
        </service>"""
    elif app_type == "tastatura":
        components = f"""
        <service
            android:name=".PythonKeyboardService"
            android:label="{name}"
            android:permission="android.permission.BIND_INPUT_METHOD"
            android:exported="true">
            <intent-filter>
                <action android:name="android.view.InputMethod" />
            </intent-filter>
            <meta-data
                android:name="android.view.im"
                android:resource="@xml/method" />
        </service>"""
    elif app_type == "widget":
        components = f"""
        <receiver
            android:name=".WidgetProvider"
            android:label="{name}"
            android:exported="false">
            <intent-filter>
                <action android:name="android.appwidget.action.APPWIDGET_UPDATE" />
            </intent-filter>
            <meta-data
                android:name="android.appwidget.provider"
                android:resource="@xml/widget_info" />
        </receiver>"""
    return f'''<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">{permissions}

    <application
        android:name="com.chaquo.python.android.PyApplication"
        android:label="{name}"
        android:theme="@android:style/Theme.Material.Light.NoActionBar"
        android:supportsRtl="true">
        <activity
            android:name=".MainActivity"
            android:exported="true"
            android:resizeableActivity="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>{components}
    </application>
</manifest>
'''


_MAIN_ACTIVITY_JAVA = r'''package __PACKAGE__;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.view.View;
import android.view.inputmethod.InputMethodManager;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ListView;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;

/**
 * Ecran fix al fabricii AutoDev: citește ui.json din assets, desenează
 * elementele și cheamă funcțiile Python din main.py prin Chaquopy.
 * Generat de robotul python_android.py — nu se editează de mână.
 */
public class MainActivity extends Activity {
    private final Map<String, EditText> inputs = new HashMap<>();
    private final Map<String, TextView> texts = new HashMap<>();
    private final Map<String, CheckBox> checks = new HashMap<>();
    private final Map<String, ArrayAdapter<String>> lists = new HashMap<>();
    private final Map<String, ProgressBar> progresses = new HashMap<>();
    // Tema aleasă de Liviu (cinci designuri fixe ale fabricii); valorile vin
    // din ui.json -> theme_values, puse de robot la împachetare.
    private int colorBackground = Color.parseColor("#F7F9FC");
    private int colorSurface = Color.WHITE;
    private int colorText = Color.parseColor("#17202B");
    private int colorMuted = Color.parseColor("#5B6B7C");
    private int colorAccent = Color.parseColor("#1E6FDB");
    private int colorOnAccent = Color.WHITE;
    private int colorBorder = Color.parseColor("#D7E0EA");
    private int cornerDp = 10;
    private int paddingDp = 16;
    private int spacingDp = 6;
    private int titleSp = 24;
    private int textSp = 16;
    private int buttonSp = 16;
    // Selecția din listă (PR #62): rândul atins călătorește în payload
    // sub cheile canonice selected_id/selected_item/selected_text/
    // selected_index/selected_list, alături de id-urile câmpurilor.
    private String selectedId = "";
    private String selectedText = "";
    private String selectedList = "";
    private int selectedIndex = -1;
    private String fontFamily = "sans";
    private String appType = "normal";

    private void readTheme(JSONObject ui) {
        appType = ui.optString("app_type", "normal");
        JSONObject t = ui.optJSONObject("theme_values");
        if (t == null) return;
        colorBackground = Color.parseColor(t.optString("background", "#F7F9FC"));
        colorSurface = Color.parseColor(t.optString("surface", "#FFFFFF"));
        colorText = Color.parseColor(t.optString("text", "#17202B"));
        colorMuted = Color.parseColor(t.optString("muted", "#5B6B7C"));
        colorAccent = Color.parseColor(t.optString("accent", "#1E6FDB"));
        colorOnAccent = Color.parseColor(t.optString("on_accent", "#FFFFFF"));
        colorBorder = Color.parseColor(t.optString("border", "#D7E0EA"));
        cornerDp = t.optInt("corner_dp", 10);
        paddingDp = t.optInt("padding_dp", 16);
        spacingDp = t.optInt("spacing_dp", 6);
        titleSp = t.optInt("title_sp", 24);
        textSp = t.optInt("text_sp", 16);
        buttonSp = t.optInt("button_sp", 16);
        fontFamily = t.optString("font", "sans");
    }

    private Typeface font(boolean bold) {
        return Typeface.create(fontFamily, bold ? Typeface.BOLD : Typeface.NORMAL);
    }

    private GradientDrawable rounded(int fill, int stroke) {
        GradientDrawable d = new GradientDrawable();
        d.setColor(fill);
        d.setCornerRadius(dp(cornerDp));
        if (stroke != 0) d.setStroke(Math.max(1, dp(1)), stroke);
        return d;
    }

    private void addTypeHelper(LinearLayout root) {
        // Butonul de pornire al tipului ales: bulă / tastatură / widget.
        if ("normal".equals(appType)) return;
        Button helper = new Button(this);
        helper.setTextColor(colorOnAccent);
        helper.setTextSize(buttonSp);
        helper.setTypeface(font(true));
        helper.setBackground(rounded(colorAccent, 0));
        helper.setAllCaps(false);
        if ("bula".equals(appType)) {
            helper.setText("Pornește bula plutitoare");
            helper.setOnClickListener(v -> startBubble());
        } else if ("tastatura".equals(appType)) {
            helper.setText("Activează tastatura (Setări)");
            helper.setOnClickListener(v -> {
                startActivity(new Intent(Settings.ACTION_INPUT_METHOD_SETTINGS));
                Toast.makeText(this,
                        "Activează tastatura aplicației, apoi alege-o ca tastatură curentă.",
                        Toast.LENGTH_LONG).show();
            });
        } else if ("widget".equals(appType)) {
            helper.setText("Cum adaug widgetul?");
            helper.setOnClickListener(v -> Toast.makeText(this,
                    "Apasă lung pe ecranul principal → Widgeturi → alege aplicația.",
                    Toast.LENGTH_LONG).show());
        } else {
            return;
        }
        root.addView(helper, params());
    }

    private void startBubble() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M
                && !Settings.canDrawOverlays(this)) {
            Toast.makeText(this,
                    "Bula are nevoie de permisiunea «Afișare peste alte aplicații». "
                            + "O acorzi tu din Setări, apoi apeși din nou butonul.",
                    Toast.LENGTH_LONG).show();
            Intent intent = new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:" + getPackageName()));
            startActivity(intent);
            return;
        }
        Intent service = new Intent(this, BubbleService.class);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            startForegroundService(service);
        } else {
            startService(service);
        }
        Toast.makeText(this, "Bula e pornită: o muți cu degetul, apeși pe ea "
                + "pentru miniatură, apăsare lungă o închide.", Toast.LENGTH_LONG).show();
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        try {
            JSONObject ui = new JSONObject(readAsset("ui.json"));
            readTheme(ui);
            setTitle(ui.optString("title", "Aplicație"));
            ScrollView scroll = new ScrollView(this);
            scroll.setBackgroundColor(colorBackground);
            LinearLayout root = new LinearLayout(this);
            root.setOrientation(LinearLayout.VERTICAL);
            root.setBackgroundColor(colorBackground);
            int pad = dp(paddingDp);
            root.setPadding(pad, pad, pad, pad);
            scroll.addView(root);
            addTypeHelper(root);
            JSONArray elements = ui.optJSONArray("elements");
            if (elements != null) {
                for (int i = 0; i < elements.length(); i++) {
                    addElement(root, elements.optJSONObject(i));
                }
            }
            setContentView(scroll);
            String onStart = ui.optString("on_start", "");
            if (!onStart.isEmpty()) {
                runAction(onStart);
            }
        } catch (Exception e) {
            TextView error = new TextView(this);
            error.setText("Eroare la pornire: " + e.getMessage());
            setContentView(error);
        }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private LinearLayout.LayoutParams params() {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        p.setMargins(0, dp(spacingDp), 0, dp(spacingDp));
        return p;
    }

    private void addElement(LinearLayout root, JSONObject el) {
        if (el == null) return;
        String type = el.optString("type", "text");
        String id = el.optString("id", "");
        String text = el.optString("text", "");
        switch (type) {
            case "title": {
                TextView view = new TextView(this);
                view.setText(text);
                view.setTextSize(titleSp);
                view.setTextColor(colorText);
                view.setTypeface(font(true));
                root.addView(view, params());
                if (!id.isEmpty()) texts.put(id, view);
                break;
            }
            case "input": {
                EditText view = new EditText(this);
                view.setHint(el.optString("hint", text));
                view.setTextColor(colorText);
                view.setHintTextColor(colorMuted);
                view.setTextSize(textSp);
                view.setTypeface(font(false));
                view.setBackground(rounded(colorSurface, colorBorder));
                view.setPadding(dp(12), dp(10), dp(12), dp(10));
                if (el.optBoolean("multiline", false)) {
                    view.setMinLines(3);
                }
                root.addView(view, params());
                if (!id.isEmpty()) inputs.put(id, view);
                break;
            }
            case "button": {
                Button view = new Button(this);
                view.setText(text.isEmpty() ? id : text);
                view.setTextColor(colorOnAccent);
                view.setTextSize(buttonSp);
                view.setTypeface(font(true));
                view.setAllCaps(false);
                view.setBackground(rounded(colorAccent, 0));
                final String action = el.optString("action", "");
                view.setOnClickListener(v -> runAction(action));
                root.addView(view, params());
                break;
            }
            case "checkbox": {
                CheckBox view = new CheckBox(this);
                view.setText(text);
                view.setTextColor(colorText);
                view.setTextSize(textSp);
                view.setTypeface(font(false));
                view.setChecked(el.optBoolean("checked", false));
                final String action = el.optString("action", "");
                if (!action.isEmpty()) {
                    view.setOnCheckedChangeListener((v, checked) -> runAction(action));
                }
                root.addView(view, params());
                if (!id.isEmpty()) checks.put(id, view);
                break;
            }
            case "list": {
                ListView view = new ListView(this);
                ArrayAdapter<String> adapter = new ArrayAdapter<>(
                        this, android.R.layout.simple_list_item_1, new ArrayList<>());
                view.setAdapter(adapter);
                view.setChoiceMode(ListView.CHOICE_MODE_SINGLE);
                final String listId = id;
                final String listAction = el.optString("action", "");
                view.setOnItemClickListener((parent, row, position, rowId) -> {
                    Object item = parent.getItemAtPosition(position);
                    selectedText = item == null ? "" : item.toString();
                    selectedId = selectedText;
                    selectedIndex = position;
                    selectedList = listId;
                    view.setItemChecked(position, true);
                    if (!listAction.isEmpty()) runAction(listAction);
                });
                LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT, dp(280));
                p.setMargins(0, dp(6), 0, dp(6));
                root.addView(view, p);
                if (!id.isEmpty()) lists.put(id, adapter);
                break;
            }
            case "progress": {
                ProgressBar view = new ProgressBar(
                        this, null, android.R.attr.progressBarStyleHorizontal);
                view.setMax(100);
                view.setVisibility(View.GONE);
                root.addView(view, params());
                if (!id.isEmpty()) progresses.put(id, view);
                break;
            }
            case "spacer": {
                View view = new View(this);
                root.addView(view, new LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT, dp(16)));
                break;
            }
            default: {
                TextView view = new TextView(this);
                view.setText(text);
                view.setTextSize(textSp);
                view.setTextColor(colorText);
                view.setTypeface(font(false));
                root.addView(view, params());
                if (!id.isEmpty()) texts.put(id, view);
                break;
            }
        }
    }

    private String readAsset(String name) throws Exception {
        StringBuilder sb = new StringBuilder();
        try (InputStream in = getAssets().open(name);
             BufferedReader reader = new BufferedReader(
                     new InputStreamReader(in, StandardCharsets.UTF_8))) {
            String line;
            while ((line = reader.readLine()) != null) {
                sb.append(line).append('\n');
            }
        }
        return sb.toString();
    }

    private String collectValues() {
        JSONObject values = new JSONObject();
        try {
            for (Map.Entry<String, EditText> e : inputs.entrySet()) {
                values.put(e.getKey(), e.getValue().getText().toString());
            }
            for (Map.Entry<String, CheckBox> e : checks.entrySet()) {
                values.put(e.getKey(), e.getValue().isChecked());
            }
            if (!lists.isEmpty()) {
                values.put("selected_id", selectedId);
                values.put("selected_item", selectedText);
                values.put("selected_text", selectedText);
                values.put("selected_index", selectedIndex);
                values.put("selected_list", selectedList);
            }
        } catch (Exception ignored) {
        }
        return values.toString();
    }

    private void runAction(String action) {
        if (action == null || action.isEmpty()) return;
        final String values = collectValues();
        new Thread(() -> {
            String result;
            try {
                PyObject module = Python.getInstance().getModule("main");
                PyObject answer = module.callAttr(action, values);
                result = answer == null ? "{}" : answer.toString();
            } catch (Exception e) {
                result = "{\"toast\": \"Eroare Python: "
                        + String.valueOf(e.getMessage()).replace("\"", "'") + "\"}";
            }
            final String finalResult = result;
            runOnUiThread(() -> applyResult(finalResult));
        }).start();
    }

    private void applyResult(String resultJson) {
        try {
            JSONObject result = new JSONObject(resultJson);
            JSONObject setText = result.optJSONObject("set_text");
            if (setText != null) {
                Iterator<String> keys = setText.keys();
                while (keys.hasNext()) {
                    String id = keys.next();
                    TextView view = texts.get(id);
                    if (view != null) view.setText(setText.optString(id, ""));
                    EditText input = inputs.get(id);
                    if (input != null) input.setText(setText.optString(id, ""));
                }
            }
            JSONObject setList = result.optJSONObject("set_list");
            if (setList != null) {
                Iterator<String> keys = setList.keys();
                while (keys.hasNext()) {
                    String id = keys.next();
                    ArrayAdapter<String> adapter = lists.get(id);
                    JSONArray items = setList.optJSONArray(id);
                    if (adapter != null && items != null) {
                        List<String> rows = new ArrayList<>();
                        for (int i = 0; i < items.length(); i++) {
                            rows.add(items.optString(i, ""));
                        }
                        adapter.clear();
                        adapter.addAll(rows);
                        adapter.notifyDataSetChanged();
                    }
                }
            }
            JSONObject setProgress = result.optJSONObject("set_progress");
            if (setProgress != null) {
                Iterator<String> keys = setProgress.keys();
                while (keys.hasNext()) {
                    String id = keys.next();
                    ProgressBar bar = progresses.get(id);
                    if (bar != null) {
                        int value = setProgress.optInt(id, 0);
                        bar.setVisibility(value > 0 && value < 100
                                ? View.VISIBLE : View.GONE);
                        bar.setProgress(Math.max(0, Math.min(100, value)));
                    }
                }
            }
            String toast = result.optString("toast", "");
            if (!toast.isEmpty()) {
                Toast.makeText(this, toast, Toast.LENGTH_LONG).show();
            }
        } catch (Exception e) {
            Toast.makeText(this, "Răspuns Python neînțeles: " + e.getMessage(),
                    Toast.LENGTH_LONG).show();
        }
    }
}
'''



_BUBBLE_SERVICE_JAVA = r'''package __PACKAGE__;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.IBinder;
import android.provider.Settings;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;

/**
 * Bula plutitoare a fabricii: cerc mutabil peste alte aplicații (overlay cu
 * permisiunea specială SYSTEM_ALERT_WINDOW, acordată de utilizator din
 * Setări). Apăsare = aplicația în miniatură (panou cu butoanele din
 * ui.json, acțiuni Python), apăsare lungă pe bulă = închidere.
 * Generat de robotul python_android.py — nu se editează de mână.
 */
public class BubbleService extends Service {
    private WindowManager windowManager;
    private TextView bubble;
    private LinearLayout panel;
    private TextView panelResult;
    private WindowManager.LayoutParams bubbleParams;
    private WindowManager.LayoutParams panelParams;
    private JSONObject ui;
    private int colorAccent = Color.parseColor("#1E6FDB");
    private int colorOnAccent = Color.WHITE;
    private int colorSurface = Color.WHITE;
    private int colorText = Color.parseColor("#17202B");
    private int cornerDp = 14;

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        startAsForeground();
        if (bubble == null) {
            try {
                ui = new JSONObject(readAsset("ui.json"));
                JSONObject t = ui.optJSONObject("theme_values");
                if (t != null) {
                    colorAccent = Color.parseColor(t.optString("accent", "#1E6FDB"));
                    colorOnAccent = Color.parseColor(t.optString("on_accent", "#FFFFFF"));
                    colorSurface = Color.parseColor(t.optString("surface", "#FFFFFF"));
                    colorText = Color.parseColor(t.optString("text", "#17202B"));
                    cornerDp = t.optInt("corner_dp", 14);
                }
            } catch (Exception ignored) {
                ui = new JSONObject();
            }
            showBubble();
        }
        return START_STICKY;
    }

    private void startAsForeground() {
        String channelId = "bula_plutitoare";
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                    channelId, "Bulă plutitoare", NotificationManager.IMPORTANCE_LOW);
            NotificationManager manager = getSystemService(NotificationManager.class);
            if (manager != null) manager.createNotificationChannel(channel);
        }
        Notification.Builder builder = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(this, channelId)
                : new Notification.Builder(this);
        Notification notification = builder
                .setContentTitle("Bula plutitoare e pornită")
                .setContentText("Apasă pe bulă pentru miniatură; apăsare lungă o închide.")
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .build();
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(1, notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        } else {
            startForeground(1, notification);
        }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private int overlayType() {
        return Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                : WindowManager.LayoutParams.TYPE_PHONE;
    }

    private GradientDrawable circle(int fill) {
        GradientDrawable d = new GradientDrawable();
        d.setShape(GradientDrawable.OVAL);
        d.setColor(fill);
        return d;
    }

    private GradientDrawable rounded(int fill) {
        GradientDrawable d = new GradientDrawable();
        d.setColor(fill);
        d.setCornerRadius(dp(cornerDp));
        return d;
    }

    private void showBubble() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M
                && !Settings.canDrawOverlays(this)) {
            Toast.makeText(this, "Lipsește permisiunea «Afișare peste alte aplicații».",
                    Toast.LENGTH_LONG).show();
            stopSelf();
            return;
        }
        windowManager = (WindowManager) getSystemService(WINDOW_SERVICE);
        bubble = new TextView(this);
        String title = ui.optString("title", "Aplicație");
        bubble.setText(title.isEmpty() ? "●" : title.substring(0, 1).toUpperCase());
        bubble.setTextColor(colorOnAccent);
        bubble.setTextSize(22);
        bubble.setGravity(Gravity.CENTER);
        bubble.setBackground(circle(colorAccent));
        bubbleParams = new WindowManager.LayoutParams(
                dp(60), dp(60), overlayType(),
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE,
                PixelFormat.TRANSLUCENT);
        bubbleParams.gravity = Gravity.TOP | Gravity.START;
        bubbleParams.x = dp(16);
        bubbleParams.y = dp(160);
        bubble.setOnTouchListener(new View.OnTouchListener() {
            private int startX;
            private int startY;
            private float touchX;
            private float touchY;
            private long downAt;
            private boolean moved;

            @Override
            public boolean onTouch(View v, MotionEvent event) {
                switch (event.getAction()) {
                    case MotionEvent.ACTION_DOWN:
                        startX = bubbleParams.x;
                        startY = bubbleParams.y;
                        touchX = event.getRawX();
                        touchY = event.getRawY();
                        downAt = System.currentTimeMillis();
                        moved = false;
                        return true;
                    case MotionEvent.ACTION_MOVE:
                        int dx = Math.round(event.getRawX() - touchX);
                        int dy = Math.round(event.getRawY() - touchY);
                        if (Math.abs(dx) > dp(6) || Math.abs(dy) > dp(6)) moved = true;
                        bubbleParams.x = startX + dx;
                        bubbleParams.y = startY + dy;
                        windowManager.updateViewLayout(bubble, bubbleParams);
                        if (panel != null) {
                            panelParams.x = bubbleParams.x;
                            panelParams.y = bubbleParams.y + dp(68);
                            windowManager.updateViewLayout(panel, panelParams);
                        }
                        return true;
                    case MotionEvent.ACTION_UP:
                        long held = System.currentTimeMillis() - downAt;
                        if (!moved && held > 700) {
                            stopSelf();
                        } else if (!moved) {
                            togglePanel();
                        }
                        return true;
                    default:
                        return false;
                }
            }
        });
        windowManager.addView(bubble, bubbleParams);
    }

    private void togglePanel() {
        if (panel != null) {
            windowManager.removeView(panel);
            panel = null;
            return;
        }
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setBackground(rounded(colorSurface));
        int pad = dp(14);
        content.setPadding(pad, pad, pad, pad);
        TextView titleView = new TextView(this);
        titleView.setText(ui.optString("title", "Aplicație"));
        titleView.setTextColor(colorText);
        titleView.setTextSize(19);
        content.addView(titleView);
        panelResult = new TextView(this);
        panelResult.setTextColor(colorText);
        panelResult.setTextSize(15);
        content.addView(panelResult);
        JSONArray elements = ui.optJSONArray("elements");
        if (elements != null) {
            for (int i = 0; i < elements.length(); i++) {
                JSONObject el = elements.optJSONObject(i);
                if (el == null || !"button".equals(el.optString("type"))) continue;
                Button button = new Button(this);
                button.setText(el.optString("text", el.optString("id", "Buton")));
                button.setTextColor(colorOnAccent);
                button.setAllCaps(false);
                button.setBackground(rounded(colorAccent));
                final String action = el.optString("action", "");
                button.setOnClickListener(v -> runAction(action));
                content.addView(button);
            }
        }
        Button openFull = new Button(this);
        openFull.setText("Deschide aplicația întreagă");
        openFull.setAllCaps(false);
        openFull.setOnClickListener(v -> {
            Intent launch = new Intent(this, MainActivity.class);
            launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(launch);
        });
        content.addView(openFull);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(content);
        panel = new LinearLayout(this);
        panel.addView(scroll);
        panelParams = new WindowManager.LayoutParams(
                dp(300), WindowManager.LayoutParams.WRAP_CONTENT, overlayType(),
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE,
                PixelFormat.TRANSLUCENT);
        panelParams.gravity = Gravity.TOP | Gravity.START;
        panelParams.x = bubbleParams.x;
        panelParams.y = bubbleParams.y + dp(68);
        windowManager.addView(panel, panelParams);
    }

    private void runAction(String action) {
        if (action == null || action.isEmpty()) return;
        new Thread(() -> {
            String text;
            try {
                PyObject module = Python.getInstance().getModule("main");
                PyObject answer = module.callAttr(action, "{}");
                JSONObject result = new JSONObject(
                        answer == null ? "{}" : answer.toString());
                String toast = result.optString("toast", "");
                JSONObject setText = result.optJSONObject("set_text");
                StringBuilder sb = new StringBuilder();
                if (setText != null) {
                    java.util.Iterator<String> keys = setText.keys();
                    while (keys.hasNext()) {
                        String id = keys.next();
                        if (sb.length() > 0) sb.append('\n');
                        sb.append(setText.optString(id, ""));
                    }
                }
                if (!toast.isEmpty()) {
                    if (sb.length() > 0) sb.append('\n');
                    sb.append(toast);
                }
                text = sb.toString();
            } catch (Exception e) {
                text = "Eroare Python: " + e.getMessage();
            }
            final String finalText = text;
            if (panelResult != null) {
                panelResult.post(() -> panelResult.setText(finalText));
            }
        }).start();
    }

    private String readAsset(String name) throws Exception {
        StringBuilder sb = new StringBuilder();
        try (InputStream in = getAssets().open(name);
             BufferedReader reader = new BufferedReader(
                     new InputStreamReader(in, StandardCharsets.UTF_8))) {
            String line;
            while ((line = reader.readLine()) != null) {
                sb.append(line).append('\n');
            }
        }
        return sb.toString();
    }

    @Override
    public void onDestroy() {
        if (windowManager != null) {
            if (panel != null) windowManager.removeView(panel);
            if (bubble != null) windowManager.removeView(bubble);
        }
        panel = null;
        bubble = null;
        super.onDestroy();
    }
}
'''

_KEYBOARD_SERVICE_JAVA = r'''package __PACKAGE__;

import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.inputmethodservice.InputMethodService;
import android.view.View;
import android.view.inputmethod.InputConnection;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.Toast;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;

/**
 * Tastatura fabricii: serviciu IME fix, taste desenate din șablon, logica
 * opțională în Python (on_key în main.py). Fără on_key tastele scriu normal.
 * Generat de robotul python_android.py — nu se editează de mână.
 */
public class PythonKeyboardService extends InputMethodService {
    private boolean shift = false;
    private boolean hasOnKey = false;
    private int colorBackground = Color.parseColor("#F7F9FC");
    private int colorSurface = Color.WHITE;
    private int colorText = Color.parseColor("#17202B");
    private int colorAccent = Color.parseColor("#1E6FDB");
    private int colorOnAccent = Color.WHITE;
    private int cornerDp = 10;

    @Override
    public View onCreateInputView() {
        readTheme();
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(colorBackground);
        int pad = dp(6);
        root.setPadding(pad, pad, pad, pad);
        String[] rows = {"1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm"};
        for (String row : rows) {
            LinearLayout line = new LinearLayout(this);
            line.setOrientation(LinearLayout.HORIZONTAL);
            for (int i = 0; i < row.length(); i++) {
                line.addView(keyButton(String.valueOf(row.charAt(i)), 1f));
            }
            root.addView(line);
        }
        LinearLayout bottom = new LinearLayout(this);
        bottom.setOrientation(LinearLayout.HORIZONTAL);
        bottom.addView(keyButton("⇧", 1.4f));
        bottom.addView(keyButton("spațiu", 4f));
        bottom.addView(keyButton("⌫", 1.4f));
        bottom.addView(keyButton("⏎", 1.4f));
        root.addView(bottom);
        return root;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void readTheme() {
        try {
            StringBuilder sb = new StringBuilder();
            try (InputStream in = getAssets().open("ui.json");
                 BufferedReader reader = new BufferedReader(
                         new InputStreamReader(in, StandardCharsets.UTF_8))) {
                String line;
                while ((line = reader.readLine()) != null) sb.append(line);
            }
            JSONObject ui = new JSONObject(sb.toString());
            hasOnKey = !ui.optString("on_key", "").isEmpty();
            JSONObject t = ui.optJSONObject("theme_values");
            if (t != null) {
                colorBackground = Color.parseColor(t.optString("background", "#F7F9FC"));
                colorSurface = Color.parseColor(t.optString("surface", "#FFFFFF"));
                colorText = Color.parseColor(t.optString("text", "#17202B"));
                colorAccent = Color.parseColor(t.optString("accent", "#1E6FDB"));
                colorOnAccent = Color.parseColor(t.optString("on_accent", "#FFFFFF"));
                cornerDp = t.optInt("corner_dp", 10);
            }
        } catch (Exception ignored) {
        }
    }

    private Button keyButton(String label, float weight) {
        Button button = new Button(this);
        button.setText(label);
        button.setAllCaps(false);
        button.setTextSize(16);
        boolean special = label.length() > 1 || "⇧⌫⏎".contains(label);
        button.setTextColor(special ? colorOnAccent : colorText);
        GradientDrawable bg = new GradientDrawable();
        bg.setColor(special ? colorAccent : colorSurface);
        bg.setCornerRadius(dp(cornerDp));
        button.setBackground(bg);
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(
                0, dp(52), weight);
        p.setMargins(dp(2), dp(2), dp(2), dp(2));
        button.setLayoutParams(p);
        button.setOnClickListener(v -> onKey(label));
        return button;
    }

    private void onKey(String label) {
        InputConnection ic = getCurrentInputConnection();
        if (ic == null) return;
        if ("⇧".equals(label)) {
            shift = !shift;
            setInputView(onCreateInputView());
            return;
        }
        String key = label;
        if ("spațiu".equals(label)) key = " ";
        else if ("⌫".equals(label)) key = "backspace";
        else if ("⏎".equals(label)) key = "enter";
        else if (shift && label.length() == 1) key = label.toUpperCase();
        if (hasOnKey) {
            try {
                PyObject module = Python.getInstance().getModule("main");
                JSONObject values = new JSONObject();
                values.put("key", key);
                PyObject answer = module.callAttr("on_key", values.toString());
                JSONObject result = new JSONObject(
                        answer == null ? "{}" : answer.toString());
                if (result.optBoolean("delete", false)) {
                    ic.deleteSurroundingText(1, 0);
                }
                String insert = result.optString("insert", "");
                if (!insert.isEmpty()) ic.commitText(insert, 1);
                String toast = result.optString("toast", "");
                if (!toast.isEmpty()) {
                    Toast.makeText(this, toast, Toast.LENGTH_SHORT).show();
                }
                if (shift && label.length() == 1) {
                    shift = false;
                    setInputView(onCreateInputView());
                }
                return;
            } catch (Exception e) {
                Toast.makeText(this, "Eroare Python la tastă: " + e.getMessage(),
                        Toast.LENGTH_SHORT).show();
                // Cădem pe scrierea normală, tastatura nu rămâne moartă.
            }
        }
        if ("backspace".equals(key)) {
            ic.deleteSurroundingText(1, 0);
        } else if ("enter".equals(key)) {
            ic.commitText("\n", 1);
        } else {
            ic.commitText(key, 1);
        }
        if (shift && label.length() == 1) {
            shift = false;
            setInputView(onCreateInputView());
        }
    }
}
'''

_WIDGET_PROVIDER_JAVA = r'''package __PACKAGE__;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.Context;
import android.content.Intent;
import android.widget.RemoteViews;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import org.json.JSONObject;

/**
 * Widgetul fabricii pe ecranul principal: titlu + text (din Python,
 * widget_text în main.py, dacă există), apăsare = deschide aplicația.
 * Generat de robotul python_android.py — nu se editează de mână.
 */
public class WidgetProvider extends AppWidgetProvider {
    @Override
    public void onUpdate(Context context, AppWidgetManager manager, int[] widgetIds) {
        String text = "";
        try {
            PyObject module = Python.getInstance().getModule("main");
            PyObject answer = module.callAttr("widget_text", "{}");
            JSONObject result = new JSONObject(
                    answer == null ? "{}" : answer.toString());
            JSONObject setText = result.optJSONObject("set_text");
            if (setText != null) {
                text = setText.optString("widget_text", "");
            }
            if (text.isEmpty()) text = result.optString("text", "");
        } catch (Exception ignored) {
            // Fără widget_text în Python, widgetul arată titlul aplicației.
        }
        for (int widgetId : widgetIds) {
            RemoteViews views = new RemoteViews(
                    context.getPackageName(), R.layout.widget_layout);
            if (!text.isEmpty()) {
                views.setTextViewText(R.id.widget_text, text);
            }
            Intent launch = new Intent(context, MainActivity.class);
            PendingIntent pending = PendingIntent.getActivity(
                    context, 0, launch,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            views.setOnClickPendingIntent(R.id.widget_root, pending);
            manager.updateAppWidget(widgetId, views);
        }
    }
}
'''

@dataclass
class PackageResult:
    status: str  # "ok" | "skipped" | "failed"
    summary: str
    apk_path: Optional[Path] = None
    output: str = ""
    template_failure: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _copy_python_sources(project_dir: Path, dest: Path) -> list[str]:
    copied: list[str] = []
    skip_dirs = {".git", "venv", ".venv", "__pycache__", ".autodev", "build",
                 "dist", "node_modules"}
    for path in sorted(project_dir.rglob("*.py")):
        rel = path.relative_to(project_dir)
        if any(part in skip_dirs for part in rel.parts):
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        copied.append(rel.as_posix())
    return copied


def _copy_wrapper(template_dir: Optional[Path], dest: Path) -> bool:
    """Copiază gradlew + jar-ul wrapper din matrița existentă; False dacă lipsește."""
    if not template_dir:
        return False
    gradlew = template_dir / "gradlew"
    wrapper_jar = template_dir / "gradle" / "wrapper" / "gradle-wrapper.jar"
    if not gradlew.is_file() or not wrapper_jar.is_file():
        return False
    shutil.copyfile(gradlew, dest / "gradlew")
    (dest / "gradlew").chmod(0o755)
    bat = template_dir / "gradlew.bat"
    if bat.is_file():
        shutil.copyfile(bat, dest / "gradlew.bat")
    jar_dest = dest / "gradle" / "wrapper" / "gradle-wrapper.jar"
    jar_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(wrapper_jar, jar_dest)
    _write(dest / "gradle" / "wrapper" / "gradle-wrapper.properties",
           "distributionBase=GRADLE_USER_HOME\n"
           "distributionPath=wrapper/dists\n"
           f"distributionUrl=https\\://services.gradle.org/distributions/gradle-{GRADLE_VERSION}-bin.zip\n"
           "zipStoreBase=GRADLE_USER_HOME\n"
           "zipStorePath=wrapper/dists\n")
    return True


def _main_activity_java(package: str, app_type: str) -> str:
    """PR #55: MainActivity per tipul ales.

    Cazul real (2026-12-26 11:15, tip Normală): șablonul comun referă
    BubbleService în startBubble(), dar BubbleService.java se scrie doar
    la tipul bulă -> «cannot find symbol BubbleService» la compilare.
    La celelalte tipuri metoda și referința dispar complet; la bulă
    rămân, cu fișierul generat alături."""
    java = _MAIN_ACTIVITY_JAVA.replace("__PACKAGE__", package)
    if app_type == "bula":
        return java
    java = java.replace("helper.setOnClickListener(v -> startBubble());",
                        "helper.setOnClickListener(v -> {});")
    start = java.find("    private void startBubble() {")
    if start >= 0:
        end = java.find("\n    @Override", start)
        if end > start:
            java = java[:start] + java[end + 1:]
    return java

def generate_template(project_dir: str | Path, convention: ConventionResult,
                      template_dir: Optional[Path] = None) -> Path:
    """Generează proiectul Android-șablon în .autodev/python-android/."""
    base = Path(project_dir)
    dest = base / GENERATED_REL
    app = convention.app
    package = str(app.get("package"))
    has_requirements = (base / "requirements.txt").is_file()

    _write(dest / "settings.gradle.kts", _settings_gradle(str(app.get("name") or "")))
    _write(dest / "build.gradle.kts", _root_build_gradle())
    _write(dest / "gradle.properties",
           "org.gradle.jvmargs=-Xmx2g -Dfile.encoding=UTF-8\n")
    _write(dest / "app" / "build.gradle.kts", _app_build_gradle(app, has_requirements))
    _write(dest / "app" / "src" / "main" / "AndroidManifest.xml", _manifest(app))
    java_dir = dest / "app" / "src" / "main" / "java" / Path(*package.split("."))
    app_type = convention.app_type
    _write(java_dir / "MainActivity.java",
           _main_activity_java(package, app_type))
    # Șablonul fix al tipului ales de Liviu (doar piesa tipului, nu toate).
    res_dir = dest / "app" / "src" / "main" / "res"
    if app_type == "bula":
        _write(java_dir / "BubbleService.java",
               _BUBBLE_SERVICE_JAVA.replace("__PACKAGE__", package))
    elif app_type == "tastatura":
        _write(java_dir / "PythonKeyboardService.java",
               _KEYBOARD_SERVICE_JAVA.replace("__PACKAGE__", package))
        _write(res_dir / "xml" / "method.xml",
               '<?xml version="1.0" encoding="utf-8"?>\n'
               '<input-method xmlns:android="http://schemas.android.com/apk/res/android">\n'
               '    <subtype\n'
               f'        android:label="{_xml_escape(app.get("name") or "Tastatură")}"\n'
               '        android:imeSubtypeLocale="ro_RO"\n'
               '        android:imeSubtypeMode="keyboard" />\n'
               '</input-method>\n')
    elif app_type == "widget":
        _write(java_dir / "WidgetProvider.java",
               _WIDGET_PROVIDER_JAVA.replace("__PACKAGE__", package))
        theme = theme_values(convention.theme)
        _write(res_dir / "layout" / "widget_layout.xml",
               '<?xml version="1.0" encoding="utf-8"?>\n'
               '<LinearLayout xmlns:android="http://schemas.android.com/apk/res/android"\n'
               '    android:id="@+id/widget_root"\n'
               '    android:layout_width="match_parent"\n'
               '    android:layout_height="match_parent"\n'
               '    android:orientation="vertical"\n'
               f'    android:background="{theme["surface"]}"\n'
               '    android:padding="14dp">\n'
               '    <TextView\n'
               '        android:id="@+id/widget_title"\n'
               '        android:layout_width="match_parent"\n'
               '        android:layout_height="wrap_content"\n'
               f'        android:text="{_xml_escape(app.get("name") or "Aplicație")}"\n'
               f'        android:textColor="{theme["text"]}"\n'
               '        android:textSize="17sp"\n'
               '        android:textStyle="bold" />\n'
               '    <TextView\n'
               '        android:id="@+id/widget_text"\n'
               '        android:layout_width="match_parent"\n'
               '        android:layout_height="wrap_content"\n'
               '        android:text="Apasă pentru a deschide aplicația"\n'
               f'        android:textColor="{theme["muted"]}"\n'
               '        android:textSize="14sp" />\n'
               '</LinearLayout>\n')
        _write(res_dir / "xml" / "widget_info.xml",
               '<?xml version="1.0" encoding="utf-8"?>\n'
               '<appwidget-provider xmlns:android="http://schemas.android.com/apk/res/android"\n'
               '    android:minWidth="180dp"\n'
               '    android:minHeight="80dp"\n'
               '    android:targetCellWidth="3"\n'
               '    android:targetCellHeight="2"\n'
               '    android:updatePeriodMillis="1800000"\n'
               '    android:initialLayout="@layout/widget_layout"\n'
               '    android:resizeMode="horizontal|vertical"\n'
               '    android:widgetCategory="home_screen" />\n')
    assets = dest / "app" / "src" / "main" / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    # Copia din assets poartă alegerea rezolvată (tip + valori de temă);
    # ui.json-ul lui Liviu/modelului rămâne neatins pe disc.
    ui_assets = dict(convention.ui)
    ui_assets["app_type"] = convention.app_type
    ui_assets["theme"] = convention.theme
    ui_assets["theme_values"] = theme_values(convention.theme)
    _write(assets / "ui.json", json.dumps(ui_assets, ensure_ascii=False, indent=2))
    _copy_python_sources(base, dest / "app" / "src" / "main" / "python")
    if has_requirements:
        shutil.copyfile(base / "requirements.txt", dest / "app" / "requirements.txt")
    _copy_wrapper(template_dir, dest)
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if not sdk and (Path.home() / "Android" / "Sdk").is_dir():
        sdk = str(Path.home() / "Android" / "Sdk")
    if sdk:
        _write(dest / "local.properties", f"sdk.dir={sdk}\n")
    return dest


def package_python_android(project_dir: str | Path, emit: Emit,
                           template_dir: Optional[Path] = None,
                           run_build: bool = True,
                           timeout: int = 1800,
                           cancel: Optional[threading.Event] = None) -> PackageResult:
    """Validează, generează șablonul și compilează APK-ul. Raportare cinstită:
    fără gradlew build-ul e SĂRIT (nu succes), fără APK după build e eșec."""
    base = Path(project_dir)
    emit("🤖🐍 Robotul Android (Python -> APK): verific convenția "
         "(main.py + ui.json + app.json)…")
    # PR #54: întâi legăm acțiunile lipsă (alias/stub), apoi judecăm.
    link_missing_actions(base, emit)
    link_untriggered_actions(base, emit)
    link_payload_keys(base, emit)
    link_return_keys(base, emit)
    convention = validate_convention(base)
    if not convention.ok:
        for problem in convention.problems:
            emit(f"✘ {problem}")
        return PackageResult(
            "failed",
            "Convenția Android (Python) nu e respectată: "
            + "; ".join(convention.problems))
    emit(f"✔ Convenție bună: {len(convention.actions)} acțiune(i) legate de funcții din main.py.")
    emit(f"🎨 Tip ales: {APP_TYPES[convention.app_type]['label']} · "
         f"Design: {THEMES[convention.theme]['label']}. "
         f"{APP_TYPES[convention.app_type]['permission']}")

    dest = generate_template(base, convention, template_dir)
    emit(f"🤖 Șablon Android fix generat în {GENERATED_REL}/ "
         f"(tip «{convention.app_type}», design «{convention.theme}», "
         f"Chaquopy {CHAQUOPY_VERSION}, Python {PYTHON_VERSION} în APK).")
    if not run_build:
        return PackageResult("skipped",
                             "Șablon generat; compilarea APK a fost sărită la cerere.")

    gradlew_name = "gradlew.bat" if os.name == "nt" else "gradlew"
    gradlew = dest / gradlew_name
    if gradlew.is_file():
        cmd = [str(gradlew), "assembleDebug", "--no-daemon"]
    elif shutil.which("gradle"):
        cmd = ["gradle", "assembleDebug", "--no-daemon"]
    else:
        emit("⚠ Lipsește gradlew (matrița Android nu a fost găsită) și lipsește "
             "gradle — compilarea APK e SĂRITĂ, aplicația NU e verificată.")
        return PackageResult(
            "skipped",
            "Build APK sărit: lipsește gradlew/gradle. Șablonul e generat, "
            "dar aplicația nu e verificată până la o compilare adevărată.")

    emit("🔨 Compilez APK-ul (assembleDebug)… prima dată descarcă Chaquopy și Python, poate dura.")
    output_lines: list[str] = []
    try:
        proc = subprocess.Popen(cmd, cwd=dest, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace")
    except OSError as exc:
        return PackageResult("failed", f"Nu pot porni Gradle: {exc}")
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            output_lines.append(line)
            if line:
                emit(line)
            if cancel is not None and cancel.is_set():
                proc.kill()
                return PackageResult("failed", "Compilarea APK a fost oprită de utilizator.",
                                     output="\n".join(output_lines)[-4000:])
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        return PackageResult("failed",
                             f"Compilarea APK a depășit timpul ({timeout}s).",
                             output="\n".join(output_lines)[-4000:])
    output = "\n".join(output_lines)[-4000:]
    apk = dest / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk"
    if rc != 0:
        # PR #55: eroare de compilare în Java-ul ȘABLONULUI generat
        # (MainActivity/BubbleService/...) nu e vina codului Python:
        # se numește ca atare și oprește curat, fără audit pe main.py.
        template_err = bool(re.search(
            r"(MainActivity|BubbleService|PythonKeyboardService|"
            r"WidgetProvider)\.java:\d+: error|cannot find symbol",
            output))
        if template_err:
            emit("✘ Compilarea APK a eșuat în șablonul Android generat "
                 "de fabrică (Java), nu în codul Python — opresc curat, "
                 "fără reparație pe main.py.")
            return PackageResult(
                "failed",
                "Eșec de compilare în șablonul Android al fabricii "
                "(Java generat), nu în codul Python al proiectului.",
                output=output, template_failure=True)
        emit("✘ Compilarea APK a eșuat — erorile Gradle sunt mai sus, în jurnal.")
        return PackageResult("failed", "Compilarea APK (Gradle) a eșuat.", output=output)
    if not apk.is_file():
        return PackageResult(
            "failed",
            "Gradle a raportat succes, dar APK-ul nu există pe disc — nu raportez succes fals.",
            output=output)
    emit(f"✔ APK compilat: {apk.relative_to(base)} ({apk.stat().st_size // 1024} KB). "
         "Dovada finală rămâne instalarea pe telefon.")
    return PackageResult("ok", f"APK compilat prin Chaquopy: {apk.name}.",
                         apk_path=apk, output=output)
