import babelParser from "@babel/eslint-parser";
import js from "@eslint/js";
import hooks from "eslint-plugin-react-hooks";
import refresh from "eslint-plugin-react-refresh";
import { runtimeValuesUsedOnlyAsTypes } from "./tooling/lint-rules.mjs";

// R21's TypeScript preset delegates these checks to TypeScript or its lint
// extensions. Its other core ESLint rules retain their original options.
const compilerChecks = [
  "constructor-super",
  "getter-return",
  "no-array-constructor",
  "no-class-assign",
  "no-const-assign",
  "no-dupe-args",
  "no-dupe-class-members",
  "no-dupe-keys",
  "no-func-assign",
  "no-import-assign",
  "no-new-native-nonconstructor",
  "no-new-symbol",
  "no-obj-calls",
  "no-redeclare",
  "no-setter-return",
  "no-this-before-super",
  "no-undef",
  "no-unreachable",
  "no-unsafe-negation",
  "no-unused-expressions",
  "no-unused-vars",
  "no-with",
];

const typeScriptOptions = (jsx) => ({
  parser: babelParser,
  parserOptions: {
    requireConfigFile: false,
    babelOptions: {
      babelrc: false,
      configFile: false,
      parserOpts: { plugins: jsx ? ["typescript", "jsx"] : ["typescript"] },
    },
  },
});

export default [
  { ignores: ["dist", "coverage", ".s1-dev-*"] },
  { ...js.configs.recommended, files: ["**/*.js", "**/*.mjs"] },
  {
    files: ["**/*.mjs"],
    languageOptions: {
      globals: { console: "readonly", process: "readonly", URL: "readonly" },
    },
  },
  {
    files: ["tooling/refresh-client.mjs"],
    languageOptions: {
      globals: { document: "readonly", EventSource: "readonly", location: "readonly" },
    },
  },
  {
    files: ["tooling/test-refresh.mjs"],
    languageOptions: {
      globals: {
        AbortSignal: "readonly",
        fetch: "readonly",
        document: "readonly",
        getComputedStyle: "readonly",
      },
    },
  },
  {
    files: ["**/*.ts", "**/*.tsx"],
    plugins: {
      "react-hooks": hooks,
      "react-refresh": refresh,
      "asf-typescript": {
        rules: { "runtime-value-used-only-as-type": runtimeValuesUsedOnlyAsTypes },
      },
    },
    rules: {
      ...js.configs.recommended.rules,
      ...Object.fromEntries(compilerChecks.map((rule) => [rule, "off"])),
      "no-var": "error",
      "prefer-const": "error",
      "prefer-rest-params": "error",
      "prefer-spread": "error",
      "asf-typescript/runtime-value-used-only-as-type": "error",
      ...hooks.configs.recommended.rules,
      "react-refresh/only-export-components": ["warn", { allowConstantExport: true }],
    },
  },
  { files: ["**/*.ts"], languageOptions: typeScriptOptions(false) },
  { files: ["**/*.tsx"], languageOptions: typeScriptOptions(true) },
];
