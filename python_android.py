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

PROJECT_TYPE = "Python-Android"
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

_PACKAGE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ACTION_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def is_python_android(project_type: str) -> bool:
    return (project_type or "").strip().lower() == PROJECT_TYPE.lower()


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
        "- ui.json describes the screen: {\"title\": \"App name\", \"elements\": "
        "[{\"id\": \"query\", \"type\": \"input\", \"hint\": \"Search\"}, "
        "{\"id\": \"go\", \"type\": \"button\", \"text\": \"Search\", \"action\": "
        "\"on_search\"}, {\"id\": \"result\", \"type\": \"text\", \"text\": \"\"}]}. "
        "Element types: title, text, input, button, list, checkbox, "
        "progress, spacer. Every button/checkbox action MUST name a function "
        "that exists in main.py. Optional \"on_start\": \"function_name\" runs "
        "once when the app opens.\n"
        "- app.json: {\"name\": \"App Name\", \"package\": \"com.autodev.appname\", "
        "\"version_name\": \"1.0\", \"version_code\": 1}. Add \"internet\": true "
        "only if the app really uses the network.\n"
        "- Pure-Python pip packages go in requirements.txt. Native packages "
        "may not exist for Android; prefer the standard library.\n"
        "- Guard long or risky work with try/except and return the error in "
        "set_text or toast instead of crashing."
    )


def architect_instructions() -> str:
    """Regulile convenției pentru arhitect (Gemini), în română."""
    return (
        "TIP SPECIAL Python-Android: muncitorul scrie DOAR Python, ui.json, "
        "app.json și opțional requirements.txt. Fabrica împachetează "
        "determinist în APK prin Chaquopy, cu șablon Android fix. Planul NU "
        "conține fișiere Kotlin/Java/XML/Gradle. Planul conține obligatoriu "
        "main.py (funcțiile de acțiune), ui.json (elemente: title, text, "
        "input, button, list, checkbox, progress, spacer; fiecare buton are "
        "\"action\" = numele unei funcții din main.py) și app.json (name, "
        "package com.autodev.<nume>, version_name, version_code). Acțiunile "
        "primesc un șir JSON cu valorile ecranului și întorc un șir JSON "
        "{\"set_text\": {...}, \"set_list\": {...}, \"toast\": \"...\"}. "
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


def validate_convention(project_dir: str | Path) -> ConventionResult:
    """Verifică determinist convenția; problemele sunt în română, pentru jurnal."""
    base = Path(project_dir)
    problems: list[str] = []
    for rel in REQUIRED_FILES:
        if not (base / rel).is_file():
            problems.append(
                f"Lipsește {rel} — convenția Python-Android cere main.py, "
                "ui.json și app.json în rădăcina proiectului.")
    if problems:
        return ConventionResult(False, problems)

    app = _read_json(base / "app.json", "app.json", problems)
    ui = _read_json(base / "ui.json", "ui.json", problems)
    functions = _main_functions(base, problems)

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
        if etype in ("button", "checkbox"):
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
    return ConventionResult(not problems, problems, app, ui, actions)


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
                     "version_name and version_code. No Android code."),
        "ui.json": ("Screen description for the fixed Android template",
                    "Write ui.json: title plus elements (title, text, input, "
                    "button, list, checkbox, progress, spacer). Every button "
                    "action names a function in main.py."),
        "main.py": ("Python entry point with the action functions",
                    "Write main.py with one function per ui.json action. Each "
                    "action takes a JSON string of screen values and returns "
                    "a JSON string with set_text/set_list/toast."),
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


def _manifest(app: dict) -> str:
    name = (str(app.get("name") or "Aplicație")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))
    internet = ""
    if app.get("internet") is True:
        internet = '\n    <uses-permission android:name="android.permission.INTERNET" />'
    return f'''<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">{internet}

    <application
        android:name="com.chaquo.python.android.PyApplication"
        android:label="{name}"
        android:theme="@android:style/Theme.Material.Light.NoActionBar"
        android:supportsRtl="true">
        <activity
            android:name=".MainActivity"
            android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
'''


_MAIN_ACTIVITY_JAVA = r'''package __PACKAGE__;

import android.app.Activity;
import android.os.Bundle;
import android.view.View;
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

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        try {
            JSONObject ui = new JSONObject(readAsset("ui.json"));
            setTitle(ui.optString("title", "Aplicație"));
            ScrollView scroll = new ScrollView(this);
            LinearLayout root = new LinearLayout(this);
            root.setOrientation(LinearLayout.VERTICAL);
            int pad = dp(16);
            root.setPadding(pad, pad, pad, pad);
            scroll.addView(root);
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
        p.setMargins(0, dp(6), 0, dp(6));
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
                view.setTextSize(24);
                root.addView(view, params());
                if (!id.isEmpty()) texts.put(id, view);
                break;
            }
            case "input": {
                EditText view = new EditText(this);
                view.setHint(el.optString("hint", text));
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
                final String action = el.optString("action", "");
                view.setOnClickListener(v -> runAction(action));
                root.addView(view, params());
                break;
            }
            case "checkbox": {
                CheckBox view = new CheckBox(this);
                view.setText(text);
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
                view.setTextSize(16);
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


@dataclass
class PackageResult:
    status: str  # "ok" | "skipped" | "failed"
    summary: str
    apk_path: Optional[Path] = None
    output: str = ""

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
    _write(java_dir / "MainActivity.java",
           _MAIN_ACTIVITY_JAVA.replace("__PACKAGE__", package))
    assets = dest / "app" / "src" / "main" / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(base / "ui.json", assets / "ui.json")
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
    emit("🤖🐍 Robotul Python-Android: verific convenția (main.py + ui.json + app.json)…")
    convention = validate_convention(base)
    if not convention.ok:
        for problem in convention.problems:
            emit(f"✘ {problem}")
        return PackageResult(
            "failed",
            "Convenția Python-Android nu e respectată: " + "; ".join(convention.problems))
    emit(f"✔ Convenție bună: {len(convention.actions)} acțiune(i) legate de funcții din main.py.")

    dest = generate_template(base, convention, template_dir)
    emit(f"🤖 Șablon Android fix generat în {GENERATED_REL}/ "
         f"(Chaquopy {CHAQUOPY_VERSION}, Python {PYTHON_VERSION} în APK).")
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
