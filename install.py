#!/usr/bin/env python3
"""Установщик opencode-research-pipeline: скилл + запись плагина в opencode.json.

Запуск из репозитория или из npm-кэша (пакет самодостаточен):
    python install.py                # глобальная установка (рекомендуется)
    python install.py --project      # плагин в opencode.json текущего проекта
    python install.py --dry-run      # показать план без изменений
    python install.py --verify       # после установки ещё и probe (нужен ключ)

После установки откройте НОВУЮ сессию opencode (плагин и скилл читаются при старте)
и запустите команду /research-setup — мастер проведёт по выбору моделей ролей.
Только stdlib; ключи API не читает и не печатает (только проверяет наличие).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

# Консоль Windows может быть cp1251: русские строки падают на print. Форсируем UTF-8.
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

PKG_VERSION = "1.1.0"
PACKAGE = "opencode-research-pipeline"
PLUGIN_SPEC = f"{PACKAGE}@^{PKG_VERSION}"

ROOT = Path(__file__).resolve().parent
SKILL_SRC = ROOT / "skill"
RESEARCH_PY = SKILL_SRC / "scripts" / "research.py"


def home() -> Path:
    return Path.home()


def skill_target(args) -> Path:
    if args.skill_dir:
        return Path(args.skill_dir).expanduser()
    return home() / ".config" / "opencode" / "skills" / PACKAGE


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
    return f"скилл установлен (копия, ссылка не удалась) -> {target}"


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


def check_key() -> str:
    if os.environ.get("CAILA_API_KEY"):
        return "ключ: env CAILA_API_KEY — найден"
    kf = home() / ".config" / "caila" / "api-key.txt"
    if kf.exists() and kf.read_text(encoding="utf-8", errors="ignore").strip():
        return f"ключ: {kf} — найден"
    db = home() / ".local" / "share" / "opencode" / "opencode.db"
    if db.exists():
        return f"ключ: возможно, в auth-сторе opencode ({db.name} есть) — проверьте probe"
    return ("ВНИМАНИЕ: ключ Caila не найден. Положите в env CAILA_API_KEY или "
            f"{kf} (значение никому не показывайте).")


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True, description=__doc__)
    ap.add_argument("--project", action="store_true",
                    help="прописать плагин в ./opencode.json проекта, а не глобально")
    ap.add_argument("--config", default="", help="путь к opencode.json (вместо глобального)")
    ap.add_argument("--skill-dir", default="", help="куда ставить скилл (вместо ~/.config/opencode/skills)")
    ap.add_argument("--no-skill", action="store_true", help="не трогать скилл")
    ap.add_argument("--no-plugin", action="store_true", help="не трогать opencode.json")
    ap.add_argument("--force", action="store_true", help="(зарезервировано)")
    ap.add_argument("--dry-run", action="store_true", help="показать план без изменений")
    ap.add_argument("--verify", action="store_true",
                    help="после установки запустить probe (проверка ключа и провайдера)")
    args = ap.parse_args()

    msgs = []
    if not args.no_skill:
        msgs.append(install_skill(skill_target(args), args.dry_run))
    if not args.no_plugin:
        msgs.append(install_plugin_entry(config_path(args), args.dry_run))
    msgs.append(check_key())

    print(f"{PACKAGE} v{PKG_VERSION}{' (dry-run)' if args.dry_run else ''}:")
    for m in msgs:
        print(" -", m)

    if args.dry_run:
        return 0
    bad = any(m.startswith("ОШИБКА") for m in msgs)
    warn = any(m.startswith("ВНИМАНИЕ") for m in msgs)
    if not bad and args.verify and RESEARCH_PY.exists():
        tmp = Path(os.environ.get("TEMP", home())) / f"orp-verify-{int(time.time())}"
        r = subprocess.run([sys.executable, str(RESEARCH_PY), "probe", "--study", str(tmp)],
                           capture_output=True, text=True, env=os.environ.copy())
        (r.stdout or "") + (r.stderr or "")
        shutil.rmtree(tmp, ignore_errors=True)
        print(" - probe:", "ок" if r.returncode == 0 else "НЕ ПРОШЁЛ — запустите вручную для деталей")
    print("\nДальше:")
    print(" 1. Откройте НОВУЮ сессию opencode (плагин и скилл читаются при старте сессии).")
    print(" 2. Запустите /research-setup — мастер предложит модели для generator/runner/judge/reporter")
    print("    и запишет ~/.config/opencode/research-pipeline.json.")
    print(" 3. Спека (аппрув человеком) -> init -> gen -> run -> judge -> report; статус: research.status.")
    return 1 if bad else 0

if __name__ == "__main__":
    sys.exit(main())
