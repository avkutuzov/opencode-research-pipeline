#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
research.py — конвейер исследований: probe -> init -> gen -> run -> judge -> report.

Принципы:
- Состояние целиком на диске (каталог исследования); фазы идемпотентны,
  перезапуск после падения продолжает с места остановки.
- Артефакты *.jsonl — append-only, руками не редактировать.
- Только stdlib Python 3. Никаких внешних зависимостей.
- Конфиг слоями (сверху вниз): CLI-флаги -> state.json исследования ->
  блок options плагина в opencode.json (проектный > глобальный) ->
  ~/.config/opencode/research-pipeline.json -> встроенные дефолты.
- Маршруты роли: route=opencode — вызов через opencode CLI (модель в формате
  providerID/modelID, ключами занимается opencode; temperature/system несёт
  агент rp-<роль>, которого скрипт пишет в opencode.json изолированной
  песочницы в temp — вне дерева проекта, чтобы AGENTS.md проекта не въезжал
  в каждый вызов роли); route=direct (по умолчанию для голых id без префикса
  провайдера) — прямой HTTP к base_url с ключом. Роли могут смешивать маршруты.
- Секреты: ключ Caila нужен только прямому маршруту: env CAILA_API_KEY ->
  файл ключа (config: key_file) -> auth-стор opencode (sqlite, read-only).
  Значение ключа НИКОГДА не печатается и не пишется в файлы; в git/npm не
  попадает. Маршрут opencode ключей не касается вовсе.

Роли моделей (анти-биас): генератор и исполнитель — одна (дешёвая) семья,
судья — ДРУГАЯ семья, слепой (не видит имя руки и предыдущие вердикты).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path.home()
AUTH_DB = HOME / ".local" / "share" / "opencode" / "opencode.db"

# Консоль Windows может быть cp1251: ₽/кириллица падают на print. Форсируем UTF-8.
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# --------------------------------------------------------------- конфигурация

DEFAULT_CONFIG = {
    "base_url": "https://caila.io/api/openai/v1",
    "key_file": str(HOME / ".config" / "caila" / "api-key.txt"),
    "n": 30,
    "budget_rub": 120.0,
    "generator": {"model": "z-ai/glm-5.3-flash", "temperature": 0.9},
    "runner": {"model": "z-ai/glm-5.3-flash", "temperature": 0.25, "max_tokens": 1200},
    "judge": {"model": "kimi-k3.1-pro", "temperature": 0.1, "max_tokens": 3000},
    "reporter": {"model": "kimi-k3.1-pro", "temperature": 0.3, "max_tokens": 8000},
    "planner": {"model": "kimi-k3.1-pro", "temperature": 0.4, "max_tokens": 8000},
    "prices": {  # руб за 1М токенов [input, output]
        "z-ai/glm-5.3-flash": [18, 60],
        "kimi-k3.1-pro": [240, 1201],
    },
    "max_attempts": 3,
    "checkpoint_every": 5,
}

USER_CONFIG_PATH = Path(
    os.environ.get("RESEARCH_PIPELINE_CONFIG")
    or (HOME / ".config" / "opencode" / "research-pipeline.json")
)

CFG: dict = {}          # эффективный конфиг, заполняется в main()
CFG_SOURCES: dict = {}  # откуда что взялось (для config/status)

ROLE_NAMES = ("planner", "generator", "runner", "judge", "reporter")
PLUGIN_PKG = "opencode-research-pipeline"
AGENT_PREFIX = "rp-"


def deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ------------------------------------------------------- блок options плагина
# Модели ролей можно задать блоком options плагина в opencode.json (глобальном
# или проектном) — там и модели (в формате opencode providerID/modelID), и
# температуры, и цены. Он перекрывает legacy-файл research-pipeline.json.

def _read_json_loose(p: Path):
    """JSON без BOM; не-парсируемый файл (JSONC) -> None."""
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _plugin_options_from(p: Path) -> dict:
    d = _read_json_loose(p)
    if not isinstance(d, dict):
        return {}
    plugins = d.get("plugins")
    if not isinstance(plugins, list):
        return {}
    for e in plugins:
        if isinstance(e, dict) and str(e.get("package", "")).split("@")[0] == PLUGIN_PKG:
            o = e.get("options")
            if isinstance(o, dict):
                return o
    return {}


_OPTIONS_KEYS = set(ROLE_NAMES) | {"n", "budget_rub", "prices", "max_attempts", "checkpoint_every"}


def opencode_options() -> tuple[dict, str]:
    """Блок options плагина: глобальный opencode.json + проектный (проектный сильнее)."""
    opts: dict = {}
    srcs: list[str] = []
    g = _plugin_options_from(HOME / ".config" / "opencode" / "opencode.json")
    if g:
        opts = deep_merge(opts, {k: v for k, v in g.items() if k in _OPTIONS_KEYS})
        srcs.append("global opencode.json")
    for name in ("opencode.json", os.path.join(".opencode", "opencode.json")):
        p = Path.cwd() / name
        pr = _plugin_options_from(p)
        if pr:
            opts = deep_merge(opts, {k: v for k, v in pr.items() if k in _OPTIONS_KEYS})
            srcs.append(str(p))
    return opts, (" + ".join(srcs) if srcs else "не найден")


_OP_PROVIDERS: list | None = None


def opencode_provider_ids() -> set:
    """id провайдеров, настроенных в opencode (глобально и в проекте) — для авто-маршрута."""
    global _OP_PROVIDERS
    if _OP_PROVIDERS is not None:
        return _OP_PROVIDERS
    ids: set = set()
    files = [HOME / ".config" / "opencode" / "opencode.json",
             Path.cwd() / "opencode.json", Path.cwd() / ".opencode" / "opencode.json"]
    for f in files:
        d = _read_json_loose(f)
        if not isinstance(d, dict):
            continue
        for key in ("provider", "providers"):
            v = d.get(key)
            if isinstance(v, dict):
                ids.update(k for k in v.keys() if k)
    _OP_PROVIDERS = ids
    return ids


def route_of(role_cfg: dict) -> str:
    """Маршрут роли: 'opencode' (через opencode CLI, ключи берёт opencode) или 'direct' (HTTP к base_url)."""
    r = str((role_cfg or {}).get("route") or "").strip().lower()
    if r in ("opencode", "direct"):
        return r
    m = str((role_cfg or {}).get("model") or "")
    head = m.split("/", 1)[0] if "/" in m else ""
    if head and head in opencode_provider_ids():
        return "opencode"
    return "direct"


def load_config() -> None:
    """Заполняет CFG и CFG_SOURCES: дефолты <- пользовательский файл."""
    global CFG
    CFG_SOURCES["defaults"] = "built-in (DEFAULT_CONFIG)"
    user = {}
    CFG_SOURCES["user_config_path"] = str(USER_CONFIG_PATH)
    if USER_CONFIG_PATH.exists():
        try:
            user = json.loads(USER_CONFIG_PATH.read_text(encoding="utf-8-sig"))
            CFG_SOURCES["user_config"] = "loaded"
        except Exception as e:
            CFG_SOURCES["user_config"] = f"ОШИБКА разбора: {e}"[:120]
    else:
        CFG_SOURCES["user_config"] = "не найден (используются дефолты)"
    CFG = deep_merge(DEFAULT_CONFIG, user)
    opts, opts_src = opencode_options()
    if opts:
        CFG_SOURCES["opencode_options"] = opts_src
        CFG = deep_merge(CFG, opts)


# ---------------------------------------------------------------- utilities

def log(msg: str) -> None:
    print(msg, flush=True)


def read_text(p: Path) -> str:
    # utf-8-sig: переживает BOM (PS 5.1 Set-Content -Encoding UTF8 пишет BOM; без sig json парсится с ошибкой)
    return p.read_text(encoding="utf-8-sig")


def load_json(p: Path):
    return json.loads(read_text(p))


def load_jsonl(p: Path) -> list:
    if not p.exists():
        return []
    out = []
    for line in read_text(p).splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def append_jsonl(p: Path, obj) -> None:
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        f.flush()


def extract_json(text: str):
    """JSON из ответа модели: напрямую, из ```-блока или по внешним скобкам."""
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            text = m.group(1)
    for a, b in (("[", "]"), ("{", "}")):
        i, j = text.find(a), text.rfind(b)
        if i >= 0 and j > i:
            try:
                return json.loads(text[i:j + 1])
            except Exception:
                pass
    raise ValueError("модель вернула не-JSON: " + text[:200].replace("\n", " "))


# ---------------------------------------------------------------- opencode route

def agent_name(role: str) -> str:
    return AGENT_PREFIX + role


def _agent_entries(roles=None) -> dict:
    """{role: (role_cfg, system_prompt)} для opencode-ролей (по умолчанию все настроенные)."""
    systems = {"planner": PLANNER_SYSTEM, "judge": JUDGE_SYSTEM, "reporter": REPORTER_SYSTEM}
    entries = {}
    for role in (roles or ROLE_NAMES):
        rc = CFG.get(role) or {}
        if rc.get("model") and route_of(rc) == "opencode":
            entries[role] = (rc, systems.get(role, ""))
    return entries


def _arm_variant_id(arm: dict) -> str:
    """Вариант модели для руки с params: безопасный суффикс #<id>."""
    raw = str((arm or {}).get("id") or "arm")
    return re.sub(r"[^0-9A-Za-z_-]+", "-", raw).strip("-") or "arm"


