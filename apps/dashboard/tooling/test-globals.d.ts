export {};

declare global {
  const describe: typeof import("./test-api").describe;
  const it: typeof import("./test-api").it;
  const test: typeof import("./test-api").it;
  const expect: typeof import("./test-api").expect;
  const beforeAll: typeof import("./test-api").beforeAll;
  const afterAll: typeof import("./test-api").afterAll;
  const beforeEach: typeof import("./test-api").beforeEach;
  const afterEach: typeof import("./test-api").afterEach;
  const vi: typeof import("./test-api").vi;
}
