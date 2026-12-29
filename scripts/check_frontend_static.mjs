/**
 * 前端静态硬门禁检查器（零外部 npm 依赖，由 pytest 与交付验收直接调用）：
 * 1. 对 drama_studio/web/static/ 下所有 .js（含 static/js/*.js 原生 ES 模块）执行语法编译校验；
 * 2. 校验所有原生 ES Module 相对导入路径存在、携带最新 ?v=<version.json> 防缓存参数、且导入具名符号均真实导出；
 * 3. 精确剥离注释、字符串与模板字面量静态文本（完整保留 ${...} 内嵌表达式），拦截任何未定义的裸函数调用；
 * 4. 交叉核对 remake.html 与 remake.js / static/js/*.js、index.html 与 app.js 中的所有 $("id") / getElementById("id")，杜绝拼错 DOM ID。
 */

import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const ROOT_DIR = path.resolve(path.dirname(__filename), "..");
const STATIC_DIR = path.join(ROOT_DIR, "drama_studio", "web", "static");

const BROWSER_AND_ES_GLOBALS = new Set([
  // JS 关键字与操作符函数形式
  "if", "for", "while", "switch", "catch", "return", "typeof", "await", "import", "super",
  "function", "async", "new", "delete", "void", "throw", "yield",
  // 标准 ES 内置对象与全局函数
  "Number", "String", "Boolean", "Array", "Object", "Map", "Set", "WeakMap", "WeakSet",
  "Date", "RegExp", "Error", "TypeError", "RangeError", "SyntaxError", "URIError",
  "Promise", "Symbol", "BigInt", "Proxy", "Reflect", "Intl", "Math", "JSON",
  "ArrayBuffer", "Uint8Array", "Int16Array", "Float32Array", "DataView",
  "parseInt", "parseFloat", "isNaN", "isFinite",
  "encodeURIComponent", "decodeURIComponent", "encodeURI", "decodeURI",
  "structuredClone", "queueMicrotask", "atob", "btoa",
  // 浏览器 Web API
  "fetch", "setTimeout", "setInterval", "clearTimeout", "clearInterval",
  "requestAnimationFrame", "cancelAnimationFrame",
  "alert", "confirm", "prompt", "getComputedStyle", "matchMedia",
  "Audio", "Image", "URL", "URLSearchParams", "FormData", "Blob", "File", "FileReader",
  "Event", "CustomEvent", "KeyboardEvent", "MouseEvent", "AbortController",
  "Headers", "Request", "Response", "XMLHttpRequest",
  "TextEncoder", "TextDecoder", "DOMParser",
  "IntersectionObserver", "ResizeObserver", "MutationObserver",
  "AudioContext", "webkitAudioContext",
]);

export function stripJsNonCode(src) {
  let out = "";
  let i = 0;
  const n = src.length;
  const exprBraces = [];
  let mode = "code";
  let lastNonWs = "";

  while (i < n) {
    const ch = src[i];
    const nx = src[i + 1];
    if (mode === "tpl") {
      if (ch === "\\") {
        out += "  ";
        i += 2;
        continue;
      }
      if (ch === "`") {
        out += " ";
        i++;
        mode = "code";
        lastNonWs = "`";
        continue;
      }
      if (ch === "$" && nx === "{") {
        out += "  ";
        i += 2;
        exprBraces.push(1);
        mode = "code";
        lastNonWs = "{";
        continue;
      }
      out += ch === "\n" ? "\n" : " ";
      i++;
      continue;
    }

    if (ch === "/" && nx === "/") {
      while (i < n && src[i] !== "\n") {
        out += " ";
        i++;
      }
      continue;
    }
    if (ch === "/" && nx === "*") {
      out += "  ";
      i += 2;
      while (i < n && !(src[i] === "*" && src[i + 1] === "/")) {
        out += src[i] === "\n" ? "\n" : " ";
        i++;
      }
      out += "  ";
      i += 2;
      continue;
    }
    if (ch === "/" && nx !== "/" && nx !== "*" && "(=:[!&|?{;,~+-*%^<>".includes(lastNonWs)) {
      out += " ";
      i++;
      let inClass = false;
      while (i < n) {
        if (src[i] === "\\") {
          out += "  ";
          i += 2;
          continue;
        }
        if (src[i] === "[") inClass = true;
        else if (src[i] === "]") inClass = false;
        else if (src[i] === "/" && !inClass) {
          out += " ";
          i++;
          while (i < n && /[a-z]/i.test(src[i])) {
            out += " ";
            i++;
          }
          break;
        } else if (src[i] === "\n") {
          break;
        }
        out += " ";
        i++;
      }
      lastNonWs = "/";
      continue;
    }
    if (ch === '"' || ch === "'") {
      const q = ch;
      out += " ";
      i++;
      while (i < n && src[i] !== q) {
        if (src[i] === "\\") {
          out += "  ";
          i += 2;
          continue;
        }
        out += src[i] === "\n" ? "\n" : " ";
        i++;
      }
      out += " ";
      i++;
      lastNonWs = q;
      continue;
    }
    if (ch === "`") {
      out += " ";
      i++;
      mode = "tpl";
      continue;
    }
    if (exprBraces.length > 0) {
      if (ch === "{") exprBraces[exprBraces.length - 1]++;
      else if (ch === "}") {
        exprBraces[exprBraces.length - 1]--;
        if (exprBraces[exprBraces.length - 1] === 0) {
          exprBraces.pop();
          out += " ";
          i++;
          mode = "tpl";
          continue;
        }
      }
    }
    out += ch;
    if (!/\s/.test(ch)) lastNonWs = ch;
    i++;
  }
  return out;
}

