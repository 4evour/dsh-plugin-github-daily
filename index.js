/**
 * GitHub daily patrol (Host-only DSH plugin).
 *
 * Exposes two model tools around the bundled read-only collector:
 *   - github_daily_collect: read all open PR/Issue comments via GitHub API, prepare scan packet
 *   - github_daily_verify: verify report completeness, then commit the scan baseline
 *
 * The plugin uses only the local `gh` login and api.github.com; it never calls any
 * web-search or web-fetch provider. Runtime data (state/scans/reports) lives outside
 * this package in a data directory (default: <session cwd>/github-daily).
 */
import { spawn } from 'node:child_process'
import { existsSync } from 'node:fs'
import { mkdir } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'github-daily'
export const inject = ['tools', 'workingDirectory']

const PKG_DIR = path.dirname(fileURLToPath(import.meta.url))
const SCRIPT_PATH = path.join(PKG_DIR, 'tools', 'github_daily.py')
const DEFAULT_LOGIN = '4evour'
const OUTPUT_CAP = 16000

const pythonCandidates = (cfg) => {
  const out = []
  const add = (value) => {
    const v = typeof value === 'string' ? value.trim() : ''
    if (v && !out.includes(v)) out.push(v)
  }
  add(cfg.pythonPath)
  add(process.env.GITHUB_DAILY_PYTHON)
  add(process.env.DSH_PYTHON_EXECUTABLE)
  add(process.env.PYTHON)
  if (process.platform === 'win32') {
    add(path.join(os.homedir(), '.dsh', 'dsh-runtimes', 'dsh-primary-runtime', 'dependencies', 'python', 'python.exe'))
    add('python')
    add('python3')
  } else {
    add(path.join(os.homedir(), '.dsh', 'dsh-runtimes', 'dsh-primary-runtime', 'dependencies', 'python', 'bin', 'python3'))
    add('python3')
    add('python')
  }
  return out
}

const appendCapped = (current, chunk) => {
  const next = current + chunk
  return next.length > OUTPUT_CAP ? next.slice(-OUTPUT_CAP) : next
}

/** Spawn without a shell; capture UTF-8 stdout/stderr and honor timeout/abort. */
function runCapture(command, args, { cwd, env, timeoutMs, signal }) {
  return new Promise((resolve) => {
    let child
    let timer = null
    let killTimer = null
    let settled = false
    let stdout = ''
    let stderr = ''
    let timedOut = false
    let aborted = false

    const finish = (result) => {
      if (settled) return
      settled = true
      if (timer) clearTimeout(timer)
      if (killTimer) clearTimeout(killTimer)
      if (signal) signal.removeEventListener('abort', onAbort)
      resolve(result)
    }

    const stop = () => {
      try { child.kill() } catch { /* already gone */ }
      if (!killTimer) {
        killTimer = setTimeout(() => finish({
          error: new Error(`Process did not exit after kill; timedOut=${timedOut}; aborted=${aborted}`),
          code: null, signal: null, stdout, stderr, timedOut, aborted,
        }), 8000)
      }
    }

    const onAbort = () => {
      aborted = true
      stop()
    }

    try {
      child = spawn(command, args, {
        cwd,
        env,
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      })
    } catch (error) {
      finish({ error, code: null, signal: null, stdout, stderr, timedOut, aborted })
      return
    }

    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (chunk) => { stdout = appendCapped(stdout, chunk) })
    child.stderr.on('data', (chunk) => { stderr = appendCapped(stderr, chunk) })
    child.on('error', (error) => finish({ error, code: null, signal: null, stdout, stderr, timedOut, aborted }))
    child.on('close', (code, signalName) => finish({
      error: null, code, signal: signalName, stdout, stderr, timedOut, aborted,
    }))

    if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
      timer = setTimeout(() => { timedOut = true; stop() }, timeoutMs)
    }
    if (signal) {
      if (signal.aborted) onAbort()
      else signal.addEventListener('abort', onAbort, { once: true })
    }
  })
}

