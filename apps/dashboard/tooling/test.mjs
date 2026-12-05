import { spawnSync } from "node:child_process";
import { readdirSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const app = fileURLToPath(new URL("../", import.meta.url));
const source = join(app, "src");
const args = process.argv.slice(2);
const requestedWorkers = args[0]?.match(/^--maxWorkers=([1-8])$/);
if (args.length > 1 || (args.length === 1 && !requestedWorkers)) {
  throw new Error("Expected an optional --maxWorkers value from 1 through 8");
}
const workers = requestedWorkers?.[1] ?? (process.env.ASF_TEST_WORKERS || "2");
if (!/^[1-8]$/.test(workers)) throw new Error("ASF_TEST_WORKERS must be between 1 and 8");
const files = readdirSync(source, { recursive: true, withFileTypes: true })
  .filter((entry) => entry.isFile() && /\.test\.tsx?$/.test(entry.name))
  .map((entry) => relative(app, join(entry.parentPath, entry.name)))
  .sort();
if (!files.length) throw new Error("No dashboard tests were selected");
const result = spawnSync(
  process.execPath,
  [
    "--import",
    "./tooling/test-environment.mjs",
    "--test",
    `--test-concurrency=${workers}`,
    "--test-force-exit",
    "--test-reporter=tap",
    ...files,
  ],
  { cwd: app, stdio: "inherit", timeout: 180_000 }
);
if (result.error) throw result.error;
process.exitCode = result.status ?? 1;
