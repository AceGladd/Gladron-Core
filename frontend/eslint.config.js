import Module from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// Direct typescript-eslint to use TypeScript 6 programmatic API
const origResolve = Module._resolveFilename;
Module._resolveFilename = function (request, parent, isMain, options) {
  if (request === 'typescript') {
    request = '@typescript/typescript6';
  }
  return origResolve.call(this, request, parent, isMain, options);
};

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const { default: tseslint } = await import('typescript-eslint');
const { default: reactHooks } = await import('eslint-plugin-react-hooks');
const { default: jsxA11y } = await import('eslint-plugin-jsx-a11y');

export default tseslint.config(
  {
    ignores: [
      'dist/**',
      'node_modules/**',
      'vite.config.ts',
      'vitest.config.ts',
      'eslint.config.js',
    ],
  },
  ...tseslint.configs.recommendedTypeChecked,
  {
    languageOptions: {
      parserOptions: {
        project: ['./tsconfig.json'],
        tsconfigRootDir: __dirname,
      },
    },
    plugins: {
      'react-hooks': reactHooks,
      'jsx-a11y': jsxA11y,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      ...jsxA11y.configs.recommended.rules,
      'no-console': 'error',
      '@typescript-eslint/no-explicit-any': 'error',
      '@typescript-eslint/ban-ts-comment': 'error',
      'no-restricted-globals': [
        'error',
        { name: 'localStorage', message: 'Use backend API for persistence instead of localStorage.' },
        { name: 'sessionStorage', message: 'Use backend API for persistence instead of sessionStorage.' },
        { name: 'indexedDB', message: 'Use backend API for persistence instead of indexedDB.' },
        { name: 'eval', message: 'eval is strictly prohibited.' },
      ],
      'no-restricted-syntax': [
        'error',
        {
          selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']",
          message: 'dangerouslySetInnerHTML is only permitted in src/components/SafeMarkdown.tsx',
        },
      ],
    },
  },
  {
    files: ['**/*.test.*', 'src/test/**/*'],
    rules: {
      '@typescript-eslint/ban-ts-comment': [
        'error',
        {
          'ts-expect-error': 'allow-with-description',
        },
      ],
    },
  },
  {
    files: ['src/components/SafeMarkdown.tsx'],
    rules: {
      'no-restricted-syntax': 'off',
    },
  }
);
