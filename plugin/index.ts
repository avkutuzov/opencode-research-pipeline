import { Plugin } from "@opencode/plugin"
import { existsSync, readFileSync, writeFileSync } from "node:fs"
import { spawn } from "node:child_process"
import os from "node:os"
import path from "node:path"
import { fileURLToPath } from "node:url"

// Путь к скрипту конвейера: options -> env -> глобальный скилл -> бандл пакета.
function resolveScript(options?: { scriptPath?: string }): string {
  if (options?.scriptPath) return options.scriptPath
  const fromEnv = process.env.RESEARCH_PIPELINE_SCRIPT
  if (fromEnv) return fromEnv
  const globalSkill = path.join(
    os.homedir(),
    ".config",
    "opencode",
    "skills",
    "research-pipeline",
    "scripts",
    "research.py",
  )
  if (existsSync(globalSkill)) return globalSkill
  return fileURLToPath(new URL("../skill/scripts/research.py", import.meta.url))
}

// Пользовательский конфиг конвейера (слой 3): env -> ~/.config/opencode/research-pipeline.json.
function userConfigPath(): string {
  return (
    process.env.RESEARCH_PIPELINE_CONFIG ||
    path.join(os.homedir(), ".config", "opencode", "research-pipeline.json")
  )
}

// JSON с защитой от BOM (PS 5.1 Set-Content -Encoding UTF8 пишет BOM; JSON.parse на \ufeff падает).
function readJsonSafe(file: string): Record<string, unknown> | null {
  try {
    if (!existsSync(file)) return null
    const raw = readFileSync(file, "utf-8").replace(/^\ufeff/, "")
    return JSON.parse(raw) as Record<string, unknown>
  } catch {
    return null
  }
}

// Версия схемы пользовательского конфига; растёт при добавлении ролей/полей.
const CONFIG_VERSION = 2
const ALL_ROLES = ["planner", "generator", "runner", "judge", "reporter"] as const

// Дрифт конфига: роли, которых нет в ФАЙЛЕ пользователя (подхвачен дефолт — пора /research-setup).
function configDrift(): string[] {
  const cfg = readJsonSafe(userConfigPath()) ?? {}
  return ALL_ROLES.filter(
    (r) => !(((cfg[r] as { model?: string } | undefined)?.model ?? "").trim()),
  )
}

function deepMerge(
  base: Record<string, unknown>,
  extra: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = { ...base }
  for (const [k, v] of Object.entries(extra)) {
    const b = out[k]
    if (
      v && typeof v === "object" && !Array.isArray(v) &&
      b && typeof b === "object" && !Array.isArray(b)
    ) {
      out[k] = deepMerge(b as Record<string, unknown>, v as Record<string, unknown>)
    } else {
      out[k] = v
    }
  }
  return out
}

function execPy(script: string, args: string[], cwd: string, signal?: AbortSignal): Promise<string> {
  return new Promise((resolve, reject) => {
    const py = process.platform === "win32" ? "python" : "python3"
    const p = spawn(py, [script, ...args], {
      cwd,
      signal,
      windowsHide: true,
      env: { ...process.env, PYTHONIOENCODING: "utf-8" },
    })
    let out = ""
    let err = ""
    p.stdout.on("data", (d) => (out += d))
    p.stderr.on("data", (d) => (err += d))
    p.on("error", reject)
    p.on("close", (code) => {
      if (code === 0) resolve(out)
      else reject(new Error(`exit ${code}: ${(err || out).slice(-600)}`))
    })
  })
}

const inputStudy = {
  type: "object" as const,
  properties: {
    study: { type: "string", description: "Каталог исследования, напр. research/pilot-thinking" },
    dir: { type: "string", description: "Рабочий каталог проекта (по умолчанию — каталог сессии)" },
  },
  required: ["study"],
  additionalProperties: false,
}

const roleSchema = {
  type: "object" as const,
  properties: {
    model: { type: "string", description: "id модели у провайдера конвейера" },
    temperature: { type: "number" },
    max_tokens: { type: "integer" },
  },
  required: ["model"],
  additionalProperties: false,
}

