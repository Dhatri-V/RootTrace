import js from "@eslint/js";

const browser = Object.fromEntries(
  [
    "window",
    "document",
    "location",
    "localStorage",
    "fetch",
    "matchMedia",
    "setInterval",
    "setTimeout",
    "clearTimeout",
    "clearInterval",
    "ResizeObserver",
    "FormData",
    "File",
  ].map((name) => [name, "readonly"]),
);

export default [
  {
    ignores: ["coverage/**", "dist/**"],
  },
  js.configs.recommended,
  {
    files: ["**/*.{js,jsx}"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "module",
      globals: browser,
      parserOptions: { ecmaFeatures: { jsx: true } },
    },
    // Without a React plugin, ESLint does not see that <Name /> uses Name.
    rules: { "no-unused-vars": ["error", { varsIgnorePattern: "^[A-Z]" }] },
  },
];
