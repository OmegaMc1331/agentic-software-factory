import assert from "node:assert/strict";
import { fork } from "node:child_process";
import { once } from "node:events";
import {
  copyFile,
  mkdir,
  mkdtemp,
  realpath,
  rename,
  rm,
  symlink,
  unlink,
  writeFile,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const app = fileURLToPath(new URL("../", import.meta.url));
const reference = process.argv[2] ? resolve(process.argv[2]) : null;
const parent = await realpath(tmpdir());
const fixture = await mkdtemp(join(parent, "asf-refresh-"));
assert.equal(dirname(await realpath(fixture)).toLowerCase(), parent.toLowerCase());
const port = reference ? 5195 : 5173;
const origin = `http://127.0.0.1:${port}`;
const asset = join(fixture, "src/Counter.tsx");
const results = { mode: reference ? "R21 Vite" : "S1.1 development", checks: [] };
let child;
let browser;
let exited;
let linked = false;
let serverOutput = "";

const component = (caption) => `import {useState} from "react"
export default function Counter() {
  const [count, setCount] = useState(0)
  return <section><h1>${caption}</h1>
    <button onClick={() => setCount(count + 1)}>Count {count}</button></section>
}
`;

const entry = (generation) => `import {createRoot} from "react-dom/client"
import Counter from "./Counter"
import "./fixture.css"
document.body.dataset.generation = "${generation}"
createRoot(document.getElementById("root")!).render(<Counter />)
`;

async function replaceFixture(path, content) {
  const pending = path + ".next";
  await writeFile(pending, content, { flag: "wx" });
  await rename(pending, path);
}

try {
  await mkdir(join(fixture, "src"));
  await mkdir(join(fixture, "public"));
  await mkdir(join(fixture, "tooling"));
  await symlink(
    join(reference ?? app, "node_modules"),
    join(fixture, "node_modules"),
    process.platform === "win32" ? "junction" : "dir"
  );
  linked = true;
  for (const name of ["frontend.mjs", "development.mjs", "refresh-client.mjs"]) {
    await copyFile(join(app, "tooling", name), join(fixture, "tooling", name));
  }
  if (reference) await copyFile(join(reference, "vite.config.ts"), join(fixture, "vite.config.ts"));
  await writeFile(join(fixture, "package.json"), '{"type":"module","private":true}');
  for (const page of ["index", "projects", "workspace", "v2"]) {
    await writeFile(
      join(fixture, page + ".html"),
      "<!doctype html><html><head><title>ASF refresh fixture</title></head><body>" +
        '<div id="root"></div><script type="module" src="/src/entry.tsx"></script></body></html>'
    );
  }
  await writeFile(asset, component("Before edit"));
  await writeFile(join(fixture, "src/entry.tsx"), entry("one"));
  await writeFile(join(fixture, "src/fixture.css"), "h1 {color: rgb(20, 40, 60)}\n");
  child = fork(
    reference
      ? join(fixture, "node_modules/vite/bin/vite.js")
      : join(fixture, "tooling/frontend.mjs"),
    reference ? ["--host", "127.0.0.1", "--port", String(port), "--strictPort"] : ["dev"],
    { cwd: fixture, windowsHide: true, stdio: ["ignore", "pipe", "pipe", "ipc"] }
  );
  exited = once(child, "exit");
  for (const stream of [child.stdout, child.stderr]) {
    stream.on("data", (chunk) => {
      serverOutput = (serverOutput + chunk).slice(-6000);
    });
  }
  for (let attempt = 0; ; attempt++) {
    const response = await fetch(origin, { signal: AbortSignal.timeout(1000) }).catch(() => null);
    if (response?.ok && (await response.text()).includes("ASF refresh fixture")) break;
    if (attempt === 99 || child.exitCode !== null)
      throw new Error("Owned development server was not ready");
    await delay(120);
  }
  browser = await chromium.launch({ channel: "msedge", headless: true });
  results.browser = browser.version();
  const page = await browser.newPage();
  await page.route("**/*", (route) =>
    new URL(route.request().url()).origin === origin ? route.continue() : route.abort()
  );
  await page.goto(origin);
  const heading = page.getByRole("heading");
  await heading.waitFor({ timeout: 8000 });
  assert.equal(await heading.innerText(), "Before edit");
  const counter = page.getByRole("button");
  await counter.click();
  await counter.click();
  let navigations = 0;
  page.on("framenavigated", (frame) => {
    if (frame === page.mainFrame()) navigations++;
  });
  await page.evaluate(() => {
    globalThis.asfRefreshProof = "same-document";
  });
  const checkState = async (label) => {
    assert.equal(await counter.innerText(), "Count 2");
    assert.equal(await page.evaluate(() => globalThis.asfRefreshProof), "same-document");
    assert.equal(navigations, 0);
    results.checks.push({ label, counter: 2, sameDocument: true });
  };
  await replaceFixture(asset, component("After edit"));
  await page.getByRole("heading", { name: "After edit" }).waitFor({ timeout: 10000 });
  await checkState("compatible component edit");

  await replaceFixture(join(fixture, "src/fixture.css"), "h1 {color: rgb(55, 66, 77)}\n");
  await page.waitForFunction(
    () => getComputedStyle(document.querySelector("h1")).color === "rgb(55, 66, 77)",
    null,
    { timeout: 10000 }
  );
  await checkState("CSS module edit");

  const overlay = page.locator(reference ? "vite-error-overlay" : "[data-asf-dev-error]");
  await replaceFixture(asset, "export default function Counter() { return <section");
  await overlay.waitFor({ state: "attached", timeout: 10000 });
  await checkState("temporary compile failure leaves prior component intact");
  await replaceFixture(asset, component("Repaired edit"));
  await page.getByRole("heading", { name: "Repaired edit" }).waitFor({ timeout: 10000 });
  await overlay.waitFor({ state: "detached", timeout: 10000 });
  await checkState("recovery from temporary compile failure");

  await replaceFixture(join(fixture, "src/entry.tsx"), entry("two"));
  await page.waitForFunction(() => document.body.dataset.generation === "two", null, {
    timeout: 10000,
  });
  assert.equal(await counter.innerText(), "Count 0");
  assert.equal(await page.evaluate(() => globalThis.asfRefreshProof), undefined);
  assert.equal(navigations, 1);
  results.checks.push({ label: "unaccepted entry edit", counter: 0, sameDocument: false });
} catch (error) {
  console.error(serverOutput);
  throw error;
} finally {
  await browser?.close();
  if (child) {
    if (child.exitCode === null && child.signalCode === null) {
      if (reference) child.kill();
      else if (child.connected) child.send("shutdown");
      const observed = await Promise.race([exited, delay(5500, null, { ref: false })]);
      if (!observed) child.kill();
    }
    await exited;
    results.ownedServerExited = true;
  }
  if (linked) await unlink(join(fixture, "node_modules"));
  await rm(fixture, { recursive: true });
  console.log(JSON.stringify(results));
}
