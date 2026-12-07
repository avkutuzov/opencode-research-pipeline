#!/usr/bin/env python3
"""Установщик opencode-research-pipeline: скилл + плагин в opencode.json + выбор моделей ролей.

Запуск из репозитория или из npm-кэша (пакет самодостаточен):
    python install.py                # глобальная установка; в терминале спросит модели ролей
    python install.py --wizard       # принудительно выбрать модели (даже без TTY)
    python install.py --no-wizard    # не спрашивать модели (для агентов/скриптов)
    python install.py --project      # плагин в opencode.json текущего проекта
    python install.py --dry-run      # показать план без изменений
    python install.py --verify       # после установки ещё и probe

Ключи API установщик не трогает: opencode уже настроен, конвейер читает ключ из его
auth-стора (read-only). Файлы ключей и конфиги лежат вне репозитория.
Выбранные роли и цены записываются в ~/.config/opencode/research-pipeline.json
(переустановка = запуск ещё раз, Enter оставляет текущий выбор).
Только stdlib.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Консоль Windows может быть cp1251: русские строки падают на print. Форсируем UTF-8.
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

PKG_VERSION = "1.4.0"
PACKAGE = "opencode-research-pipeline"
PLUGIN_SPEC = f"{PACKAGE}@^{PKG_VERSION}"

ROOT = Path(__file__).resolve().parent
SKILL_SRC = ROOT / "skill"
RESEARCH_PY = SKILL_SRC / "scripts" / "research.py"
EXAMPLE_CFG = ROOT / "config" / "pipeline.example.json"

ROLES = [
    ("planner", "планер — черновик спеки (1 вызов на исследование) — сильная методология и проза"),
    ("generator", "генератор кейсов (t=0.9) — дешёвая и разнообразная"),
    ("runner", "исполнитель кейсов (t=0.25) — дешёвая и стабильная (часто = generator)"),
    ("judge", "слепой судья (t=0.1) — СТРОГО другая семья, сильная в JSON"),
    ("reporter", "итоги задачи после судьи — сильная русская проза (можно = judge)"),
]


def home() -> Path:
    return Path.home()


def is_link(p: Path) -> bool:
    """Symlink или NTFS-junction (Path.is_symlink() junction не видит)."""
    if p.is_symlink():
        return True
    if os.name == "nt" and p.exists():
        try:
            return os.path.realpath(p) != os.path.abspath(p)
        except OSError:
            return False
    return False


# ------------------------------------------------------------------ skill / plugin

def in_npm_cache(p: Path) -> bool:
    """Пакет запущен из npm-кэша opencode? Кэш эфемерен: ссылки туда ставить нельзя."""
    try:
        return Path(p).resolve().is_relative_to(home() / ".cache" / "opencode" / "npm")
    except (AttributeError, OSError, ValueError):
        return False


def install_skill(target: Path, dry: bool) -> str:
    if not SKILL_SRC.is_dir():
        return f"ОШИБКА: в пакете нет каталога skill/ ({SKILL_SRC})"
    if target.exists() or target.is_symlink():
        if is_link(target):
            return f"скилл уже установлен (ссылка на {target.resolve()}) — не трогаю"
        # обычный каталог от прошлой копии: обновляем файлы
        if not dry:
            shutil.copytree(SKILL_SRC, target, dirs_exist_ok=True)
        return f"скилл обновлён (копия) -> {target}"
    if dry:
        return f"скилл: будет установлен -> {target}"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not in_npm_cache(ROOT):
        if os.name == "nt":
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(target), str(SKILL_SRC)],
                               capture_output=True, text=True)
            if r.returncode == 0 and target.exists():
                return f"скилл установлен (junction) -> {target}"
        else:
            try:
                target.symlink_to(SKILL_SRC, target_is_directory=True)
                return f"скилл установлен (symlink) -> {target}"
            except OSError:
                pass
    shutil.copytree(SKILL_SRC, target)
    return (f"скилл установлен (копия{' — пакет из npm-кэша, ссылку ставить нельзя' if in_npm_cache(ROOT) else ', ссылка не удалась'})"
            f" -> {target}")


def strip_jsonc(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"(^|[^:\"'])//.*?$", r"\1", text, flags=re.M)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    return text


def config_path(args) -> Path:
    if args.config:
        return Path(args.config).expanduser()
    if args.project:
        return Path.cwd() / "opencode.json"
    return home() / ".config" / "opencode" / "opencode.json"


def install_plugin_entry(cfg_file: Path, dry: bool) -> str:
    raw = cfg_file.read_text(encoding="utf-8") if cfg_file.exists() else ""
    data: dict | None = None
    plain = False
    if not raw.strip():
        data, plain = {}, True  # файла нет — создадим
    else:
        try:
            data = json.loads(raw)
            plain = True
        except json.JSONDecodeError:
            try:
                data = json.loads(strip_jsonc(raw))
            except json.JSONDecodeError:
                data = None
    if data is None or not isinstance(data, dict):
        return (f"ОШИБКА: {cfg_file} не парсится как JSON/JSONC — добавьте вручную:\n"
                f'  "plugins": [{{ "package": "{PLUGIN_SPEC}" }}]')
    if not plain:
        # Файл с комментариями: перезапись потеряет их — только инструкция.
        plugins = data.get("plugins")
        has = isinstance(plugins, list) and any(
            isinstance(x, dict) and str(x.get("package", "")).split("@")[0] == PACKAGE
            for x in plugins)
        if has:
            return f"плагин уже прописан в {cfg_file} (файл с комментариями — не правил)"
        return (f"ВНИМАНИЕ: {cfg_file} содержит комментарии — добавьте вручную в \"plugins\":\n"
                f'  {{ "package": "{PLUGIN_SPEC}" }}')
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        plugins = []
    entry = next((x for x in plugins
                  if isinstance(x, dict) and str(x.get("package", "")).split("@")[0] == PACKAGE),
                 None)
    if entry is None:
        plugins.append({"package": PLUGIN_SPEC})
        data["plugins"] = plugins
    elif str(entry.get("package", "")).split("@")[-1] != PLUGIN_SPEC.split("@")[-1]:
        entry["package"] = PLUGIN_SPEC
    else:
        return f"плагин уже прописан в {cfg_file}"
    if dry:
        verb = "будет создан" if not cfg_file.exists() else "плагин: будет добавлен в"
        return f"{cfg_file}: {verb}" if "создан" in verb else f"плагин: будет добавлен в {cfg_file}"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"плагин прописан в {cfg_file}"


# ------------------------------------------------------------------ выбор моделей

def pipeline_config_path(args) -> Path:
    if getattr(args, "pipeline_config", ""):
        return Path(args.pipeline_config).expanduser()
    return Path(os.environ.get("RESEARCH_PIPELINE_CONFIG") or
                home() / ".config" / "opencode" / "research-pipeline.json")


def load_json_file(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def known_prices(args) -> dict:
    prices: dict = {}
    ex = load_json_file(EXAMPLE_CFG).get("prices")
    if isinstance(ex, dict):
        prices.update({k: v for k, v in ex.items() if isinstance(v, list) and len(v) == 2})
    cur = load_json_file(pipeline_config_path(args)).get("prices")
    if isinstance(cur, dict):
        prices.update({k: v for k, v in cur.items() if isinstance(v, list) and len(v) == 2})
    return prices


def fetch_catalog(provider: str) -> tuple[list[dict], str]:
    """Каталог моделей из настроенного opencode (без ключей). Фолбэк — дефолты пакета."""
    try:
        exe = shutil.which("opencode") or ""
        if exe:
            r = subprocess.run([exe, "api", "get", "/api/model"],
                               capture_output=True, text=True, timeout=30)
            data = (json.loads(r.stdout or "{}") or {}).get("data") or []
        models = [
            {"id": (f"{m.get('providerID')}/{m.get('id')}" if m.get("providerID") else m.get("id", "")),
             "name": m.get("name") or m.get("id", ""),
             "cost": (m.get("cost") or [{}])[0] if m.get("cost") else {}}
            for m in data
            if m.get("providerID") == provider
            and m.get("type") in (None, "", "chat")  # у провайдерских каталогов type может быть None
            and m.get("id")
        ]
        if models:
            return models, f"реестр opencode, provider '{provider}' ({len(models)} моделей)"
    except Exception:
        pass
    ex = load_json_file(EXAMPLE_CFG)
    models = [{"id": (ex.get(r_) or {}).get("model", ""), "name": r_, "cost": {}}
              for r_, _ in ROLES if (ex.get(r_) or {}).get("model")]
    return models, "дефолты пакета (opencode CLI недоступен)"


def price_str(mid: str, known: dict, cost: dict) -> str:
    if mid in known:
        return f"{known[mid][0]}/{known[mid][1]} ₽/1М"
    try:
        if cost.get("input") is not None or cost.get("output") is not None:
            return f"~{float(cost.get('input') or 0):.2f}/{float(cost.get('output') or 0):.2f} USD/1М"
    except Exception:
        pass
    return "цена неизвестна"


def pick_model(role: str, title: str, current: str, catalog: list[dict], known: dict) -> str:
    print(f"\n=== {role} — {title}")
    print(f"Текущая (Enter — оставить): {current}")
    # полезное первым: модели с известной ценой, потом остальные (без дублей)
    suggestions = [m for m in catalog if m["id"] in known]
    suggestions += [m for m in catalog if m["id"] not in known]
    seen: set = set()
    suggestions = [m for m in suggestions
                   if not (m["id"] in seen or seen.add(m["id"]))][:15]
    shown = suggestions or catalog[:12]
    while True:
        for i, m in enumerate(shown, 1):
            print(f" {i:2}) {m['id']:<42} {str(m.get('name'))[:26]:<26} "
                  f"{price_str(m['id'], known, m.get('cost') or {})}")
        raw = input("Номер, /фильтр или id (Enter — оставить): ").strip()
        if not raw:
            return current
        if raw.startswith("/"):
            f = raw[1:].lower()
            shown = [m for m in catalog
                     if f in m["id"].lower() or f in str(m.get("name", "")).lower()][:15] or shown
            continue
        if raw.isdigit() and 1 <= int(raw) <= len(shown):
            return shown[int(raw) - 1]["id"]
        return raw


def ask_price(mid: str, known: dict) -> list | None:
    if mid in known:
        raw = input(f"Цена ₽/1М [in,out] для {mid} (Enter = {known[mid][0]},{known[mid][1]}): ").strip()
        if not raw:
            return known[mid]
    else:
        raw = input(f"Цена ₽/1М [in,out] для {mid} (Enter — пропустить, стоимость будет 0): ").strip()
        if not raw:
            return None
    parts = re.split(r"[,\s;]+", raw)
    try:
        nums = [float(p) for p in parts if p]
        if len(nums) == 2:
            return nums
    except ValueError:
        pass
    print("  не понял цену — пропускаю")
    return None


def family(mid: str) -> str:
    s = mid.lower()
    if "@" in s:
        s = s.lstrip("@")
    head = s.split("/")[0]
    return head.split("-")[0] if "/" not in mid else head


def wizard(args) -> str:
    cfg_file = pipeline_config_path(args)
    existing = load_json_file(cfg_file)
    known = known_prices(args)
    provider = str(existing.get("catalog_provider") or args.provider)
    catalog, src = fetch_catalog(provider)
    print(f"\n=== Выбор моделей ролей ({src}; другие: /фильтр или свой id) ===")
    chosen: dict[str, str] = {}
    prices_new: dict = {}
    for role, title in ROLES:
        current = str((existing.get(role) or {}).get("model")
                      or (load_json_file(EXAMPLE_CFG).get(role) or {}).get("model") or "")
        mid = pick_model(role, title, current, catalog, known)
        if mid not in known:
            p = ask_price(mid, known)
            if p:
                prices_new[mid] = p
        chosen[role] = mid
    if family(chosen["runner"]) == family(chosen["judge"]):
        print("\nВНИМАНИЕ: runner и judge из одной семьи — риск self-bias (судья должен быть слепым и другим).")
        if input("Оставить как есть? (y/N): ").strip().lower() not in ("y", "yes"):
            j = pick_model("judge", "повторный выбор судьи (другая семья)", chosen["judge"], catalog, known)
            chosen["judge"] = j
            if j not in known:
                p = ask_price(j, known)
                if p:
                    prices_new[j] = p
    merged = dict(existing)
    for role, mid in chosen.items():
        merged[role] = {**(merged.get(role) or {}), "model": mid}
    all_prices = dict(known)
    all_prices.update(prices_new)
    merged["prices"] = all_prices
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [f" - {r}: {m} ({all_prices.get(m, 'цена не задана')})" for r, m in chosen.items()]
    return ("модели ролей записаны в " + str(cfg_file) + ":\n" + "\n".join(lines))


# ------------------------------------------------------------------ main

def main() -> int:
    ap = argparse.ArgumentParser(add_help=True, description=__doc__)
    ap.add_argument("--project", action="store_true",
                    help="прописать плагин в ./opencode.json проекта, а не глобально")
    ap.add_argument("--config", default="", help="путь к opencode.json (вместо глобального)")
    ap.add_argument("--skill-dir", default="", help="куда ставить скилл (вместо ~/.config/opencode/skills)")
    ap.add_argument("--pipeline-config", default="", help="путь к research-pipeline.json (вместо дефолта)")
    ap.add_argument("--provider", default="caila", help="провайдер в реестре opencode для каталога моделей")
    ap.add_argument("--no-skill", action="store_true", help="не трогать скилл")
    ap.add_argument("--no-plugin", action="store_true", help="не трогать opencode.json")
    ap.add_argument("--wizard", action="store_true", help="принудительно выбрать модели ролей")
    ap.add_argument("--no-wizard", action="store_true", help="не спрашивать модели (неинтерактивно)")
    ap.add_argument("--dry-run", action="store_true", help="показать план без изменений")
    ap.add_argument("--verify", action="store_true",
                    help="после установки запустить probe (проверка провайдера)")
    args = ap.parse_args()

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    do_wizard = not args.no_wizard and (args.wizard or interactive) and not args.dry_run

    msgs = []
    if not args.no_skill:
        msgs.append(install_skill(
            Path(args.skill_dir).expanduser() if args.skill_dir
            else home() / ".config" / "opencode" / "skills" / PACKAGE,
            args.dry_run))
    if not args.no_plugin:
        msgs.append(install_plugin_entry(config_path(args), args.dry_run))

    print(f"{PACKAGE} v{PKG_VERSION}{' (dry-run)' if args.dry_run else ''}:")
    for m in msgs:
        print(" -", m)

    if args.dry_run:
        return 0
    bad = any(m.startswith("ОШИБКА") for m in msgs)
    if do_wizard:
        try:
            print(" -", wizard(args))
        except (KeyboardInterrupt, EOFError):
            print(" - выбор моделей пропущен (прерван) — можно позже: /research-setup или python install.py")
    elif not args.no_wizard:
        print(" - выбор моделей пропущен (неинтерактивный запуск).")
        print("   АГЕНТ: настройку ролей нужно продолжить самому, не оставляя выбор пользователю:")
        print("   1) вызови research.models — получишь модели opencode (ссылки providerID/id, приоритет)") 
        print("      и каталог провайдера конвейера (голые id, цены ₽);")
        print("   2) для КАЖДОЙ роли (planner/generator/runner/judge/reporter) свой фильтр: спроси примерное")
        print("      название/префикс (например glm, kimi), отфильтруй оба каталога по подстроке;")
        print("      без фильтра — бери рекомендованные;")
        print("   3) тут же предложи максимум 6 кандидатов из отфильтрованного этой роли")
        print("      инструментом question (модель, цена, одна строка — почему подходит);")
        print("   4) для моделей без цены спроси ₽/1М [input, output];")
        print("   5) запиши выбор через research.setup и покажи итог роль -> модель -> цена.")
        print("   (То же самое делает команда /research-setup в сессии.)")

    if not bad and args.verify and RESEARCH_PY.exists():
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="orp-verify-"))
        r = subprocess.run([sys.executable, str(RESEARCH_PY), "probe", "--study", str(tmp)],
                           capture_output=True, text=True, env=os.environ.copy())
        shutil.rmtree(tmp, ignore_errors=True)
        print(" - probe:", "ок" if r.returncode == 0 else "НЕ ПРОШЁЛ — запустите вручную для деталей")
    print("\nДальше:")
    print(" 1. Откройте НОВУЮ сессию opencode (плагин и скилл читаются при старте сессии).")
    print(" 2. Модели ролей можно поменять в любой момент: ещё раз python install.py (Enter сохраняет текущее),")
    print("    или /research-setup в сессии. Правка руками: ~/.config/opencode/research-pipeline.json.")
    print(" 3. Спека (аппрув человеком) -> init -> gen -> run -> judge -> report; статус: research.status.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
