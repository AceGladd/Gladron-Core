# Third-party notices

This file records the upstream projects used by Gladron Core and the notices available for the files distributed with the frontend. The versioned sources reflect the current dependency lock and manifests. Each component retains its upstream license. Gladron Core's own distribution terms require a separate project license.

## Bundled Zed assets

All 42 files listed in the [asset manifest](frontend/public/assets/zed/manifest.json) matched the SHA-256 digests of their upstream counterparts in [Zed revision c6e642ca02a6](https://github.com/zed-industries/zed/tree/c6e642ca02a6442954dfb352d7b23ea243aa257b/assets). The staging script records the original upstream paths and the bundled filenames.

| Asset | Upstream and license evidence | Included notice |
| --- | --- | --- |
| IBM Plex Sans | [IBM Plex](https://github.com/IBM/plex), [Zed copy](https://github.com/zed-industries/zed/blob/c6e642ca02a6442954dfb352d7b23ea243aa257b/assets/fonts/ibm-plex-sans/license.txt), SIL OFL 1.1 | [IBM Plex Sans OFL](frontend/public/assets/zed/licenses/IBM-Plex-Sans-OFL.txt) |
| Lilex | [Lilex](https://github.com/mishamyrt/Lilex), [Zed copy](https://github.com/zed-industries/zed/blob/c6e642ca02a6442954dfb352d7b23ea243aa257b/assets/fonts/lilex/OFL.txt), SIL OFL 1.1 | [Lilex OFL](frontend/public/assets/zed/licenses/Lilex-OFL.txt) |
| SVG icons | [Zed icons](https://github.com/zed-industries/zed/blob/c6e642ca02a6442954dfb352d7b23ea243aa257b/assets/icons), [Zed's Lucide ISC attribution](https://github.com/zed-industries/zed/blob/c6e642ca02a6442954dfb352d7b23ea243aa257b/assets/icons/LICENSES) | [Zed icon attribution](frontend/public/assets/zed/licenses/Zed-Icon-Attribution.txt) |
| Completion sound | [Zed agent_done.wav](https://github.com/zed-industries/zed/blob/c6e642ca02a6442954dfb352d7b23ea243aa257b/assets/sounds/agent_done.wav) | Asset-specific redistribution terms unverified |

Zed's [repository licensing statement](https://github.com/zed-industries/zed/blob/c6e642ca02a6442954dfb352d7b23ea243aa257b/README.md#licensing) describes GPL-3.0-or-later and explicitly marked Apache-2.0 components. The icon attribution covers artwork derived from Lucide. The per-file license for other Zed graphics and the completion sound, and any permissions needed for use of provider logos or trademarks, require confirmation before redistribution.

## Frontend distribution

The frontend's public directory provides the license files from the installed, version-matched production packages. The build carries these files into its output.

- [react-LICENSE](frontend/public/licenses/react-LICENSE)
- [react-dom-LICENSE](frontend/public/licenses/react-dom-LICENSE)
- [zustand-LICENSE](frontend/public/licenses/zustand-LICENSE)
- [dompurify-LICENSE](frontend/public/licenses/dompurify-LICENSE)
- [dompurify-LICENSE-MPL](frontend/public/licenses/dompurify-LICENSE-MPL)
- [lucide-react-LICENSE](frontend/public/licenses/lucide-react-LICENSE)
- [monaco-editor-LICENSE](frontend/public/licenses/monaco-editor-LICENSE)
- [monaco-editor-ThirdPartyNotices.txt](frontend/public/licenses/monaco-editor-ThirdPartyNotices.txt)
- [monaco-editor-react-LICENSE](frontend/public/licenses/monaco-editor-react-LICENSE)
- [tailwindcss-LICENSE](frontend/public/licenses/tailwindcss-LICENSE)

| Additional runtime package | Locked version | Included notice |
| --- | --- | --- |
| [@monaco-editor/loader](https://github.com/suren-atoyan/monaco-loader) | 1.7.0 | [MIT](frontend/public/licenses/monaco-editor-loader-LICENSE) |
| [marked](https://github.com/markedjs/marked) | 14.0.0 | [MIT](frontend/public/licenses/marked-LICENSE.md) |
| [scheduler](https://github.com/react/react) | 0.28.0 | [MIT](frontend/public/licenses/scheduler-LICENSE) |
| [state-local](https://github.com/suren-atoyan/state-local) | 1.0.7 | [MIT](frontend/public/licenses/state-local-LICENSE) |

## Python packages

| Component | Verified release | Upstream license |
| --- | --- | --- |
| [alembic](https://github.com/sqlalchemy/alembic) | [1.20.0](https://pypi.org/project/alembic/1.20.0/) | MIT |
| [bandit](https://github.com/PyCQA/bandit) | [1.9.4](https://pypi.org/project/bandit/1.9.4/) | Apache-2.0 |
| [coverage](https://github.com/coveragepy/coveragepy) | [7.16.2](https://pypi.org/project/coverage/7.16.2/) | Apache-2.0 |
| [fastapi](https://github.com/fastapi/fastapi) | [0.143.1](https://pypi.org/project/fastapi/0.143.1/) | MIT |
| [graphifyy](https://github.com/Graphify-Labs/graphify) | [0.9.90](https://pypi.org/project/graphifyy/0.9.90/) | Apache-2.0 |
| [httpx](https://github.com/encode/httpx) | [0.28.1](https://pypi.org/project/httpx/0.28.1/) | [BSD-3-Clause](https://github.com/encode/httpx/blob/0.28.1/LICENSE.md) |
| [hypothesis](https://github.com/HypothesisWorks/hypothesis) | [6.169.1](https://pypi.org/project/hypothesis/6.169.1/) | MPL-2.0 |
| [jsonschema](https://github.com/python-jsonschema/jsonschema) | [4.26.0](https://pypi.org/project/jsonschema/4.26.0/) | MIT |
| [keyring](https://github.com/jaraco/keyring) | [25.7.0](https://pypi.org/project/keyring/25.7.0/) | MIT |
| [mcp](https://github.com/modelcontextprotocol/python-sdk) | [2.3.0](https://pypi.org/project/mcp/2.3.0/) | MIT |
| [mypy](https://github.com/python/mypy) | [2.4.0](https://pypi.org/project/mypy/2.4.0/) | MIT |
| [packaging](https://github.com/pypa/packaging) | [26.3](https://pypi.org/project/packaging/26.3/) | Apache-2.0 OR BSD-2-Clause |
| [pillow](https://github.com/python-pillow/Pillow) | [12.3.0](https://pypi.org/project/pillow/12.3.0/) | MIT-CMU |
| [pip-audit](https://github.com/pypa/pip-audit) | [2.10.1](https://pypi.org/project/pip-audit/2.10.1/) | [Apache-2.0](https://github.com/pypa/pip-audit/blob/v2.10.1/LICENSE) |
| [playwright](https://github.com/Microsoft/playwright-python) | [1.64.0](https://pypi.org/project/playwright/1.64.0/) | Apache-2.0 |
| [psutil](https://github.com/giampaolo/psutil) | [7.2.2](https://pypi.org/project/psutil/7.2.2/) | BSD-3-Clause |
| [pydantic](https://github.com/pydantic/pydantic) | [2.14.1](https://pypi.org/project/pydantic/2.14.1/) | MIT |
| [pystray](https://github.com/moses-palmer/pystray) | [0.19.5](https://pypi.org/project/pystray/0.19.5/) | LGPL v3 |
| [pytest](https://github.com/pytest-dev/pytest) | [9.1.1](https://pypi.org/project/pytest/9.1.1/) | MIT |
| [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio) | [1.4.0](https://pypi.org/project/pytest-asyncio/1.4.0/) | Apache-2.0 |
| [pytest-cov](https://github.com/pytest-dev/pytest-cov) | [7.1.0](https://pypi.org/project/pytest-cov/7.1.0/) | MIT |
| [ruff](https://github.com/astral-sh/ruff) | [0.17.0](https://pypi.org/project/ruff/0.17.0/) | MIT |
| [sqlalchemy](https://github.com/sqlalchemy/sqlalchemy) | [2.1.4](https://pypi.org/project/sqlalchemy/2.1.4/) | MIT |
| [tree-sitter](https://github.com/tree-sitter/py-tree-sitter) | [0.26.0](https://pypi.org/project/tree-sitter/0.26.0/) | MIT |
| [tree-sitter-python](https://github.com/tree-sitter/tree-sitter-python) | [0.25.0](https://pypi.org/project/tree-sitter-python/0.25.0/) | MIT |
| [tree-sitter-typescript](https://github.com/tree-sitter/tree-sitter-typescript) | [0.23.2](https://pypi.org/project/tree-sitter-typescript/0.23.2/) | MIT |
| [types-psutil](https://github.com/python/typeshed) | [7.2.2.20260906](https://pypi.org/project/types-psutil/7.2.2.20260906/) | Apache-2.0 |
| [uv](https://github.com/astral-sh/uv) | [0.13.1](https://pypi.org/project/uv/0.13.1/) | MIT OR Apache-2.0 |
| [uvicorn](https://github.com/Kludex/uvicorn) | [0.54.0](https://pypi.org/project/uvicorn/0.54.0/) | BSD-3-Clause |
| [watchdog](https://github.com/gorakhargosh/watchdog) | [6.0.0](https://pypi.org/project/watchdog/6.0.0/) | [Apache-2.0](https://github.com/gorakhargosh/watchdog/blob/v6.0.0/LICENSE) |
| [websockets](https://github.com/python-websockets/websockets) | [17.2](https://pypi.org/project/websockets/17.2/) | BSD-3-Clause |
| [windows-toasts](https://github.com/DatGuy1/Windows-Toasts) | [1.3.1](https://pypi.org/project/windows-toasts/1.3.1/) | [Apache-2.0](https://github.com/DatGuy1/Windows-Toasts/blob/v1.3.1/LICENSE) |

## npm packages

| Component | Verified release | Upstream license |
| --- | --- | --- |
| [@monaco-editor/react](https://github.com/suren-atoyan/monaco-react) | [4.7.0](https://www.npmjs.com/package/@monaco-editor/react/v/4.7.0) | MIT |
| [@playwright/test](https://github.com/microsoft/playwright) | [1.64.1](https://www.npmjs.com/package/@playwright/test/v/1.64.1) | Apache-2.0 |
| [@tailwindcss/vite](https://github.com/tailwindlabs/tailwindcss) | [4.3.3](https://www.npmjs.com/package/@tailwindcss/vite/v/4.3.3) | MIT |
| [@testing-library/jest-dom](https://github.com/testing-library/jest-dom) | [7.0.1](https://www.npmjs.com/package/@testing-library/jest-dom/v/7.0.1) | MIT |
| [@testing-library/react](https://github.com/testing-library/react-testing-library) | [16.3.3](https://www.npmjs.com/package/@testing-library/react/v/16.3.3) | MIT |
| [@testing-library/user-event](https://github.com/testing-library/user-event) | [14.6.8](https://www.npmjs.com/package/@testing-library/user-event/v/14.6.8) | MIT |
| [@types/node](https://github.com/DefinitelyTyped/DefinitelyTyped) | [26.6.5](https://www.npmjs.com/package/@types/node/v/26.6.5) | MIT |
| [@types/react](https://github.com/DefinitelyTyped/DefinitelyTyped) | [19.3.0](https://www.npmjs.com/package/@types/react/v/19.3.0) | MIT |
| [@types/react-dom](https://github.com/DefinitelyTyped/DefinitelyTyped) | [19.3.0](https://www.npmjs.com/package/@types/react-dom/v/19.3.0) | MIT |
| [@typescript/typescript6](https://github.com/microsoft/TypeScript) | [6.0.2](https://www.npmjs.com/package/@typescript/typescript6/v/6.0.2) | Apache-2.0 |
| [@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react) | [6.1.2](https://www.npmjs.com/package/@vitejs/plugin-react/v/6.1.2) | MIT |
| [autoprefixer](https://github.com/postcss/autoprefixer) | [10.6.1](https://www.npmjs.com/package/autoprefixer/v/10.6.1) | MIT |
| [dompurify](https://github.com/cure53/DOMPurify) | [3.4.17](https://www.npmjs.com/package/dompurify/v/3.4.17) | MPL-2.0 OR Apache-2.0 |
| [eslint](https://github.com/eslint/eslint) | [10.12.0](https://www.npmjs.com/package/eslint/v/10.12.0) | MIT |
| [eslint-plugin-jsx-a11y](https://github.com/jsx-eslint/eslint-plugin-jsx-a11y) | [6.10.2](https://www.npmjs.com/package/eslint-plugin-jsx-a11y/v/6.10.2) | MIT |
| [eslint-plugin-react-hooks](https://github.com/facebook/react) | [7.1.1](https://www.npmjs.com/package/eslint-plugin-react-hooks/v/7.1.1) | MIT |
| [jsdom](https://github.com/jsdom/jsdom) | [30.1.3](https://www.npmjs.com/package/jsdom/v/30.1.3) | MIT |
| [lucide-react](https://github.com/lucide-icons/lucide) | [1.57.0](https://www.npmjs.com/package/lucide-react/v/1.57.0) | ISC |
| [monaco-editor](https://github.com/microsoft/monaco-editor) | [0.57.0](https://www.npmjs.com/package/monaco-editor/v/0.57.0) | MIT |
| [postcss](https://github.com/postcss/postcss) | [8.5.31](https://www.npmjs.com/package/postcss/v/8.5.31) | MIT |
| [react](https://github.com/react/react) | [19.3.1](https://www.npmjs.com/package/react/v/19.3.1) | MIT |
| [react-dom](https://github.com/react/react) | [19.3.1](https://www.npmjs.com/package/react-dom/v/19.3.1) | MIT |
| [tailwindcss](https://github.com/tailwindlabs/tailwindcss) | [4.3.3](https://www.npmjs.com/package/tailwindcss/v/4.3.3) | MIT |
| [typescript](https://github.com/microsoft/TypeScript) | [7.0.2](https://www.npmjs.com/package/typescript/v/7.0.2) | Apache-2.0 |
| [typescript-eslint](https://github.com/typescript-eslint/typescript-eslint) | [8.72.0](https://www.npmjs.com/package/typescript-eslint/v/8.72.0) | MIT |
| [vite](https://github.com/vitejs/vite) | [8.3.4](https://www.npmjs.com/package/vite/v/8.3.4) | MIT |
| [vitest](https://github.com/vitest-dev/vitest) | [5.0.4](https://www.npmjs.com/package/vitest/v/5.0.4) | MIT |
| [zustand](https://github.com/pmndrs/zustand) | [5.0.15](https://www.npmjs.com/package/zustand/v/5.0.15) | MIT |

## Rust crates

| Component | Verified release | Upstream license |
| --- | --- | --- |
| [serde](https://github.com/serde-rs/serde) | [1.0.217](https://crates.io/crates/serde/1.0.217) | MIT OR Apache-2.0 |
| [serde_json](https://github.com/serde-rs/json) | [1.0.138](https://crates.io/crates/serde_json/1.0.138) | MIT OR Apache-2.0 |
| [tauri](https://github.com/tauri-apps/tauri) | [2.2.0](https://crates.io/crates/tauri/2.2.0) | Apache-2.0 OR MIT |
| [tauri-build](https://github.com/tauri-apps/tauri) | [2.0.5](https://crates.io/crates/tauri-build/2.0.5) | Apache-2.0 OR MIT |

The Rust rows identify releases listed by the technology lock or declared by the manifest. The Cargo requirements are version ranges and this checkout has no Cargo lockfile. The rows identify those releases, while the exact dependency graph of any built desktop package depends on the resolved Cargo versions.

## Windows desktop launcher

The Windows build embeds `Microsoft.Web.WebView2.Core.dll`, `Microsoft.Web.WebView2.WinForms.dll`, and the x64 `WebView2Loader.dll` from the host's Visual Studio installation. The three files in the verification build matched [Microsoft's WebView2 SDK 1.0.2903.40](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.2903.40) by SHA-256. That release carries a [BSD 3-Clause license](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.2903.40/License). Keep its [license text](frontend/public/licenses/Microsoft-WebView2-SDK-LICENSE.txt) alongside binaries built with those files. The [WebView2 Runtime distribution guide](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution) covers the separately installed runtime.

## Additional tools

| Tool | License evidence |
| --- | --- |
| [Python](https://github.com/python/cpython) | [PSF license and accompanying historical terms](https://github.com/python/cpython/blob/v3.11.9/LICENSE) |
| [Node.js](https://github.com/nodejs/node) | [MIT and bundled component notices](https://github.com/nodejs/node/blob/v24.14.0/LICENSE) |
| [Git for Windows](https://github.com/git-for-windows/git) | [GPL-2.0-only for Git, with exceptions where indicated](https://github.com/git-for-windows/git/blob/v2.51.1.windows.1/COPYING) |
| [Gitleaks](https://github.com/gitleaks/gitleaks) | [MIT](https://github.com/gitleaks/gitleaks/blob/v8.30.1/LICENSE) |
| [Semgrep CLI](https://github.com/semgrep/semgrep) | [LGPL v2.1](https://github.com/semgrep/semgrep/blob/v1.180.0/LICENSE). Rule sets have their own licensing terms. |

The verification script runs Gitleaks and Semgrep when available. Optional provider CLIs are installed separately under their providers' terms.
