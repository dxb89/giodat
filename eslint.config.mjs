// ESLint for the TypeScript workspaces: packages/shared, apps/web, apps/admin-web.
// `npm run lint` (CI too). Type-aware: the typescript-eslint rules use each file's
// tsconfig, which is what catches unawaited and misused promises.
import js from "@eslint/js";
import nextPlugin from "@next/eslint-plugin-next";
import jsxA11y from "eslint-plugin-jsx-a11y";
import reactHooks from "eslint-plugin-react-hooks";
import { defineConfig, globalIgnores } from "eslint/config";
import tseslint from "typescript-eslint";

export default defineConfig([
  globalIgnores([
    ".venv/", "**/node_modules/", "**/.next/", "**/next-env.d.ts", "**/playwright-report/", "**/test-results/",
    "apps/admin-web/lib/openapi.d.ts", // generated from the API's OpenAPI schema
  ]),
  js.configs.recommended,
  tseslint.configs.recommendedTypeChecked,
  {
    languageOptions: {
      parserOptions: {
        // every tsconfig, including the ones for tests (`npm run typecheck` checks the same set)
        project: [
          "packages/shared/tsconfig.json", "packages/shared/tsconfig.test.json",
          "apps/web/tsconfig.json", "apps/web/e2e/tsconfig.json",
          "apps/admin-web/tsconfig.json", "apps/admin-web/e2e/tsconfig.json",
        ],
        tsconfigRootDir: import.meta.dirname,
      },
    },
    rules: {
      // node:test's test()/describe() return promises the runner tracks; nothing else may float
      "@typescript-eslint/no-floating-promises": ["error", {
        allowForKnownSafeCalls: [{ from: "package", package: "node:test", name: ["test", "describe", "it", "suite"] }],
      }],
      // async methods that implement an async interface (stores, fakes) needn't await anything
      "@typescript-eslint/require-await": "off",
    },
  },
  {
    // the library both apps import: its exported functions state their return types (its contract);
    // app components and pages don't need them (JSX, inferred exactly)
    files: ["packages/shared/src/**/*.ts"],
    ignores: ["**/*.test.ts"],
    rules: { "@typescript-eslint/explicit-module-boundary-types": "error" },
  },
  {
    files: ["apps/**/*.{ts,tsx}"],
    ignores: ["apps/*/e2e/**", "apps/*/playwright.config.ts"], // Playwright, not React
    plugins: { "@next/next": nextPlugin, "react-hooks": reactHooks, "jsx-a11y": jsxA11y },
    rules: {
      ...nextPlugin.configs["core-web-vitals"].rules,
      // the classic hook rules; the v7 preset's other rules are for the React Compiler, which isn't used
      "react-hooks/rules-of-hooks": "error",
      "react-hooks/exhaustive-deps": "error",
      ...jsxA11y.flatConfigs.recommended.rules,
    },
    settings: { next: { rootDir: ["apps/web/", "apps/admin-web/"] } },
  },
  {
    files: ["apps/*/e2e/**/*.ts"],
    rules: { "no-empty-pattern": "off" }, // Playwright fixtures destructure `({}, use)` on purpose
  },
  {
    files: ["**/*.{js,mjs,cjs}"],
    extends: [tseslint.configs.disableTypeChecked],
    // Node scripts: next.config.mjs, tests/e2e/oidc_refresh/check.mjs
    languageOptions: { globals: { process: "readonly", console: "readonly", URL: "readonly", fetch: "readonly" } },
  },
]);
