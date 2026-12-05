import type { Assertion, ExpectStatic } from "@vitest/expect";
import * as spy from "@vitest/spy";
import type { TestingLibraryMatchers } from "@testing-library/jest-dom/matchers";

type TestResult = unknown;
type TestBody = () => TestResult;
type EachArguments<T> = [T] extends [readonly unknown[]] ? [...T] : [T];
type Test = {
  (title: string, callback: TestBody): unknown;
  each<T>(
    rows: readonly T[]
  ): (title: string, callback: (...args: EachArguments<T>) => TestResult) => void;
};

type BrowserAssertion<T> = Omit<Assertion<T>, "not"> &
  TestingLibraryMatchers<unknown, T> & {
    readonly not: BrowserAssertion<T>;
  };
type BrowserExpect = Omit<ExpectStatic, never> & {
  <T>(value: T, message?: string): BrowserAssertion<T>;
};

export declare const it: Test;
export declare const describe: (title: string, callback: () => void) => unknown;
export declare const beforeAll: (callback: TestBody) => void;
export declare const afterAll: typeof beforeAll;
export declare const beforeEach: typeof beforeAll;
export declare const afterEach: typeof beforeAll;
export declare const expect: BrowserExpect;
export declare const vi: typeof spy & {
  mocked<T>(value: T): spy.MaybeMocked<T>;
  hoisted<T>(factory: () => T): T;
  mock(name: string, factory: (original: <T>() => Promise<T>) => object | Promise<object>): void;
  resetModules(): void;
  stubGlobal(key: string, value: unknown): void;
  unstubAllGlobals(): void;
  useFakeTimers(options?: { toFake?: string[] }): typeof vi;
  useRealTimers(): typeof vi;
  getTimerCount(): number;
  advanceTimersByTimeAsync(milliseconds: number): Promise<number>;
  setSystemTime(value: Date | number): void;
  waitFor<T>(
    callback: () => T,
    options?: { timeout?: number; interval?: number } | number
  ): Promise<T>;
};
