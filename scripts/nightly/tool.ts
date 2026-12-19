// Only expose the project's restricted command and file operations to omp.
import { spawn } from "node:child_process"

export default function (pi: any) {
  pi.registerTool({
    name: "nightly",
    label: "Nightly",
    description: "Run one allowed command (no shell), write a log file with path and text, or replace unique old text with text at path. Commands wait for completion.",
    parameters: {
      type: "object",
      properties: {
        command: { type: "string" },
        path: { type: "string" },
        text: { type: "string" },
        old: { type: "string" },
      },
    },
    async execute(id, args, signal) {
      const child = spawn("python3", ["scripts/nightly/tool.py"], { signal })
      let output = ""
      for (const stream of [child.stdout, child.stderr]) {
        stream.setEncoding("utf8")
        stream.on("data", data => { output = (output + data).slice(-32000) })
      }
      const code = await new Promise((resolve, reject) => {
        child.on("error", reject)
        child.on("close", resolve)
        child.stdin.end(JSON.stringify(args))
      })
      return { content: [{ type: "text", text: "Exit " + code + "\n" + output }], details: { code } }
    },
  })
}
