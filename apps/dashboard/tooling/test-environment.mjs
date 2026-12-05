import { existsSync, readFileSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import { extname, resolve as resolvePath } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { transformSync } from "esbuild";
import { JSDOM } from "jsdom";
import ts from "typescript";
import * as api from "./test-api.mjs";

const root = new URL("../src/", import.meta.url).href;
const installed = new URL("../node_modules/", import.meta.url).href;
const apiUrl = new URL("./test-api.mjs", import.meta.url).href;
const dom = new JSDOM("", { url: "http://localhost:3000", pretendToBeVisual: true });
const preserved = new Set([
  "global",
  "globalThis",
  "setTimeout",
  "setInterval",
  "clearTimeout",
  "clearInterval",
  "window",
  "self",
  "top",
  "parent",
  "performance",
  "fetch",
  "Request",
  "Response",
  "Headers",
  "AbortController",
  "AbortSignal",
  "URL",
  "URLSearchParams",
  "FormData",
  "EventTarget",
  "queueMicrotask",
  "structuredClone",
  "atob",
  "btoa",
]);
for (const key of Reflect.ownKeys(dom.window)) {
  if (typeof key !== "string" || preserved.has(key) || key.startsWith("_")) continue;
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, key);
  if (descriptor && !descriptor.configurable) continue;
  const value = dom.window[key];
  if (typeof value !== "undefined")
    Object.defineProperty(globalThis, key, {
      value: typeof value === "function" && /^[a-z]/.test(key) ? value.bind(dom.window) : value,
      writable: true,
      configurable: true,
    });
}
Object.assign(globalThis, {
  ...api,
  window: dom.window,
  self: dom.window,
  top: dom.window,
  parent: dom.window,
});

const mocks = new Map();
const ids = new Map();
const mockSymbol = Symbol.for("asf.s1.testModules");
globalThis[mockSymbol] = ids;
let epoch = 0;

function sourceUrl(specifier, parent) {
  if (!specifier.startsWith(".") || !parent?.startsWith("file:")) return null;
  const requested = new URL(specifier, parent);
  if (!requested.href.startsWith(root)) return null;
  const path = fileURLToPath(requested);
  for (const candidate of [
    path,
    ...[".ts", ".tsx", ".js", ".css", ".json"].map((suffix) => path + suffix),
    resolvePath(path, "index.ts"),
    resolvePath(path, "index.tsx"),
  ]) {
    if (existsSync(candidate) && statSync(candidate).isFile()) return pathToFileURL(candidate);
  }
  return null;
}

api.vi.resetModules = () => {
  epoch++;
};
api.vi.mock = async (parent, specifier, create) => {
  const location = sourceUrl(specifier, parent);
  const key = location?.href ?? packageKey(specifier);
  if (!key || typeof create !== "function") throw new Error("Unsupported S1 mock declaration");
  const original = () => import(location ? location.href + "?s1Actual=" + epoch : specifier);
  const object = await create(original);
  const unconfigured = location
    ? declaredExports(location).filter((name) => !Object.hasOwn(object, name))
    : [];
  const id = "s1mock:" + ids.size;
  for (const name of [...Object.keys(object), ...unconfigured]) {
    if (!/^[\w$]+$/.test(name) || /^\d/.test(name)) throw new Error("Unsupported S1 mock export");
  }
  ids.set(id, { object, unconfigured });
  mocks.set(key, id);
};

function packageKey(specifier) {
  return /^(?:@[\w.-]+\/)?[\w.-]+(?:\/[\w.-]+)*$/.test(specifier) ? "package:" + specifier : null;
}

function declaredExports(url) {
  const path = fileURLToPath(url);
  const ast = ts.createSourceFile(path, readFileSync(path, "utf8"), ts.ScriptTarget.Latest, true);
  const names = new Set();
  for (const statement of ast.statements) {
    if (ts.isExportAssignment(statement) && !statement.isExportEquals) {
      names.add("default");
    } else if (
      ts.isExportDeclaration(statement) &&
      !statement.isTypeOnly &&
      statement.exportClause &&
      ts.isNamedExports(statement.exportClause)
    ) {
      for (const item of statement.exportClause.elements)
        if (!item.isTypeOnly) names.add(item.name.text);
    } else if (statement.modifiers?.some((item) => item.kind === ts.SyntaxKind.ExportKeyword)) {
      if (statement.modifiers.some((item) => item.kind === ts.SyntaxKind.DefaultKeyword)) {
        names.add("default");
      } else if (
        ts.isFunctionDeclaration(statement) ||
        ts.isClassDeclaration(statement) ||
        ts.isEnumDeclaration(statement)
      ) {
        if (statement.name) names.add(statement.name.text);
      } else if (ts.isVariableStatement(statement)) {
        for (const item of statement.declarationList.declarations)
          if (ts.isIdentifier(item.name)) names.add(item.name.text);
      }
    }
  }
  return [...names];
}

