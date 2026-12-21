<div align="center">
  <img src="gladron_core_logo.png" alt="Gladron Core" width="210" />
  <h1>Gladron Core v2</h1>
  <p><strong>Local-first Windows workspace for AI-assisted development, multi-IDE memory orchestration, and strict quality enforcement.</strong></p>
  <p>
    <a href="#english">English</a> · <a href="#türkçe">Türkçe</a>
  </p>
</div>

---

## English

[Architecture](#architecture) · [AI Providers](#ai-providers) · [Requirements](#requirements) · [Quick Start & Build](#quick-start--build) · [Usage](#usage) · [Troubleshooting](#troubleshooting) · [Uninstall](#uninstall) · [Upstream Projects](#upstream-projects) · [Documentation](#documentation)

Gladron Core v2 is a local-first Windows desktop application combining **Gladron Brain Studio** and **Gladron Core Inspector** with a compiled Rust edge binary (**`gladron-edge`**, `<5 MB`). It unifies portable `.devbrain/` memory, AST/SARIF code intelligence, mandatory multi-pass AI auditing, and strict technical guardrails across **6 IDEs**: **Antigravity, Codex, Claude Code, Gemini CLI, Cursor, and OpenCode**.

### Architecture

- **Dual-panel native desktop UI.** Switch between **Gladron Brain Studio** (fleet management, 6-IDE adapter matrix, single-button Deep Analyze / AI Synthesize / Integrate pipeline, Tech Radar, Findings, and Memory Inspector) and **Gladron Core Inspector** (`.devbrain/` browser, hook JSONL audit logs, and MCP tools/skills).
- **Compiled Rust `gladron-edge` binary (`<5 MB`).** Executes synchronous `<15 ms` lifecycle hooks, dual-era MCP (`2026-07-28` + `2025-11-25`) with `SEP-2640` skills, multi-signal Reciprocal Rank Fusion (`RRF`, `k=60`) memory recall with Turkish/English glossary expansion, redaction-first `>4 KB` SQLite FTS5 command output externalization (`gladron_query_output`), and SQLite WAL / FTS5 health probing.
- **Strict mandatory enforcement (all 6 IDEs).** Rules in `.devbrain/policy.json` are technically enforced by `gladron-edge`: blocks `git push`, destructive shell commands (`rm -rf /`, `git reset --hard`, `git clean -f`, pipe-to-shell, `DROP DATABASE`), `.env` and outbound secret exfiltration, secrets/`<private>` blocks/Trojan Source bidi Unicode in writes, `TODO`/`FIXME`/`NotImplementedError`/`todo!()` stubs, bare `# type: ignore`, `@ts-ignore`, and test skips.
- **Phase A deterministic code intelligence & SARIF scanners.** Builds Tree-sitter AST CodeMaps, PageRank `REPO_MAP.md`, `%LOCALAPPDATA%` SQLite FTS5 + git co-change indexes, Live Tech Radar + OSV CVE checks, and built-in zero-dependency scanners for GitHub Actions security, SQL/RLS tenant isolation (`ENABLE ROW LEVEL SECURITY`, permissive `USING (true)`, `SECURITY DEFINER`), hidden bidi Unicode, bare `except:`, and circular imports — plus automatic detection for `ruff`, `ty`, `cargo-deny`, `zizmor`, and `oxlint`.
- **Phase B multi-pass AI audit & non-destructive Brain synthesis.** Runs read-only analysis over a cryptographic nonce-isolated, risk-weighted repository dossier with deterministic `0–100` risk scoring, an anti-weakening diff guard, automatic **Cross-Model Skeptic** verification when two distinct model families are configured, and non-destructive marker-block merging into `.devbrain/` (`Core.md`, `Rules.md`, `Glossary.md`, `knowledge/architecture.md`) plus 4 curated AAIF skills (`gladron-verify`, `gladron-impact-review`, `gladron-test-integrity`, `gladron-boundary-review`).
- **Local-only security & credentials.** FastAPI loopback server with per-session Bearer tokens; all provider API keys are stored via Python `keyring` in Windows Credential Manager (DPAPI) and never written to repo files or browser storage.

### AI Providers

Gladron Brain requires at least one configured AI provider (API key, CLI subscription, or local Ollama model) before running the single-button integration pipeline. Configure providers in **Settings → Providers & Keys**:

| Provider Type | Supported Options | Setup |
| --- | --- | --- |
| **API Keys** | Anthropic, OpenAI, Google Gemini API, DeepSeek, Zhipu GLM, xAI, Mistral, Qwen, Groq, OpenRouter | Paste API key in **Settings → Providers & Keys** (stored in Windows Credential Manager) and click **Test connection**. |
| **CLI Subscriptions** | Claude Code CLI, Codex CLI | Install the CLI locally and complete its one-time login command; Gladron detects the active CLI automatically. |
| **Local Models** | Ollama | Run a local Ollama server; Gladron lists installed models automatically. |
| **Cross-Model Verification** | Any 2 distinct model families (e.g. Anthropic + OpenAI or Gemini + Codex) | Automatically runs a read-only skeptic pass on high/critical findings to eliminate false positives. |

### Requirements

- Windows 11 x64, PowerShell, and WebView2 Runtime.
- Python **3.11.9** x64, Node.js **24.14.0** (with npm), and Git for Windows **2.51.1.windows.1** on `PATH` (exact pins recorded in [tech-lock.json](tech-lock.json)).
- Rust **1.95.0** with Windows MSVC build tools for building `gladron-edge` (and optional Tauri **2.2.0** supervisor in [src-tauri/Cargo.toml](src-tauri/Cargo.toml)).
- Windows .NET Framework x64 C# compiler and WebView2 SDK (auto-located by [scripts/build_exe.ps1](scripts/build_exe.ps1)) for building `GladronCore.exe`.

### Quick Start & Build

Clone the repository and run the setup steps from the repository root in PowerShell:

```powershell
# 1. Build and install the Rust edge binary (<5 MB)
cargo build --release -p gladron-edge
.\target\release\gladron-edge.exe install

# 2. Set up the Python backend environment
python -m venv backend/.venv
.\backend\.venv\Scripts\python.exe -m pip install --require-hashes -r backend/requirements.lock

# 3. Build the React frontend
Push-Location frontend
npm.cmd ci --ignore-scripts
npm.cmd run build
Pop-Location
```

Launch the desktop app from the repository root:

```powershell
.\scripts\start_gladron.bat
```

Or run `powershell -NoProfile -File scripts/start_gladron.ps1`.

**Development mode (hot reload):** start the backend in one PowerShell window (keep the printed token private) and Vite in another:

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m app --port 8420 --print-token
```

```powershell
Set-Location frontend
npm.cmd run dev
```

Open `http://127.0.0.1:5173/#token=<session-token>` in a local browser.

**Windows executable build:** produces `GladronCore.exe` after staging frontend assets:

```powershell
powershell -File scripts/build_exe.ps1
```

### Usage

1. **Configure AI.** Open **Settings → Providers & Keys** and add at least one API key, CLI subscription, or local Ollama provider.
2. **Attach a repository.** In **Gladron Brain Studio**, choose a local repository folder using the folder picker or path input.
3. **Select target IDEs.** Choose any combination of the 6 supported IDEs (existing custom `.devbrain/` files, custom hooks, and third-party MCP servers are preserved non-destructively, and legacy Python DevBrain plugins are archived automatically).
4. **Run single-button integration.** Click **Deep Analyze, AI Synthesize & Integrate**. Gladron runs Phase A (AST CodeMap, RepoMap, SARIF scanners, Live Tech Radar), Phase B (read-only AI audit + Cross-Model Skeptic + Brain synthesis), non-destructive 6-IDE sync, and live Verify-Until-GREEN checks.
5. **Review & verify.** Inspect the **Health**, **Tech Radar**, **Findings** (with `0–100` risk scores and approval-gated patch review), and **Memory** tabs. Use **Rollback** at any time to restore the pre-sync snapshot.

### Troubleshooting

- **App fails to start.** Inspect `%LOCALAPPDATA%\Gladron\logs\startup-doctor.txt` and `launcher-crash.txt` (or under `GLADRON_DATA_DIR\logs` if customized).
- **UI unavailable.** Run `npm.cmd run build` inside `frontend` and verify `frontend/dist/index.html` exists. Check `http://127.0.0.1:8420/api/health` while running.
- **Integration button locked (`AI Provider Required`).** Configure at least one valid API key, CLI subscription, or Ollama model in **Settings → Providers & Keys**, then refresh models.
- **`gladron-edge` missing or outdated.** Rebuild and install with `cargo build --release -p gladron-edge` followed by `.\target\release\gladron-edge.exe install`.

### Uninstall

Preview managed cleanup before removing anything:

```powershell
powershell -File scripts/uninstall.ps1 -WhatIf
```

Run without `-WhatIf` to remove managed hooks, tool environments, and scheduled tasks. Enter `DELETE` when prompted to remove `%LOCALAPPDATA%\Gladron`, and pass `-RemoveCredentials` to also clear entries from Windows Credential Manager.

### Upstream Projects

- **Edge & Desktop** · [Rust](https://www.rust-lang.org/), [rusqlite](https://github.com/rusqlite/rusqlite), [clap](https://github.com/clap-rs/clap), [Tauri](https://github.com/tauri-apps/tauri), [Zed](https://github.com/zed-industries/zed).
- **Backend** · [FastAPI](https://github.com/fastapi/fastapi), [Uvicorn](https://github.com/Kludex/uvicorn), [Pydantic](https://github.com/pydantic/pydantic), [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy), [Alembic](https://github.com/sqlalchemy/alembic), [HTTPX](https://github.com/encode/httpx), [keyring](https://github.com/jaraco/keyring), [Tree-sitter](https://github.com/tree-sitter/py-tree-sitter).
- **Frontend** · [React](https://github.com/react/react), [Vite](https://github.com/vitejs/vite), [Tailwind CSS](https://github.com/tailwindlabs/tailwindcss), [Zustand](https://github.com/pmndrs/zustand), [Monaco Editor](https://github.com/microsoft/monaco-editor), [DOMPurify](https://github.com/cure53/DOMPurify), [Lucide](https://github.com/lucide-icons/lucide).

See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for full dependency licenses and provenance.

### Documentation

- [Architecture](docs/ARCHITECTURE.md) · [Security](docs/SECURITY.md) · [Operations Runbook](docs/RUNBOOK.md)
- [Interfaces](docs/INTERFACES.md) · [Decisions](docs/DECISIONS.md) · [Turkish Usage Guide](docs/KULLANIM_KILAVUZU.md)

---

## Türkçe

[Mimari](#mimari) · [Yapay Zekâ Sağlayıcıları](#yapay-zekâ-sağlayıcıları) · [Gereksinimler](#gereksinimler) · [Hızlı Başlangıç ve Derleme](#hızlı-başlangıç-ve-derleme) · [Kullanım](#kullanım) · [Sorun Giderme](#sorun-giderme) · [Kaldırma](#kaldırma) · [Kaynak Projeler](#kaynak-projeler) · [Belgeler](#belgeler)

Gladron Core v2; **Gladron Brain Studio**, **Gladron Core Inspector** ve derlenmiş Rust uç ikilisi (**`gladron-edge`**, `<5 MB`) ile Windows üzerinde yerel öncelikli çalışan bir yazılım geliştirme ve hafıza orkestrasyon ortamıdır. Taşınabilir `.devbrain/` hafızasını, AST/SARIF kod zekâsını, zorunlu çok-geçişli AI denetimini ve teknik olarak bağlayıcı kalite/güvenlik kancalarını **6 IDE** üzerinde birleştirir: **Antigravity, Codex, Claude Code, Gemini CLI, Cursor ve OpenCode**.

### Mimari

- **Çift panelli yerel masaüstü arayüz.** **Gladron Brain Studio** (proje filosu, 6 IDE adaptör matrisi, tek butonlu Deep Analyze / AI Synthesize / Integrate hattı, Tech Radar, Bulgular ve Hafıza İnceleyici) ile **Gladron Core Inspector** (`.devbrain/` görüntüleyici, hook JSONL denetim kayıtları ve MCP araç/skill listesi) arasında tek tıkla geçiş yapılır.
- **Derlenmiş Rust `gladron-edge` ikilisi (`<5 MB`).** Senkron `<15 ms` yaşam döngüsü kancaları, çift dönem MCP (`2026-07-28` + `2025-11-25`) ve `SEP-2640` yetenekleri, Türkçe/İngilizce sözlük destekli çok-sinyalli Reciprocal Rank Fusion (`RRF`, `k=60`) hatırlama, önce-redaksiyonlu `>4 KB` SQLite FTS5 çıktı haricileştirme (`gladron_query_output`) ve SQLite WAL / FTS5 sağlık denetimi sunar.
- **Zorunlu katı kural denetimi (6 IDE).** `.devbrain/policy.json` içindeki kurallar `gladron-edge` tarafından teknik olarak engellenir: `git push`, yıkıcı kabuk komutları (`rm -rf /`, `git reset --hard`, `git clean -f`, pipe-to-shell, `DROP DATABASE`), `.env` ve dışa sır sızıntısı, dosyalarda sır/`<private>`/Trojan Source gizli Unicode yazımı, `TODO`/`FIXME`/`NotImplementedError`/`todo!()` taslakları, bare `# type: ignore`, `@ts-ignore` ve test atlamaları otomatik durdurulur.
- **Faz A deterministik kod zekâsı ve SARIF tarayıcıları.** Tree-sitter AST CodeMap, PageRank `REPO_MAP.md`, `%LOCALAPPDATA%` SQLite FTS5 + git birlikte-değişim (co-change) indeksi, Canlı Tech Radar + OSV CVE kontrolü ve sıfır-bağımlılıklı yerleşik tarayıcılar (GitHub Actions güvenliği, SQL/RLS kiracı izolasyonu, gizli bidi Unicode, çıplak `except:`, dairesel importlar) çalıştırır; sistemde kuruluysa `ruff`, `ty`, `cargo-deny`, `zizmor` ve `oxlint` araçlarını otomatik ekler.
- **Faz B çok-geçişli AI denetimi ve tahribatsız Brain sentezi.** Rastgele kriptografik XML nonce ile izole edilmiş, risk-ağırlıklı depo dosyası üzerinden salt-okunur denetim yapar; deterministik `0–100` risk puanı, kalite-zayıflatma karşıtı diff filtresi, iki farklı model ailesi yapılandırıldığında otomatik **Cross-Model Skeptic** doğrulaması ve `.devbrain/` (`Core.md`, `Rules.md`, `Glossary.md`, `knowledge/architecture.md`) içine tahribatsız işaretli-blok birleştirmesi + 4 küratörlü AAIF skill (`gladron-verify`, `gladron-impact-review`, `gladron-test-integrity`, `gladron-boundary-review`) kurar.
- **Yerel güvenlik ve kimlik bilgileri.** Oturuma özel Bearer belirteçli geri döngü FastAPI sunucusu; tüm API anahtarları Python `keyring` üzerinden Windows Kimlik Bilgileri Yöneticisi'nde (DPAPI) saklanır, repo dosyalarına veya tarayıcı deposuna yazılmaz.

### Yapay Zekâ Sağlayıcıları

Tek butonlu entegrasyon hattının çalışabilmesi için en az bir yapay zekâ sağlayıcısının (API anahtarı, CLI aboneliği veya yerel Ollama modeli) yapılandırılmış olması gerekir. Sağlayıcıları **Ayarlar → Providers & Keys** bölümünden ekleyebilirsin:

| Sağlayıcı Türü | Desteklenen Seçenekler | Kurulum |
| --- | --- | --- |
| **API Anahtarları** | Anthropic, OpenAI, Google Gemini API, DeepSeek, Zhipu GLM, xAI, Mistral, Qwen, Groq, OpenRouter | **Settings → Providers & Keys** ekranına API anahtarını ekle (Windows Kimlik Bilgileri Yöneticisi'nde şifreli saklanır) ve **Test connection** ile doğrula. |
| **CLI Abonelikleri** | Claude Code CLI, Codex CLI | İlgili CLI aracını sisteme kur ve tek seferlik oturum açma komutunu çalıştır; Gladron aktif CLI'ı otomatik algılar. |
| **Yerel Modeller** | Ollama | Yerel Ollama sunucusunu başlat; Gladron kurulu modelleri otomatik listeler. |
| **Çapraz-Model Doğrulama** | Farklı ailelerden herhangi 2 sağlayıcı (ör. Anthropic + OpenAI veya Gemini + Codex) | Yüksek/kritik bulgularda otomatik salt-okunur ikinci model (Skeptic) geçişi çalıştırarak yanlış pozitifleri eler. |

### Gereksinimler

- Windows 11 x64, PowerShell ve WebView2 Runtime.
- `PATH` üzerinde Python **3.11.9** x64, Node.js **24.14.0** (npm ile) ve Git for Windows **2.51.1.windows.1** (tam kilit sürümleri [tech-lock.json](tech-lock.json) içindedir).
- `gladron-edge` derlemesi için Rust **1.95.0** ve Windows MSVC derleme araçları (isteğe bağlı Tauri **2.2.0** başlatıcısı [src-tauri/Cargo.toml](src-tauri/Cargo.toml) içindedir).
- `GladronCore.exe` derlemesi için Windows .NET Framework x64 C# derleyicisi ve WebView2 SDK ([scripts/build_exe.ps1](scripts/build_exe.ps1) tarafından otomatik bulunur).

### Hızlı Başlangıç ve Derleme

Depoyu yerel klasöre klonlayıp kök dizinde PowerShell üzerinden kurulum adımlarını sırayla çalıştır:

```powershell
# 1. Rust edge ikilisini derle ve kur (<5 MB)
cargo build --release -p gladron-edge
.\target\release\gladron-edge.exe install

# 2. Python arka uç ortamını hazırla
python -m venv backend/.venv
.\backend\.venv\Scripts\python.exe -m pip install --require-hashes -r backend/requirements.lock

# 3. React ön yüzünü derle
Push-Location frontend
npm.cmd ci --ignore-scripts
npm.cmd run build
Pop-Location
```

Uygulamayı kök dizinden başlat:

```powershell
.\scripts\start_gladron.bat
```

Alternatif olarak `powershell -NoProfile -File scripts/start_gladron.ps1` komutunu kullanabilirsin.

**Geliştirme modu (hot reload):** bir PowerShell penceresinde arka ucu (yazdırılan oturum belirtecini gizli tut), ikinci pencerede Vite'ı başlat:

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m app --port 8420 --print-token
```

```powershell
Set-Location frontend
npm.cmd run dev
```

Yerel tarayıcında `http://127.0.0.1:5173/#token=<oturum-belirteci>` adresini aç.

**Windows yürütülebilir derlemesi (`GladronCore.exe`):**

```powershell
powershell -File scripts/build_exe.ps1
```

### Kullanım

1. **AI sağlayıcısını bağla.** **Settings → Providers & Keys** ekranından en az bir API anahtarı, CLI aboneliği veya yerel Ollama sağlayıcısı yapılandır.
2. **Proje ekle.** **Gladron Brain Studio** içinde klasör seçici veya yol girişiyle yerel git deposunu ekle.
3. **Hedef IDE'leri seç.** Desteklenen 6 IDE'den istediğini aktif et (mevcut özel `.devbrain/` dosyaları, özel hook'lar ve üçüncü taraf MCP sunucuları bozulmadan korunur; eski Python DevBrain eklentileri otomatik arşivlenir).
4. **Tek butonla entegre et.** **Deep Analyze, AI Synthesize & Integrate** butonuna bas. Faz A (AST CodeMap, RepoMap, SARIF tarayıcıları, Canlı Tech Radar), Faz B (salt-okunur AI denetimi + Cross-Model Skeptic + Brain sentezi), tahribatsız 6-IDE senkronizasyonu ve canlı Verify-Until-GREEN kontrolleri otomatik tamamlanır.
5. **İncele ve doğrula.** **Health**, **Tech Radar**, **Findings** (`0–100` risk puanları ve onaylı yama inceleme) ve **Memory** sekmelerini incele. İstediğin zaman **Rollback** ile senkronizasyon öncesi yedeğe dönebilirsin.

### Sorun Giderme

- **Uygulama başlamıyor.** `%LOCALAPPDATA%\Gladron\logs\startup-doctor.txt` ve `launcher-crash.txt` günlüklerini kontrol et (`GLADRON_DATA_DIR` tanımlıysa o dizinin altındaki `logs` klasörüne bak).
- **Arayüz açılmıyor.** `frontend` klasöründe `npm.cmd run build` çalıştır ve `frontend/dist/index.html` dosyasının oluştuğunu doğrula. Çalışırken arka ucu `http://127.0.0.1:8420/api/health` adresinden kontrol edebilirsin.
- **Entegrasyon butonu kilitli (`AI Provider Required`).** **Settings → Providers & Keys** üzerinden en az bir geçerli API anahtarı, CLI aboneliği veya Ollama modeli ekle ve modelleri yenile.
- **`gladron-edge` eksik veya eski.** `cargo build --release -p gladron-edge` ve `.\target\release\gladron-edge.exe install` komutlarıyla yeniden kur.

### Kaldırma

Önce temizlik önizlemesini çalıştır:

```powershell
powershell -File scripts/uninstall.ps1 -WhatIf
```

Yönetilen kancaları, araç ortamlarını ve zamanlanmış görevleri kaldırmak için `-WhatIf` olmadan çalıştır. `%LOCALAPPDATA%\Gladron` dizinini silmek için istendiğinde `DELETE` yaz; Windows Kimlik Bilgileri Yöneticisi kayıtlarını da temizlemek için `-RemoveCredentials` parametresini ekle.

### Kaynak Projeler

- **Edge ve Masaüstü** · [Rust](https://www.rust-lang.org/), [rusqlite](https://github.com/rusqlite/rusqlite), [clap](https://github.com/clap-rs/clap), [Tauri](https://github.com/tauri-apps/tauri), [Zed](https://github.com/zed-industries/zed).
- **Arka Uç** · [FastAPI](https://github.com/fastapi/fastapi), [Uvicorn](https://github.com/Kludex/uvicorn), [Pydantic](https://github.com/pydantic/pydantic), [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy), [Alembic](https://github.com/sqlalchemy/alembic), [HTTPX](https://github.com/encode/httpx), [keyring](https://github.com/jaraco/keyring), [Tree-sitter](https://github.com/tree-sitter/py-tree-sitter).
- **Ön Yüz** · [React](https://github.com/react/react), [Vite](https://github.com/vitejs/vite), [Tailwind CSS](https://github.com/tailwindlabs/tailwindcss), [Zustand](https://github.com/pmndrs/zustand), [Monaco Editor](https://github.com/microsoft/monaco-editor), [DOMPurify](https://github.com/cure53/DOMPurify), [Lucide](https://github.com/lucide-icons/lucide).

Tüm doğrudan bağımlılıkların lisans bilgileri [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) dosyasında yer alır.

### Belgeler

- [Mimari](docs/ARCHITECTURE.md) · [Güvenlik](docs/SECURITY.md) · [İşletim Kılavuzu](docs/RUNBOOK.md)
- [Arayüz Sözleşmeleri](docs/INTERFACES.md) · [Kararlar](docs/DECISIONS.md) · [Türkçe Kullanım Kılavuzu](docs/KULLANIM_KILAVUZU.md)
