import js from '@eslint/js'
import globals from 'globals'
import react from 'eslint-plugin-react'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{js,jsx}'],
    extends: [
      js.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    plugins: { react },
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
      parserOptions: {
        ecmaVersion: 'latest',
        ecmaFeatures: { jsx: true },
        sourceType: 'module',
      },
    },
    rules: {
      // Count identifiers referenced from JSX (e.g. <motion.div>) as used,
      // so no-unused-vars doesn't false-positive on them.
      'react/jsx-uses-vars': 'error',
      'no-unused-vars': ['error', { varsIgnorePattern: '^[A-Z_]' }],
      // Design system: type sizes come from the fixed --fs-* scale (text-2xs … text-4xl).
      'no-restricted-syntax': [
        'error',
        {
          selector: "JSXAttribute[name.name='className'] Literal[value=/text-\\[/]",
          message: 'Arbitrary font size — use the fixed type scale (text-2xs … text-4xl) from theme.css.',
        },
        {
          selector: "JSXAttribute[name.name='className'] TemplateElement[value.raw=/text-\\[/]",
          message: 'Arbitrary font size — use the fixed type scale (text-2xs … text-4xl) from theme.css.',
        },
      ],
    },
  },
])
