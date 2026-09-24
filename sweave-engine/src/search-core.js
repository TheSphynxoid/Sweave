import { promises as fs } from "node:fs";
import { basename, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { TextDecoder } from "node:util";
import { Worker, isMainThread, parentPort, workerData } from "node:worker_threads";

export const SEARCH_LIMITS = Object.freeze({
  maxRows: 500,
  maxGlobResults: 500,
  maxFileBytes: 16 * 1024 * 1024,
  maxFiles: 100000,
  maxTotalBytes: 512 * 1024 * 1024,
  maxDepth: 64,
  maxLineBytes: 1024 * 1024,
  maxPatternChars: 8192,
  previewChars: 1000,
  workers: 4,
  timeoutMs: 120000,
});

const HARD_DIRECTORIES = new Set([
  ".git",
  "node_modules",
  ".sweave",
  ".worktrees",
  ".cache",
  ".pytest_cache",
  ".ruff_cache",
  ".mypy_cache",
  "__pycache__",
  ".venv",
  "venv",
  ".tox",
  ".nox",
  ".yarn",
  ".pnpm-store",
  ".next",
  ".nuxt",
  ".parcel-cache",
  "dist",
  "build",
  "coverage",
  "target",
]);
const HARD_FILES = new Set([
  ".env",
  "credentials.json",
  "auth.json",
  "id_rsa",
  "id_ed25519",
  "config.yaml",
  "rules.yaml",
  "models.yaml",
  "models.meta.json",
  "opencode.json",
]);
const EMPTY_STATS = () => ({
  matchCount: 0,
  occurrenceCount: 0,
  searchedFiles: 0,
  skippedFiles: 0,
  filesDiscovered: 0,
  bytesRead: 0,
  truncated: false,
  partial: false,
  timedOut: false,
  aborted: false,
  skippedReasons: {
    hidden: 0,
    ignored: 0,
    binary: 0,
    invalidEncoding: 0,
    oversize: 0,
    lineTooLong: 0,
    symlink: 0,
    brokenLink: 0,
    unreadable: 0,
    outside: 0,
    excluded: 0,
    depth: 0,
    fileLimit: 0,
    byteLimit: 0,
  },
});

export class SearchError extends Error {
  constructor(message, code = "search_error") {
    super(message);
    this.name = "SearchError";
    this.code = code;
  }
}

export class SearchAbortError extends Error {
  constructor(message = "search aborted") {
    super(message);
    this.name = "SearchAbortError";
    this.code = "aborted";
  }
}

function slash(value) {
  return String(value ?? "").replaceAll("\\", "/");
}

function within(root, target) {
  const rel = relative(root, target);
  return rel === "" || (rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel));
}

function clipPreview(value, limit = SEARCH_LIMITS.previewChars) {
  const text = String(value ?? "");
  if (text.length <= limit) return text;
  let end = limit;
  const code = text.charCodeAt(end - 1);
  if (code >= 0xd800 && code <= 0xdbff) end -= 1;
  return `${text.slice(0, end)}...`;
}

function expandBraces(pattern) {
  let values = [pattern];
  for (let round = 0; round < 32; round += 1) {
    let changed = false;
    const next = [];
    for (const value of values) {
      let open = -1;
      let depth = 0;
      for (let i = 0; i < value.length; i += 1) {
        if (value[i] === "\\") {
          i += 1;
          continue;
        }
        if (value[i] === "{") {
          if (open < 0) open = i;
          depth += 1;
        } else if (value[i] === "}" && open >= 0) {
          depth -= 1;
          if (depth === 0) {
            const parts = [];
            let start = open + 1;
            let inner = 0;
            for (let j = open + 1; j < i; j += 1) {
              if (value[j] === "\\") {
                j += 1;
                continue;
              }
              if (value[j] === "{") inner += 1;
              else if (value[j] === "}") inner -= 1;
              else if (value[j] === "," && inner === 0) {
                parts.push(value.slice(start, j));
                start = j + 1;
              }
            }
            parts.push(value.slice(start, i));
            if (parts.length > 1) {
              const prefix = value.slice(0, open);
              const suffix = value.slice(i + 1);
              for (const part of parts) next.push(`${prefix}${part}${suffix}`);
              changed = true;
              break;
            }
            break;
          }
        }
      }
      if (!changed) next.push(value);
    }
    values = next;
    if (!changed) return values;
    if (values.length > 256) throw new SearchError("search include: too many brace expansions", "invalid_pattern");
  }
  throw new SearchError("search include: brace expansion is too deep", "invalid_pattern");
}

