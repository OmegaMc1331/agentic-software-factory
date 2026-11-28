import assert from "node:assert/strict";
import http from "node:http";
import { once } from "node:events";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import test from "node:test";
import { browserFailure, launchFactory, requireHttpOk } from "./browser-diagnostics.mjs";

test("PRIV-07 authenticated error projects status alone", async () => {
  const payload = "synthetic-private-response-body";
  const credential = "synthetic-test-credential-only";
  const server = http.createServer((request, response) => {
    response.writeHead(request.headers.authorization === credential ? 409 : 401);
    response.end(payload);
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const raw = await fetch(`http://127.0.0.1:${server.address().port}/synthetic`, {
      headers: { authorization: credential },
    });
    const response = {
      ok: () => raw.ok,
      status: () => raw.status,
      text: () => assert.fail("Body access is forbidden on this failure path"),
    };
    let output;
    try {
      requireHttpOk(response);
      assert.fail("Non-success response must fail");
    } catch (error) {
      output = browserFailure(error);
    }
    assert.equal(raw.bodyUsed, false);
    assert.deepEqual(output, { code: "HTTP_STATUS", expected: "2xx", actual: 409 });
    const json = JSON.stringify(output);
    assert.ok(!json.includes(payload) && !json.includes(credential));
    assert.deepEqual(browserFailure(new Error(payload)), { code: "BROWSER_EXECUTION" });
  } finally {
    server.close();
    await once(server, "close");
  }
});

test("keyboard failure emits bounded enum fields without private browser details", () => {
  const synthetic = "synthetic-private-focus-description";
  const state = { checkpoint: "root_ready", role: "search", action: "quick_open",
    focusReached: false, tabCount: 7 };
  const error = new Error(synthetic);
  const projected = browserFailure(error, { ...state, focusLabel: synthetic });
  assert.deepEqual(projected, { code: "BROWSER_EXECUTION", keyboard: state });
  assert.ok(!JSON.stringify(projected).includes(synthetic));
  for (const unchecked of [
    { checkpoint: synthetic }, { action: synthetic }, { role: synthetic },
    { focusReached: synthetic }, { tabCount: Infinity }, { tabCount: 181 },
  ]) {
    assert.deepEqual(browserFailure(error, { ...state, ...unchecked }), { code: "BROWSER_EXECUTION" });
  }
});

test("browser target loss projects only an observed lifecycle state", () => {
  const synthetic = "synthetic-private-connection-description";
  assert.deepEqual(browserFailure(new Error(synthetic), undefined, "page_crashed"),
    { code: "BROWSER_TARGET_LOST", lifecycle: "page_crashed" });
  assert.deepEqual(browserFailure(new Error(synthetic), undefined, synthetic),
    { code: "BROWSER_EXECUTION" });
});

test("staged launch verifies and uses the pinned executable descriptor", { skip: process.platform !== "linux" }, async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "asf-binary-proof-"));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const binary = path.join(root, "factory");
  const data = await fs.readFile("/bin/true");
  async function stage() {
    await fs.writeFile(binary, data, { flag: "wx", mode: 0o500 });
    const info = await fs.stat(binary, { bigint: true });
    return JSON.stringify({ sha256: createHash("sha256").update(data).digest("hex"),
      bytes: data.length, dev: info.dev.toString(), ino: info.ino.toString() });
  }
  const proof = await stage();
  const job = await launchFactory(binary, proof, (command, fds) => {
    assert.equal(command, "/proc/self/fd/3");
    assert.equal(fds.length, 1);
    return spawnSync(command, [], { stdio: ["ignore", "pipe", "pipe", ...fds] });
  });
  assert.equal(job.status, 0);
  const reject = identity => assert.rejects(
    launchFactory(binary, identity, () => assert.fail("Unverified binary reached launch")),
    error => browserFailure(error).code === "STAGED_BINARY_REJECTED",
  );
  await fs.link(binary, path.join(root, "alias"));
  await reject(proof);
  await fs.unlink(path.join(root, "alias"));
  await fs.chmod(binary, 0o700);
  await fs.writeFile(binary, Buffer.alloc(data.length));
  await fs.chmod(binary, 0o500);
  await reject(proof);
  await fs.rename(binary, path.join(root, "old"));
  await stage();
  await reject(proof);
  await fs.unlink(binary);
  await fs.symlink("/bin/true", binary);
  await reject(proof);
});