function collectJsFiles(dir) {
  const results = [];
  if (!fs.existsSync(dir)) return results;
  for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, ent.name);
    if (ent.isDirectory()) {
      results.push(...collectJsFiles(full));
    } else if (ent.isFile() && ent.name.endsWith(".js")) {
      results.push(full);
    }
  }
  return results.sort();
}

function extractExportedSymbols(cleanCode) {
  const exportsSet = new Set();
  for (const m of cleanCode.matchAll(/\bexport\s+(?:async\s+)?function\s+([A-Za-z_$][\w$]*)/g)) {
    exportsSet.add(m[1]);
  }
  for (const m of cleanCode.matchAll(/\bexport\s+(?:const|let|var|class)\s+([A-Za-z_$][\w$]*)/g)) {
    exportsSet.add(m[1]);
  }
  for (const m of cleanCode.matchAll(/\bexport\s*\{([^}]+)\}/g)) {
    for (const part of m[1].split(",")) {
      const exported = part.trim().split(/\s+as\s+/).pop().trim();
      if (/^[A-Za-z_$][\w$]*$/.test(exported)) exportsSet.add(exported);
    }
  }
  return exportsSet;
}

function extractDeclaredSymbols(cleanCode) {
  const decls = new Set();
  const addParams = (paramStr) => {
    for (const p of paramStr.split(",")) {
      const cleaned = p.split("=")[0].replace(/[{}\[\].]/g, " ").trim();
      for (const tok of cleaned.split(/\s+/)) {
        if (/^[A-Za-z_$][\w$]*$/.test(tok)) decls.add(tok);
      }
    }
  };

  for (const m of cleanCode.matchAll(/\bfunction\s+([A-Za-z_$][\w$]*)\s*\(([^)]*)\)/g)) {
    decls.add(m[1]);
    addParams(m[2]);
  }
  for (const m of cleanCode.matchAll(/\bfunction\s*\(([^)]*)\)/g)) {
    addParams(m[1]);
  }
  for (const m of cleanCode.matchAll(/\bclass\s+([A-Za-z_$][\w$]*)/g)) {
    decls.add(m[1]);
  }
  for (const m of cleanCode.matchAll(/\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)/g)) {
    decls.add(m[1]);
  }
  for (const m of cleanCode.matchAll(/\b(?:const|let|var)\s*\{([^}]+)\}/g)) {
    for (const part of m[1].split(",")) {
      const name = part.split(":").pop().split("=")[0].trim();
      if (/^[A-Za-z_$][\w$]*$/.test(name)) decls.add(name);
    }
  }
  for (const m of cleanCode.matchAll(/\b(?:const|let|var)\s*\[([^\]]+)\]/g)) {
    for (const part of m[1].split(",")) {
      const name = part.split("=")[0].replace(/\.\.\./g, "").trim();
      if (/^[A-Za-z_$][\w$]*$/.test(name)) decls.add(name);
    }
  }
  for (const m of cleanCode.matchAll(/\(([^()]*)\)\s*=>/g)) {
    addParams(m[1]);
  }
  for (const m of cleanCode.matchAll(/\b([A-Za-z_$][\w$]*)\s*=>/g)) {
    decls.add(m[1]);
  }
  for (const m of cleanCode.matchAll(/\bimport\s+([\s\S]*?)\s+from\b/g)) {
    const clause = m[1].trim();
    const braceMatch = clause.match(/\{([^}]+)\}/);
    if (braceMatch) {
      for (const part of braceMatch[1].split(",")) {
        const local = part.trim().split(/\s+as\s+/).pop().trim();
        if (/^[A-Za-z_$][\w$]*$/.test(local)) decls.add(local);
      }
    }
    const nsMatch = clause.match(/\*\s+as\s+([A-Za-z_$][\w$]*)/);
    if (nsMatch) decls.add(nsMatch[1]);
    const defPart = clause.replace(/\{[^}]*\}/, "").replace(/\*\s+as\s+[A-Za-z_$][\w$]*/, "").replace(/,/g, "").trim();
    if (/^[A-Za-z_$][\w$]*$/.test(defPart)) decls.add(defPart);
  }
  return decls;
}