def _arm_variants(runner_rc: dict, arms) -> list:
    """[(variant_id, params, model_ref)] для рук с params на opencode-маршруте.

    params руки идут в запрос как провайдер-опции варианта модели: в песочнице
    пишется provider.<pid>.models.<mid>.variants.<id>.options = params (живой
    тест: reasoning_effort=high через вариант даёт reasoning-токены, plain — нет),
    вызов руки — с --model providerID/modelID#<variant>.
    """
    out: list = []
    if route_of(runner_rc) != "opencode":
        return out
    for a in arms or []:
        p = a.get("params") or {}
        if p:
            out.append((_arm_variant_id(a), dict(p), str(runner_rc["model"])))
    return out


def ensure_agent_file(run_dir: Path, entries: dict, variants: list | None = None) -> bool:
    """Пишет <run_dir>/opencode.json: агенты ролей + варианты рук runner'а.

    entries: {role: (role_cfg, system_prompt)}. Агент несёт модель, temperature,
    system-промпт и запрет инструментов (слепота судьи, чистое завершение).
    variants (см. _arm_variants) превращаются в provider.*.models.*.variants:
    конфиг песочницы — pipeline-управляемый, глобальные определения моделей
    opencode до-мерживает своими (deep merge по ключам).
    "plugins": [] отключает чужие хуки в сессиях ролей. Идемпотентно: при
    неизменном контенте не перезаписывает (частая перезапись перед вызовом
    гонится с вотчером фонового сервиса — тот читает старую версию и агент
    «не найден»). Возвращает True, если файл изменился.
    """
    agents = {}
    for role, (rc, system) in entries.items():
        if route_of(rc) != "opencode":
            continue
        a: dict = {
            "mode": "all",
            "hidden": True,
            "model": rc["model"],
            "steps": 1,
            "tools": {"*": False},
            "permission": {"*": "deny"},
        }
        if rc.get("variant"):
            a["variant"] = rc["variant"]
        t = rc.get("temperature")
        if t is not None:
            a["temperature"] = t
        if system:
            a["prompt"] = system
        agents[agent_name(role)] = a
    provider: dict = {}
    for vid, params, ref in (variants or []):
        pid, _, mid = ref.partition("/")
        if not pid or not mid:
            continue
        m = provider.setdefault(pid, {}).setdefault("models", {}).setdefault(mid, {})
        m.setdefault("variants", {})[vid] = {"options": params}
    if not agents:
        return False
    cfg: dict = {"$schema": "https://opencode.ai/config.json", "agent": agents}
    if provider:
        cfg["provider"] = provider
    cfg["plugins"] = []
    body = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    p = run_dir / "opencode.json"
    try:
        if p.read_text(encoding="utf-8-sig") == body:
            return False
    except OSError:
        pass
    p.write_text(body, encoding="utf-8")
    return True


def _roles_sandbox(study: Path) -> Path:
    """Каталог-песочница для вызовов opencode-ролей: вне дерева проекта.

    opencode собирает AGENTS.md/instructions вверх по дереву от cwd — в песочнице
    (temp, путь детерминирован от абс-пути исследования) контекста проекта нет,
    и каждый вызов роли не тащит тысячи лишних input-токенов. Файлы исследования
    при этом остаются в своём каталоге: песочница нужна только как cwd прогона
    (там лежит opencode.json с агентами).
    """
    h = hashlib.sha1(str(study.resolve()).encode("utf-8")).hexdigest()[:10]
    sb = Path(tempfile.gettempdir()) / f"orp-roles-{h}"
    sb.mkdir(parents=True, exist_ok=True)
    agents_md = sb / "AGENTS.md"
    if not agents_md.exists():
        agents_md.write_text(
            "# opencode-research-pipeline: изолированная песочница ролей.\n"
            "Контекст проекта пользователя сюда сознательно не подключён.\n",
            encoding="utf-8")
    return sb


def sync_agents(run_dir: Path, roles=None, runner_rc: dict | None = None,
                arms=None) -> None:
    """Полный набор агентов (+варианты рук) в конфиг песочницы; после изменения — пауза на вотчер."""
    sb = _roles_sandbox(run_dir)
    changed = ensure_agent_file(sb, _agent_entries(roles),
                                _arm_variants(runner_rc or (CFG.get("runner") or {}), arms))
    if changed:
        log(f"агенты ролей записаны в {sb / 'opencode.json'}")
        time.sleep(1.5)  # вотчер фонового сервиса opencode не мгновенный


def _which_opencode() -> str:
    exe = shutil.which("opencode")
    if not exe:
        sys.exit("opencode CLI не найден в PATH — маршрут 'opencode' недоступен "
                 "(или задайте роли route=direct)")
    return exe


def _run_opencode(args_prefix: list, user: str, run_dir: Path, timeout: int) -> str:
    exe = _which_opencode()
    cmd = list(args_prefix)
    if exe.lower().endswith((".cmd", ".bat")):
        cmd = ["cmd", "/c", exe] + cmd
    else:
        cmd = [exe] + cmd
    cmd.append(user)
    try:
        p = subprocess.run(cmd, cwd=str(run_dir), capture_output=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"opencode run превысил таймаут {timeout} с")
    if (p.stdout or "").strip():
        return p.stdout
    raise RuntimeError(f"opencode run упал (exit {p.returncode}): "
                       f"{(p.stderr or p.stdout or '')[-300:]}")


def _chat_opencode(rc: dict, messages: list, *, role: str, run_dir: Path,
                   title: str = "", timeout: int = 300,
                   variant_suffix: str = "") -> dict:
    """Вызов роли через opencode CLI. Системный промпт/temperature несёт агент
    (см. ensure_agent_file); здесь только пользовательский текст. variant_suffix —
    вариант модели руки с params (#<id>, см. _arm_variants)."""
    user = "\n\n".join(m.get("content") or "" for m in messages if m.get("role") == "user")
    if len(user) > 28000:
        raise RuntimeError("промпт >28k знаков не влезает в argv Windows — "
                           "используйте прямой маршрут (route=direct)")
    ref = str(rc["model"])
    suffix = variant_suffix or str(rc.get("variant") or "")
    if suffix:
        ref += "#" + suffix
    args = ["run", "--agent", agent_name(role), "--format", "json", "--archived",
            "--model", ref]
    if title:
        args += ["--title", title]
    out = _run_opencode(args, user, run_dir, timeout)
    text, tin, tout, treason, cost_usd = "", 0, 0, 0, 0.0
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text" and isinstance(part.get("text"), str):
            text += part["text"]
        elif ev.get("type") == "step_finish":
            tk = part.get("tokens") or {}
            tin += int(tk.get("input") or 0)
            tout += int(tk.get("output") or 0)
            treason += int(tk.get("reasoning") or 0)
            try:
                cost_usd += float(part.get("cost") or 0)
            except (TypeError, ValueError):
                pass
    if not text.strip():
        raise RuntimeError("opencode run не вернул текст: " + out[-200:])
    usage = {"prompt_tokens": tin, "completion_tokens": tout,
             "completion_tokens_details": {"reasoning_tokens": treason}}
    return {"text": text, "reasoning": "", "reasoning_len": treason,
            "usage": usage, "latency_ms": 0, "model": ref, "cost_usd": round(cost_usd, 6)}


def chat_role(role: str, rc: dict, messages: list, *, run_dir: Path | None = None,
              system: str = "", title: str = "", timeout: int = 300,
              arm: dict | None = None):
    """Единая точка вызова роли: opencode CLI или прямой HTTP к base_url.

    arm — рука runner'а: на прямом маршруте её params уходят в тело запроса,
    на opencode — вариант модели #<arm-id> (см. _arm_variants); у руки без
    params остаётся вариант роли, если задан."""
    if route_of(rc) == "opencode":
        if run_dir is None:
            raise RuntimeError(f"роли {role} (route=opencode) нужен каталог run_dir")
        # полный набор агентов, но вызываемая роль — с фактическими параметрами
        # (state.json может отличаться от CFG после CLI-флагов init);
        # вызов идёт из песочницы вне дерева проекта (без AGENTS.md проекта)
        entries = _agent_entries()
        entries[role] = (rc, system)
        variants = _arm_variants(rc, [arm]) if arm else []
        sb = _roles_sandbox(run_dir)
        if ensure_agent_file(sb, entries, variants):
            time.sleep(1.5)  # вотчер фонового сервиса opencode не мгновенный
        suffix = _arm_variant_id(arm) if (arm and (arm.get("params") or {})) else ""
        return _chat_opencode(rc, messages, role=role, run_dir=sb,
                              title=title, timeout=timeout, variant_suffix=suffix)
    key = resolve_key()
    extra = dict((arm or {}).get("params") or {}) if role == "runner" else {}
    return chat(key, rc["model"], messages,
                temperature=rc.get("temperature"),
                max_tokens=rc.get("max_tokens") or None,
                extra=extra or None,
                timeout=timeout)


# ---------------------------------------------------------------- key / api