async function runPython(cfg, args, options) {
  let last = null
  for (const candidate of pythonCandidates(cfg)) {
    const isPath = candidate.includes('/') || candidate.includes('\\')
    if (isPath && !existsSync(candidate)) continue
    const result = await runCapture(candidate, [SCRIPT_PATH, ...args], options)
    last = { ...result, python: candidate }
    if (result.error && (result.error.code === 'ENOENT' || result.error.code === 'EACCES')) continue
    return last
  }
  const error = last?.error || new Error('No Python 3.9+ interpreter found. Set config.pythonPath or put python on PATH.')
  return {
    ...(last || { code: null, signal: null, stdout: '', stderr: '', timedOut: false, aborted: false }),
    python: last?.python || null,
    error,
  }
}

function parseOutput(stdout) {
  const map = new Map()
  const warnings = []
  const flags = new Set()
  for (const raw of String(stdout || '').split(/\r?\n/)) {
    const line = raw.trim()
    if (!line) continue
    if (line === 'COLLECT_OK' || line === 'VERIFY_OK') {
      flags.add(line)
      continue
    }
    if (line.startsWith('WARNING=')) {
      warnings.push(line.slice('WARNING='.length))
      continue
    }
    const eq = line.indexOf('=')
    if (eq > 0 && !map.has(line.slice(0, eq))) {
      map.set(line.slice(0, eq), line.slice(eq + 1))
    }
  }
  return { map, warnings, flags }
}

const tail = (text, limit = 5000) => {
  const s = String(text || '').trim()
  return s.length > limit ? s.slice(-limit) : s
}

const intOf = (value, fallback = 0) => {
  const n = Number.parseInt(String(value ?? ''), 10)
  return Number.isFinite(n) ? n : fallback
}

const errText = (result) => {
  const pieces = []
  if (result?.error) pieces.push(String(result.error.message || result.error))
  if (result?.timedOut) pieces.push('process timed out and was killed')
  if (result?.aborted) pieces.push('tool call was aborted')
  if (result?.signal) pieces.push(`signal=${result.signal}`)
  if (result?.code !== undefined && result?.code !== null) pieces.push(`exit code ${result.code}`)
  const stderr = tail(result?.stderr || '', 3000)
  const stdout = tail(result?.stdout || '', 2000)
  if (stderr) pieces.push(`stderr:\n${stderr}`)
  if (stdout) pieces.push(`stdout:\n${stdout}`)
  return pieces.join('\n')
}

async function resolveContext(ctx, cfg, exec) {
  let dataDir = cfg.dataDir
  if (!dataDir) {
    let cwd = process.cwd()
    if (exec.agent) {
      try {
        cwd = await ctx.workingDirectory.ensure(exec.agent, exec.signal)
      } catch (error) {
        throw new Error(
          `Cannot resolve the session working directory for the default dataDir: ${error?.message || error}. `
          + 'Set the github-daily row config dataDir to an absolute runtime data directory and retry.',
        )
      }
    }
    dataDir = path.join(cwd, 'github-daily')
  }
  dataDir = path.resolve(dataDir)
  return {
    dataDir,
    statePath: path.join(dataDir, 'state', 'current.json'),
    login: cfg.login,
    cwd: dataDir,
  }
}

function pythonEnv(dataDir) {
  return {
    ...process.env,
    GITHUB_DAILY_DATA_DIR: dataDir,
    PYTHONUTF8: '1',
    PYTHONIOENCODING: 'utf-8',
  }
}

const collectOutputSchema = {
  type: 'object',
  additionalProperties: false,
  properties: {
    ok: { type: 'boolean' },
    summary: { type: 'string' },
    scanId: { type: 'string' },
    mode: { type: 'string' },
    reportPath: { type: 'string' },
    inputPath: { type: 'string' },
    templatePath: { type: 'string' },
    scanDir: { type: 'string' },
    requiredRows: { type: 'integer' },
    actionRows: { type: 'integer' },
    botEvents: { type: 'integer' },
    newExternalHuman: { type: 'integer' },
    warnings: { type: 'array', items: { type: 'string' } },
    error: { type: 'string' },
  },
  required: ['ok', 'summary', 'scanId', 'mode', 'reportPath', 'inputPath', 'templatePath', 'scanDir',
    'requiredRows', 'actionRows', 'botEvents', 'newExternalHuman', 'warnings', 'error'],
}

