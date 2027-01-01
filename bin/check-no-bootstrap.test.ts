// Runs the Bootstrap-residue guard as part of `bun test`.
//
// `bun run lint:check` runs it in the JavaScript lint workflow, but that
// workflow only triggers on script changes, so a template-only or
// CSS-only change could add residue without it ever running. The test
// runner workflow triggers on every path and runs `bun test`, so this
// closes that gap without depending on the lint workflow's filters.

import { expect, test } from 'bun:test'
import { join } from 'node:path'

test('the tree has no Bootstrap residue', () => {
  const run = Bun.spawnSync({
    cmd: [process.execPath, join(import.meta.dir, 'check-no-bootstrap.ts')],
    stdout: 'pipe',
    stderr: 'pipe',
  })
  const output = run.stdout.toString() + run.stderr.toString()
  expect(output).toContain('No Bootstrap residue')
  expect(run.exitCode).toBe(0)
})