def _key_from_db() -> str:
    """Ключ из auth-стора opencode V2 (sqlite, только чтение). Не печатается."""
    if not AUTH_DB.exists():
        return ""
    try:
        con = sqlite3.connect(f"file:{AUTH_DB.as_posix()}?mode=ro", uri=True)
        tables = [r[0] for r in con.execute("select name from sqlite_master where type='table'")]
        for t in tables:
            cols = [c[1] for c in con.execute(f"pragma table_info('{t}')")]
            if not cols:
                continue
            id_cols = [c for c in cols if c.lower() in ("provider", "provider_id", "name", "id", "label", "title")]
            val_cols = [c for c in cols if c.lower() in ("key", "apikey", "api_key", "value", "credential", "secret", "data")]
            if not (id_cols and val_cols):
                continue
            where = " or ".join(f"lower({c}) like '%caila%'" for c in id_cols)
            for vc in val_cols:
                for row in con.execute(f"select {vc} from '{t}' where {where}"):
                    v = row[0]
                    if isinstance(v, bytes):
                        v = v.decode("utf-8", "ignore")
                    if isinstance(v, str):
                        if 20 < len(v.strip()) < 400 and not v.strip().startswith("{"):
                            return v.strip()
                        try:
                            j = json.loads(v)

                            def dig(o):
                                if isinstance(o, dict):
                                    for _, x in o.items():
                                        if isinstance(x, str) and 20 < len(x) < 400:
                                            return x
                                        r = dig(x)
                                        if r:
                                            return r
                                return None

                            found = dig(j)
                            if found:
                                return found
                        except Exception:
                            pass
        con.close()
    except Exception:
        pass
    return ""


def resolve_key(cfg: dict | None = None, with_source: bool = False):
    cfg = cfg or CFG
    k = os.environ.get("CAILA_API_KEY", "").strip()
    if k:
        return ("env:CAILA_API_KEY", k) if with_source else k
    kf = Path(os.path.expanduser(cfg.get("key_file") or ""))
    if kf.exists():
        k = kf.read_text(encoding="utf-8-sig").strip()
        if k:
            return (f"file:{kf}", k) if with_source else k
    k = _key_from_db()
    if k:
        return ("opencode-auth-db (read-only)", k) if with_source else k
    sys.exit(
        "Нет ключа Caila. Задайте один из вариантов:\n"
        "  1) env CAILA_API_KEY\n"
        "  2) файл ключа (config: key_file, по умолчанию " + str(HOME / '.config/caila/api-key.txt') + ")\n"
        "Ключ не печатать в чат и не коммитить."
    )


def api(path: str, key: str, payload=None, timeout: int = 300):
    req = urllib.request.Request(
        CFG["base_url"].rstrip("/") + path,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # тело ошибки нужно в логах: провайдеры отдают 400/429 с объяснением в теле,
        # а биллинг может списывать даже за неудачный вызов
        body = ""
        try:
            body = (e.read() or b"").decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code} от провайдера: {body or '(пустое тело ответа)'}") from None


def chat(key: str, model: str, messages: list, *, temperature=None, max_tokens=None,
         extra=None, timeout: int = 300):
    body = {"model": model, "messages": messages}
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if extra:
        body.update(extra)
    t0 = time.time()
    r = api("/chat/completions", key, body, timeout=timeout)
    dt_ms = int((time.time() - t0) * 1000)
    msg = r["choices"][0]["message"]
    usage = r.get("usage") or {}
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    return {
        "text": msg.get("content") or "",
        "reasoning": reasoning,
        "reasoning_len": len(reasoning) if isinstance(reasoning, str) else 0,
        "usage": usage,
        "latency_ms": dt_ms,
        "model": r.get("model", model),
    }


def tok(u: dict, *names) -> int:
    for n in names:
        v = u.get(n)
        if isinstance(v, int):
            return v
    return 0


def cost_rub(prices: dict, model: str, usage: dict) -> float:
    pin, pout = prices.get(model, [0, 0])
    tin = tok(usage, "prompt_tokens", "input_tokens")
    tout = tok(usage, "completion_tokens", "output_tokens")
    return tin / 1e6 * pin + tout / 1e6 * pout


def answer_tokens(u: dict) -> int:
    t = tok(u, "completion_tokens", "output_tokens")
    det = u.get("completion_tokens_details") or {}
    rt = det.get("reasoning_tokens")
    if isinstance(rt, int) and rt > t:
        t = rt
    return t


# ---------------------------------------------------------------- study state

def check_budget(state: dict, spend: float, est: float = 0.05) -> None:
    if spend + est > state["budget_rub"]:
        log(f"СТОП ПО БЮДЖЕТУ: израсходовано {spend:.1f} ₽ из {state['budget_rub']} ₽ "
            f"(лимит в state.json). Останов — exit 2.")
        sys.exit(2)


def total_spend(study: Path) -> float:
    s = 0.0
    for name, field in (("gen.json", "cost_total_rub"), ("runs.jsonl", "cost_rub"),
                        ("judge.jsonl", "cost_rub"), ("report.json", "cost_rub")):
        p = study / name
        if not p.exists():
            continue
        if name.endswith(".jsonl"):
            for row in load_jsonl(p):
                s += float(row.get(field) or 0)
        else:
            try:
                j = load_json(p)
                s += float(j.get(field) or j.get("cost_rub") or 0)
            except Exception:
                pass
    return s


def current_phase(study: Path, state: dict) -> str:
    cases = load_jsonl(study / "cases.jsonl")
    runs = load_jsonl(study / "runs.jsonl")
    judged = load_jsonl(study / "judge.jsonl")
    n = state.get("n_actual") or state.get("n") or len(cases)
    if (study / "report.md").exists():
        return "report (done)"
    if len(judged) >= 2 * n and n > 0:
        return "judge (done) -> report"
    if len(judged) > 0:
        return f"judge {len(judged)}/{2 * n}"
    if len(runs) >= 2 * n and n > 0:
        return "run (done) -> judge"
    if len(runs) > 0:
        return f"run {len(runs)}/{2 * n}"
    if cases:
        return "gen (done) -> run"
    return "init (done) -> gen"


# ---------------------------------------------------------------- commands