const emptyCollectResult = (error, warnings = []) => ({
  ok: false,
  summary: '',
  scanId: '',
  mode: '',
  reportPath: '',
  inputPath: '',
  templatePath: '',
  scanDir: '',
  requiredRows: 0,
  actionRows: 0,
  botEvents: 0,
  newExternalHuman: 0,
  warnings,
  error,
})

function renderCollect(_args, value) {
  if (!value.ok) {
    const lines = [
      'COLLECT_FAILED',
      value.error || value.summary || 'Unknown collection failure.',
      'State: baseline NOT advanced, no report was accepted. Do NOT call github_daily_verify with an old report.',
      'Next: fix the cause (plugin/network/gh auth/Python), rerun github_daily_collect, and only verify a report written from that successful scan. If collection keeps failing, report the error to the user.',
    ]
    if (value.warnings?.length) {
      lines.push('Warnings:')
      for (const w of value.warnings) lines.push(`- ${w}`)
    }
    return [{ type: 'text', text: lines.join('\n') }]
  }
  const lines = [
    'COLLECT_OK',
    `scanId: ${value.scanId}`,
    `mode: ${value.mode}`,
    `requiredRows: ${value.requiredRows} (action ${value.actionRows}, reference ${value.requiredRows - value.actionRows})`,
    `botEvents: ${value.botEvents}`,
    `newExternalHuman: ${value.newExternalHuman}`,
    `scanDir: ${value.scanDir}`,
    `inputPath: ${value.inputPath}`,
    `templatePath: ${value.templatePath}`,
    `reportPath: ${value.reportPath}`,
  ]
  if (value.warnings?.length) {
    lines.push('warnings:')
    for (const w of value.warnings) lines.push(`- ${w}`)
  } else {
    lines.push('warnings: none')
  }
  lines.push('Next: read inputPath and templatePath completely; write the final report to reportPath; then call github_daily_verify with report = reportPath and scanId = the scanId above. State is not advanced until verify succeeds.')
  return [{ type: 'text', text: lines.join('\n') }]
}

const verifyOutputSchema = {
  type: 'object',
  additionalProperties: false,
  properties: {
    ok: { type: 'boolean' },
    summary: { type: 'string' },
    reportPath: { type: 'string' },
    statePath: { type: 'string' },
    requiredRows: { type: 'integer' },
    botEvents: { type: 'integer' },
    error: { type: 'string' },
  },
  required: ['ok', 'summary', 'reportPath', 'statePath', 'requiredRows', 'botEvents', 'error'],
}

const emptyVerifyResult = (reportPath, statePath, error) => ({
  ok: false,
  summary: '',
  reportPath,
  statePath,
  requiredRows: 0,
  botEvents: 0,
  error,
})

function renderVerify(_args, value) {
  if (!value.ok) {
    return [{ type: 'text', text: ['VERIFY_FAILED', value.error || value.summary || 'Verification failed.'].join('\n') }]
  }
  return [{
    type: 'text',
    text: [
      'VERIFY_OK',
      `reportPath: ${value.reportPath}`,
      `statePath: ${value.statePath}`,
      `requiredRows: ${value.requiredRows}`,
      `botEvents: ${value.botEvents}`,
      'State committed. Now reply to the user with the complete final report (keep every main-table row and link).',
    ].join('\n'),
  }]
}