const WIZARD_PROMPT = `Ты проводишь интерактивный мастер настройки конвейера research-pipeline: пользователь выбирает модели для ролей. Действуй по шагам; все выборы спрашивай у пользователя инструментом question (3-6 конкретных вариантов + возможность своего ответа), за него не выбирай.

ШАГ 1 - данные. Вызови research.models. В ответе: provider_pipeline.recommended - модели с известными ценами (НАЧНИ КАНДИДАТОВ С НИХ), provider_pipeline.catalog - полный каталог id (только для тебя; каталог id реально доступен по ключу), opencode_registry - модели opencode (цены USD/1M). Предлагать можно ТОЛЬКО id из каталога провайдера конвейера - именно через него идут прогоны.

ШАГ 2 - роли, по одной, у КАЖДОЙ свой фильтр. Для роли по порядку:
а) question "По какому примерному названию фильтровать модели для <роль>?" - варианты: "показать рекомендованные", "тот же фильтр, что для предыдущей роли" (кроме первой роли), 2-3 популярных префикса из каталога (например "glm", "kimi", "deepseek") + свободный ввод.
б) отфильтруй catalog по подстроке (без учёта регистра, по id и имени). Фильтр пуст или "показать рекомендованные" - основа recommended.
в) question с максимум 6 кандидатами ИЗ ОТФИЛЬТРОВАННОГО: id, цена, одной строкой - почему подходит; если фильтрованных меньше трёх - дополни из recommended.
НИКОГДА не выводи полный каталог в вопрос - каталог нужен только тебе для подбора кандидатов. Пользователь всегда может ввести свою модель свободным ответом. Роли и их особенности:
- planner - планер, пишет черновик спеки (research.py spec, вызывается 1 раз на исследование): сильная методология и русская проза; допустимо совпадение с судьёй.
- generator - генератор кейсов, temperature 0.9: дешёвая и разнообразная.
- runner - исполнитель кейсов, temperature 0.25: дешёвая и стабильная; чаще всего та же, что generator.
- judge - слепой судья, temperature 0.1: СТРОГО другая семья моделей, чем runner (анти-биас), сильная и дисциплинированная в JSON.
- reporter - репортёр, пишет раздел «Подведение итогов» задачи после судьи (цель -> метод -> цифры -> выводы): сильная русская проза и аккуратность с числами; вызывается 1 раз на исследование, поэтому цена вторична; допустимо совпадение с судьёй.

ШАГ 3 - цены. Для каждой выбранной модели без известной цены спроси цену за 1М токенов [input, output] в рублях (можно приблизительную; влияет только на учёт бюджета).

ШАГ 4 - запись. Вызови research.setup с config: выбранные роли (поле model обязательно; temperature/max_tokens не передавай - возьмутся по умолчанию, если пользователь явно не попросил иное) и prices для новых моделей. Покажи итог: роль -> модель -> цена, путь записанного конфига; напомни порядок запуска: спека (аппрув человека) -> init -> gen -> run -> judge -> report, а перед первым прогоном полезен probe.

Ничего, кроме пользовательского конфига конвейера, не меняй. Ключи API не запрашивай и никуда не записывай.`

const ORCHESTRATOR_PROMPT = `Ты дирижёр конвейера research-pipeline, а не исполнитель. Проводи задачу пользователя СТРОГО через конвейер - фазы выполняют настроенные роли-модели через API провайдера, твоя сессионная модель в прогон не входит.

ШАГ 1 - состояние. Вызови research.status (study - каталог исследования; если его ещё нет - предложи slug и создай). Прочитай ~/.config/opencode/research-pipeline.json и покажи пользователю таблицу: роль -> модель -> цена; рядом - текущую модель сессии. Если роли не настроены - остановись и предложи /research-setup.

ШАГ 2 - спека. Запусти research.phase (phase=spec, brief=суть задачи от пользователя) - черновик напишет роль planner. Если planner не настроен - предложи /research-setup или составь спеку сам по references/templates.md из скилла. БЕЗ явного аппрува человека фазы не запускать.

ШАГ 3 - фазы в порядке: spec (уже сделан в шаге 2) -> probe -> init -> gen -> run -> judge -> report.
- probe/gen/run/judge/report - ТОЛЬКО инструментом research.phase (он зовёт роли-модели провайдера); init не делает вызовов моделей - запусти scripts/research.py init из скилла.
- ЗАПРЕЩЕНО: генерировать кейсы, выполнять прогоны, судить вердикты или писать выводы исследования своей сессионной моделью - её ответы не попадают в runs.jsonl/judge.jsonl и обесценивают измерение.
- После каждой фазы вызови research.status и покажи счётчики и потраченное; чекпоинт - в work.md проекта.

Бюджет проверяй перед каждой фазой (spend в status): превышение - стоп и вопрос пользователю. Интерпретация готовых цифр из статуса и отчёта - твоя работа, делай её после report.`

const DISCIPLINE_RULE = `ЖЕЛЕЗНОЕ ПРАВИЛО research-pipeline: исследовательские задачи (провести исследование, сравнить модели/режимы, прогнать кейсы, батч-оценка) выполняются ТОЛЬКО через конвейер - фазы spec/probe/gen/run/judge/report инструментами research.* или scripts/research.py, которые вызывают настроенные роли-модели по API провайдера. ЗАПРЕЩЕНО генерировать кейсы, делать прогоны, судить, писать спеку или итоги исследования своей сессионной моделью (черновик спеки - роль planner) - её ответы не попадают в артефакты конвейера и обесценивают измерение. Команды: /research (провести исследование), /research-setup (выбор моделей ролей).`