def cmd_probe(args) -> None:
    study = Path(args.study) if args.study else Path.cwd()
    study.mkdir(parents=True, exist_ok=True)
    routes = {r: route_of(CFG.get(r) or {})
              for r in ROLE_NAMES if (CFG.get(r) or {}).get("model")}
    log("Маршруты ролей: " + (", ".join(f"{r}={v}" for r, v in routes.items()) or "роли не настроены"))
    need_direct = "direct" in routes.values()

    key, key_src = "", None
    thinking = {}
    kimis: list = []
    direct_probe: dict = {}
    if need_direct:
        try:
            key = resolve_key()
            key_src = resolve_key(with_source=True)[0]
            log(f"Ключ: {key_src}; базовый URL: {CFG['base_url']}")
            models = api("/models", key).get("data", [])
            ids = sorted(m.get("id", "") for m in models)
            kimis = [i for i in ids if re.search(r"kimi|moonshot|k2\.|k3\.", i, re.I)]
            log(f"Всего моделей у провайдера: {len(ids)}")
            log("Kimi/Moonshot id (кандидаты в судьи):")
            for i in kimis:
                log(f"  {i}")
        except SystemExit as e:
            direct_probe["key_error"] = str(e)[:160]
            log(f"Ключ прямого маршрута недоступен: {str(e)[:120]} "
                f"(прямые роли будут с ошибкой, opencode-роли проверятся)")
        except Exception as e:
            direct_probe["catalog_error"] = str(e)[:160]
            log(f"Каталог моделей прямого провайдера недоступен: {str(e)[:120]}")

        if key:
            base = [{"role": "user", "content": "У Маши было 3 яблока, одну она отдала. Сколько яблок осталось? Ответь одним числом."}]
            variants = [
                ("plain", {}),
                ("thinking:{type:enabled}", {"thinking": {"type": "enabled"}}),
                ("reasoning_effort:high", {"reasoning_effort": "high"}),
                ("enable_thinking:true", {"enable_thinking": True}),
            ]
            log("\nПроба режимов thinking на " + CFG["runner"]["model"] + ":")
            for name, extra in variants:
                try:
                    r = chat(key, CFG["runner"]["model"], base, max_tokens=1500, extra=extra)
                    rt = (r["usage"].get("completion_tokens_details") or {}).get("reasoning_tokens")
                    thinking[name] = {
                        "ok": True, "reasoning_len": r["reasoning_len"],
                        "reasoning_tokens_api": rt, "completion_tokens": tok(r["usage"], "completion_tokens"),
                        "latency_ms": r["latency_ms"], "preview": r["text"][:60],
                        "cost_rub": round(cost_rub(CFG["prices"], CFG["runner"]["model"], r["usage"]), 4),
                    }
                except urllib.error.HTTPError as e:
                    thinking[name] = {"ok": False, "error": f"HTTP {e.code}: {e.read()[:120].decode('utf-8', 'ignore')}"}
                except Exception as e:
                    thinking[name] = {"ok": False, "error": str(e)[:160]}
                log(f"  {name}: {json.dumps(thinking[name], ensure_ascii=False)}")
    else:
        log("Прямой маршрут не используется — ключ Caila не нужен.")

    # Пинг каждой настроенной роли через её реальный маршрут (мелочь по деньгам).
    ping_dir = study if args.study else Path(tempfile.mkdtemp(prefix="orp-probe-"))
    roles_ping: dict = {}
    log("\nПроверка ролей:")
    for role in ROLE_NAMES:
        rc = CFG.get(role) or {}
        if not rc.get("model"):
            continue
        entry: dict = {"route": route_of(rc), "model": rc["model"]}
        try:
            r = chat_role(role, rc,
                          [{"role": "user", "content": "Проверка связи. Ответь одним словом: pong"}],
                          run_dir=ping_dir, title=f"orp probe {role}", timeout=120)
            usage = r.get("usage") or {}
            entry.update({
                "ok": True, "latency_ms": r.get("latency_ms"),
                "tokens_in": tok(usage, "prompt_tokens", "input_tokens"),
                "tokens_out": answer_tokens(usage),
                "cost_rub": round(cost_rub(CFG["prices"], rc["model"], usage), 6),
                "preview": (r.get("text") or "")[:40],
            })
            if isinstance(r.get("cost_usd"), (int, float)) and r["cost_usd"]:
                entry["cost_usd"] = r["cost_usd"]
        except SystemExit as e:
            entry.update({"ok": False, "error": str(e)[:160]})
        except Exception as e:
            entry.update({"ok": False, "error": str(e)[:160]})
        roles_ping[role] = entry
        mark = "OK" if entry.get("ok") else "ОШИБКА"
        extra = entry.get("error") or f"{entry.get('tokens_in')}t/{entry.get('tokens_out')}t"
        log(f"  {role} [{entry['route']} {entry['model']}]: {mark} {extra}")

    (study / "probe.json").write_text(
        json.dumps({"ts": time.time(), "key_source": key_src, "base_url": CFG.get("base_url"),
                    "routes": routes, "roles": roles_ping, "direct_probe": direct_probe,
                    "kimi_ids": kimis, "thinking_probe": thinking},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"\nprobe.json записан в {study}")
    rec = [i for i in kimis if re.search(r"k3\.1.*pro", i, re.I) and not re.search(r"highspeed", i, re.I)]
    if rec:
        log(f"Рекомендация судьи: {rec[0]}")


def cmd_spec(args) -> None:
    """Черновик спеки от роли planner (вызывается ДО init; аппрув человека обязателен)."""
    study = Path(args.study)
    spec_dst = study / "spec.md"
    if spec_dst.exists() and not args.force:
        sys.exit(f"{spec_dst} уже существует; для перезаписи добавьте --force")
    sync_agents(study)

    brief = (args.brief or "").strip()
    if args.brief_file:
        brief = read_text(args.brief_file).strip()
    if not brief:
        sys.exit('пустой бриф: передайте --brief "..." или --brief-file <файл>')

    pcfg = CFG.get("planner") or {}
    if not pcfg.get("model"):
        sys.exit("planner не настроен (planner.model в ~/.config/opencode/research-pipeline.json "
                 "или в блоке options плагина в opencode.json); "
                 "запустите /research-setup или напишите спеку вручную по references/templates.md")

    study.mkdir(parents=True, exist_ok=True)
    kind = resolve_kind(args.kind)
    mt = int(pcfg.get("max_tokens", 8000))
    info, text = {}, ""
    for attempt in (1, 2):
        r = chat_role("planner", pcfg,
                      [{"role": "user",
                        "content": f"Бриф задачи:\n\n{brief}\n\nКаталог исследования: {study}"
                                   + (KINDS[kind]["planner"] or "")}],
                      run_dir=study, system=PLANNER_SYSTEM,
                      title=f"orp {study.name} spec")
        usage = r.get("usage") or {}
        info = {
            "model": pcfg["model"],
            "tokens_in": tok(usage, "prompt_tokens", "input_tokens"),
            "tokens_out": answer_tokens(usage),
            "reasoning_len": r.get("reasoning_len", 0),
            "cost_rub": round(cost_rub(CFG["prices"], pcfg["model"], usage), 4),
            "latency_ms": r.get("latency_ms"),
            "attempts": attempt,
        }
        text = (r.get("text") or "").strip()
        if text or mt >= 12000:
            break
        mt = min(12000, mt * 2)  # reasoning-модель могла израсходовать лимит на размышления
    (study / "spec.json").write_text(json.dumps(
        {"ts": time.time(), "kind": kind, "used": bool(text), **info},
        ensure_ascii=False, indent=2), encoding="utf-8")
    if not text:
        sys.exit("планер вернул пустой ответ (reasoning съел max_tokens?) — "
                 "перезапустите spec или увеличьте planner.max_tokens")
    if not text.lstrip().startswith("#"):
        text = f"# Спека: {study.name}\n\n" + text
    spec_dst.write_text(text + "\n", encoding="utf-8")
    log(f"planner: черновик спеки в {spec_dst} ({info['model']}, "
        f"{info['tokens_in']}/{info['tokens_out']}t, {info['cost_rub']} ₽; сценарий {kind})")
    log("ДАЛЬШЕ: спека требует АППРУВА ЧЕЛОВЕКА до init/gen — проверьте arms, "
        "рубрику судьи, n и бюджет; затем init -> probe -> gen -> run -> judge -> report.")


def cmd_init(args) -> None:
    study = Path(args.study)
    state_path = study / "state.json"
    if state_path.exists() and not args.force:
        sys.exit(f"{state_path} уже существует; для пересоздания добавьте --force")

    spec_src = Path(args.spec)
    if not spec_src.exists():
        sys.exit(f"спека не найдена: {spec_src}")
    study.mkdir(parents=True, exist_ok=True)
    spec_dst = study / "spec.md"
    if spec_src.resolve() != spec_dst.resolve():
        spec_dst.write_text(read_text(spec_src), encoding="utf-8")

    # сценарий: явный --kind > spec.json (от фазы spec) > compare
    spec_meta = load_json(study / "spec.json") if (study / "spec.json").exists() else {}
    kind = resolve_kind(args.kind or str(spec_meta.get("kind") or ""))

    arms_src = Path(args.arms)
    arms = load_json(arms_src) if arms_src.exists() else sys.exit(f"arms не найден: {arms_src}")
    (study / "arms.json").write_text(json.dumps(arms, ensure_ascii=False, indent=2), encoding="utf-8")

    judge_model = args.judge or CFG["judge"]["model"]
    prices = dict(CFG["prices"])
    if args.judge_price:
        prices[judge_model] = [float(x) for x in args.judge_price.split(",")]

    def snap_role(rcfg: dict, model: str, temperature, max_tokens=None) -> dict:
        """Снапшот роли в state.json: параметры + маршрут (модель/temperature фиксируются)."""
        out = {"model": model, "temperature": temperature}
        if max_tokens:
            out["max_tokens"] = max_tokens
        # route/variant копируем только если модель не переопределена CLI-флагом:
        # чужой model с чужим route = рассинхрон (bare id на opencode-агенте и т.п.)
        if model == rcfg.get("model"):
            for f in ("route", "variant"):
                v = rcfg.get(f)
                if v not in (None, ""):
                    out[f] = v
        return out

    state = {
        "slug": study.name,
        "kind": kind,
        "created_ts": time.time(),
        "n": args.n or CFG["n"],
        "budget_rub": args.budget if args.budget is not None else CFG["budget_rub"],
        "generator": snap_role(CFG["generator"],
                               args.gen_model or CFG["generator"]["model"],
                               args.gen_temperature if args.gen_temperature is not None else CFG["generator"]["temperature"]),
        "runner": snap_role(CFG["runner"],
                            args.run_model or CFG["runner"]["model"],
                            args.run_temperature if args.run_temperature is not None else CFG["runner"]["temperature"],
                            args.run_max_tokens or CFG["runner"]["max_tokens"]),
        "judge": snap_role(CFG["judge"], judge_model,
                           args.judge_temperature if args.judge_temperature is not None else CFG["judge"]["temperature"],
                           args.judge_max_tokens or CFG["judge"]["max_tokens"]),
        "reporter": snap_role(CFG["reporter"],
                              args.reporter or CFG["reporter"]["model"],
                              args.reporter_temperature if args.reporter_temperature is not None else CFG["reporter"]["temperature"],
                              args.reporter_max_tokens or CFG["reporter"]["max_tokens"]),
        "prices": prices,
        "max_attempts": args.max_attempts or CFG["max_attempts"],
        "checkpoint_every": args.checkpoint_every or CFG["checkpoint_every"],
        "spec_hash": hashlib.sha256(read_text(spec_dst).encode("utf-8")).hexdigest()[:16],
    }
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    sync_agents(study)
    log(f"Инициализировано {study}/ (state.json, spec.md, arms.json; сценарий {kind}). "
        f"Бюджет {state['budget_rub']} ₽, судья {judge_model or 'НЕ ЗАДАН'} "
        f"(маршруты: runner={route_of(state['runner'])}, judge={route_of(state['judge'])})")


def cmd_gen(args) -> None:
    study = Path(args.study)
    state = load_json(study / "state.json")
    cases_path = study / "cases.jsonl"
    spec = read_text(study / "spec.md")
    kind = state.get("kind", "compare")
    gcfg = state["generator"]
    prices = state["prices"]
    sync_agents(study)
    target = args.n or state.get("n_actual") or state["n"]
    have = load_jsonl(cases_path)

    if len(have) >= target and not args.regenerate:
        log(f"gen: уже {len(have)} кейсов (цель {target}) — пропуск. (--regenerate для новой генерации)")
        return

    cases: list = list(have)  # слияние с существующими, а не перезапись
    seen: set = {c["hash"] for c in cases}
    gen_cost = 0.0
    existing_summary = "\n".join(f"- {c['prompt'][:80]}" for c in cases[-30:]) or "(пока нет)"
    batches = 0
    while len(cases) < target and batches < 6:
        batches += 1
        m = min(10, target - len(cases))
        check_budget(state, total_spend(study) + gen_cost)
        r = chat_role("generator", gcfg,
                      [{"role": "user",
                        "content": GEN_PROMPT.format(spec=spec, existing=existing_summary, m=m)
                                   + KINDS.get(kind, {}).get("gen", "")}],
                      run_dir=study, title=f"orp {study.name} gen")
        gen_cost += cost_rub(prices, gcfg["model"], r["usage"])
        try:
            arr = extract_json(r["text"])
            if not isinstance(arr, list):
                raise ValueError("не массив")
        except ValueError as e:
            log(f"  батч {batches}: распарсить не удалось ({e}) — ретрай")
            continue
        added = 0
        for c in arr:
            if not all(k in c for k in ("prompt", "expected_answer")):
                continue
            h = hashlib.sha256(c["prompt"].encode("utf-8")).hexdigest()[:16]
            if h in seen:
                continue
            seen.add(h)
            cases.append({
                "id": c.get("id") or f"c{len(cases) + 1:02d}",
                "domain": c.get("domain", ""),
                "prompt": str(c["prompt"]).strip(),
                "expected_answer": str(c["expected_answer"]).strip(),
                "hash": h,
            })
            added += 1
        existing_summary = "\n".join(f"- {c['prompt'][:80]}" for c in cases[-30:]) or "(пока нет)"
        log(f"  батч {batches}: +{added} уникальных, всего {len(cases)}/{target}")

    # контрольный проход: соответствие спеке
    if cases:
        check_budget(state, total_spend(study) + gen_cost)
        listing = "\n".join(
            f"{i + 1}. [{c['id']}] PROMPT: {c['prompt'][:600]}\n   ЭТАЛОН: {str(c['expected_answer'])[:80]}"
            for i, c in enumerate(cases))
        r = chat_role("generator", gcfg,
                      [{"role": "user",
                        "content": REVIEW_PROMPT.format(spec=spec, cases=listing)
                                   + KINDS.get(kind, {}).get("review", "")}],
                      run_dir=study, title=f"orp {study.name} review")
        gen_cost += cost_rub(prices, gcfg["model"], r["usage"])
        try:
            verdicts = {v.get("id"): v for v in extract_json(r["text"]) if isinstance(v, dict)}
            bad = [c for c in cases if verdicts.get(c["id"], {}).get("ok") is False]
            if bad:
                log(f"  контроль качества: отбраковано {len(bad)}: "
                    f"{[(c['id'], verdicts[c['id']].get('reason', '')) for c in bad]}")
                cases = [c for c in cases if verdicts.get(c["id"], {}).get("ok") is not False]
        except ValueError:
            log("  контроль качества: не распарсился — кейсы оставлены как есть")

    if len(cases) < target:
        log(f"ВНИМАНИЕ: кейсов {len(cases)} из {target} (нехватка отражена в n_actual)")
    for i, c in enumerate(cases, 1):
        c["id"] = f"c{i:02d}"
    cases_path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
    state["n_actual"] = len(cases)
    (study / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    prev_gen = {}
    gp = study / "gen.json"
    if gp.exists():
        try:
            prev_gen = load_json(gp)
        except Exception:
            pass
    (study / "gen.json").write_text(json.dumps(
        {"batches": batches, "cases": len(cases), "cost_rub": round(gen_cost, 2),
         "cost_total_rub": round(float(prev_gen.get("cost_total_rub") or 0) + gen_cost, 2),
         "ts": time.time()}, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"gen: {len(cases)} кейсов -> cases.jsonl, потрачено {gen_cost:.2f} ₽")


def cmd_run(args) -> None:
    study = Path(args.study)
    state = load_json(study / "state.json")
    cases = load_jsonl(study / "cases.jsonl")
    arms = load_json(study / "arms.json")
    runs_path = study / "runs.jsonl"
    rcfg = state["runner"]
    prices = state["prices"]
    # параметры рук на opencode-маршруте проводятся вариантами модели
    # (#<arm-id> с options в песочнице) — см. _arm_variants
    sync_agents(study, runner_rc=rcfg, arms=arms if route_of(rcfg) == "opencode" else None)
    done = {(r["case_id"], r["arm"]) for r in load_jsonl(runs_path)}

    planned = [(c, a) for c in cases for a in arms if (c["id"], a["id"]) not in done]
    direct = route_of(rcfg) == "direct"
    key = resolve_key() if direct else ""
    log(f"run: кейсов {len(cases)}, рук {len(arms)}, к выполнению {len(planned)} "
        f"(модель {rcfg['model']}, t={rcfg.get('temperature')}, маршрут {'direct' if direct else 'opencode'})")
    for i, (case, arm) in enumerate(planned, 1):
        spend = total_spend(study)
        check_budget(state, spend)
        try:
            if direct:
                r = chat(key, rcfg["model"], [{"role": "user", "content": case["prompt"]}],
                         temperature=rcfg["temperature"], max_tokens=rcfg["max_tokens"],
                         extra=arm.get("params") or {})
            else:
                r = chat_role("runner", rcfg, [{"role": "user", "content": case["prompt"]}],
                              run_dir=study, title=f"orp {study.name} run", arm=arm)
        except Exception as e:
            log(f"  [{i}/{len(planned)}] {case['id']}/{arm['id']}: ОШИБКА {str(e)[:120]} — пропуск")
            continue
        row = {
            "case_id": case["id"], "arm": arm["id"], "ts": time.time(),
            "answer": r["text"], "reasoning_len": r["reasoning_len"],
            "tokens_in": tok(r["usage"], "prompt_tokens", "input_tokens"),
            "tokens_out": answer_tokens(r["usage"]),
            "latency_ms": r["latency_ms"],
            "cost_rub": round(cost_rub(prices, rcfg["model"], r["usage"]), 4),
        }
        append_jsonl(runs_path, row)
        if i % state.get("checkpoint_every", 5) == 0 or i == len(planned):
            log(f"  [{i}/{len(planned)}] {case['id']}/{arm['id']} "
                f"out={row['tokens_out']}t {row['latency_ms']}ms "
                f"reasoning={row['reasoning_len']}ch spend={total_spend(study):.2f}₽")
    log(f"run: готово. Всего прогонов: {len(load_jsonl(runs_path))}, "
        f"потрачено всего {total_spend(study):.2f} ₽")


def cmd_judge(args) -> None:
    study = Path(args.study)
    state = load_json(study / "state.json")
    cases = {c["id"]: c for c in load_jsonl(study / "cases.jsonl")}
    runs = load_jsonl(study / "runs.jsonl")
    judge_path = study / "judge.jsonl"
    rubric = load_json(study / "rubric.json")
    jcfg = state["judge"]
    prices = state["prices"]
    if not jcfg.get("model"):
        sys.exit("Судья не задан (state.json -> judge.model). Перезапустите init с --judge.")
    direct = route_of(jcfg) == "direct"
    key = resolve_key() if direct else ""
    sync_agents(study)
    done = {(j["case_id"], j["arm"]) for j in load_jsonl(judge_path) if j.get("verdict")}

    todo = [r for r in runs if (r["case_id"], r["arm"]) not in done]
    log(f"judge: модель {jcfg['model']} (слепой, маршрут {'direct' if direct else 'opencode'}), "
        f"к оценке {len(todo)} из {len(runs)}")
    for i, run in enumerate(todo, 1):
        case = cases.get(run["case_id"])
        if not case:
            log(f"  [{i}/{len(todo)}] нет кейса {run['case_id']} — пропуск")
            continue
        kind_add = KINDS.get(state.get("kind", "compare"), {}).get("judge", "")
        user_prompt = (
            f"ЗАДАЧА:\n{case['prompt']}\n\n"
            f"ЭТАЛОННЫЙ ОТВЕТ (для сверки): {case['expected_answer']}\n\n"
            f"ОТВЕТ ИСПЫТУЕМОЙ МОДЕЛИ:\n{run['answer']}\n\n"
            f"РУБРИКА:\n{json.dumps(rubric, ensure_ascii=False, indent=1)}\n\n"
            + (kind_add + "\n\n" if kind_add else "")
            + "Верни СТРОГО JSON: "
            '{"correct": true|false, "format": true|false, "quality": 0|1|2, '
            '"issues": ["..."], "evidence": "краткое обоснование по пунктам рубрики"}'
        )
        verdict, usage, attempts, last_err = None, None, 0, ""
        while attempts < state.get("max_attempts", 3):
            attempts += 1
            check_budget(state, total_spend(study))
            try:
                if direct:
                    r = chat(key, jcfg["model"],
                             [{"role": "system", "content": JUDGE_SYSTEM},
                              {"role": "user", "content": user_prompt}],
                             temperature=jcfg["temperature"], max_tokens=jcfg["max_tokens"])
                else:
                    r = chat_role("judge", jcfg,
                                  [{"role": "user", "content": user_prompt}],
                                  run_dir=study, system=JUDGE_SYSTEM,
                                  title=f"orp {study.name} judge")
            except Exception as e:
                last_err = str(e)[:200]
                time.sleep(2)  # провайдер может отдавать транзиентные 4xx/5xx; ретрай-шторм без паузы жжёт бюджет
                continue
            usage = r["usage"]
            try:
                v = extract_json(r["text"])
                if not isinstance(v, dict) or "correct" not in v:
                    raise ValueError("нет поля correct")
                verdict = v
                break
            except ValueError as e:
                last_err = str(e)[:140]
        row = {
            "case_id": run["case_id"], "arm": run["arm"], "ts": time.time(),
            "attempts": attempts, "verdict": verdict,
            "error": None if verdict else last_err,
            "tokens_in": tok(usage or {}, "prompt_tokens", "input_tokens"),
            "tokens_out": answer_tokens(usage or {}),
            "cost_rub": round(cost_rub(prices, jcfg["model"], usage or {}), 4),
        }
        append_jsonl(judge_path, row)
        if i % state.get("checkpoint_every", 5) == 0 or i == len(todo):
            mark = "OK " if verdict else "FAIL"
            log(f"  [{i}/{len(todo)}] {mark} {run['case_id']}/{run['arm']} "
                f"attempts={attempts} spend={total_spend(study):.2f}₽")
    fails = [j for j in load_jsonl(judge_path) if not j.get("verdict")]
    log(f"judge: готово. Нераспарсенных вердиктов (стоп-бак): {len(fails)}")
    if fails:
        log(f"  стоп-бак: {[(j['case_id'], j['arm'], j['error']) for j in fails]}")


def cmd_report(args) -> None:
    study = Path(args.study)
    state = load_json(study / "state.json")
    runs = load_jsonl(study / "runs.jsonl")
    judged = [j for j in load_jsonl(study / "judge.jsonl") if j.get("verdict")]
    gen = load_json(study / "gen.json") if (study / "gen.json").exists() else {}

    def agg(rows):
        if not rows:
            return {"n": 0}
        pairs = {(r["case_id"], r["arm"]) for r in rows}
        cor = [j["verdict"].get("correct") is True for j in judged if (j["case_id"], j["arm"]) in pairs]
        fmt = [j["verdict"].get("format") is True for j in judged if (j["case_id"], j["arm"]) in pairs]
        qual = [j["verdict"].get("quality", 0) for j in judged if (j["case_id"], j["arm"]) in pairs]
        return {
            "n": len(rows),
            "correct_rate": round(sum(cor) / len(cor), 3) if cor else None,
            "format_rate": round(sum(fmt) / len(fmt), 3) if fmt else None,
            "mean_quality": round(sum(qual) / len(qual), 2) if qual else None,
            "mean_tokens_out": round(sum(r["tokens_out"] for r in rows) / len(rows), 1),
            "mean_reasoning_chars": round(sum(r.get("reasoning_len", 0) for r in rows) / len(rows), 1),
            "mean_latency_ms": round(sum(r["latency_ms"] for r in rows) / len(rows)),
            "cost_rub": round(sum(r["cost_rub"] for r in rows), 2),
        }

    arms = [a["id"] for a in load_json(study / "arms.json")]
    by_arm = {a: agg([r for r in runs if r["arm"] == a]) for a in arms}
    jmap = {(j["case_id"], j["arm"]): j["verdict"] for j in judged}
    a0, a1 = arms[0], arms[1] if len(arms) > 1 else arms[0]
    paired = {"both_correct": [], "both_wrong": [], f"only_{a0}": [], f"only_{a1}": []}
    for cid in {r["case_id"] for r in runs}:
        v0, v1 = jmap.get((cid, a0)), jmap.get((cid, a1)) if len(arms) > 1 else None
        if v0 and v1:
            x, y = v0.get("correct") is True, v1.get("correct") is True
            key = "both_correct" if x and y else "both_wrong" if not x and not y else \
                  (f"only_{a0}" if x else f"only_{a1}")
            paired[key].append(cid)
    stats = {
        "generated_cases": gen.get("cases"), "gen_cost_rub": gen.get("cost_total_rub"),
        "judge_cost_rub": round(sum(j["cost_rub"] for j in load_jsonl(study / "judge.jsonl")), 2),
        "judge_failures": len(load_jsonl(study / "judge.jsonl")) - len(judged),
        "by_arm": by_arm, "paired": {k: v for k, v in paired.items()},
        "total_spend_rub": round(total_spend(study), 2), "budget_rub": state["budget_rub"],
    }
    (study / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [f"# Отчёт: {state['slug']}", "",
          f"Спека: spec.md (hash {state['spec_hash']}), судья: `{state['judge']['model']}` (слепой), "
          f"исполнитель: `{state['runner']['model']}`", "",
          "## Результаты по рукам", "",
          "| Рука | n | correct | format | quality | токены out | reasoning, зн. | латентность мс | ₽ |",
          "|---|---|---|---|---|---|---|---|---|"]
    for a, s in by_arm.items():
        md.append(f"| {a} | {s['n']} | {s['correct_rate']} | {s['format_rate']} | {s['mean_quality']} | "
                  f"{s['mean_tokens_out']} | {s['mean_reasoning_chars']} | {s['mean_latency_ms']} | {s['cost_rub']} |")
    md += ["", "## Парные исходы (correct)", ""]
    for k, v in paired.items():
        md.append(f"- {k}: {len(v)} {v if len(v) <= 10 else ''}")
    md += ["", f"## Бюджет: {stats['total_spend_rub']} ₽ из {state['budget_rub']} ₽ "
               f"(генерация {gen.get('cost_total_rub')} ₽, судья {stats['judge_cost_rub']} ₽)",
           f"Судья-сбои (стоп-бак): {stats['judge_failures']}"]

    # Репортёр: подытоживает задачу после судьи (цель -> метод -> цифры -> выводы).
    rcfg = state.get("reporter") or CFG.get("reporter") or {}
    conclusion, rep_used, rep_reason, rep_info = None, False, None, None
    if not rcfg.get("model"):
        rep_reason = "репортёр не задан"
    elif not judged:
        rep_reason = "нет вердиктов судьи"
    else:
        try:
            mt = int(rcfg.get("max_tokens", 8000))
            for attempt in (1, 2):
                r = chat_role("reporter", rcfg,
                              [{"role": "user", "content": reporter_input(
                                  state, read_text(study / "spec.md"),
                                  load_json(study / "arms.json"), stats, judged)}],
                              run_dir=study, system=REPORTER_SYSTEM,
                              title=f"orp {study.name} report")
                usage = r.get("usage") or {}
                rep_info = {
                    "model": rcfg["model"],
                    "tokens_in": tok(usage, "prompt_tokens", "input_tokens"),
                    "tokens_out": answer_tokens(usage),
                    "reasoning_len": r.get("reasoning_len", 0),
                    "cost_rub": round(cost_rub(state["prices"], rcfg["model"], usage), 4),
                    "latency_ms": r.get("latency_ms"),
                    "attempts": attempt,
                }
                conclusion = (r.get("text") or "").strip()
                if conclusion or mt >= 12000:
                    break
                # reasoning-модель могла израсходовать лимит на размышления: удваиваем и повторяем
                mt = min(12000, mt * 2)
            rep_used = bool(conclusion)
            if not rep_used:
                rep_reason = ("пустой ответ репортёра (reasoning съел лимит? "
                              "увеличьте reporter.max_tokens)")
        except SystemExit:
            rep_reason = "ключ не найден"
        except Exception as e:
            rep_reason = str(e)[:160]
    (study / "report.json").write_text(json.dumps(
        {"ts": time.time(), "used": rep_used, "reason": rep_reason,
         **(rep_info or {})},
        ensure_ascii=False, indent=2), encoding="utf-8")
    if rep_used:
        log(f"reporter: итоги написаны ({rep_info['model']}, "
            f"{rep_info['tokens_in']}/{rep_info['tokens_out']}t, {rep_info['cost_rub']} ₽)")
    else:
        log(f"reporter: пропущен ({rep_reason}) — раздел итогов оставлен шаблонным")
    md += ["", conclusion if conclusion else "## Выводы"]
    if not conclusion:
        md += ["", "<заполняет агент/человек: интерпретация с учётом n и порога шума>"]
    md += [""]
    (study / "report.md").write_text("\n".join(md), encoding="utf-8")
    log(json.dumps(stats, ensure_ascii=False, indent=1))
    log(f"\nreport.md, stats.json, report.json записаны в {study}")


def cmd_status(args) -> None:
    study = Path(args.study)
    state = load_json(study / "state.json")
    cases = load_jsonl(study / "cases.jsonl")
    runs = load_jsonl(study / "runs.jsonl")
    judged_all = load_jsonl(study / "judge.jsonl")
    judged = [j for j in judged_all if j.get("verdict")]
    arms = [a["id"] for a in load_json(study / "arms.json")]
    per_arm_runs = {a: sum(1 for r in runs if r["arm"] == a) for a in arms}
    per_arm_pass = {}
    for a in arms:
        v = [j["verdict"].get("correct") is True for j in judged if j["arm"] == a]
        per_arm_pass[a] = f"{sum(v)}/{len(v)}" if v else "-"
    spend = total_spend(study)
    info = {
        "study": str(study), "phase": current_phase(study, state),
        "kind": state.get("kind", "compare"),
        "cases": len(cases), "target": state.get("n_actual") or state.get("n"),
        "runs_per_arm": per_arm_runs,
        "judged_per_arm": {a: sum(1 for j in judged if j["arm"] == a) for a in arms},
        "pass_rate_so_far": per_arm_pass,
        "judge_failures": len(judged_all) - len(judged),
        "spend_rub": round(spend, 2), "budget_rub": state["budget_rub"],
        "budget_left_rub": round(state["budget_rub"] - spend, 2),
        "runner": state["runner"]["model"], "judge": state["judge"]["model"],
        "reporter": (state.get("reporter") or CFG.get("reporter") or {}).get("model"),
        "config_source": CFG_SOURCES.get("user_config"),
    }
    if args.json:
        log(json.dumps(info, ensure_ascii=False, indent=1))
    else:
        log(f"Исследование: {info['study']}")
        log(f"Фаза: {info['phase']}; сценарий: {info['kind']}")
        log(f"Кейсы: {info['cases']} (цель {info['target']}); прогоны: {per_arm_runs}; "
            f"оценено: {info['judged_per_arm']}; pass-rate: {per_arm_pass}")
        log(f"Судья-сбои: {info['judge_failures']}; бюджет: {info['spend_rub']} / "
            f"{info['budget_rub']} ₽ (осталось {info['budget_left_rub']} ₽)")


def cmd_config(args) -> None:
    """Показать эффективный конфиг и источник ключа (значение ключа НЕ печатается)."""
    key_src = "-"
    try:
        key_src = resolve_key(with_source=True)[0]
    except SystemExit:
        key_src = "КЛЮЧ НЕ НАЙДЕН (нужен только для прямого маршрута)"
    opts_src = CFG_SOURCES.get("opencode_options")
    # дрифт: роли, которых нет ни в legacy-файле, ни в блоке options плагина
    configured: set = set()
    if CFG_SOURCES.get("user_config") == "loaded":
        try:
            user_cfg = load_json(USER_CONFIG_PATH)
            configured |= {r for r in ROLE_NAMES
                           if ((user_cfg.get(r) or {}).get("model") or "").strip()}
        except Exception:
            pass
    if opts_src:
        configured |= {r for r in ROLE_NAMES if ((CFG.get(r) or {}).get("model") or "").strip()}
    missing = [r for r in ROLE_NAMES if r not in configured]
    out = {
        "user_config_path": str(USER_CONFIG_PATH),
        "user_config": CFG_SOURCES.get("user_config"),
        "opencode_options": opts_src or "не найден (можно задать роли в блоке options плагина)",
        "key_source": key_src,
        "routes": {r: route_of(CFG.get(r) or {}) for r in ROLE_NAMES if (CFG.get(r) or {}).get("model")},
        "roles_not_configured": missing,
        "effective": CFG,
    }
    if missing:
        out["hint"] = "запустите /research-setup — мастер выберет модели и для новых ролей"
    log(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_models(args) -> None:
    """Каталог моделей провайдера конвейера (GET /models). Ключ не печатается."""
    key = resolve_key()
    try:
        data = api("/models", key).get("data", [])
    except Exception as e:
        sys.exit(f"Не удалось получить каталог моделей ({CFG['base_url']}/models): {str(e)[:160]}")
    ids = sorted(m.get("id", "") for m in data if m.get("id"))
    log(json.dumps({"base_url": CFG["base_url"], "count": len(ids), "models": ids,
                    "known_prices_rub": CFG["prices"],
                    "opencode_providers": sorted(opencode_provider_ids()),
                    "hint": "модели opencode (providerID/id) перечисляет инструмент research.models "
                            "плагина — их можно ставить ролям с route=opencode"},
                   ensure_ascii=False, indent=1))


# ---------------------------------------------------------------- prompts

GEN_PROMPT = """Ты — генератор тестовых кейсов для исследования LLM. Строго следуй спецификации:

<SPEC>
{spec}
</SPEC>

Уже сгенерированные ранее кейсы (НЕ повторяй их по структуре и сюжету):
{existing}

Сгенерируй {m} РАЗЛИЧНЫХ кейсов. Верни СТРОГО JSON-массив объектов без markdown:
[{{"id": "c<номер>", "domain": "<категория>", "prompt": "<полный текст задачи>", "expected_answer": "<короткий проверяемый ответ>"}}]
Требования: покрытие всех категорий домена из спецификации; разнообразие формулировок;
однозначная выводимость ответа из условия; ничего вне спецификации."""

REVIEW_PROMPT = """Ты — контролёр качества кейсов. Спецификация:

<SPEC>
{spec}
</SPEC>

Кейсы (текст промпта показан с обрезкой до 600 знаков для экономии — сам факт
обрезки показа НЕ дефект кейса; оценивай только видимое содержание):

{cases}

Проверь каждый кейс на соответствие спецификации (включая раздел «Запрещено», если есть):
однозначная выводимость ответа, отсутствие тривиальности/двойного дна/зависимости от контекста.
Верни СТРОГО JSON-массив, каждый id РОВНО ОДИН РАЗ:
[{{"id": "...", "ok": true|false, "reason": "<кратко, только если !ok>"}}]
для ВСЕХ кейсов."""

JUDGE_SYSTEM = """Ты — строгий независимый судья ответов LLM. Судишь слепо: тебе не сообщается,
какая модель или режим сгенерировал ответ. Оценивай только по рубрике. Не смягчай вердикты,
не угадывай намерения. Ответ — СТРОГО один JSON-объект без markdown."""


PLANNER_SYSTEM = """Ты — методолог исследований LLM, пишешь черновик спеки (spec.md) для конвейера
research-pipeline: спека -> генерация кейсов -> прогоны -> слепой судья -> отчёт.
По брифу пользователя составь спецификацию сравнительного исследования. Обязательные разделы:
1) Цель и главный вопрос (что сравниваем и какой исход считаем успехом);
2) Руки (arms): id, модель, параметры (thinking/temperature), зачем каждая в сравнении;
3) Кейсы: что такое один кейс, поля (prompt, answer keys), требования к сложности
   (base fail-rate желательно 30-60%, иначе разницу не увидеть), источник, n;
4) Рубрика судьи: поля вердикта (correct/format/quality 0-5), критерии, анти-биас (судья не видит руку);
5) Метрики и план анализа: парные исходы, пороги шума с учётом n;
6) Бюджет и стоп-условия: оценки стоимости по ролям, лимит ₽, стоп-бак на ретраи;
7) Ограничения и угрозы валидности.
Пиши на русском, компактный markdown, заголовок первого уровня "# Спека: <slug>".
Цены моделей не выдумывай: если их нет в брифе — помети "<цена: уточнить>".
Верни ЧИСТЫЙ markdown без мета-комментариев о себе. Спеку будет утверждать человек."""

REPORTER_SYSTEM = """Ты — аналитик, подводящий итоги завершённого исследования LLM. Тебе даны спецификация задачи,
руки сравнения, статистика и типичные замечания судьи. Напиши раздел «Подведение итогов» на русском языке.
Правила: опирайся ТОЛЬКО на переданные данные; не выдумывай числа — цифры бери из статистики как есть;
учитывай размер выборки (при малых n разница <10 п.п. — шум); отдельно отметь ограничения и что исследовать дальше.
Структура: цель задачи; метод (кто генерировал, исполнял, судил — одной строкой); ключевые результаты (главные цифры);
вывод; ограничения; рекомендации. Верни ЧИСТЫЙ markdown: начни строкой "## Подведение итогов", без заголовка первого
уровня, без мета-комментариев о себе."""


def reporter_input(state: dict, spec: str, arms_def: list, stats: dict, judged: list) -> str:
    issues, seen = [], set()
    for j in judged:
        for s in ((j.get("verdict") or {}).get("issues") or []):
            if isinstance(s, str) and s.strip():
                k = s.strip().lower()
                if k not in seen:
                    seen.add(k)
                    issues.append(s.strip())
    spec = (spec or "").strip()
    if len(spec) > 6000:
        spec = spec[:6000] + "\n…(обрезано для экономии контекста)"
    issues_str = "\n".join("- " + s for s in issues[:30]) or "- (не зафиксировано)"
    return (
        "СПЕЦИФИКАЦИЯ ЗАДАЧИ:\n<SPEC>\n" + spec + "\n</SPEC>\n\n"
        + "РУКИ СРАВНЕНИЯ: " + json.dumps(arms_def, ensure_ascii=False)[:800] + "\n"
        + f"Генератор кейсов: {state['generator']['model']}; "
        + f"исполнитель: {state['runner']['model']}; судья (слепой): {state['judge']['model']}\n\n"
        + "СТАТИСТИКА (stats.json):\n" + json.dumps(stats, ensure_ascii=False, indent=1) + "\n\n"
        + "ТИПИЧНЫЕ ЗАМЕЧАНИЯ СУДЬИ (уникальные, до 30):\n" + issues_str + "\n\n"
        + "Напиши раздел «Подведение итогов» задачи согласно системной инструкции."
    )


# ---------------------------------------------------------------- сценарии (kind)
# Сценарий задаётся при spec (--kind), сохраняется в spec.json и state.json (при init)
# и добавляет адресные аддендумы к промптам планера, генератора, контролёра и судьи.
# Кейсы во всех сценариях самодостаточны: контекст проекта подаётся фрагментами в условии,
# исполнитель работает без инструментов; слепота судьи не нарушается.

KINDS = {
    "compare": {  # базовый: сравнение рук/моделей на знаниевых задачах
        "planner": "",
        "gen": "",
        "review": "",
        "judge": "",
    },
    "audit": {  # аудит с указанием цели
        "planner": (
            "\n\nСЦЕНАРИЙ: аудит с указанием цели. Дополнительно зафиксируй в спеке:\n"
            "- Цель аудита: что именно проверяется (безопасность, корректность, качество кода/текста, соответствие требованиям);\n"
            "- Материалы аудита: что входит в условие кейса (фрагмент кода/документа/плана — целиком в условии, исполнитель работает без инструментов);\n"
            "- Эталонные находки: known-issue список для каждого кейса; expected_answer = перечень эталонных находок;\n"
            "- Рубрика: полнота обнаружения эталонных находок + отсутствие ложных срабатываний + приоритизация."
        ),
        "gen": (
            "\n\nСЦЕНАРИЙ: аудит с указанием цели. Каждый кейс — аудиторская задача: в prompt входят материалы "
            "(фрагмент кода/документа/плана с ЗАРАНЕЕ ЗАЛОЖЕННЫМИ конкретными дефектами, находки однозначно выводимы) "
            "и явная цель аудита. expected_answer = эталонный перечень находок (короткие проверяемые формулировки). "
            "Правило «не требуются код» не применяется: материалы в условии обязательны; интернет и внешние данные по-прежнему не нужны."
        ),
        "review": (
            "\n\nСЦЕНАРИЙ: аудит. Дополнительно проверь: в кейсе есть и материалы, и явная цель аудита; "
            "в материалы заложены конкретные проверяемые дефекты; expected_answer — перечень находок, "
            "однозначно выводимых из материалов, без домысливания."
        ),
        "judge": (
            "\n\nСЦЕНАРИЙ: аудит с целью. «correct» = все эталонные находки обнаружены (перефразировки допустимы); "
            "пропуск хотя бы одной эталонной находки = correct=false. Ложные срабатывания отмечай в issues и снижай quality. "
            "Оценивай качество приоритизации находок."
        ),
    },
    "feature": {  # задача-фича / доработка существующего проекта
        "planner": (
            "\n\nСЦЕНАРИЙ: задача-фича / доработка существующего проекта. Дополнительно зафиксируй в спеке:\n"
            "- Контекст проекта: стек/структура и ФРАГМЕНТЫ существующего кода (вставляются целиком в условия кейсов);\n"
            "- Формулировка фичи: что должно появиться/измениться, ограничения совместимости со стилем и интерфейсами существующего кода;\n"
            "- Эталонный ответ: ключевые элементы верного решения (подход, функции/сигнатуры, обработка граничных случаев);\n"
            "- Рубрика: корректность подхода, согласованность с существующим кодом, полнота решения.\n"
            "Если применимо, зафиксируй базовую линию: как задача ведёт себя без фичи."
        ),
        "gen": (
            "\n\nСЦЕНАРИЙ: задача-фича. Каждый кейс — самодостаточная задача доработки: в prompt входят фрагменты "
            "существующего кода (реалистичный мини-проект) и однозначное описание требуемой фичи/изменения. "
            "expected_answer = перечень ключевых элементов верного решения (короткие проверяемые пункты). "
            "Правило «не требуются код» не применяется: код в условии обязателен; задача решается без инструментов и интернета."
        ),
        "review": (
            "\n\nСЦЕНАРИЙ: фича/доработка. Дополнительно проверь: в кейсе есть фрагменты существующего кода и "
            "однозначное описание фичи; условия достаточно для решения без угадываний; "
            "expected_answer — проверяемые ключевые пункты решения, согласованные с кодом из условия."
        ),
        "judge": (
            "\n\nСЦЕНАРИЙ: фича/доработка. «correct» = решение покрывает все эталонные ключевые пункты и согласуется "
            "с существующим кодом из условия (стиль, интерфейсы, граничные случаи). "
            "Расхождения с существующим кодом и пропущенные граничные случаи — в issues и минус quality."
        ),
    },
    "bugfix": {  # исправление багов
        "planner": (
            "\n\nСЦЕНАРИЙ: исправление багов. Дополнительно зафиксируй в спеке:\n"
            "- Типы багов: логические ошибки, краевые случаи, регрессии, несоответствие спецификации;\n"
            "- Формат кейса: симптом (что наблюдается) + код с дефектом + ожидаемое поведение; воспроизводимость строго из условия;\n"
            "- Эталонный ответ: первопричина + суть исправления;\n"
            "- Рубрика: верная первопричина, корректность фикса, отсутствие регрессий; фикс «в лоб» (заметание симптома) = неверный."
        ),
        "gen": (
            "\n\nСЦЕНАРИЙ: багфикс. Каждый кейс — самодостаточный баг-репорт: в prompt входят код с дефектом, "
            "симптом (неверный вывод/ошибка) и ожидаемое поведение; дефект однозначно диагностируем из условия "
            "(нет двух равновероятных причин). expected_answer = «первопричина: ...; фикс: ...» кратко. "
            "Варьируй типы багов: логическая ошибка, краевой случай, регрессия, несоответствие спецификации. "
            "Правило «не требуются код» не применяется: код в условии обязателен."
        ),
        "review": (
            "\n\nСЦЕНАРИЙ: багфикс. Дополнительно проверь: в кейсе есть код с дефектом, симптом и ожидаемое поведение; "
            "дефект однозначно диагностируем из условия; expected_answer называет первопричину и суть исправления."
        ),
        "judge": (
            "\n\nСЦЕНАРИЙ: багфикс. «correct» = верно названа первопричина И корректно описано исправление. "
            "Исправление, лишь устраняющее симптом без устранения причины = correct=false с пометкой в issues. "
            "За отсутствие анализа регрессий — минус quality."
        ),
    },
}


def resolve_kind(value: str) -> str:
    k = (value or "compare").strip() or "compare"
    if k not in KINDS:
        sys.exit(f"неизвестный сценарий '{k}'; допустимы: {', '.join(KINDS)}")
    return k


# ---------------------------------------------------------------- cli

def main() -> None:
    load_config()
    ap = argparse.ArgumentParser(
        description="Research pipeline (spec/probe/init/gen/run/judge/report/status/config)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("spec", help="черновик спеки от роли planner (аппрув человека — до init)")
    p.add_argument("--study", required=True)
    p.add_argument("--brief", default="", help="бриф задачи текстом")
    p.add_argument("--brief-file", default="", help="бриф задачи из файла (utf-8)")
    p.add_argument("--kind", default="compare", choices=sorted(KINDS),
                   help="сценарий: compare | audit | feature | bugfix")
    p.add_argument("--force", action="store_true", help="перезаписать существующий spec.md")
    p.set_defaults(fn=cmd_spec)

    p = sub.add_parser("probe", help="проверка ключа, моделей и thinking-режимов")
    p.add_argument("--study", default="")
    p.set_defaults(fn=cmd_probe)

    p = sub.add_parser("init", help="создать исследование из спеки")
    p.add_argument("--study", required=True)
    p.add_argument("--spec", required=True)
    p.add_argument("--kind", default="",
                   help="сценарий (compare|audit|feature|bugfix); по умолчанию — из spec.json или compare")
    p.add_argument("--arms", required=True)
    p.add_argument("--n", type=int, default=0)
    p.add_argument("--budget", type=float, default=None)
    p.add_argument("--judge", default="")
    p.add_argument("--judge-price", default="")
    p.add_argument("--judge-temperature", type=float, default=None)
    p.add_argument("--judge-max-tokens", type=int, default=0)
    p.add_argument("--reporter", default="")
    p.add_argument("--reporter-temperature", type=float, default=None)
    p.add_argument("--reporter-max-tokens", type=int, default=0)
    p.add_argument("--gen-model", default="")
    p.add_argument("--gen-temperature", type=float, default=None)
    p.add_argument("--run-model", default="")
    p.add_argument("--run-temperature", type=float, default=None)
    p.add_argument("--run-max-tokens", type=int, default=0)
    p.add_argument("--max-attempts", type=int, default=0)
    p.add_argument("--checkpoint-every", type=int, default=0)
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_init)

    for name, fn in (("gen", cmd_gen), ("run", cmd_run), ("judge", cmd_judge),
                     ("report", cmd_report), ("status", cmd_status)):
        p = sub.add_parser(name)
        p.add_argument("--study", required=True)
        if name == "gen":
            p.add_argument("--n", type=int, default=0)
            p.add_argument("--regenerate", action="store_true")
        if name == "status":
            p.add_argument("--json", action="store_true")
        p.set_defaults(fn=fn)

    p = sub.add_parser("config", help="показать эффективный конфиг и источник ключа")
    p.set_defaults(fn=cmd_config)

    p = sub.add_parser("models", help="каталог моделей провайдера (для выбора ролей)")
    p.set_defaults(fn=cmd_models)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
