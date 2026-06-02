import { spawn } from 'child_process';
import fs from 'fs';
import os from 'os';
import path from 'path';
import { pathToFileURL } from 'url';
import { ESLintManager } from './eslint-manager.js';
import { resolvePackageBin } from './resolver.js';

const NO_LINTER_REASON = 'no ESLint or oxlint config found';
const ESLINT_CONFIG_PREFIX = 'eslint.config.';
const ESLINT_RC_PREFIX = '.eslintrc';
const OXLINT_CONFIG_NAMES = new Set(['.oxlintrc.json', '.oxlintrc.jsonc']);
const OXLINT_CONFIG_PREFIX = 'oxlint.config.';
const OXLINT_CONFIG_EXTENSIONS = new Set(['js', 'mjs', 'cjs', 'ts', 'mts', 'cts']);

function isInsideOrEqual(child, parent) {
  const relative = path.relative(parent, child);
  return relative === '' || (!relative.startsWith('..') && !path.isAbsolute(relative));
}

function sortedDirectoryEntries(dir) {
  try {
    return fs.readdirSync(dir).sort();
  } catch {
    return [];
  }
}

function packageJsonHasESLintConfig(filepath) {
  try {
    const packageJson = JSON.parse(fs.readFileSync(filepath, 'utf8'));
    return Object.prototype.hasOwnProperty.call(packageJson, 'eslintConfig');
  } catch {
    return false;
  }
}

function findESLintConfig(dir) {
  const entries = sortedDirectoryEntries(dir);

  for (const entry of entries) {
    if (entry.startsWith(ESLINT_CONFIG_PREFIX)) {
      return path.join(dir, entry);
    }
  }

  for (const entry of entries) {
    if (entry.startsWith(ESLINT_RC_PREFIX)) {
      return path.join(dir, entry);
    }
  }

  const packageJson = path.join(dir, 'package.json');
  if (fs.existsSync(packageJson) && packageJsonHasESLintConfig(packageJson)) {
    return packageJson;
  }

  return null;
}

function findOxlintConfig(dir) {
  const entries = sortedDirectoryEntries(dir);

  for (const entry of entries) {
    if (OXLINT_CONFIG_NAMES.has(entry)) {
      return path.join(dir, entry);
    }
  }

  for (const entry of entries) {
    if (!entry.startsWith(OXLINT_CONFIG_PREFIX)) {
      continue;
    }
    const extension = entry.slice(OXLINT_CONFIG_PREFIX.length);
    if (OXLINT_CONFIG_EXTENSIONS.has(extension)) {
      return path.join(dir, entry);
    }
  }

  return null;
}

function skippedLintResult(reason = NO_LINTER_REASON) {
  return {
    runner: null,
    skipped: true,
    reason,
    messages: [],
    issues: [],
    errorCount: 0,
    warningCount: 0,
    fixed: false,
    fixedCode: null,
    fixedContent: null,
  };
}

function normalizeSeverity(severity) {
  const normalized = String(severity || '').toLowerCase();
  if (normalized === 'error' || normalized === '2') {
    return 'error';
  }
  if (normalized === 'warning' || normalized === 'warn' || normalized === '1') {
    return 'warning';
  }
  return normalized || 'warning';
}

function firstLabelSpan(diagnostic) {
  const labels = Array.isArray(diagnostic?.labels) ? diagnostic.labels : [];
  for (const label of labels) {
    if (label?.span) {
      return label.span;
    }
  }
  return {};
}

function normalizeOxlintDiagnostics(diagnostics) {
  const safeDiagnostics = Array.isArray(diagnostics) ? diagnostics : [];
  return safeDiagnostics.map((diagnostic) => {
    const span = firstLabelSpan(diagnostic);
    return {
      ruleId: diagnostic?.code ?? null,
      severity: normalizeSeverity(diagnostic?.severity),
      message: diagnostic?.message ?? '',
      line: Number.isInteger(span.line) ? span.line : null,
      column: Number.isInteger(span.column) ? span.column : null,
      fixable: false,
    };
  });
}

function countIssues(messages) {
  let errorCount = 0;
  let warningCount = 0;

  for (const message of messages) {
    const severity = normalizeSeverity(message.severity);
    if (severity === 'error') {
      errorCount += 1;
    } else if (severity === 'warning') {
      warningCount += 1;
    }
  }

  return { errorCount, warningCount };
}

function parseOxlintOutput(stdout, stderr, exitCode) {
  const trimmed = stdout.trim();
  if (!trimmed) {
    if (exitCode === 0) {
      return { diagnostics: [] };
    }
    throw new Error(stderr.trim() || `oxlint exited with status ${exitCode}`);
  }

  try {
    return JSON.parse(trimmed);
  } catch (error) {
    throw new Error(
      `Failed to parse oxlint JSON output: ${error.message}${stderr ? `; stderr: ${stderr.trim()}` : ''}`,
    );
  }
}

function configFormat(configPath) {
  const basename = path.basename(configPath);
  if (basename === '.oxlintrc.json') {
    return 'json';
  }
  if (basename === '.oxlintrc.jsonc') {
    return 'jsonc';
  }
  return path.extname(configPath).replace(/^\./, '') || 'unknown';
}

class OxlintManager {
  constructor(projectRoot) {
    this.projectRoot = path.resolve(projectRoot);
    this.oxlintBin = resolvePackageBin('oxlint', this.projectRoot);
  }