export function apply(ctx, config = {}) {
  const cfg = {
    login: typeof config?.login === 'string' && config.login.trim() ? config.login.trim() : DEFAULT_LOGIN,
    dataDir: typeof config?.dataDir === 'string' ? config.dataDir.trim() : '',
    pythonPath: typeof config?.pythonPath === 'string' ? config.pythonPath.trim() : '',
  }

  ctx.tools.register({
    name: 'github_daily_collect',
    host: 'independent',
    description:
      'Collect the GitHub data needed for the daily patrol report. Reads every open PR and Issue authored by the configured GitHub login ' +
      '(all pages of conversation comments, reviews, inline review comments, plus CI/merge state), verifies comment counts, diffs against the saved baseline, ' +
      'and writes a scan packet with inputPath, templatePath and reportPath. Uses only the local authenticated `gh` account and api.github.com; it never calls web search or fetch. ' +
      'This tool does NOT advance the baseline. After it succeeds, read inputPath and templatePath, write the complete Markdown report to reportPath, then call github_daily_verify with report = reportPath and scanId = the scanId from this result.',
    parameters: {
      type: 'object',
      additionalProperties: false,
      properties: {},
    },
    output: { schema: collectOutputSchema, render: renderCollect },
    timeoutMs: 330000,
    async execute(_args, exec) {
      try {
        const info = await resolveContext(ctx, cfg, exec)
        if (!existsSync(SCRIPT_PATH)) {
          return { ...emptyCollectResult(`Bundled collector not found: ${SCRIPT_PATH}`) }
        }
        await mkdir(info.dataDir, { recursive: true })
        const res = await runPython(cfg, [
          'collect', '--state', info.statePath, '--login', info.login,
        ], {
          cwd: info.cwd,
          env: pythonEnv(info.dataDir),
          timeoutMs: 300000,
          signal: exec.signal,
        })
        const parsed = parseOutput(res.stdout)
        const map = parsed.map
        const warnings = parsed.warnings
        const reportPath = map.get('REPORT_PATH') || ''
        const scanDir = map.get('SCAN_DIR') || ''
        const inputPath = scanDir ? path.join(scanDir, 'input.md') : ''
        const templatePath = scanDir ? path.join(scanDir, 'report_template.md') : ''
        const ok = !res.error && res.code === 0 && parsed.flags.has('COLLECT_OK') && Boolean(reportPath)
        if (!ok) {
          const detail = errText(res)
          const error = `collect failed${map.get('MODE') ? ` (mode=${map.get('MODE')})` : ''}:\n${detail || 'no output'}`
          return { ...emptyCollectResult(error, warnings), mode: map.get('MODE') || '', scanId: map.get('SCAN_ID') || '' }
        }
        const requiredRows = intOf(map.get('REQUIRED_ROWS'))
        const actionRows = intOf(map.get('ACTION_ROWS'))
        const botEvents = intOf(map.get('BOT_EVENTS'))
        const newExternalHuman = intOf(map.get('NEW_EXTERNAL_HUMAN'))
        const summary = `COLLECT_OK: scan ${map.get('SCAN_ID') || ''} (${map.get('MODE') || 'unknown'}), ${requiredRows} required row(s), ${botEvents} bot event(s). Report target: ${reportPath}`
        return {
          ok: true,
          summary,
          scanId: map.get('SCAN_ID') || '',
          mode: map.get('MODE') || '',
          reportPath,
          inputPath,
          templatePath,
          scanDir,
          requiredRows,
          actionRows,
          botEvents,
          newExternalHuman,
          warnings,
          error: '',
        }
      } catch (error) {
        return { ...emptyCollectResult(`github_daily_collect crashed: ${error?.stack || error}`) }
      }
    },
    presentCall: () => ({ card: 'generic', title: 'Collect GitHub daily data', kind: 'execute' }),
  })

  ctx.tools.register({
    name: 'github_daily_verify',
    host: 'independent',
    description:
      'Verify that a written GitHub daily report covers every required row/link, every bot event, all overview/audit sections, and contains no "待填写" placeholder. ' +
      'Checks the report structurally (7-column main rows with non-empty gist and advice cells, 6-column bot rows, overview rows and scanId) against the immutable scan archive named by scanId. ' +
      'On success it commits that scan as the new baseline; on failure it returns the exact missing items and does not advance state. ' +
      'Call only after github_daily_collect succeeded and you wrote the report to reportPath. Relative report paths resolve inside the runtime data directory.',
    parameters: {
      type: 'object',
      additionalProperties: false,
      properties: {
        report: {
          type: 'string',
          description: 'Path of the finished daily report Markdown file. Use the absolute reportPath returned by github_daily_collect; relative paths resolve against the runtime data directory (default <session cwd>/github-daily).',
        },
        scanId: {
          type: 'string',
          description: 'The exact scanId returned by github_daily_collect for this report. Verification reads scans/archive/<scanId> so a newer collection cannot make an old report pass against the wrong candidate state.',
        },
      },
      required: ['report', 'scanId'],
    },
    output: { schema: verifyOutputSchema, render: renderVerify },
    timeoutMs: 120000,
    async execute(args, exec) {
      try {
        const info = await resolveContext(ctx, cfg, exec)
        const raw = typeof args?.report === 'string' ? args.report.trim() : ''
        const reportPath = raw ? (path.isAbsolute(raw) ? path.normalize(raw) : path.resolve(info.dataDir, raw)) : ''
        const scanId = typeof args?.scanId === 'string' ? args.scanId.trim() : ''
        if (!reportPath) {
          const error = 'Missing required parameter "report" (path of the finished Markdown report).'
          return { ...emptyVerifyResult('', info.statePath, error), summary: 'VERIFY_FAILED: missing report path' }
        }
        if (!existsSync(reportPath)) {
          const error = `Report file not found: ${reportPath}. Write the report to the reportPath returned by github_daily_collect first.`
          return { ...emptyVerifyResult(reportPath, info.statePath, error), summary: 'VERIFY_FAILED: report missing' }
        }
        if (!scanId) {
          const error = 'Missing required parameter "scanId" (the scanId returned by github_daily_collect for this report).'
          return { ...emptyVerifyResult(reportPath, info.statePath, error), summary: 'VERIFY_FAILED: missing scanId' }
        }
        if (!/^[0-9A-Za-z._-]+$/.test(scanId)) {
          const error = `Invalid scanId "${scanId}": expected only letters, digits, dot, underscore or hyphen.`
          return { ...emptyVerifyResult(reportPath, info.statePath, error), summary: 'VERIFY_FAILED: invalid scanId' }
        }
        const scanArchive = path.join(info.dataDir, 'scans', 'archive', scanId)
        if (!existsSync(path.join(scanArchive, 'scan.json')) || !existsSync(path.join(scanArchive, 'candidate_state.json'))) {
          const error = `Scan archive not found for scanId ${scanId}: ${scanArchive}. Call github_daily_collect again and use the scanId + reportPath it returns; never verify a stale scan.`
          return { ...emptyVerifyResult(reportPath, info.statePath, error), summary: 'VERIFY_FAILED: scan archive missing' }
        }
        const res = await runPython(cfg, [
          'verify', '--scan-dir', scanArchive, '--report', reportPath, '--state', info.statePath,
        ], {
          cwd: info.cwd,
          env: pythonEnv(info.dataDir),
          timeoutMs: 100000,
          signal: exec.signal,
        })
        const parsed = parseOutput(res.stdout)
        const map = parsed.map
        const statePath = map.get('STATE_COMMITTED') || info.statePath
        const ok = !res.error && res.code === 0 && parsed.flags.has('VERIFY_OK')
        if (!ok) {
          const error = `verify failed:\n${errText(res) || 'no output'}`
          return {
            ...emptyVerifyResult(reportPath, statePath, error),
            requiredRows: intOf(map.get('REQUIRED_ROWS')),
            botEvents: intOf(map.get('BOT_EVENTS')),
            summary: 'VERIFY_FAILED',
          }
        }
        return {
          ok: true,
          summary: `VERIFY_OK: report ${reportPath} passed for scan ${scanId}; state committed at ${statePath}`,
          reportPath,
          statePath,
          requiredRows: intOf(map.get('REQUIRED_ROWS')),
          botEvents: intOf(map.get('BOT_EVENTS')),
          error: '',
        }
      } catch (error) {
        return {
          ...emptyVerifyResult('', '', `github_daily_verify crashed: ${error?.stack || error}`),
          summary: 'VERIFY_FAILED: internal error',
        }
      }
    },
    presentCall: () => ({ card: 'generic', title: 'Verify GitHub daily report and commit baseline', kind: 'execute' }),
  })
}