export default Plugin.define({
  id: "research-pipeline",
  async setup(ctx) {
    const script = resolveScript(ctx.options as { scriptPath?: string } | undefined)
    let drift = configDrift()
    await ctx.tool.transform((editor) => {
      editor.namespace({
        name: "research",
        description:
          "Research pipeline: статус и фазы конвейера (gen/run/judge/report), модели и настройка ролей. Любая исследовательская задача выполняется ТОЛЬКО через этот namespace: фазы гоняют настроенные роли-модели через API провайдера, сессионная модель агента в прогон не попадает.",
      })
      editor.add({
        name: "status",
        description:
          "Статус исследования: фаза, счётчики, pass-rate, бюджет. ВЫЗЫВАТЬ ПЕРЕД ЛЮБЫМ действием с конвейером и после каждого шага — состояние живёт на диске, не в памяти сессии.",
        input: inputStudy,
        options: { namespace: "research", codemode: true },
        execute: async (input, context) => {
          const dir = (input as { dir?: string }).dir ?? ctx.location.directory
          const study = (input as { study: string }).study
          const out = await execPy(script, ["status", "--study", study, "--json"], dir, context?.signal)
          return { content: out }
        },
      })
      editor.add({
        name: "phase",
        description:
          "Запустить фазу конвейера: spec | probe | gen | run | judge | report (spec — черновик спеки ролью planner, требует brief; аппрув человека обязателен до gen). Фаза сама вызывает настроенные роли-модели через API провайдера - сессионная модель агента в прогон не входит. ЗАПРЕЩЕНО заменять фазу своей работой в чате (генерация кейсов, прогоны, вердикты): такие ответы не попадают в артефакты. Фазы идемпотентны; артефакты jsonl append-only. Фаза report после judge вызывает репортёра. После фазы вызвать research_status.",
        input: {
          type: "object",
          properties: {
            phase: {
              type: "string",
              enum: ["spec", "probe", "gen", "run", "judge", "report"],
              description: "Фаза",
            },
            study: { type: "string", description: "Каталог исследования" },
            brief: { type: "string", description: "Для phase=spec: бриф задачи (цель, руки, ожидания)" },
            force: {
              type: "boolean",
              description: "Для phase=spec: перезаписать существующий spec.md",
            },
            dir: { type: "string", description: "Рабочий каталог проекта" },
          },
          required: ["phase", "study"],
          additionalProperties: false,
        },
        options: { namespace: "research", codemode: true },
        execute: async (input, context) => {
          const { phase, study, brief, force } = input as {
            phase: string
            study: string
            brief?: string
            force?: boolean
            dir?: string
          }
          const dir = (input as { dir?: string }).dir ?? ctx.location.directory
          const args =
            phase === "probe" ? ["probe", "--study", study] : [phase, "--study", study]
          if (phase === "spec") {
            if (!brief || !brief.trim()) {
              return {
                content:
                  "Для phase=spec нужен brief — суть задачи одним абзацем (цель, что сравниваем, ожидания). Спросите у пользователя, если не задан.",
              }
            }
            args.push("--brief", brief)
            if (force) args.push("--force")
          }
          const out = await execPy(script, args, dir, context?.signal)
          // хвост вывода, чтобы не раздувать контекст
          const lines = out.split("\n")
          const tail = lines.slice(-40).join("\n")
          return {
            content: tail.length < out.length ? `${tail}\n[... полный вывод: ${lines.length} строк]` : out,
          }
        },
      })
      editor.add({
        name: "models",
        description:
          "Каталог доступных моделей для выбора ролей конвейера: провайдер конвейера (реальные id по ключу + известные цены ₽/1М) и модели opencode (цены USD/1M). Используется мастером /research-setup.",
        input: { type: "object", properties: {}, additionalProperties: false },
        options: { namespace: "research", codemode: true },
        execute: async (_input, context) => {
          const dir = ctx.location.directory
          let provider: unknown
          try {
            provider = JSON.parse(await execPy(script, ["models"], dir, context?.signal))
          } catch (e) {
            provider = { error: String(e).slice(0, 300) }
          }
          const p = provider as {
            error?: string
            base_url?: string
            count?: number
            models?: string[]
            known_prices_rub?: Record<string, number[]>
          }
          // шорт-лист для question: только модели с известными ценами (реально доступные по ключу)
          const ids = p.models ?? []
          const known = p.known_prices_rub ?? {}
          const recommended = ids
            .filter((id) => known[id])
            .map((id) => ({ id, price_rub: known[id] }))
          const shortProvider = {
            base_url: p.base_url,
            count: p.count,
            error: p.error,
            recommended,
            catalog: ids,
          }
          const res = await ctx.model.list({ types: ["chat"] } as {
            types?: ReadonlyArray<string>
          })
          const list = (res as { data?: readonly unknown[] }).data ?? []
          const registry = list.slice(0, 60).map((raw) => {
            const m = raw as {
              providerID: string
              id: string
              name?: string
              cost?: Array<{ input?: number; output?: number }>
            }
            return {
              id: `${m.providerID}/${m.id}`,
              name: m.name ?? m.id,
              cost_usd_per_1m:
                Array.isArray(m.cost) && m.cost[0]
                  ? { input: m.cost[0].input, output: m.cost[0].output }
                  : null,
            }
          })
          return {
            content: JSON.stringify(
              { provider_pipeline: shortProvider, opencode_registry: registry },
              null,
              1,
            ),
          }
        },
      })
      editor.add({
        name: "setup",
        description:
          "Записать выбор ролей конвейера (generator/runner/judge/reporter) и цены в пользовательский конфиг ~/.config/opencode/research-pipeline.json (глубокое слияние с существующим). Ключи API не принимаются и не хранятся. Используется мастером /research-setup.",
        input: {
          type: "object",
          properties: {
            config: {
              type: "object",
              properties: {
                planner: roleSchema,
                generator: roleSchema,
                runner: roleSchema,
                judge: roleSchema,
                reporter: roleSchema,
                prices: {
                  type: "object",
                  description: "Цены ₽/1М токенов [input, output] по id модели",
                  additionalProperties: {
                    type: "array",
                    items: { type: "number" },
                    minItems: 2,
                    maxItems: 2,
                  },
                },
                n: { type: "integer", description: "кейсов по умолчанию" },
                budget_rub: { type: "number", description: "бюджет по умолчанию, ₽" },
              },
              additionalProperties: false,
            },
          },
          required: ["config"],
          additionalProperties: false,
        },
        options: { namespace: "research", codemode: true },
        execute: async (input) => {
          const cfg = (input as { config: Record<string, unknown> }).config
          for (const role of ALL_ROLES) {
            const r = cfg[role] as { model?: string } | undefined
            if (r != null && (!r.model || !String(r.model).trim())) {
              throw new Error(`${role}.model обязателен и не может быть пустым`)
            }
          }
          const file = userConfigPath()
          const existing = readJsonSafe(file) ?? {}
          if (existsSync(file) && existing === null) {
            throw new Error(`Существующий конфиг ${file} не парсится — исправьте его вручную`)
          }
          const merged = deepMerge(existing, cfg)
          merged.config_version = CONFIG_VERSION
          writeFileSync(file, JSON.stringify(merged, null, 2) + "\n", "utf-8")
          drift = configDrift()
          return {
            content: `Записано в ${file}:\n${JSON.stringify(merged, null, 2)}`,
          }
        },
      })
    })
    await ctx.command.transform((editor) => {
      editor.add({
        name: "research",
        description:
          "Провести исследование строго через конвейер research-pipeline: фазы через research.phase, роли-модели из конфига (спека с аппрувом, потом probe -> init -> gen -> run -> judge -> report)",
        execute: async ({ sessionID, prompt, delivery }) => {
          const extra = prompt?.text?.trim()
          await ctx.session.prompt({
            sessionID,
            delivery,
            text: ORCHESTRATOR_PROMPT + (extra ? `\n\nЗадача: ${extra}` : ""),
          })
        },
      })
      editor.add({
        name: "research-setup",
        description:
          "Мастер research-pipeline: провести по выбору моделей ролей (generator/runner/judge/reporter) из доступных и записать конфиг",
        execute: async ({ sessionID, prompt, delivery }) => {
          const extra = prompt?.text?.trim()
          await ctx.session.prompt({
            sessionID,
            delivery,
            text: WIZARD_PROMPT + (extra ? `\n\nПожелания пользователя: ${extra}` : ""),
          })
        },
      })
    })
    await ctx.session.hook("context", (event) => {
      event.system.push({ type: "text", text: DISCIPLINE_RULE })
      if (drift.length > 0) {
        event.system.push({
          type: "text",
          text: `[research-pipeline] Плагин обновился, конфиг ролей устарел: не настроены роли ${drift.join(", ")}. Сообщите пользователю и предложите /research-setup (выбор моделей всех ролей, включая новые).`,
        })
      }
    })
  },
})