  async lint(filepath, content, fix, configPath) {
    const temp = this.createTempMirror(filepath, content);
    try {
      const args = [
        '--format=json',
        '--config',
        configPath,
        '--no-error-on-unmatched-pattern',
      ];

      if (fix) {
        args.push('--fix');
      }

      args.push(temp.filepath);

      const { stdout, stderr, exitCode } = await this.runOxlint(args);
      const parsed = parseOxlintOutput(stdout, stderr, exitCode);
      const messages = normalizeOxlintDiagnostics(parsed.diagnostics);
      const { errorCount, warningCount } = countIssues(messages);
      const fixedCode = fix ? fs.readFileSync(temp.filepath, 'utf8') : null;
      const fixed = fixedCode !== null && fixedCode !== content;

      return {
        runner: 'oxlint',
        skipped: false,
        reason: null,
        messages,
        issues: messages,
        errorCount,
        warningCount,
        fixed,
        fixedCode: fixed ? fixedCode : null,
        fixedContent: fixed ? fixedCode : null,
        configPath,
      };
    } finally {
      fs.rmSync(temp.root, { recursive: true, force: true });
    }
  }

  getConfig(configPath) {
    return {
      runner: 'oxlint',
      skipped: false,
      reason: null,
      configFile: configPath,
      configFileUri: pathToFileURL(configPath).href,
      configFormat: configFormat(configPath),
      note: 'oxlint does not provide ESLint-style calculated config; returning the selected oxlint config file metadata.',
    };
  }

  createTempMirror(filepath, content) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'jons-mcp-typescript-oxlint-'));
    const absoluteFilepath = path.resolve(filepath);
    const relative = path.relative(this.projectRoot, absoluteFilepath);
    const safeRelative = isInsideOrEqual(absoluteFilepath, this.projectRoot)
      ? relative
      : path.basename(filepath);
    const mirroredPath = path.join(root, safeRelative);
    fs.mkdirSync(path.dirname(mirroredPath), { recursive: true });
    fs.writeFileSync(mirroredPath, content, 'utf8');
    return { root, filepath: mirroredPath };
  }

  runOxlint(args) {
    return new Promise((resolve, reject) => {
      const child = spawn(this.oxlintBin, args, {
        cwd: this.projectRoot,
        env: process.env,
        shell: process.platform === 'win32',
      });
      let stdout = '';
      let stderr = '';

      child.stdout.on('data', (chunk) => {
        stdout += chunk;
      });
      child.stderr.on('data', (chunk) => {
        stderr += chunk;
      });
      child.on('error', reject);
      child.on('close', (exitCode) => {
        resolve({ stdout, stderr, exitCode });
      });
    });
  }
}

export class LinterManager {
  constructor(projectRoot) {
    this.projectRoot = path.resolve(projectRoot);
    this.eslintManager = null;
    this.oxlintManager = null;
  }

  discoverRunner(filepath) {
    const root = this.projectRoot;
    let dir = path.dirname(path.resolve(filepath));

    if (!isInsideOrEqual(dir, root)) {
      dir = root;
    }

    while (true) {
      const eslintConfig = findESLintConfig(dir);
      if (eslintConfig) {
        return {
          runner: 'eslint',
          configPath: eslintConfig,
          skipped: false,
          reason: null,
        };
      }

      const oxlintConfig = findOxlintConfig(dir);
      if (oxlintConfig) {
        return {
          runner: 'oxlint',
          configPath: oxlintConfig,
          skipped: false,
          reason: null,
        };
      }

      if (dir === root) {
        break;
      }

      const parent = path.dirname(dir);
      if (parent === dir || !isInsideOrEqual(parent, root)) {
        break;
      }
      dir = parent;
    }

    return {
      runner: null,
      configPath: null,
      skipped: true,
      reason: NO_LINTER_REASON,
    };
  }

  async lint(filepath, content, fix = false) {
    const selection = this.discoverRunner(filepath);
    if (selection.skipped) {
      return skippedLintResult(selection.reason);
    }

    if (selection.runner === 'eslint') {
      const result = await this.getESLintManager().lint(filepath, content, fix);
      return {
        runner: 'eslint',
        skipped: false,
        reason: null,
        ...result,
      };
    }

    return await this.getOxlintManager().lint(
      filepath,
      content,
      fix,
      selection.configPath,
    );
  }

  async getConfig(filepath) {
    const selection = this.discoverRunner(filepath);
    if (selection.skipped) {
      return {
        runner: null,
        skipped: true,
        reason: selection.reason,
      };
    }

    if (selection.runner === 'eslint') {
      const result = await this.getESLintManager().getConfig(filepath);
      return {
        runner: 'eslint',
        skipped: false,
        reason: null,
        ...result,
      };
    }

    return this.getOxlintManager().getConfig(selection.configPath);
  }

  getESLintManager() {
    if (!this.eslintManager) {
      this.eslintManager = new ESLintManager(this.projectRoot);
    }
    return this.eslintManager;
  }

  getOxlintManager() {
    if (!this.oxlintManager) {
      this.oxlintManager = new OxlintManager(this.projectRoot);
    }
    return this.oxlintManager;
  }
}

export {
  NO_LINTER_REASON,
  OxlintManager,
  findESLintConfig,
  findOxlintConfig,
  normalizeOxlintDiagnostics,
};