function rewriteTest(source, filename) {
  // Only test entry modules are transformed. Test functions and assertions are
  // unchanged. Lift module setup, then import consumers of those mocks.
  const ast = ts.createSourceFile(
    filename,
    source,
    ts.ScriptTarget.Latest,
    true,
    extname(filename) === ".tsx" ? ts.ScriptKind.TSX : ts.ScriptKind.TS
  );
  const incoming = [];
  const hoisted = [];
  const mocks = [];
  const rest = [];
  for (const statement of ast.statements) {
    const original = statement.getFullText(ast);
    if (ts.isImportDeclaration(statement)) {
      const { importClause, moduleSpecifier } = statement;
      const target = moduleSpecifier.text;
      if (!target.startsWith(".")) {
        incoming.push(original);
      } else if (importClause && !importClause.isTypeOnly) {
        const from = `await import(${JSON.stringify(target)})`;
        const { name, namedBindings } = importClause;
        if (name) incoming.push({ import: `const { default: ${name.text} } = ${from};` });
        if (namedBindings && ts.isNamespaceImport(namedBindings)) {
          incoming.push({ import: `const ${namedBindings.name.text} = ${from};` });
        } else if (namedBindings) {
          const names = namedBindings.elements
            .filter((item) => !item.isTypeOnly)
            .map((item) =>
              item.propertyName ? `${item.propertyName.text}: ${item.name.text}` : item.name.text
            );
          if (names.length) incoming.push({ import: `const { ${names.join(", ")} } = ${from};` });
        }
      } else if (!importClause) {
        incoming.push({ import: `await import(${JSON.stringify(target)});` });
      }
    } else if (
      ts.isVariableStatement(statement) &&
      statement.declarationList.declarations.some((item) =>
        item.initializer?.getText(ast).startsWith("vi.hoisted(")
      )
    ) {
      hoisted.push(original);
    } else if (
      ts.isExpressionStatement(statement) &&
      ts.isCallExpression(statement.expression) &&
      statement.expression.expression.getText(ast) === "vi.mock"
    ) {
      mocks.push(
        `await vi.mock(import.meta.url, ${statement.expression.arguments.map((arg) => arg.getText(ast)).join(", ")});`
      );
    } else {
      rest.push(original);
    }
  }
  if (!mocks.length && !hoisted.length) return source;
  return [
    ...incoming.filter((item) => typeof item === "string"),
    ...hoisted,
    ...mocks,
    ...incoming.filter((item) => typeof item === "object").map((item) => item.import),
    ...rest,
  ].join("\n");
}

registerHooks({
  resolve(specifier, context, next) {
    if (specifier === "vitest") return { url: apiUrl, shortCircuit: true };
    if (specifier === "@testing-library/jest-dom/vitest")
      return { url: "data:text/javascript,export{}", shortCircuit: true };
    const externalMock = context.parentURL?.startsWith(root)
      ? mocks.get(packageKey(specifier))
      : undefined;
    if (externalMock) return { url: externalMock, shortCircuit: true };
    const url = sourceUrl(specifier, context.parentURL);
    if (!url) return next(specifier, context);
    const mock = mocks.get(url.href);
    if (mock) return { url: mock, shortCircuit: true };
    url.searchParams.set("s1", String(epoch));
    return { url: url.href, shortCircuit: true };
  },
  load(url, context, next) {
    if (ids.has(url)) {
      const { object, unconfigured } = ids.get(url);
      const lines = [
        `const { object } = globalThis[Symbol.for("asf.s1.testModules")].get(${JSON.stringify(url)});`,
      ];
      for (const [index, key] of Object.keys(object).entries()) {
        lines.push(
          `const slot${index} = object[${JSON.stringify(key)}]; export { slot${index} as ${key} };`
        );
      }
      for (const [index, name] of unconfigured.entries()) {
        const message = JSON.stringify("Unconfigured original mock export used: " + name);
        lines.push(`const absent${index} = new Proxy(() => { throw new Error(${message}); },
          { get() { throw new Error(${message}); } }); export { absent${index} as ${name} };`);
      }
      return { format: "module", source: lines.join("\n"), shortCircuit: true };
    }
    if (url.startsWith(installed) && url.endsWith(".css")) {
      return { format: "module", source: "export default {};", shortCircuit: true };
    }
    if (!url.startsWith(root)) return next(url, context);
    const path = fileURLToPath(url);
    const suffix = extname(path);
    if (suffix === ".css")
      return { format: "module", source: "export default {};", shortCircuit: true };
    if (suffix !== ".ts" && suffix !== ".tsx") return next(url, context);
    let source = readFileSync(path, "utf8");
    if (/\.test\.tsx?$/.test(path)) source = rewriteTest(source, path);
    const { code } = transformSync(source, {
      loader: suffix.slice(1),
      jsx: "automatic",
      format: "esm",
      sourcefile: path,
      sourcemap: "inline",
      target: "node24",
    });
    return { format: "module", source: code, shortCircuit: true };
  },
});
