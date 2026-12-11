<h1 align="center">Gladron Core</h1>

<p align="center">
  <img src="gladron_core_logo.png" alt="Gladron Core logo" width="500">
</p>

<p align="center">
  <a href="#english">English</a> · <a href="#türkçe">Türkçe</a>
</p>

## English

[Architecture](#architecture) · [Requirements](#requirements) · [Installation and build](#quick-start-and-build) · [Usage](#usage) · [Interface preview](#interface-preview) · [Troubleshooting](#troubleshooting) · [Uninstall](#uninstall) · [Credits](#credits-libraries-and-upstream-resources) · [Documentation](#documentation)

Gladron Core is a local-first Windows workspace for AI-assisted software development. Use the chat workspace for individual tasks or define a module dependency graph for a project. The module pipeline prepares worker context, runs verification gates, and surfaces failures and approval requests for operator review.

### Architecture

```mermaid
flowchart LR
    UI["React workspace<br/>WebView2 or local browser"]
    API["FastAPI<br/>Loopback HTTP and WebSocket"]
    DB[("Local SQLite<br/>Projects, chats and runs")]
    VAULT["Windows Credential Manager"]
    RUN["Commander<br/>Module dependency graph"]
    MAP["Code Map<br/>Tree-sitter and Graphify"]
    WORK["Git worktree<br/>CLI worker"]
    GATE["Verification gates"]
    UI <-->|"Requests and events"| API
    API --> DB
    API --> VAULT
    API --> RUN
    RUN --> MAP
    RUN --> WORK
    WORK --> GATE
    GATE --> API
```

1. Project Hub opens a local folder. The backend stores project, chat, and run state in the local application data directory.
2. In a module-based run, the Commander assembles the approved module context. The Code Map provides symbol and dependency information when available.
3. A configured CLI worker operates in the module worktree. The verification pipeline evaluates the resulting changes against the configured gates.
4. The UI receives run and gate events. Review blocked attempts, retry decisions, and approvals in Triage.

Windows Credential Manager holds configured provider credentials. Requests to a remote model or a signed-in CLI follow that provider's configuration. See [the security model](docs/SECURITY.md) for the scope and limits of these controls.

### Requirements

- Windows 11 x64, PowerShell, and WebView2 Runtime for the native web view.
- Python **3.11.9** x64 for the locked setup. The exact toolchain versions are recorded in [the technology lock](tech-lock.json).
- Node.js **24.24.0** with npm. Use the locked Node version for the frontend toolchain.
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

#### ChatGPT sign-in with Codex CLI

Install the [Codex CLI](https://developers.openai.com/codex/cli/) and run `codex login` once as the Windows user who runs Gladron. Use `codex login status` to confirm ChatGPT sign-in. New profiles enable detected CLI providers automatically. Codex CLI becomes selectable after Gladron verifies the ChatGPT session and loads its model catalog. In an existing profile, enable **ChatGPT Pro · Codex CLI** under **Settings → Providers & Keys** if it is off. Select **Test connection** to check the session. Gladron starts Codex when needed, so you can close the terminal after signing in.

In **Ask**, select Google API or a connected CLI. In **Agent (Edit)**, choose the Prompt provider and choose a connected CLI for Code. **Settings → Models** holds global defaults. **Project Settings** can override them. The effort selector shows the levels reported by the selected CLI model.

### Interface preview

The current Project Hub on a fresh local instance displays the new-project form and an empty project list.

![Gladron Core Project Hub on a fresh instance](docs/images/current-project-hub.png)

Prompt Studio with an example project and the local Settings dialog.

![Prompt Studio with a sample project](docs/images/current-prompt-studio.png)

![Gladron Core Settings](docs/images/current-settings.png)

### Troubleshooting

- **The app fails to start.** Check `%LOCALAPPDATA%\Gladron\logs\startup-doctor.txt` and `launcher-crash.txt` under the same `logs` directory. If you set `GLADRON_DATA_DIR`, look under that directory's `logs` folder instead.
- **The UI is unavailable.** Run `npm.cmd run build` from `frontend` and check that `frontend/dist/index.html` exists. While Gladron is running with the default port, open `http://127.0.0.1:8420/api/health` to check the backend separately.
- **npm reports `EBADENGINE`.** Check that the shell uses the Node.js version listed above before reinstalling dependencies.
- **A provider or CLI worker is unavailable.** Check its installation, sign-in, and diagnostics in Settings. The project can be opened and inspected before a provider is configured.

### Uninstall

Close Gladron and back up any local data you need. Preview the managed cleanup first:

```powershell
powershell -File scripts/uninstall.ps1 -WhatIf
```

Run the script without `-WhatIf` to remove managed hooks, tool environments, and scheduled tasks. Enter `DELETE` when prompted to delete the application data directory, which defaults to `%LOCALAPPDATA%\Gladron` and can be overridden by `GLADRON_DATA_DIR`. Add `-RemoveCredentials` if you also want to remove Gladron credentials from Windows Credential Manager. Remove any separately created shortcut or checkout after backing it up.

### Credits, libraries and upstream resources

The application source is available under the [MIT License](LICENSE). Third-party assets and tools retain the terms in [Third-party notices](THIRD_PARTY_NOTICES.md).

Gladron Core uses the following upstream projects. For pinned versions, asset provenance, and license texts, see the [third-party notices](THIRD_PARTY_NOTICES.md) and [technology lock](tech-lock.json).

#### Backend and data

- Local HTTP and WebSocket server · [FastAPI](https://github.com/fastapi/fastapi), [Uvicorn](https://github.com/Kludex/uvicorn).
- Models, contracts, and schemas · [Pydantic](https://github.com/pydantic/pydantic), [jsonschema](https://github.com/python-jsonschema/jsonschema).
- SQLite persistence and migrations · [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy), [Alembic](https://github.com/sqlalchemy/alembic).
- Async HTTP and WebSocket communication · [HTTPX](https://github.com/encode/httpx), [websockets](https://github.com/python-websockets/websockets).
- Windows credential storage, file monitoring, and process inspection · [keyring](https://github.com/jaraco/keyring), [watchdog](https://github.com/gorakhargosh/watchdog), [psutil](https://github.com/giampaolo/psutil).
- Tray, image processing, and Windows notifications · [pystray](https://github.com/moses-palmer/pystray), [Pillow](https://github.com/python-pillow/Pillow), [Windows-Toasts](https://github.com/DatGuy1/Windows-Toasts).

#### Frontend and desktop

- UI, static types, development server, and build · [React](https://github.com/react/react), [TypeScript](https://github.com/microsoft/TypeScript), [Vite](https://github.com/vitejs/vite), [@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react).
- Styling, client state, and icons · [Tailwind CSS](https://github.com/tailwindlabs/tailwindcss), [PostCSS](https://github.com/postcss/postcss), [Zustand](https://github.com/pmndrs/zustand), [Lucide](https://github.com/lucide-icons/lucide).
- Code and diff editor · [Monaco Editor](https://github.com/microsoft/monaco-editor), [@monaco-editor/react](https://github.com/suren-atoyan/monaco-react).
- Markdown HTML sanitization in the workspace. Monaco also depends on marked. · [DOMPurify](https://github.com/cure53/DOMPurify), [marked](https://github.com/markedjs/marked).
- Windows native web view and optional Rust supervisor · [Microsoft WebView2 SDK](https://www.nuget.org/packages/Microsoft.Web.WebView2/), [Tauri](https://github.com/tauri-apps/tauri), [Serde](https://github.com/serde-rs/serde), [serde_json](https://github.com/serde-rs/json).

#### Code intelligence and bundled assets

- Structural parsing and repository indexing · [Tree-sitter Python bindings](https://github.com/tree-sitter/py-tree-sitter), [Python grammar](https://github.com/tree-sitter/tree-sitter-python), [TypeScript grammar](https://github.com/tree-sitter/tree-sitter-typescript), [Graphify](https://github.com/Graphify-Labs/graphify).
- Tool and context integration · [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk).
- Font files sourced through Zed. Generic Lucide symbols and a project-generated completion cue are bundled separately. · [Zed](https://github.com/zed-industries/zed), [IBM Plex Sans](https://github.com/IBM/plex), [Lilex](https://github.com/mishamyrt/Lilex).

#### Testing, auditing, and runtimes

- Python tests, coverage, type checking, lint, and dependency tooling · [pytest](https://github.com/pytest-dev/pytest), [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio), [Hypothesis](https://github.com/HypothesisWorks/hypothesis), [Coverage.py](https://github.com/coveragepy/coveragepy), [mypy](https://github.com/python/mypy), [Ruff](https://github.com/astral-sh/ruff), [uv](https://github.com/astral-sh/uv).
- Frontend tests, browser automation, and lint · [Vitest](https://github.com/vitest-dev/vitest), [Testing Library](https://github.com/testing-library/react-testing-library), [jsdom](https://github.com/jsdom/jsdom), [Playwright](https://github.com/microsoft/playwright), [ESLint](https://github.com/eslint/eslint), [typescript-eslint](https://github.com/typescript-eslint/typescript-eslint).
- Static analysis, dependency advisories, and secret scanning · [Bandit](https://github.com/PyCQA/bandit), [pip-audit](https://github.com/pypa/pip-audit), [Gitleaks](https://github.com/gitleaks/gitleaks), [Semgrep](https://github.com/semgrep/semgrep).
- Runtime and Git tooling · [Python](https://github.com/python/cpython), [Node.js](https://github.com/nodejs/node), [Git for Windows](https://github.com/git-for-windows/git).

### Documentation

- [Architecture](docs/ARCHITECTURE.md) · [Security](docs/SECURITY.md) · [Operations runbook](docs/RUNBOOK.md)
- [Interfaces](docs/INTERFACES.md) · [Decisions](docs/DECISIONS.md) · [Turkish usage guide](docs/KULLANIM_KILAVUZU.md)

## Türkçe

[Mimari](#mimari) · [Gereksinimler](#gereksinimler) · [Kurulum ve derleme](#hızlı-başlangıç-ve-derleme) · [Kullanım](#kullanım) · [Arayüz önizlemesi](#arayüz-önizlemesi) · [Sorun giderme](#sorun-giderme) · [Kaldırma](#kaldırma) · [Kaynak projeler](#kütüphaneler-ve-kaynak-projeler) · [Belgeler](#belgeler)

Gladron Core, yapay zekâ destekli yazılım geliştirme için Windows üzerinde çalışan, yerel öncelikli bir çalışma ortamıdır. Tekil işler için sohbet alanını kullanabilir, proje çalışmaları için modül bağımlılık grafiği tanımlayabilirsin. Modül iş akışı, CLI çalışanlarına bağlam hazırlar, doğrulama kontrollerini çalıştırır ve inceleme gerektiren hataları ve onayları gösterir.

### Mimari

```mermaid
flowchart LR
    UI["React çalışma alanı<br/>WebView2 veya yerel tarayıcı"]
    API["FastAPI<br/>Geri döngüde HTTP ve WebSocket"]
    DB[("Yerel SQLite<br/>Projeler, sohbetler ve çalıştırmalar")]
    VAULT["Windows Kimlik Bilgileri Yöneticisi"]
    RUN["Commander<br/>Modül bağımlılık grafiği"]
    MAP["Code Map<br/>Tree-sitter ve Graphify"]
    WORK["Git worktree<br/>CLI çalışanı"]
    GATE["Doğrulama kontrolleri"]
    UI <-->|"İstekler ve olaylar"| API
    API --> DB
    API --> VAULT
    API --> RUN
    RUN --> MAP
    RUN --> WORK
    WORK --> GATE
    GATE --> API
```

1. Project Hub yerel bir klasör açar. Arka uç proje, sohbet ve çalıştırma durumunu yerel uygulama veri dizinine kaydeder.
2. Modül tabanlı çalışmada Commander onaylı modülün bağlamını hazırlar. Code Map, kullanılabilir olduğunda sembol ve bağımlılık bilgisi sağlar.
3. Yapılandırılan CLI çalışanı modülün worktree’sinde çalışır. Doğrulama hattı ortaya çıkan değişiklikleri yapılandırılmış kontrollerden geçirir.
4. Arayüz çalıştırma ve doğrulama olaylarını gösterir. Engellenen denemeleri, yeniden deneme kararlarını ve onayları Triage panelinde inceleyebilirsin.

Sağlayıcı kimlik bilgileri Windows Kimlik Bilgileri Yöneticisi’nde tutulur. Uzak modele veya oturum açılmış bir CLI aracına yapılan istekler ilgili sağlayıcının yapılandırmasına bağlıdır. Kontrollerin kapsamı ve sınırları için [güvenlik modeline](docs/SECURITY.md) bak.

### Gereksinimler

- Windows 11 x64, PowerShell ve yerel web görünümü için WebView2 Runtime.
- Kilitli kurulum için Python **3.11.9** x64 kullan. Araçların tam sürümleri [teknoloji kilidinde](tech-lock.json) kayıtlıdır.
- npm içeren Node.js **24.24.0**. Ön yüz araçları için kilitli Node sürümünü kullan.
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

#### Codex CLI ile ChatGPT oturumu

[Codex CLI'ı](https://developers.openai.com/codex/cli/) kur ve Gladron'u çalıştıran Windows kullanıcısıyla bir kez `codex login` komutunu çalıştır. `codex login status` ile oturumu doğrula. Yeni profillerde algılanan CLI sağlayıcıları otomatik etkinleşir. Gladron, ChatGPT oturumunu doğrulayıp model listesini yüklediğinde Codex CLI model seçimlerinde görünür. Mevcut profilde kapalıysa **Settings → Providers & Keys** altında **ChatGPT Pro · Codex CLI** seçeneğini etkinleştir. Oturumu kontrol etmek için **Test connection** düğmesine bas. Gladron, Codex'i gerektiğinde başlatır. Girişten sonra terminali kapatabilirsin.

### Arayüz önizlemesi

Yeni açılmış yerel bir uygulama oturumunda Project Hub, proje oluşturma formunu ve boş proje listesini gösterir.

![İlk açılışta Gladron Core Project Hub](docs/images/current-project-hub.png)

Örnek projeyle Prompt Studio ve yerel Ayarlar penceresi.

![Örnek projeyle Prompt Studio](docs/images/current-prompt-studio.png)

![Gladron Core Ayarları](docs/images/current-settings.png)

### Sorun giderme

- **Uygulama başlamıyor.** `%LOCALAPPDATA%\Gladron\logs\startup-doctor.txt` dosyasını ve aynı `logs` klasöründeki `launcher-crash.txt` dosyasını kontrol et. `GLADRON_DATA_DIR` ayarlıysa günlükler o dizinin altındaki `logs` klasöründedir.
- **Arayüz açılmıyor.** `frontend` klasöründe `npm.cmd run build` çalıştır ve `frontend/dist/index.html` dosyasının oluştuğunu kontrol et. Gladron varsayılan portta çalışırken arka ucu ayrıca denetlemek için `http://127.0.0.1:8420/api/health` adresini aç.
- **npm `EBADENGINE` bildiriyor.** Bağımlılıkları yeniden kurmadan önce terminalde yukarıda belirtilen Node.js sürümünün kullanıldığını doğrula.
- **Sağlayıcı veya CLI çalışanı kullanılamıyor.** Ayarlar’dan aracın kurulumunu, oturumunu ve tanılama sonucunu kontrol et. Sağlayıcıyı yapılandırmadan da projeyi açıp inceleyebilirsin.

### Kaldırma

Gladron’u kapat ve saklamak istediğin yerel verileri yedekle. Önce kaldırma işlemlerini önizle:

```powershell
powershell -File scripts/uninstall.ps1 -WhatIf
```

Yönetilen kancaları, araç ortamlarını ve zamanlanmış görevleri kaldırmak için betiği `-WhatIf` olmadan çalıştır. Uygulama veri dizinini silmek için istendiğinde `DELETE` yaz. Varsayılan veri dizini `%LOCALAPPDATA%\Gladron` konumudur ve `GLADRON_DATA_DIR` ile değiştirilebilir. Gladron kimlik bilgilerini Windows Kimlik Bilgileri Yöneticisi’nden de kaldırmak için `-RemoveCredentials` seçeneğini ekle. Ayrı oluşturulmuş kısayolları ve yerel kopyayı yedekledikten sonra kaldırabilirsin.

### Kütüphaneler ve kaynak projeler

Uygulama kaynak kodu [MIT Lisansı](LICENSE) ile yayımlanır. Üçüncü taraf varlıkların ve araçların koşulları [üçüncü taraf bildirimlerinde](THIRD_PARTY_NOTICES.md) açıklanır.

Gladron Core aşağıdaki kaynak projeleri kullanır. Sabitlenen sürümler, varlıkların kaynakları ve lisans metinleri [üçüncü taraf bildirimlerinde](THIRD_PARTY_NOTICES.md) ve [teknoloji kilidinde](tech-lock.json) yer alır.

#### Arka uç ve veri

- Yerel HTTP ve WebSocket sunucusu · [FastAPI](https://github.com/fastapi/fastapi), [Uvicorn](https://github.com/Kludex/uvicorn).
- Modeller, sözleşmeler ve şemalar · [Pydantic](https://github.com/pydantic/pydantic), [jsonschema](https://github.com/python-jsonschema/jsonschema).
- SQLite kalıcılığı ve şema geçişleri · [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy), [Alembic](https://github.com/sqlalchemy/alembic).
- Eşzamansız HTTP ve WebSocket iletişimi · [HTTPX](https://github.com/encode/httpx), [websockets](https://github.com/python-websockets/websockets).
- Windows kimlik bilgileri, dosya izleme ve süreç incelemesi · [keyring](https://github.com/jaraco/keyring), [watchdog](https://github.com/gorakhargosh/watchdog), [psutil](https://github.com/giampaolo/psutil).
- Sistem tepsisi, görüntü işleme ve Windows bildirimleri · [pystray](https://github.com/moses-palmer/pystray), [Pillow](https://github.com/python-pillow/Pillow), [Windows-Toasts](https://github.com/DatGuy1/Windows-Toasts).

#### Ön yüz ve masaüstü

- Arayüz, statik tipler, geliştirme sunucusu ve derleme · [React](https://github.com/react/react), [TypeScript](https://github.com/microsoft/TypeScript), [Vite](https://github.com/vitejs/vite), [@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react).
- Stiller, istemci durumu ve ikonlar · [Tailwind CSS](https://github.com/tailwindlabs/tailwindcss), [PostCSS](https://github.com/postcss/postcss), [Zustand](https://github.com/pmndrs/zustand), [Lucide](https://github.com/lucide-icons/lucide).
- Kod ve fark düzenleyicisi · [Monaco Editor](https://github.com/microsoft/monaco-editor), [@monaco-editor/react](https://github.com/suren-atoyan/monaco-react).
- Çalışma alanında Markdown HTML temizliği. Monaco ayrıca marked kullanır. · [DOMPurify](https://github.com/cure53/DOMPurify), [marked](https://github.com/markedjs/marked).
- Windows yerel web görünümü ve isteğe bağlı Rust başlatıcısı · [Microsoft WebView2 SDK](https://www.nuget.org/packages/Microsoft.Web.WebView2/), [Tauri](https://github.com/tauri-apps/tauri), [Serde](https://github.com/serde-rs/serde), [serde_json](https://github.com/serde-rs/json).

#### Kod analizi ve paketlenen varlıklar

- Yapısal ayrıştırma ve depo dizinleme · [Tree-sitter Python bindings](https://github.com/tree-sitter/py-tree-sitter), [Python grammar](https://github.com/tree-sitter/tree-sitter-python), [TypeScript grammar](https://github.com/tree-sitter/tree-sitter-typescript), [Graphify](https://github.com/Graphify-Labs/graphify).
- Araç ve bağlam entegrasyonu · [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk).
- Zed üzerinden alınan yazı tipleri. Genel Lucide simgeleri ve proje için üretilen tamamlanma sesi ayrıca paketlenir. · [Zed](https://github.com/zed-industries/zed), [IBM Plex Sans](https://github.com/IBM/plex), [Lilex](https://github.com/mishamyrt/Lilex).

#### Testler, denetim ve çalışma ortamları

- Python testleri, kapsama, tip denetimi, lint ve bağımlılık araçları · [pytest](https://github.com/pytest-dev/pytest), [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio), [Hypothesis](https://github.com/HypothesisWorks/hypothesis), [Coverage.py](https://github.com/coveragepy/coveragepy), [mypy](https://github.com/python/mypy), [Ruff](https://github.com/astral-sh/ruff), [uv](https://github.com/astral-sh/uv).
- Ön yüz testleri, tarayıcı otomasyonu ve lint · [Vitest](https://github.com/vitest-dev/vitest), [Testing Library](https://github.com/testing-library/react-testing-library), [jsdom](https://github.com/jsdom/jsdom), [Playwright](https://github.com/microsoft/playwright), [ESLint](https://github.com/eslint/eslint), [typescript-eslint](https://github.com/typescript-eslint/typescript-eslint).
- Statik analiz, bağımlılık açıkları ve sır taraması · [Bandit](https://github.com/PyCQA/bandit), [pip-audit](https://github.com/pypa/pip-audit), [Gitleaks](https://github.com/gitleaks/gitleaks), [Semgrep](https://github.com/semgrep/semgrep).
- Çalışma ortamı ve Git araçları · [Python](https://github.com/python/cpython), [Node.js](https://github.com/nodejs/node), [Git for Windows](https://github.com/git-for-windows/git).

### Belgeler

- [Mimari](docs/ARCHITECTURE.md) · [Güvenlik](docs/SECURITY.md) · [İşletim kılavuzu](docs/RUNBOOK.md)
- [Arayüz sözleşmeleri](docs/INTERFACES.md) · [Kararlar](docs/DECISIONS.md) · [Türkçe kullanım kılavuzu](docs/KULLANIM_KILAVUZU.md)
