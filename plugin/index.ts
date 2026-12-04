import { Plugin } from "@opencode/plugin"
import { existsSync } from "node:fs"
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

export default Plugin.define({
  id: "research-pipeline",
  async setup(ctx) {
    const script = resolveScript(ctx.options as { scriptPath?: string } | undefined)
    await ctx.tool.transform((editor) => {
      editor.namespace({
        name: "research",
        description: "Research pipeline: статус и фазы конвейера (gen/run/judge/report)",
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
          "Запустить фазу конвейера: probe | gen | run | judge | report. Фазы идемпотентны; артефакты jsonl append-only. После фазы вызвать research_status.",
        input: {
          type: "object",
          properties: {
            phase: {
              type: "string",
              enum: ["probe", "gen", "run", "judge", "report"],
              description: "Фаза",
            },
            study: { type: "string", description: "Каталог исследования" },
            dir: { type: "string", description: "Рабочий каталог проекта" },
          },
          required: ["phase", "study"],
          additionalProperties: false,
        },
        options: { namespace: "research", codemode: true },
        execute: async (input, context) => {
          const { phase, study } = input as { phase: string; study: string; dir?: string }
          const dir = (input as { dir?: string }).dir ?? ctx.location.directory
          const args =
            phase === "probe" ? ["probe", "--study", study] : [phase, "--study", study]
          const out = await execPy(script, args, dir, context?.signal)
          // хвост вывода, чтобы не раздувать контекст
          const lines = out.split("\n")
          const tail = lines.slice(-40).join("\n")
          return {
            content: tail.length < out.length ? `${tail}\n[... полный вывод: ${lines.length} строк]` : out,
          }
        },
      })
    })
  },
})
