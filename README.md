# Gladron Core

[English](#english) · [Türkçe](#türkçe)

## English

[Architecture](#architecture) · [Requirements](#requirements) · [Installation and build](#quick-start-and-build) · [Usage](#usage) · [Troubleshooting](#troubleshooting) · [Uninstall](#uninstall) · [Upstream projects](#upstream-projects) · [Documentation](#documentation)

Gladron Core is a local-first Windows workspace for AI-assisted software development. Use the chat workspace for individual tasks or define a module dependency graph for a project. The module pipeline prepares worker context, runs verification gates, and surfaces failures and approval requests for operator review.

### Architecture

- **Local API.** A FastAPI backend serves HTTP and WebSocket endpoints on loopback. The launch flow provides a per-session bearer token. The security documentation describes origin and host validation and WebSocket authentication.
- **Project execution.** The Commander schedules modules in dependency order and uses Git branches and isolated worktrees for module execution and verification. The configured gates check contracts, code quality, tests, dependencies, and secrets. A blocked run can be inspected from Triage.
- **Credentials.** Provider credentials are stored through Python keyring in Windows Credential Manager, backed by Windows Data Protection API (DPAPI). Backend environment and log handling are documented in the security model.
- **Code map.** The Code Map indexes supported repositories for symbol and relationship queries. Graphify runs as a separately managed provider. The built-in parsers can supply structural information when configured. Worker requests to a remote model or external CLI are subject to the selected provider's configuration.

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

Gladron Core, yapay zekâ destekli yazılım geliştirme için Windows üzerinde çalışan, yerel öncelikli bir çalışma ortamıdır. Tekil işler için sohbet alanını kullanabilir, proje çalışmaları için modül bağımlılık grafiği tanımlayabilirsin. Modül iş akışı, CLI çalışanlarına bağlam hazırlar, doğrulama kontrollerini çalıştırır ve inceleme gerektiren hataları ve onayları gösterir.

### Mimari

- **Yerel API.** FastAPI arka ucu HTTP ve WebSocket uç noktalarını geri döngü adresinde sunar. Başlatıcı oturuma özel bir bearer belirteci sağlar. Origin ve Host doğrulaması ile WebSocket kimlik doğrulamasının ayrıntıları güvenlik belgesindedir.
- **Proje yürütme.** Commander, modülleri bağımlılık sırasına göre planlar ve yürütme ile doğrulama için Git dalları ve yalıtılmış worktree’ler kullanır. Yapılandırılan kontroller sözleşmeleri, kod kalitesini, testleri, bağımlılıkları ve sırları denetler. Engellenen çalıştırmaları Triage panelinden inceleyebilirsin.
- **Kimlik bilgileri.** Sağlayıcı kimlik bilgileri Python keyring aracılığıyla Windows Kimlik Bilgileri Yöneticisi’nde saklanır. Windows bu depolamayı Data Protection API (DPAPI) ile korur. Ortam ve günlük işleme kuralları güvenlik belgesinde açıklanır.
- **Kod haritası.** Code Map, desteklenen depoları sembol ve ilişki sorguları için dizinler. Graphify ayrı yönetilen bir sağlayıcıdır. Uygun yapılandırmayla yerleşik ayrıştırıcılar da yapısal bilgi sağlar. Uzak modele veya harici CLI aracına yapılan istekler seçilen sağlayıcının yapılandırmasına bağlıdır.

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