function globPart(pattern) {
  let out = "";
  for (let i = 0; i < pattern.length; i += 1) {
    const c = pattern[i];
    if (c === "*") {
      if (pattern[i + 1] === "*") {
        i += 1;
        if (pattern[i + 1] === "/") {
          i += 1;
          out += "(?:.*/)?";
        } else {
          out += ".*";
        }
      } else {
        out += "[^/]*";
      }
    } else if (c === "?") {
      out += "[^/]";
    } else if (c === "[") {
      const end = pattern.indexOf("]", i + 1);
      if (end < 0) throw new SearchError("search include: unterminated character class", "invalid_pattern");
      let body = pattern.slice(i + 1, end);
      if (body.startsWith("!")) body = `^${body.slice(1)}`;
      out += `[${body}]`;
      i = end;
    } else {
      out += c.replace(/[.+^${}()|[\]\\]/g, "\\$&");
    }
  }
  return out;
}

function globRegex(pattern, anchored = false) {
  const normalized = slash(pattern).replace(/^\.\//, "");
  const alternatives = expandBraces(normalized);
  const flags = process.platform === "win32" ? "i" : "";
  const parts = alternatives.map((value) => {
    const prefix = anchored || value.includes("/") ? "^" : "^(?:.*/)?";
    return `${prefix}${globPart(value)}$`;
  });
  return new RegExp(parts.join("|"), flags);
}

function makeGlobMatcher(pattern, literal = false) {
  const requested = slash(pattern).replace(/^\.\//, "");
  if (literal) {
    return (relativePath) => {
      const normalized = slash(relativePath);
      return requested === normalized || requested === basename(normalized);
    };
  }
  const regex = globRegex(requested);
  return (relativePath) => {
    const normalized = slash(relativePath);
    return regex.test(normalized) || (!requested.includes("/") && regex.test(basename(normalized)));
  };
}

function parseIgnoreText(text, base) {
  const rules = [];
  for (const raw of String(text ?? "").split(/\r?\n/)) {
    let line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    if (line.startsWith("\\#") || line.startsWith("\\!")) line = line.slice(1);
    const negated = line.startsWith("!");
    if (negated) line = line.slice(1);
    const directoryOnly = line.endsWith("/");
    if (directoryOnly) line = line.slice(0, -1);
    const anchored = line.startsWith("/");
    line = line.replace(/^\/+/, "");
    if (!line) continue;
    const relativeRule = anchored || line.includes("/");
    rules.push({
      regex: globRegex(line, anchored),
      relative: relativeRule,
      directoryOnly,
      negated,
      base: slash(base ?? ""),
    });
  }
  return rules;
}

function ruleMatches(rule, relativePath, isDirectory) {
  const value = slash(relativePath);
  const base = rule.base;
  if (base && value !== base && !value.startsWith(`${base}/`)) return false;
  const local = base ? value.slice(base.length + 1) : value;
  if (!local) return false;
  const candidates = [local];
  if (rule.directoryOnly) {
    const parts = local.split("/");
    for (let i = 1; i < parts.length; i += 1) candidates.push(parts.slice(0, i).join("/"));
  }
  return candidates.some((candidate) => {
    if (rule.regex.test(candidate)) return true;
    if (!rule.relative && rule.regex.test(basename(candidate))) return true;
    return false;
  }) || (isDirectory && rule.directoryOnly && rule.regex.test(local));
}

function ignored(relativePath, isDirectory, rules) {
  let result = false;
  for (const rule of rules) {
    if (ruleMatches(rule, relativePath, isDirectory)) result = !rule.negated;
  }
  return result;
}

function mayReincludeDirectory(relativePath, rules) {
  const value = slash(relativePath);
  return rules.some((rule) => {
    if (!rule.negated) return false;
    const base = rule.base;
    return !base || value === base || value.startsWith(`${base}/`);
  });
}

function hidden(relativePath) {
  return slash(relativePath).split("/").some((part) => part.startsWith(".") && part !== "." && part !== "..");
}

function hardExcluded(relativePath, isDirectory) {
  const parts = slash(relativePath).toLowerCase().split("/");
  const name = parts[parts.length - 1] ?? "";
  if (parts.some((part) => HARD_DIRECTORIES.has(part))) return true;
  if (isDirectory) return false;
  if (HARD_FILES.has(name) || name.startsWith(".env.")) return true;
  if (/\.(pem|key|p12|pfx|log|pid)$/i.test(name)) return true;
  return false;
}

async function readIgnoreFiles(directory, base, rules, cache) {
  const key = slash(directory);
  if (cache.has(key)) return;
  cache.add(key);
  for (const name of [".gitignore", ".ignore", ".rgignore"]) {
    try {
      const text = await fs.readFile(join(directory, name), "utf8");
      rules.push(...parseIgnoreText(text, base));
    } catch {
    }
  }
}

async function resolveTarget(cwd, requestedPath, follow, allowOutside) {
  const lexical = resolve(cwd, requestedPath || ".");
  let link;
  try {
    link = await fs.lstat(lexical);
  } catch {
    throw new SearchError(`search target not found: ${requestedPath}`, "not_found");
  }
  let real = lexical;
  if (link.isSymbolicLink()) {
    if (!follow) throw new SearchError(`search target is a symlink: ${requestedPath}`, "symlink");
    try {
      real = await fs.realpath(lexical);
    } catch {
      throw new SearchError(`search target is a broken symlink: ${requestedPath}`, "broken_link");
    }
  } else {
    try {
      real = await fs.realpath(lexical);
    } catch {
    }
  }
  if (!allowOutside && !within(await fs.realpath(cwd), real)) {
    throw new SearchError(`search target is outside the authorized root: ${requestedPath}`, "permission");
  }
  let stat;
  try {
    stat = await fs.stat(real);
  } catch {
    throw new SearchError(`search target cannot be read: ${requestedPath}`, "unreadable");
  }
  return { lexical, real, stat, relative: slash(relative(await fs.realpath(cwd), real)) };
}

function throwIfAborted(signal) {
  if (signal?.aborted) throw new SearchAbortError();
}

function increment(stats, reason) {
  stats.skippedFiles += 1;
  stats.skippedReasons[reason] = (stats.skippedReasons[reason] ?? 0) + 1;
}

async function collectFiles(target, options, rootReal, rules, cache, stats, signal) {
  if (target.stat.isFile()) {
    return [{ display: target.relative || basename(target.real), real: target.real, size: target.stat.size, mtime: target.stat.mtimeMs }];
  }
  if (!target.stat.isDirectory()) return [];
  const files = [];
  const stack = [{ directory: target.real, relative: target.relative, depth: 0 }];
  const seen = new Set();
  let bytes = 0;
  while (stack.length) {
    throwIfAborted(signal);
    const current = stack.pop();
    let realDirectory = current.directory;
    try {
      realDirectory = await fs.realpath(current.directory);
    } catch {
      increment(stats, "unreadable");
      continue;
    }
    if (seen.has(realDirectory)) {
      increment(stats, "symlink");
      continue;
    }
    seen.add(realDirectory);
    await readIgnoreFiles(current.directory, current.relative, rules, cache);
    let entries;
    try {
      entries = await fs.readdir(current.directory, { withFileTypes: true });
    } catch {
      increment(stats, "unreadable");
      continue;
    }
    entries.sort((a, b) => a.name.localeCompare(b.name));
    const childDirectories = [];
    for (const entry of entries) {
      throwIfAborted(signal);
      const display = current.relative ? `${current.relative}/${entry.name}` : entry.name;
      if (hardExcluded(display, entry.isDirectory())) continue;
      if (!options.hidden && hidden(display)) {
        increment(stats, "hidden");
        continue;
      }
      if (!options.includeIgnored && ignored(display, entry.isDirectory(), rules)) {
        if (!entry.isDirectory() || !mayReincludeDirectory(display, rules)) {
          increment(stats, "ignored");
          continue;
        }
      }
      const absolute = join(current.directory, entry.name);
      let isDirectory = entry.isDirectory();
      let isFile = entry.isFile();
      let real = absolute;
      let stat = null;
      if (entry.isSymbolicLink()) {
        if (!options.follow) {
          increment(stats, "symlink");
          continue;
        }
        try {
          real = await fs.realpath(absolute);
        } catch {
          increment(stats, "brokenLink");
          continue;
        }
        if (rootReal && !within(rootReal, real)) {
          increment(stats, "outside");
          continue;
        }
        try {
          stat = await fs.stat(real);
        } catch {
          increment(stats, "brokenLink");
          continue;
        }
        isDirectory = stat.isDirectory();
        isFile = stat.isFile();
        const realDisplay = slash(relative(rootReal || target.real, real));
        if (hardExcluded(realDisplay, isDirectory)) {
          increment(stats, "excluded");
          continue;
        }
      } else if (isFile || isDirectory) {
        try {
          stat = await fs.stat(absolute);
        } catch {
          increment(stats, "unreadable");
          continue;
        }
      } else {
        increment(stats, "unreadable");
        continue;
      }
      if (!options.includeIgnored && ignored(display, isDirectory, rules)) {
        if (!isDirectory || !mayReincludeDirectory(display, rules)) {
          increment(stats, "ignored");
          continue;
        }
      }
      if (isDirectory) {
        if (current.depth + 1 > SEARCH_LIMITS.maxDepth) {
          stats.truncated = true;
          increment(stats, "depth");
          continue;
        }
        childDirectories.push({ directory: absolute, relative: display, depth: current.depth + 1 });
        continue;
      }
      if (!isFile) continue;
      if (files.length >= SEARCH_LIMITS.maxFiles) {
        stats.truncated = true;
        increment(stats, "fileLimit");
        break;
      }
      if (stat.size > SEARCH_LIMITS.maxFileBytes) {
        stats.truncated = true;
        increment(stats, "oversize");
        continue;
      }
      if (bytes + stat.size > SEARCH_LIMITS.maxTotalBytes) {
        stats.truncated = true;
        increment(stats, "byteLimit");
        break;
      }
      bytes += stat.size;
      files.push({ display, real, size: stat.size, mtime: stat.mtimeMs });
    }
    for (let index = childDirectories.length - 1; index >= 0; index -= 1) {
      stack.push(childDirectories[index]);
    }
  }
  stats.filesDiscovered = files.length;
  return files;
}

function splitLines(text) {
  if (text.length === 0) return { lines: [], starts: [] };
  const lines = text.split(/\r\n|\n|\r/);
  const starts = [];
  let offset = 0;
  for (let index = 0; index < lines.length; index += 1) {
    starts.push(offset);
    offset += lines[index].length + 1;
  }
  if (lines[lines.length - 1] === "") {
    lines.pop();
    starts.pop();
  }
  return { lines, starts };
}

function countOccurrences(regex, text) {
  const flags = regex.flags.includes("g") ? regex.flags : `${regex.flags}g`;
  const matcher = new RegExp(regex.source, flags);
  let count = 0;
  let match;
  while ((match = matcher.exec(text)) !== null && count < 10000) {
    count += 1;
    if (match[0] === "") matcher.lastIndex += 1;
  }
  return count;
}

function compilePattern(options) {
  const pattern = String(options.pattern ?? "");
  if (!pattern || pattern.length > SEARCH_LIMITS.maxPatternChars) {
    throw new SearchError("search pattern must be non-empty and bounded", "invalid_pattern");
  }
  let source = pattern;
  if (options.literal) source = source.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const flags = [
    options.caseInsensitive ? "i" : "",
    options.multiline ? "m" : "",
    options.dotAll ? "s" : "",
    options.unicode ? "u" : "",
  ].join("");
  try {
    return new RegExp(source, flags);
  } catch (error) {
    throw new SearchError(`search pattern is invalid: ${error.message}`, "invalid_pattern");
  }
}

function lineAt(starts, offset) {
  let low = 0;
  let high = starts.length - 1;
  while (low <= high) {
    const middle = (low + high) >> 1;
    if (starts[middle] <= offset) low = middle + 1;
    else high = middle - 1;
  }
  return Math.max(0, high);
}

function recordMatch(rows, row, stats) {
  stats.matchCount += 1;
  stats.occurrenceCount += row.occurrences;
  if (rows.length >= SEARCH_LIMITS.maxRows) {
    stats.truncated = true;
    return;
  }
  rows.push(row);
}

function scanText(file, text, regex, options, stats) {
  const parsed = splitLines(text);
  const rows = [];
  if (options.multiline) {
    const matcher = new RegExp(regex.source, `${regex.flags.replace(/g/g, "")}g`);
    let match;
    const touched = new Set();
    while ((match = matcher.exec(text)) !== null) {
      const startLine = lineAt(parsed.starts, match.index);
      const endOffset = match.index + Math.max(1, match[0].length);
      const endLine = lineAt(parsed.starts, Math.min(text.length, endOffset - 1));
      for (let line = startLine; line <= endLine; line += 1) {
        if (touched.has(line)) continue;
        touched.add(line);
        const lineText = parsed.lines[line] ?? "";
        if (Buffer.byteLength(lineText, "utf8") > SEARCH_LIMITS.maxLineBytes) {
          stats.truncated = true;
          increment(stats, "lineTooLong");
          continue;
        }
        recordMatch(rows, { path: file.display, line: line + 1, text: clipPreview(lineText), occurrences: countOccurrences(regex, lineText) }, stats);
      }
      if (match[0] === "") matcher.lastIndex += 1;
    }
    return rows;
  }
  for (let index = 0; index < parsed.lines.length; index += 1) {
    const line = parsed.lines[index];
    if (Buffer.byteLength(line, "utf8") > SEARCH_LIMITS.maxLineBytes) {
      stats.truncated = true;
      increment(stats, "lineTooLong");
      continue;
    }
    regex.lastIndex = 0;
    if (regex.test(line)) {
      recordMatch(rows, { path: file.display, line: index + 1, text: clipPreview(line), occurrences: countOccurrences(regex, line) }, stats);
    }
  }
  return rows;
}

function decodeStrict(encoding, buffer, stats) {
  try {
    return new TextDecoder(encoding, { fatal: true }).decode(buffer);
  } catch {
    increment(stats, "invalidEncoding");
    return null;
  }
}

async function decodeFile(file, stats) {
  let buffer;
  try {
    buffer = await fs.readFile(file.real);
  } catch {
    increment(stats, "unreadable");
    return null;
  }
  if (file.size > SEARCH_LIMITS.maxFileBytes || buffer.length > SEARCH_LIMITS.maxFileBytes) {
    stats.truncated = true;
    increment(stats, "oversize");
    return null;
  }
  if (stats.bytesRead + buffer.length > SEARCH_LIMITS.maxTotalBytes) {
    stats.truncated = true;
    increment(stats, "byteLimit");
    return null;
  }
  stats.bytesRead += buffer.length;
  let text;
  if (buffer[0] === 0xff && buffer[1] === 0xfe) {
    text = decodeStrict("utf-16le", buffer.subarray(2), stats);
  } else if (buffer[0] === 0xfe && buffer[1] === 0xff) {
    text = decodeStrict("utf-16be", buffer.subarray(2), stats);
  } else {
    if (buffer.includes(0)) {
      increment(stats, "binary");
      return null;
    }
    if (buffer[0] === 0xef && buffer[1] === 0xbb && buffer[2] === 0xbf) {
      text = decodeStrict("utf-8", buffer.subarray(3), stats);
    } else {
      text = decodeStrict("utf-8", buffer, stats);
    }
  }
  if (text === null) return null;
  if (text.includes("\0")) {
    increment(stats, "binary");
    return null;
  }
  return text;
}

async function mapLimit(items, limit, fn, signal) {
  let cursor = 0;
  let stopped = false;
  const workers = Array.from({ length: Math.max(1, Math.min(limit, items.length || 1)) }, async () => {
    while (!stopped) {
      throwIfAborted(signal);
      const index = cursor;
      cursor += 1;
      if (index >= items.length) return;
      try {
        await fn(items[index], index);
      } catch (error) {
        stopped = true;
        throw error;
      }
    }
  });
  await Promise.all(workers);
}

async function runInProcess(options, signal, onProgress) {
  const stats = EMPTY_STATS();
  const rows = [];
  const files = [];
  const regex = options.kind === "grep" ? compilePattern(options) : null;
  const globPattern = options.kind === "glob" ? String(options.pattern ?? "") : "";
  if (options.kind === "glob" && (!globPattern || globPattern.length > SEARCH_LIMITS.maxPatternChars)) {
    throw new SearchError("search pattern must be non-empty and bounded", "invalid_pattern");
  }
  const globMatcher = options.kind === "glob" ? makeGlobMatcher(globPattern, options.literal) : null;
  const includeMatcher = options.include ? makeGlobMatcher(options.include) : null;
  const root = await fs.realpath(resolve(options.cwd));
  const target = await resolveTarget(root, options.path, options.follow, options.allowOutside);
  const targetRealDisplay = slash(relative(root, target.real));
  if (hardExcluded(target.relative, target.stat.isDirectory()) || hardExcluded(targetRealDisplay, target.stat.isDirectory())) {
    throw new SearchError(`search target is excluded: ${options.path ?? "."}`, "permission");
  }
  const rules = [];
  const cache = new Set();
  await readIgnoreFiles(target.real, target.relative, rules, cache);
  const targetOutside = !within(root, target.real);
  const boundaryRoot = targetOutside || options.restrictFollowToTarget
    ? (target.stat.isDirectory() ? target.real : root)
    : null;
  const candidates = await collectFiles(target, options, boundaryRoot, rules, cache, stats, signal);
  const output = new Array(candidates.length);
  const notify = (force = false) => {
    if (!onProgress) return;
    if (!force && stats.searchedFiles % 50 !== 0 && stats.matchCount % 50 !== 0) return;
    onProgress({
      rows: output.flat().slice(0, SEARCH_LIMITS.maxRows),
      files: files.slice(),
      stats: { ...stats, skippedReasons: { ...stats.skippedReasons } },
    });
  };
  if (options.kind === "glob") {
    const included = includeMatcher
      ? candidates.filter((file) => includeMatcher(file.display))
      : candidates;
    const fileRows = included
      .filter((file) => globMatcher(file.display))
      .sort((a, b) => b.mtime - a.mtime || a.display.localeCompare(b.display))
      .slice(0, SEARCH_LIMITS.maxGlobResults)
      .map((file) => ({ path: file.display, mtime: file.mtime }));
    if (included.length > fileRows.length) stats.truncated = true;
    files.push(...fileRows);
    stats.searchedFiles = candidates.length;
    stats.filesDiscovered = candidates.length;
    notify(true);
    return { kind: "glob", files, rows: [], stats };
  }
  await mapLimit(candidates, options.workers || SEARCH_LIMITS.workers, async (file, index) => {
    throwIfAborted(signal);
    if (includeMatcher && !includeMatcher(file.display)) return;
    stats.searchedFiles += 1;
    const text = await decodeFile(file, stats);
    if (text !== null) output[index] = scanText(file, text, regex, options, stats);
    notify();
  }, signal);
  for (const fileRows of output) {
    if (!fileRows) continue;
    for (const row of fileRows) {
      if (rows.length >= SEARCH_LIMITS.maxRows) {
        stats.truncated = true;
        break;
      }
      rows.push(row);
    }
  }
  rows.sort((left, right) => left.path.localeCompare(right.path) || left.line - right.line);
  notify(true);
  return { kind: "grep", files: [], rows, stats };
}

function partialResult(progress, timedOut = false, aborted = false) {
  const stats = { ...(progress?.stats || EMPTY_STATS()), partial: true, timedOut, aborted };
  return {
    kind: progress?.kind || "grep",
    files: progress?.files || [],
    rows: progress?.rows || [],
    stats,
    partial: true,
    timedOut,
    aborted,
  };
}

export async function runSearch(options, execOptions = {}) {
  const normalized = {
    kind: options.kind === "glob" ? "glob" : "grep",
    cwd: resolve(options.cwd),
    path: options.path || ".",
    pattern: options.pattern ?? "",
    include: options.include || "",
    literal: Boolean(options.literal),
    caseInsensitive: Boolean(options.caseInsensitive),
    multiline: Boolean(options.multiline),
    dotAll: Boolean(options.dotAll),
    unicode: Boolean(options.unicode),
    hidden: Boolean(options.hidden),
    includeIgnored: Boolean(options.includeIgnored),
    follow: Boolean(options.follow),
    allowOutside: Boolean(options.allowOutside),
    restrictFollowToTarget: Boolean(options.restrictFollowToTarget),
    workers: Math.max(1, Math.min(SEARCH_LIMITS.workers, Math.floor(Number(options.workers) || SEARCH_LIMITS.workers))),
  };
  if (execOptions.inProcess) {
    return runInProcess(normalized, execOptions.signal, execOptions.onProgress);
  }
  return new Promise((resolvePromise, rejectPromise) => {
    let settled = false;
    let progress;
    let timer;
    let worker;
     const cleanup = () => {
       if (timer) clearTimeout(timer);
       if (execOptions.signal) execOptions.signal.removeEventListener("abort", onAbort);
     };
     const finish = (value) => {
       if (settled) return;
       settled = true;
       cleanup();
       resolvePromise(value);
     };
     const stop = (value) => {
       if (settled) return;
       settled = true;
       cleanup();
       let termination;
       try {
         termination = worker?.terminate();
       } catch {
         termination = undefined;
       }
       void Promise.resolve(termination)
         .catch(() => {})
         .finally(() => resolvePromise(value));
     };
     const fail = (error) => {
       if (settled) return;
       settled = true;
       cleanup();
       rejectPromise(error instanceof Error ? error : new SearchError(String(error)));
     };
     const onAbort = () => {
       stop(partialResult(progress, false, true));
     };
    if (execOptions.signal?.aborted) {
      onAbort();
      return;
    }
    if (execOptions.signal) execOptions.signal.addEventListener("abort", onAbort, { once: true });
    try {
      worker = new Worker(fileURLToPath(import.meta.url), {
        workerData: { type: "sweave-search", options: normalized },
      });
    } catch (error) {
      fail(error);
      return;
    }
    worker.on("message", (message) => {
      if (message?.type === "progress") {
        progress = message.result;
      } else if (message?.type === "result") {
        finish(message.result);
      } else if (message?.type === "error") {
        fail(new SearchError(message.error?.message || "search worker failed", message.error?.code || "search_error"));
      }
    });
    worker.on("error", (error) => {
      if (!settled) fail(error);
    });
    worker.on("exit", (code) => {
      if (!settled && code !== 0) fail(new SearchError(`search worker exited with code ${code}`, "worker_exit"));
    });
     timer = setTimeout(() => {
       stop(partialResult(progress, true, false));
     }, execOptions.timeoutMs || normalized.timeoutMs || SEARCH_LIMITS.timeoutMs);
  });
}

if (!isMainThread && workerData?.type === "sweave-search") {
  runInProcess(workerData.options, undefined, (result) => {
    parentPort.postMessage({ type: "progress", result: { ...result, kind: workerData.options.kind } });
  }).then((result) => {
    parentPort.postMessage({ type: "result", result });
  }).catch((error) => {
    parentPort.postMessage({ type: "error", error: { message: error.message, code: error.code || "search_error" } });
  });
}
