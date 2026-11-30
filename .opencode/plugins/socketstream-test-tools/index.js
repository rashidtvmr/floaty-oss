/**
 * SocketStream synthetic test controls for OpenCode.
 *
 * This adapter intentionally exposes only local, synthetic operations. It
 * never accepts a command, path, provider, URL, or capture flag. Screen and
 * audio capture stay behind the app's own explicit user consent flow.
 */

import { spawn } from "node:child_process"
import { existsSync } from "node:fs"
import { join } from "node:path"

const ID = "socketstream.test-tools"
const NAMESPACE = "socketstream"
const SCRIPT = "scripts/socketstream_test_control.py"
const MAX_OUTPUT_BYTES = 64 * 1024
const PASS_ENV = [
  "PATH",
  "HOME",
  "USER",
  "LOGNAME",
  "LANG",
  "LC_ALL",
  "TERM",
  "DISPLAY",
  "WAYLAND_DISPLAY",
  "XDG_RUNTIME_DIR",
  "XDG_SESSION_TYPE",
  "DBUS_SESSION_BUS_ADDRESS",
  "XAUTHORITY",
  "PYTHONPATH",
  "SOCKET_STREAM_CLI",
  "SOCKET_STREAM_HOME",
  "SOCKET_STREAM_OVERLAY",
  "SOCKET_STREAM_TEST_STATE_DIR",
]

function projectRoot(ctx) {
  const roots = [ctx.location?.directory, ctx.location?.project?.canonical].filter(Boolean)
  const root = roots.find((candidate) => existsSync(join(candidate, SCRIPT)))
  if (!root) {
    throw new Error("SocketStream test adapter could not find " + SCRIPT + " in the project root")
  }
  return root
}

function childEnv() {
  const env = {}
  for (const name of PASS_ENV) {
    if (typeof process.env[name] === "string") env[name] = process.env[name]
  }
  return env
}

function parseResult(stdout, code) {
  const lines = stdout.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
  const last = lines.at(-1)
  if (!last) return { ok: false, error: `control exited with code ${code} and no result` }
  try {
    return JSON.parse(last)
  } catch {
    return { ok: false, error: `control returned non-JSON output (exit ${code})` }
  }
}

function runControl(ctx, args, { timeoutMs = 20_000, signal } = {}) {
  const root = projectRoot(ctx)
  const environment = childEnv()
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new Error("SocketStream test control was cancelled"))
      return
    }
    const child = spawn(process.env.SOCKET_STREAM_PYTHON || "python3", [join(root, SCRIPT), ...args], {
      cwd: root,
      env: environment,
      stdio: ["ignore", "pipe", "pipe"],
    })
    let stdout = ""
    let stderr = ""
    let settled = false
    let timer

    const finish = (error) => {
      if (settled) return
      settled = true
      if (timer) clearTimeout(timer)
      if (signal) signal.removeEventListener("abort", abort)
      if (error) reject(error)
    }
    const abort = () => {
      child.kill("SIGTERM")
      finish(new Error("SocketStream test control was cancelled"))
    }
    if (signal) signal.addEventListener("abort", abort, { once: true })
    timer = setTimeout(() => {
      child.kill("SIGTERM")
      finish(new Error(`SocketStream test control timed out after ${Math.round(timeoutMs / 1000)}s`))
    }, timeoutMs)

    child.stdout.on("data", (chunk) => {
      stdout += chunk.toString("utf8")
      if (Buffer.byteLength(stdout) > MAX_OUTPUT_BYTES) {
        child.kill("SIGTERM")
        finish(new Error("SocketStream test control produced too much output"))
      }
    })
    child.stderr.on("data", (chunk) => {
      if (Buffer.byteLength(stderr) < MAX_OUTPUT_BYTES) stderr += chunk.toString("utf8")
    })
    child.on("error", (error) => finish(error))
    child.on("close", (code) => {
      if (settled) return
      const result = parseResult(stdout, code)
      if (!result.ok && !result.error && stderr.trim()) result.error = stderr.trim().slice(0, 400)
      finish()
      resolve(result)
    })
  })
}

