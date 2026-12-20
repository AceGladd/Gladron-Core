# Gladron Core v2.0

[English](#english) · [Türkçe](#türkçe)

## English

[Architecture](#architecture) · [Requirements](#requirements) · [Installation and build](#quick-start-and-build) · [Usage](#usage) · [Troubleshooting](#troubleshooting) · [Uninstall](#uninstall) · [Upstream projects](#upstream-projects) · [Documentation](#documentation)

Gladron Core v2.0 is a local-first Windows desktop workspace for AI-assisted software development and multi-IDE memory orchestration. It ships a dual-panel native interface (**Gladron Brain Studio** and **Gladron Core Inspector**) with frameless window chrome, a compiled Rust **`gladron-edge` v2.0** hook & MCP binary, and **strict mandatory enforcement** across all 6 supported IDEs (**Antigravity, Codex Desktop/CLI, Claude Code, Gemini CLI, Cursor, and OpenCode**).

### Architecture

- **Dual-panel desktop UI.** Launch into **Gladron Brain Studio** (6-IDE adapter matrix, multi-provider model picker, Tech-Stack & Dependency Radar, and blocking Verify-Until-GREEN pipeline) or switch to **Gladron Core Inspector** (`.devbrain/` viewer, hook JSONL logs, and MCP `SEP-2640` skills). Both panels share a native draggable `WindowTitleBar` with minimize, maximize, and close (`×`) controls.
- **Rust `gladron-edge` v2.0 binary.** Synchronous `<15 ms` multi-IDE lifecycle hooks, dual-era MCP (`2026-07-28` + `2025-11-25`) with `SEP-2640` skills (`skill://gladron/...`), lossless `>4 KB` FTS5 command output externalization, and SQLite WAL + `BEGIN IMMEDIATE` indexing.
- **Strict mandatory enforcement (all 6 IDEs).** Every quality and safety rule in `.devbrain/policy.json` is enforced technically by `gladron-edge` (not merely advisory): blocks `git push`, destructive shell commands (`rm -rf /`, `git reset --hard`, `git clean -f`, pipe-to-shell, `DROP DATABASE`), `.env` and outbound secret exfiltration, secrets/`<private>` blocks in writes, `TODO`/`FIXME`/`NotImplementedError`/`todo!()` stubs, bare `# type: ignore`, `@ts-ignore`, and test skips.
- **Persistent observation memory & hygiene lint.** Automatically captures redacted session observations for 3-tier progressive recall (`search` → `timeline` → `get`), checks OKM `(as of YYYY-MM-DD)` freshness stamps, detects broken `[[wikilinks]]`, and tracks context token budgets.
- **Multi-provider model catalog.** Surfaces curated models grouped by provider (**Anthropic · Claude, OpenAI · GPT, Google · Gemini API, Codex CLI, Claude CLI, DeepSeek, Zhipu GLM, Local Ollama**) in the Brain Studio selector. Personal Google OAuth subprocess wrappers are excluded.
- **Local API & credentials.** FastAPI backend on loopback with per-session Bearer token authentication; provider keys stored via Python keyring in Windows Credential Manager (DPAPI).

### Requirements

- Windows 11 x64, PowerShell, and WebView2 Runtime for the native web view.
- Python **3.11.9** x64 for the locked setup. The exact toolchain versions are recorded in [the technology lock](tech-lock.json).
- Node.js **24.14.0** with npm. Use the locked Node version for the frontend toolchain.
- Git for Windows **2.51.1.windows.1** on PATH, as recorded in the lock.
- The desktop launcher build uses the Windows .NET Framework x64 C# compiler and the WebView2 SDK assemblies located by [build_exe.ps1](scripts/build_exe.ps1) in a Visual Studio installation. The separate Tauri supervisor requires Rust, the Windows MSVC build toolchain, and WebView2. The lock records Rust **1.95.0** and Tauri **2.2.0**.
- Install and authenticate any provider CLI you intend to use. Local startup and provider setup are separate steps.

### Quick start and build

Clone the repository to a local folder. In GitHub Desktop, use **File → Clone repository**. Open PowerShell in the checkout root, check `python --version`, `node --version`, and `git --version` against the requirements above, and run each installation command after the previous one succeeds.

```powershell
python -m venv backend/.venv
.\backend\.venv\Scripts\python.exe -m pip install --require-hashes -r backend/requirements.lock
Push-Location frontend
npm.cmd ci --ignore-scripts
npm.cmd run build
Pop-Location
```

Launch from the repository root. The launcher checks the frontend build and runs Doctor diagnostics before starting the application.

```powershell
.\scripts\start_gladron.bat
```

You can also run `powershell -NoProfile -File scripts/start_gladron.ps1` when your PowerShell policy permits the script.

**Frontend development.** In one PowerShell window, start the backend and keep the printed session token private. Add `--production` when developing features that need the background services.

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m app --port 8420 --print-token
```

In a second window, start Vite:

```powershell
Set-Location frontend
npm.cmd run dev
```

Open `http://127.0.0.1:5173/#token=<session-token>` in your local browser. Vite proxies API and WebSocket calls to loopback port `8420`.

**Desktop build.** After installing dependencies, run the Windows launcher build from the repository root. It stages assets, builds the frontend, and produces `GladronCore.exe`. The executable uses the checkout and its backend environment. See [the Tauri manifest](src-tauri/Cargo.toml) for the separate optional Tauri feature.

```powershell
powershell -File scripts/build_exe.ps1
```

### Usage

1. **Create or onboard a project.** Open Project Hub and select a local folder. Use an empty folder for a new project. For an existing codebase, review the folder inspection and project onboarding summary before approving it.
2. **Configure a provider.** Open Settings and choose a model/provider or configure a CLI worker. Install the CLI separately, complete its sign-in, and use the worker diagnostics to confirm detection. Enter provider API credentials through the application settings when needed.
3. **Research and Tech-Lock.** For module-based work, review the requirements and technology choices in Inception. Resolve required decisions, review the generated ADRs and project technology lock, and approve the plan before starting the pipeline.
4. **Run the Module DAG.** Review module dependencies and the verification plan, then start the run. Follow each attempt and its gate results. Inspect blocked attempts and approvals in the Triage Console before retrying or aborting.
5. **Diagnose issues.** Open Doctor in the app. For the quick `gladron doctor` diagnostics, activate the backend virtual environment and run `python .gladron_brain/scripts/doctor.py --quick` from the root. Use the [runbook](docs/RUNBOOK.md) for a blocked run, provider quota issue, or crash.

For a single task, open the project's chat workspace and start a conversation. Review file changes and verification results before approving work that modifies the project.

### ChatGPT sign-in with Codex CLI

Install the [Codex CLI](https://developers.openai.com/codex/cli/) and run `codex login` once as the Windows user who runs Gladron. Use `codex login status` to confirm ChatGPT sign-in. Then enable **ChatGPT Pro · Codex CLI** in **Settings → Providers & Keys** and select **Test connection**. Gladron starts Codex when needed, so you can close the terminal after signing in.

In **Ask**, select Google API or a connected CLI. In **Agent (Edit)**, choose the Prompt provider and choose a connected CLI for Code. **Settings → Models** holds global defaults. **Project Settings** can override them. The effort selector shows the levels reported by the selected CLI model.

### Troubleshooting

- **The app fails to start.** Check `%LOCALAPPDATA%\Gladron\logs\startup-doctor.txt` and `launcher-crash.txt` under the same `logs` directory. If you set `GLADRON_DATA_DIR`, look under that directory's `logs` folder instead.
- **The UI is unavailable.** Run `npm.cmd run build` from `frontend` and check that `frontend/dist/index.html` exists. While Gladron is running with the default port, open `http://127.0.0.1:8420/api/health` to check the backend separately.
- **npm reports `EBADENGINE`.** Some frontend test dependencies declare a newer Node.js minimum than the current pin. Check the exit status of installation and build. A strict engine policy requires an updated, verified technology lock before installation can succeed.
- **A provider or CLI worker is unavailable.** Check its installation, sign-in, and diagnostics in Settings. The project can be opened and inspected before a provider is configured.

### Uninstall

Close Gladron and back up any local data you need. Preview the managed cleanup first:

```powershell
powershell -File scripts/uninstall.ps1 -WhatIf
```

Run the script without `-WhatIf` to remove managed hooks, tool environments, and scheduled tasks. Enter `DELETE` when prompted to delete the application data directory, which defaults to `%LOCALAPPDATA%\Gladron` and can be overridden by `GLADRON_DATA_DIR`. Add `-RemoveCredentials` if you also want to remove Gladron credentials from Windows Credential Manager. Remove any separately created shortcut or checkout after backing it up.

### Upstream projects

- **Backend** · [FastAPI](https://github.com/fastapi/fastapi), [Uvicorn](https://github.com/Kludex/uvicorn), [Pydantic](https://github.com/pydantic/pydantic), [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy), [Alembic](https://github.com/sqlalchemy/alembic), [HTTPX](https://github.com/encode/httpx), [keyring](https://github.com/jaraco/keyring).
- **Frontend** · [React](https://github.com/react/react), [Vite](https://github.com/vitejs/vite), [Tailwind CSS](https://github.com/tailwindlabs/tailwindcss), [Zustand](https://github.com/pmndrs/zustand), [Monaco Editor](https://github.com/microsoft/monaco-editor), [Monaco React](https://github.com/suren-atoyan/monaco-react), [DOMPurify](https://github.com/cure53/DOMPurify), [Lucide](https://github.com/lucide-icons/lucide).
- **Code map, desktop, assets, and browser tests** · [Tree-sitter Python bindings](https://github.com/tree-sitter/py-tree-sitter), [Graphify](https://github.com/Graphify-Labs/graphify), [Tauri](https://github.com/tauri-apps/tauri), [Zed](https://github.com/zed-industries/zed), [Playwright](https://github.com/microsoft/playwright).

See [Third-party notices](THIRD_PARTY_NOTICES.md) for the complete direct dependency list, license identifiers, and bundled asset provenance.

### Documentation

- [Architecture](docs/ARCHITECTURE.md) · [Security](docs/SECURITY.md) · [Operations runbook](docs/RUNBOOK.md)
- [Interfaces](docs/INTERFACES.md) · [Decisions](docs/DECISIONS.md) · [Turkish usage guide](docs/KULLANIM_KILAVUZU.md)

## Türkçe

[Mimari](#mimari) · [Gereksinimler](#gereksinimler) · [Kurulum ve derleme](#hızlı-başlangıç-ve-derleme) · [Kullanım](#kullanım) · [Sorun giderme](#sorun-giderme) · [Kaldırma](#kaldırma) · [Kaynak projeler](#kaynak-projeler) · [Belgeler](#belgeler)

Gladron Core v2.0, yapay zekâ destekli yazılım geliştirme ve çoklu IDE hafıza yönetimi için Windows üzerinde çalışan, yerel öncelikli bir masaüstü çalışma ortamıdır. Çerçevesiz yerel pencere çubuğuna sahip çift panelli arayüz (**Gladron Brain Studio** ve **Gladron Core Inspector**), derlenmiş Rust **`gladron-edge` v2.0** hook/MCP ikilisi ve desteklenen 6 IDE'nin tamamında (**Antigravity, Codex Desktop/CLI, Claude Code, Gemini CLI, Cursor ve OpenCode**) **zorunlu katı kural denetimi** sunar.

### Mimari

- **Çift panelli masaüstü arayüz.** **Gladron Brain Studio** (6 IDE adaptör matrisi, çok sağlayıcılı model seçici, Tech-Stack & Dependency Radar ve Verify-Until-GREEN hattı) ile **Gladron Core Inspector** (`.devbrain/` görüntüleyici, hook JSONL kayıtları ve MCP `SEP-2640` yetenekleri) arasında tek tıkla geçiş yapılır. Üst çubuk (`WindowTitleBar`) sürükleme, küçültme, büyütme ve kapatma (`×`) düğmelerini içerir.
- **Rust `gladron-edge` v2.0 ikilisi.** Senkron `<15 ms` çoklu IDE yaşam döngüsü hook'ları, çift dönem MCP (`2026-07-28` + `2025-11-25`) ve `SEP-2640` yetenekleri (`skill://gladron/...`), kayıpsız `>4 KB` FTS5 çıktı haricileştirme ve SQLite WAL + `BEGIN IMMEDIATE` indeksleme.
- **Zorunlu katı kural denetimi (6 IDE).** `.devbrain/policy.json` içindeki tüm kalite ve güvenlik kuralları `gladron-edge` tarafından teknik olarak zorunlu uygulanır: `git push`, yıkıcı kabuk komutları (`rm -rf /`, `git reset --hard`, `git clean -f`, pipe-to-shell, `DROP DATABASE`), `.env` ve ağ üzerinden sır sızıntısı, yazmalarda sır/`<private>` blokları, `TODO`/`FIXME`/`NotImplementedError`/`todo!()` taslakları, bare `# type: ignore`, `@ts-ignore` ve test atlamaları otomatik engellenir.
- **Kalıcı gözlem hafızası ve hijyen denetimi.** Düzenlemeler ve doğrulama komutları redakte edilerek otomatik gözlem olarak kaydedilir (`search` → `timeline` → `get` 3 katmanlı geri çağırma). OKM `(as of YYYY-MM-DD)` güncellik damgaları, kırık `[[wikilink]]` bağlantıları ve bağlam token bütçesi otomatik denetlenir.
- **Çok sağlayıcılı model kataloğu.** Brain Studio seçicisinde **Anthropic · Claude, OpenAI · GPT, Google · Gemini API, Codex CLI, Claude CLI, DeepSeek, Zhipu GLM ve Local Ollama** modelleri sağlayıcı bazlı gruplanarak listelenir.
- **Yerel API ve kimlik bilgileri.** Oturuma özel Bearer belirteçli geri döngü FastAPI arka ucu; sağlayıcı anahtarları Python keyring ile Windows Kimlik Bilgileri Yöneticisi'nde (DPAPI) saklanır.

### Gereksinimler

- Windows 11 x64, PowerShell ve yerel web görünümü için WebView2 Runtime.
- Kilitli kurulum için Python **3.11.9** x64 kullan. Araçların tam sürümleri [teknoloji kilidinde](tech-lock.json) kayıtlıdır.
- npm içeren Node.js **24.14.0**. Ön yüz araçları için kilitli Node sürümünü kullan.
- PATH üzerinde Git for Windows **2.51.1.windows.1**. Bu sürüm teknoloji kilidinde kayıtlıdır.
- Masaüstü başlatıcısı Windows .NET Framework x64 C# derleyicisini ve [build_exe.ps1](scripts/build_exe.ps1) betiğinin Visual Studio kurulumunda bulduğu WebView2 SDK derlemelerini kullanır. Ayrı Tauri başlatıcısı Rust, Windows MSVC derleme araçları ve WebView2 gerektirir. Kilitte Rust **1.95.0** ve Tauri **2.2.0** kayıtlıdır.
- Kullanacağın sağlayıcı CLI araçlarını ayrıca kur ve oturum aç. Uygulamayı başlatma ve sağlayıcı kurulumu ayrı adımlardır.

### Hızlı başlangıç ve derleme

Depoyu yerel bir klasöre klonla. GitHub Desktop’ta **File → Clone repository** yolunu kullanabilirsin. PowerShell’i yerel kopyanın kök dizininde aç, `python --version`, `node --version` ve `git --version` çıktılarını yukarıdaki gereksinimlerle karşılaştır. Her kurulum komutuna, bir önceki başarıyla tamamlandıktan sonra geç.

```powershell
python -m venv backend/.venv
.\backend\.venv\Scripts\python.exe -m pip install --require-hashes -r backend/requirements.lock
Push-Location frontend
npm.cmd ci --ignore-scripts
npm.cmd run build
Pop-Location
```

Uygulamayı deponun kök dizininden başlat. Başlatıcı, uygulamayı açmadan önce ön yüz derlemesini kontrol eder ve Doctor tanılamasını çalıştırır.

```powershell
.\scripts\start_gladron.bat
```

PowerShell ilken betiğin çalıştırılmasına izin veriyorsa `powershell -NoProfile -File scripts/start_gladron.ps1` komutunu da kullanabilirsin.

**Ön yüz geliştirme.** Bir PowerShell penceresinde arka ucu çalıştır ve yazdırılan oturum belirtecini gizli tut. Arka plan servislerine ihtiyaç duyan özellikleri geliştirirken `--production` seçeneğini ekle.

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m app --port 8420 --print-token
```

İkinci pencerede Vite’ı başlat:

```powershell
Set-Location frontend
npm.cmd run dev
```

Yerel tarayıcında `http://127.0.0.1:5173/#token=<oturum-belirteci>` adresini aç. Vite API ve WebSocket isteklerini geri döngü adresindeki `8420` portuna yönlendirir.

**Masaüstü derlemesi.** Bağımlılıkları kurduktan sonra Windows başlatıcı derlemesini deponun kökünden çalıştır. Betik varlıkları hazırlar, ön yüzü derler ve `GladronCore.exe` üretir. Yürütülebilir dosya yerel kopyayı ve arka uç ortamını kullanır. Ayrı ve isteğe bağlı Tauri özelliği [Tauri manifestinde](src-tauri/Cargo.toml) tanımlanır.

```powershell
powershell -File scripts/build_exe.ps1
```

### Kullanım

1. **Proje oluştur veya mevcut projeyi ekle.** Project Hub’ı açıp yerel klasörü seç. Yeni proje için boş bir klasör kullan. Var olan kodu içe alırken klasör incelemesini ve proje özetini onaydan önce gözden geçir.
2. **Sağlayıcıyı yapılandır.** Ayarlar’dan model ve sağlayıcı seç veya bir CLI çalışanı yapılandır. CLI aracını ayrıca kur, oturum aç ve çalışan tanılamasından algılandığını kontrol et. Gerekiyorsa API kimlik bilgilerini uygulama ayarlarında gir.
3. **Araştırma ve Tech-Lock.** Modül tabanlı çalışma için Inception ekranında gereksinimleri ve teknoloji seçimlerini incele. Zorunlu kararları ver, oluşturulan ADR’leri ve proje teknoloji kilidini gözden geçir ve iş akışını başlatmadan planı onayla.
4. **Modül DAG’ını çalıştır.** Modül bağımlılıklarını ve doğrulama planını inceleyip çalıştırmayı başlat. Denemeleri ve kontrol sonuçlarını izle. Yeniden denemeden veya iptal etmeden önce engellenen denemeleri ve onayları Triage Console’da incele.
5. **Sorunları tanıla.** Uygulamada Doctor panelini aç. Hızlı `gladron doctor` tanılaması için arka uç sanal ortamını etkinleştirip kök dizinde `python .gladron_brain/scripts/doctor.py --quick` komutunu çalıştır. Engellenen çalıştırma, kota veya çökme durumlarında [işletim kılavuzuna](docs/RUNBOOK.md) bak.

Tekil işler için projenin sohbet alanını aç ve yeni bir konuşma başlat. Projeyi değiştiren çalışmaları onaylamadan önce dosya değişikliklerini ve doğrulama sonuçlarını incele.

### Sorun giderme

- **Uygulama başlamıyor.** `%LOCALAPPDATA%\Gladron\logs\startup-doctor.txt` dosyasını ve aynı `logs` klasöründeki `launcher-crash.txt` dosyasını kontrol et. `GLADRON_DATA_DIR` ayarlıysa günlükler o dizinin altındaki `logs` klasöründedir.
- **Arayüz açılmıyor.** `frontend` klasöründe `npm.cmd run build` çalıştır ve `frontend/dist/index.html` dosyasının oluştuğunu kontrol et. Gladron varsayılan portta çalışırken arka ucu ayrıca denetlemek için `http://127.0.0.1:8420/api/health` adresini aç.
- **npm `EBADENGINE` bildiriyor.** Bazı ön yüz test bağımlılıkları kilitteki Node.js sürümünden daha yeni bir asgari sürüm istiyor. Kurulumun ve derlemenin çıkış durumunu kontrol et. Sürüm uyumluluğunu zorunlu tutan ortamlarda kurulum için teknoloji kilidinin doğrulanarak güncellenmesi gerekir.
- **Sağlayıcı veya CLI çalışanı kullanılamıyor.** Ayarlar’dan aracın kurulumunu, oturumunu ve tanılama sonucunu kontrol et. Sağlayıcıyı yapılandırmadan da projeyi açıp inceleyebilirsin.

### Kaldırma

Gladron’u kapat ve saklamak istediğin yerel verileri yedekle. Önce kaldırma işlemlerini önizle:

```powershell
powershell -File scripts/uninstall.ps1 -WhatIf
```

Yönetilen kancaları, araç ortamlarını ve zamanlanmış görevleri kaldırmak için betiği `-WhatIf` olmadan çalıştır. Uygulama veri dizinini silmek için istendiğinde `DELETE` yaz. Varsayılan veri dizini `%LOCALAPPDATA%\Gladron` konumudur ve `GLADRON_DATA_DIR` ile değiştirilebilir. Gladron kimlik bilgilerini Windows Kimlik Bilgileri Yöneticisi’nden de kaldırmak için `-RemoveCredentials` seçeneğini ekle. Ayrı oluşturulmuş kısayolları ve yerel kopyayı yedekledikten sonra kaldırabilirsin.

### Kaynak projeler

- **Arka uç** · [FastAPI](https://github.com/fastapi/fastapi), [Uvicorn](https://github.com/Kludex/uvicorn), [Pydantic](https://github.com/pydantic/pydantic), [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy), [Alembic](https://github.com/sqlalchemy/alembic), [HTTPX](https://github.com/encode/httpx), [keyring](https://github.com/jaraco/keyring).
- **Ön yüz** · [React](https://github.com/react/react), [Vite](https://github.com/vitejs/vite), [Tailwind CSS](https://github.com/tailwindlabs/tailwindcss), [Zustand](https://github.com/pmndrs/zustand), [Monaco Editor](https://github.com/microsoft/monaco-editor), [Monaco React](https://github.com/suren-atoyan/monaco-react), [DOMPurify](https://github.com/cure53/DOMPurify), [Lucide](https://github.com/lucide-icons/lucide).
- **Kod haritası, masaüstü, varlıklar ve tarayıcı testleri** · [Tree-sitter Python bağlayıcıları](https://github.com/tree-sitter/py-tree-sitter), [Graphify](https://github.com/Graphify-Labs/graphify), [Tauri](https://github.com/tauri-apps/tauri), [Zed](https://github.com/zed-industries/zed), [Playwright](https://github.com/microsoft/playwright).

Doğrudan bağımlılıkların tam listesi, lisansları ve paketlenen varlıkların kaynakları [üçüncü taraf bildirimlerinde](THIRD_PARTY_NOTICES.md) yer alır.

### Belgeler

- [Mimari](docs/ARCHITECTURE.md) · [Güvenlik](docs/SECURITY.md) · [İşletim kılavuzu](docs/RUNBOOK.md)
- [Arayüz sözleşmeleri](docs/INTERFACES.md) · [Kararlar](docs/DECISIONS.md) · [Türkçe kullanım kılavuzu](docs/KULLANIM_KILAVUZU.md)