function lineOfIndex(src, idx) {
  let line = 1;
  for (let i = 0; i < idx && i < src.length; i++) {
    if (src[i] === "\n") line++;
  }
  return line;
}

function main() {
  const errors = [];
  const versionInfo = JSON.parse(fs.readFileSync(path.join(STATIC_DIR, "version.json"), "utf8"));
  const expectedVer = String(versionInfo.version || "").trim();

  const jsFiles = collectJsFiles(STATIC_DIR);
  const rawByFile = new Map();
  const cleanByFile = new Map();
  const exportsByFile = new Map();

  // 1. 语法校验与导出表构建
  for (const file of jsFiles) {
    const rel = path.relative(ROOT_DIR, file).replace(/\\/g, "/");
    const raw = fs.readFileSync(file, "utf8");
    rawByFile.set(file, raw);

    const isModule = /\b(?:import|export)\b/.test(stripJsNonCode(raw));
    try {
      if (isModule && typeof vm.SourceTextModule === "function") {
        new vm.SourceTextModule(raw, { identifier: rel });
      } else if (!isModule) {
        new vm.Script(raw, { filename: rel });
      }
    } catch (err) {
      errors.push(`[JS 语法错误] ${rel}: ${err.message}`);
    }

    const clean = stripJsNonCode(raw);
    cleanByFile.set(file, clean);
    exportsByFile.set(file, extractExportedSymbols(clean));
  }

  // 2. ES Module 相对导入完整性 + ?v= 版本号同步 + 未定义裸函数调用扫描
  const importRegex = /\bimport\s+([\s\S]*?)\s+from\s*["']([^"']+)["']/g;
  for (const file of jsFiles) {
    const rel = path.relative(ROOT_DIR, file).replace(/\\/g, "/");
    const raw = rawByFile.get(file);
    const clean = cleanByFile.get(file);

    // 扫描原始代码中的 import ... from "..."（避免 stripJsNonCode 擦除路径字符串）
    for (const m of raw.matchAll(importRegex)) {
      // 确保不在注释里（检查 clean 同位置是否保留了 import 关键字）
      if (clean.slice(m.index, m.index + 6) !== "import") continue;
      const clause = m[1].trim();
      const spec = m[2].trim();
      const line = lineOfIndex(raw, m.index);

      if (!spec.startsWith("./") && !spec.startsWith("../")) {
        errors.push(`[非法模块导入] ${rel}:${line} 仅允许相对路径 ES Module 导入，实际为 "${spec}"`);
        continue;
      }
      const [relPathPart, queryPart = ""] = spec.split("?");
      const targetFile = path.resolve(path.dirname(file), relPathPart);
      if (!fs.existsSync(targetFile)) {
        errors.push(`[缺失导入文件] ${rel}:${line} 导入的目标文件不存在: "${spec}"`);
        continue;
      }
      const expectedQuery = `v=${expectedVer}`;
      if (queryPart !== expectedQuery) {
        errors.push(
          `[模块版本号未同步] ${rel}:${line} 导入 "${spec}" 必须携带 "?${expectedQuery}" 以防浏览器缓存旧子模块`,
        );
      }

      const targetExports = exportsByFile.get(targetFile) || new Set();
      const braceMatch = clause.match(/\{([^}]+)\}/);
      if (braceMatch) {
        for (const part of braceMatch[1].split(",")) {
          const importedName = part.trim().split(/\s+as\s+/)[0].trim();
          if (importedName && !targetExports.has(importedName)) {
            const targetRel = path.relative(ROOT_DIR, targetFile).replace(/\\/g, "/");
            errors.push(`[导入符号未导出] ${rel}:${line} 导入的 "${importedName}" 未在 ${targetRel} 中 export`);
          }
        }
      }
    }

    // 扫描未定义裸函数调用
    const decls = extractDeclaredSymbols(clean);
    for (const m of clean.matchAll(/(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(/g)) {
      const fnName = m[1];
      if (!BROWSER_AND_ES_GLOBALS.has(fnName) && !decls.has(fnName)) {
        const line = lineOfIndex(raw, m.index);
        errors.push(`[未定义函数调用] ${rel}:${line} 调用了未定义或未导入的标识符 "${fnName}()"`);
      }
    }
  }

  // 3. DOM ID 交叉完整性校验（remake.html <-> remake.js + static/js/*.js；index.html <-> app.js）
  const checkDomIds = (htmlName, targetJsFiles) => {
    const htmlPath = path.join(STATIC_DIR, htmlName);
    const html = fs.readFileSync(htmlPath, "utf8");
    const validIds = new Set([...html.matchAll(/\bid=["']([^"']+)["']/g)].map((m) => m[1]));
    for (const jf of targetJsFiles) {
      const raw = rawByFile.get(jf) || "";
      for (const m of raw.matchAll(/\bid=["']([^"'$]+)["']/g)) {
        validIds.add(m[1]);
      }
    }
    for (const jf of targetJsFiles) {
      const rel = path.relative(ROOT_DIR, jf).replace(/\\/g, "/");
      const raw = rawByFile.get(jf) || "";
      const clean = cleanByFile.get(jf) || "";
      for (const m of raw.matchAll(/(?<![.\w$])(?:\$|getElementById)\(\s*["']([A-Za-z0-9_-]+)["']\s*\)/g)) {
        // 排除被注释掉的代码行：检查 clean 在 $( 处是否仍保留了 $ 或 g
        const headChar = clean[m.index];
        if (headChar !== "$" && headChar !== "g") continue;
        const id = m[1];
        if (!validIds.has(id)) {
          const line = lineOfIndex(raw, m.index);
          errors.push(`[DOM ID 不存在] ${rel}:${line} 引用了 $("${id}")，但 ${htmlName} 与动态模板中均无此 id`);
        }
      }
    }
  };

  const remakeJsGroup = jsFiles.filter((f) => path.basename(f) !== "app.js");
  const studioJsGroup = jsFiles.filter((f) => path.basename(f) === "app.js");
  checkDomIds("remake.html", remakeJsGroup);
  checkDomIds("index.html", studioJsGroup);

  // 4. 8767 主工作台零 Emoji 视觉规范硬门禁（禁止在 remake.html 与 static/js/*.js 中放入 Emoji 图形符号）
  const emojiBanRe = /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{23F0}-\u{23FA}]/u;
  const uiFilesToCheckEmoji = [path.join(STATIC_DIR, "remake.html"), ...remakeJsGroup];
  for (const uf of uiFilesToCheckEmoji) {
    const rel = path.relative(ROOT_DIR, uf).replace(/\\/g, "/");
    const content = fs.readFileSync(uf, "utf8");
    const lines = content.split(/\r?\n/);
    for (let i = 0; i < lines.length; i++) {
      const m = lines[i].match(emojiBanRe);
      if (m) {
        errors.push(`[UI 禁用 Emoji 规范] ${rel}:${i + 1} 含有 Emoji 图标 "${m[0]}"，请改用纯文本标签、状态圆点或 SVG 线条图标`);
      }
    }
  }

  if (errors.length > 0) {
    console.error(`前端静态硬门禁检查失败（共 ${errors.length} 项）：`);
    for (const e of errors) console.error(`  - ${e}`);
    process.exit(1);
  }

  console.log(
    JSON.stringify({
      ok: true,
      version: expectedVer,
      checked_js_files: jsFiles.length,
    }),
  );
}

if (process.argv[1] && path.resolve(process.argv[1]) === __filename) {
  main();
}