async function assertPermission(ctx, context, action, resources, metadata) {
  if (!ctx.permission?.assert) {
    throw new Error("OpenCode permission API is unavailable; refusing to run a mutating test control")
  }
  await ctx.permission.assert({
    sessionID: context.sessionID,
    agent: context.agent,
    action,
    resources,
    save: resources,
    metadata,
    source: { type: "tool", messageID: context.messageID, id: String(context.id) },
  })
}

function content(result) {
  return { content: JSON.stringify(result, null, 2) }
}

export default {
  id: ID,
  async setup(ctx) {
    await ctx.tool.transform((editor) => {
      editor.namespace({
        name: NAMESPACE,
        description: "Synthetic SocketStream test controls. No screen/audio capture is exposed.",
      })

      editor.add({
        name: "test_start",
        description:
          "Start a synthetic SocketStream run. preview launches the Linux GTK shell with the built-in preview sample; replay runs the bundled JSONL fixture. Both are local-only and never read the screen or audio.",
        input: {
          type: "object",
          properties: {
            mode: {
              type: "string",
              enum: ["preview", "replay"],
              description: "preview = Linux GTK preview without capture; replay = bundled JSONL fixture through the CLI.",
            },
          },
          required: ["mode"],
          additionalProperties: false,
        },
        options: { namespace: NAMESPACE, codemode: true },
        execute: async (input, context) => {
          const mode = input?.mode
          await assertPermission(ctx, context, "socketstream_test_start", [String(mode)], {
            synthetic: true,
            capture: "none",
          })
          return content(await runControl(ctx, ["start", "--mode", String(mode)], {
            timeoutMs: 20_000,
            signal: context.signal,
          }))
        },
      })

      editor.add({
        name: "test_status",
        description:
          "Read the last synthetic SocketStream run (mode, pid, running, exit code, bounded event/log counts). Read-only; no capture.",
        input: {
          type: "object",
          properties: {},
          additionalProperties: false,
        },
        options: { namespace: NAMESPACE, codemode: true },
        execute: async (_input, context) => {
          return content(await runControl(ctx, ["status"], {
            timeoutMs: 10_000,
            signal: context.signal,
          }))
        },
      })

      editor.add({
        name: "test_stop",
        description:
          "Stop the exact synthetic SocketStream run started by this adapter. It verifies the recorded process start token before signalling, so it never targets an unrelated PID.",
        input: {
          type: "object",
          properties: {},
          additionalProperties: false,
        },
        options: { namespace: NAMESPACE, codemode: true },
        execute: async (_input, context) => {
          await assertPermission(ctx, context, "socketstream_test_stop", ["active"], {
            synthetic: true,
            capture: "none",
          })
          return content(await runControl(ctx, ["stop"], {
            timeoutMs: 15_000,
            signal: context.signal,
          }))
        },
      })

      editor.add({
        name: "ocr_test",
        description:
          "Run local OCR on the bundled synthetic sample-code image and verify the two required code identifiers. This does not capture the screen or call a provider.",
        input: {
          type: "object",
          properties: {
            fixture: {
              type: "string",
              enum: ["sample-code"],
              description: "Only the bundled synthetic fixture is accepted.",
            },
          },
          required: ["fixture"],
          additionalProperties: false,
        },
        options: { namespace: NAMESPACE, codemode: true },
        execute: async (input, context) => {
          const fixture = input?.fixture
          await assertPermission(ctx, context, "socketstream_ocr_test", [String(fixture)], {
            synthetic: true,
            capture: "none",
          })
          return content(await runControl(ctx, ["ocr-test", "--fixture", String(fixture)], {
            timeoutMs: 120_000,
            signal: context.signal,
          }))
        },
      })
    })
  },
}
