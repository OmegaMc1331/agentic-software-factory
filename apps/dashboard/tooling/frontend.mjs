import { createServer, request } from "node:http";
import { createConnection } from "node:net";
import {
  lstat,
  mkdir,
  mkdtemp,
  readFile,
  readdir,
  realpath,
  rm,
  writeFile,
} from "node:fs/promises";
import { extname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const app = fileURLToPath(new URL("../", import.meta.url));
const [mode, scope = "dashboard"] = process.argv.slice(2);
const pilot = scope === "v2";
const pages = pilot ? ["v2"] : ["index", "projects", "workspace"];
const templates = new Map(
  await Promise.all(
    pages.map(async (page) => [page, await readFile(join(app, page + ".html"), "utf8")])
  )
);
const sourceScript = /<script type="module" src="\/(src\/[A-Za-z0-9/._-]+)"><\/script>/;
const entryPoints = Object.fromEntries(
  [...templates].map(([page, html]) => [page, html.match(sourceScript)[1]])
);
const out = pilot ? resolve(app, "../../.factory/v2/p02/dist") : resolve(app, "dist");
const serving = mode === "dev" || mode === "preview";
const port = pilot ? 5182 : scope === "workspace" ? 5183 : mode === "preview" ? 4173 : 5173;
const pilotHeaders = {
  "Content-Security-Policy":
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
  "X-Content-Type-Options": "nosniff",
};

async function copyPublic(from, to) {
  for (const entry of await readdir(from, { withFileTypes: true })) {
    const source = join(from, entry.name);
    const destination = join(to, entry.name);
    if (entry.isDirectory()) {
      await mkdir(destination, { recursive: true });
      await copyPublic(source, destination);
    } else if (entry.isFile()) {
      await writeFile(destination, await readFile(source), { flag: "wx" });
    } else {
      throw new Error("The frontend public tree must contain only regular files and directories");
    }
  }
}

function options(root) {
  return {
    absWorkingDir: app,
    entryPoints,
    outdir: root,
    entryNames: "assets/[name]-[hash]",
    chunkNames: "assets/[name]-[hash]",
    assetNames: "assets/[name]-[hash]",
    bundle: true,
    format: "esm",
    splitting: true,
    jsx: "automatic",
    target: ["chrome111", "edge111", "firefox114", "safari16.4"],
    minify: true,
    sourcemap: false,
    metafile: true,
    loader: { ".woff": "file", ".woff2": "file", ".png": "file", ".svg": "file" },
    define: { "process.env.NODE_ENV": JSON.stringify("production") },
    plugins: [
      {
        name: "html-entrypoints",
        setup(builder) {
          builder.onEnd(async (result) => {
            if (result.errors.length) return;
            const assetUrl = (file) =>
              "/" + relative(root, resolve(app, file)).split(sep).join("/");
            for (const [page, entry] of Object.entries(entryPoints)) {
              const matched = Object.entries(result.metafile.outputs).find(
                ([, info]) => info.entryPoint === entry
              );
              if (!matched) throw new Error("No bundled entrypoint for " + page);
              const [file, info] = matched;
              const css = info.cssBundle
                ? `<link rel="stylesheet" href="${assetUrl(info.cssBundle)}" />`
                : "";
              const html = templates
                .get(page)
                .replace(sourceScript, `<script type="module" src="${assetUrl(file)}"></script>`)
                .replace("</head>", css + "</head>");
              await writeFile(join(root, page + ".html"), html);
            }
          });
        },
      },
    ],
  };
}

async function checkedOutput(root) {
  const parent = resolve(root, "..");
  await mkdir(parent, { recursive: true });
  if ((await realpath(parent)).toLowerCase() !== parent.toLowerCase()) {
    throw new Error("Frontend output parent must be canonical");
  }
  const state = await lstat(root).catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  if (
    state &&
    (!state.isDirectory() ||
      state.isSymbolicLink() ||
      (await realpath(root)).toLowerCase() !== root.toLowerCase())
  ) {
    throw new Error("Frontend output must be an owned directory");
  }
}

const mime = new Map([
  [".css", "text/css"],
  [".html", "text/html; charset=utf-8"],
  [".js", "text/javascript"],
  [".json", "application/json"],
  [".mjs", "text/javascript"],
  [".png", "image/png"],
  [".svg", "image/svg+xml"],
  [".txt", "text/plain"],
  [".woff", "font/woff"],
  [".woff2", "font/woff2"],
]);

const apiRoute = (url) => !pilot && /^\/api(?:[/?]|$)/.test(url);

function registerApiUpgrade(server) {
  server.on("upgrade", (incoming, client, head) => {
    if (!apiRoute(incoming.url)) return client.destroy();
    const backend = createConnection({ host: "127.0.0.1", port: 4321 }, () => {
      backend.write(`${incoming.method} ${incoming.url} HTTP/1.1\r\n`);
      for (const [key, value] of Object.entries(incoming.headers)) {
        backend.write(`${key}: ${key === "host" ? "127.0.0.1:4321" : value}\r\n`);
      }
      backend.write("\r\n");
      backend.write(head);
      client.pipe(backend).pipe(client);
    });
    backend.on("error", () => client.destroy());
    client.on("error", () => backend.destroy());
  });
}

function forward(req, res, upstream) {
  const proxy = request(
    {
      host: "127.0.0.1",
      port: upstream,
      path: req.url,
      method: req.method,
      headers: { ...req.headers, host: `127.0.0.1:${upstream}` },
    },
    (reply) => {
      res.writeHead(reply.statusCode, reply.headers);
      reply.pipe(res);
    }
  );
  proxy.on("error", () => res.writeHead(502).end());
  req.pipe(proxy);
}

async function serveFile(req, res, root, raw, headers) {
  try {
    const path = resolve(root, "." + raw);
    if (
      !path.startsWith(root + sep) ||
      (await realpath(path)).toLowerCase() !== path.toLowerCase() ||
      !(await lstat(path)).isFile()
    )
      return res.writeHead(404).end();
    const data = req.method === "HEAD" ? undefined : await readFile(path);
    res.writeHead(200, {
      "Content-Type": mime.get(extname(path)) ?? "application/octet-stream",
      ...headers,
    });
    res.end(data);
  } catch {
    res.writeHead(404).end();
  }
}

if (mode === "build") {
  await checkedOutput(out);
  await rm(out, { recursive: true, force: true });
  await mkdir(out);
  await copyPublic(join(app, "public"), out);
  const result = await build(options(out));
  if (process.env.ASF_S1_BUILD_META) {
    await writeFile(process.env.ASF_S1_BUILD_META, JSON.stringify(result.metafile, null, 2));
  }
} else if (serving) {
  let development;
  let temp;
  if (mode === "dev") {
    temp = await mkdtemp(join(app, ".s1-dev-"));
    try {
      await copyPublic(join(app, "public"), temp);
      const { watchDashboard } = await import("./development.mjs");
      development = await watchDashboard(app, temp, entryPoints);
    } catch (error) {
      await rm(temp, { recursive: true });
      throw error;
    }
  } else {
    await checkedOutput(out);
    await readFile(join(out, pages[0] + ".html"));
  }
  const responseHeaders = {
    ...(pilot ? pilotHeaders : {}),
    ...(development ? { "Cache-Control": "no-cache" } : {}),
  };
  const server = createServer((req, res) => {
    if (apiRoute(req.url)) {
      forward(req, res, 4321);
      return;
    }
    if (req.url === "/" && development && (pilot || scope === "workspace")) {
      res.writeHead(302, { Location: pilot ? "/v2.html" : "/workspace.html" }).end();
      return;
    }
    let path;
    try {
      path = decodeURIComponent(new URL(req.url, "http://127.0.0.1").pathname);
    } catch {
      return res.writeHead(400).end();
    }
    if (development && path === "/__hmr" && req.method === "GET") {
      return development.watchEvents(res);
    }
    if (path === "/") path = pilot ? "/v2.html" : "/index.html";
    const page = path.slice(1, -5);
    if (development && path.endsWith(".html") && templates.has(page)) {
      const assets = development.entryAssets(page);
      if (!assets) return res.writeHead(503, { "Retry-After": "1" }).end();
      const head = assets
        .filter((name) => name.endsWith(".css"))
        .map((name) => `<link rel="stylesheet" href="/${name}">`)
        .join("");
      const scripts = assets
        .filter((name) => name.endsWith(".js"))
        .map((name) => `<script defer src="/${name}"></script>`)
        .join("");
      const html = templates
        .get(page)
        .replace(sourceScript, scripts)
        .replace("</head>", head + "</head>");
      res.writeHead(200, { "Content-Type": mime.get(".html"), ...responseHeaders });
      return res.end(req.method === "HEAD" ? undefined : html);
    }
    void serveFile(req, res, temp ?? out, path, responseHeaders);
  });
  registerApiUpgrade(server);
  const shutdown = async () => {
    server.close();
    server.closeAllConnections();
    await development?.close();
    if (temp) await rm(temp, { recursive: true });
    process.disconnect?.();
  };
  try {
    await new Promise((ready, failed) => {
      server.once("error", failed);
      server.listen(port, "127.0.0.1", ready);
    });
  } catch (error) {
    await shutdown();
    throw error;
  }
  console.log(`Listening on http://127.0.0.1:${port}/`);
  process.once("SIGINT", shutdown);
  process.once("SIGTERM", shutdown);
  if (process.send) {
    process.on("message", (operation) => {
      if (operation === "shutdown") void shutdown();
    });
  }
} else {
  throw new Error("Expected build, dev, or preview");
}
