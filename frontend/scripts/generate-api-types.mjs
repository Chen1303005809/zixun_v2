/* global console, process, URL */

import { readFile, writeFile } from 'node:fs/promises'
import openapiTS from 'openapi-typescript'
import ts from 'typescript'

const args = process.argv.slice(2)
const check = args.includes('--check')
const source = args.find((arg) => !arg.startsWith('--')) ?? process.env.ZIXUN_OPENAPI_URL ?? 'http://127.0.0.1:8000/openapi.json'
const output = new URL('../src/api/generated.ts', import.meta.url)
const nodes = await openapiTS(source, { alphabetize: true })
const printer = ts.createPrinter({ newLine: ts.NewLineKind.LineFeed })
const sourceFile = ts.createSourceFile('generated.ts', '', ts.ScriptTarget.Latest, false, ts.ScriptKind.TS)
const generated = nodes.map((node) => printer.printNode(ts.EmitHint.Unspecified, node, sourceFile)).join('\n\n')
const outputText = `// Generated from the running FastAPI OpenAPI document. Run npm run generate:api while the API is running.\n${generated}\n`

if (check) {
  const current = await readFile(output, 'utf8')
  if (current !== outputText) {
    console.error('generated.ts is out of date; run npm run generate:api')
    process.exitCode = 1
  }
} else {
  await writeFile(output, outputText)
}
