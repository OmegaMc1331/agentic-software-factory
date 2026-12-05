import { setTimeout as delay } from "node:timers/promises";
import { Buffer } from "node:buffer";
import {
  after,
  afterEach,
  before,
  beforeEach,
  describe as nodeDescribe,
  it as nodeIt,
} from "node:test";
import { formatWithOptions, inspect } from "node:util";
import { relative } from "node:path";
import FakeTimers from "@sinonjs/fake-timers";
import {
  ASYMMETRIC_MATCHERS_OBJECT,
  ChaiStyleAssertions,
  GLOBAL_EXPECT,
  JestAsymmetricMatchers,
  JestChaiExpect,
  JestExtend,
  chai,
  customMatchers,
  setState,
} from "@vitest/expect";
import * as spy from "@vitest/spy";
import * as domMatchers from "@testing-library/jest-dom/matchers";

for (const plugin of [JestExtend, JestChaiExpect, ChaiStyleAssertions, JestAsymmetricMatchers]) {
  chai.use(plugin);
}
const expect = Object.assign(
  (value, message) => chai.expect(value, message),
  chai.expect,
  globalThis[ASYMMETRIC_MATCHERS_OBJECT]
);
setState({ assertionCalls: 0 }, expect);
globalThis[GLOBAL_EXPECT] = expect;
expect.extend = (items) => chai.expect.extend(expect, items);
expect.extend(customMatchers);
expect.extend(domMatchers);

const suites = [];
function describe(name, register) {
  return nodeDescribe(name, () => {
    suites.push(name);
    try {
      return register();
    } finally {
      suites.pop();
    }
  });
}

function it(name, callback) {
  const ancestors = suites.slice();
  return nodeIt(name, { timeout: 5000 }, async () => {
    await callback();
    if (process.env.ASF_S1_TEST_IDENTITIES === "1") {
      const file = relative(process.cwd(), process.argv[1]).replaceAll("\\", "/");
      const record = Buffer.from(JSON.stringify({ file, ancestors, title: name }), "utf8");
      console.log("ASF_S1_CASE " + record.toString("base64url"));
    }
  });
}

it.each = (rows) => (name, callback) => {
  const allRowsAreArrays = rows.every(Array.isArray);
  for (const [index, row] of rows.entries()) {
    const args = Array.isArray(row) ? row : [row];
    let item = 0;
    const title = name.replace(/%[#$%sdijoOf]|\$[\w.]+/g, (token) => {
      if (token === "%#") return String(index);
      if (token === "%$") return String(index + 1);
      if (token === "%%") return "%";
      if (token.startsWith("$")) {
        let value = row;
        for (const key of token.slice(1).split(".")) {
          if (value == null || !Object.hasOwn(value, key)) return token;
          value = value[key];
        }
        return inspect(value, { depth: 0 });
      }
      return formatWithOptions({ depth: 0 }, token, args[item++]);
    });
    it(title, () => callback(...(allRowsAreArrays ? row : [row])));
  }
};

const stubs = new Map();
let clock;
const vi = {
  ...spy,
  mocked: (value) => value,
  hoisted: (factory) => factory(),
  stubGlobal(key, value) {
    if (!stubs.has(key))
      stubs.set(key, [
        Object.getOwnPropertyDescriptor(globalThis, key),
        Object.getOwnPropertyDescriptor(globalThis.window, key),
      ]);
    Object.defineProperty(globalThis, key, {
      value,
      writable: true,
      enumerable: true,
      configurable: true,
    });
    const windowMember = Object.getOwnPropertyDescriptor(globalThis.window, key);
    if (!windowMember || windowMember.configurable) {
      Object.defineProperty(globalThis.window, key, {
        value,
        writable: true,
        enumerable: true,
        configurable: true,
      });
    }
  },
  unstubAllGlobals() {
    for (const [key, descriptors] of stubs) {
      for (const [index, target] of [globalThis, globalThis.window].entries()) {
        const descriptor = descriptors[index];
        if (descriptor) Object.defineProperty(target, key, descriptor);
        else Reflect.deleteProperty(target, key);
      }
    }
    stubs.clear();
  },
  useFakeTimers(options) {
    if (!clock)
      clock = FakeTimers.install({
        // React's async act must retain the native immediate used to flush work.
        toFake: ["Date", "setTimeout", "clearTimeout", "setInterval", "clearInterval"],
        ...options,
      });
    return vi;
  },
  useRealTimers() {
    clock?.uninstall();
    clock = undefined;
    return vi;
  },
  getTimerCount: () => clock.countTimers(),
  advanceTimersByTimeAsync: (milliseconds) => clock.tickAsync(milliseconds),
  setSystemTime: (value) => clock.setSystemTime(value),
  async waitFor(assertion, options = {}) {
    const timeout = typeof options === "number" ? options : (options.timeout ?? 1000);
    const interval = typeof options === "number" ? 50 : (options.interval ?? 50);
    for (let elapsed = 0; ; elapsed += interval) {
      try {
        return await assertion();
      } catch (error) {
        if (elapsed >= timeout) throw error;
        if (clock) await clock.tickAsync(interval);
        else await delay(interval);
      }
    }
  },
};

const beforeAll = before;
const afterAll = after;
export { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi };
