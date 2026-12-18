# Gladron Core — Kapsamlı Türkçe Kullanım ve Proje Geliştirme Kılavuzu

Bu kılavuz, **Gladron Core** masaüstü geliştirme ortamını en yüksek verim, en düşük token/kota maliyeti ve en yüksek kod kalitesiyle nasıl kullanacağınızı adım adım açıklar.

---

## 1. İki Çalışma Modu: "Full Sohbet Modu" vs "Otonom Pipeline Modu"

Gladron Core içinde iki farklı geliştirme yöntemi vardır. İkisini tek başına veya birlikte kullanabilirsiniz:

### A) Full Sohbet Modu (Şu An Kullandığınız Yöntem — %90 Günlük İşler İçin İdeal)
Orta alandaki sohbet kutusundan (`Agent (Edit)` veya `Ask` modunda) doğrudan prompt yazarak ilerlediğiniz moddur.

**Arka planda otomatik çalışanlar:**
- **Agent Beyni (`.gladron_brain/`):** Her mesajınızda `Rules.md` (kendi eklediğiniz kurallar dahil), `CONVENTIONS.md` ve `PROJECT_ANALYSIS.md` otomatik okunur.
- **Kod Haritası (Graphify + Tree-sitter + AST):** Projenin giriş noktaları (`entry points`), ana modülleri, dil dağılımı ve sembol haritası (~480 token'lık sıkıştırılmış özet olarak) her mesaja otomatik eklenir.
- **Akıllı Geçmiş Sıkıştırma (4.000 Token Bütçesi):** Son **6 mesaj turu** birebir tam çözünürlükte gönderilir; daha eski mesajlardaki uzun kod blokları otomatik özetlenerek hem kalite korunur hem de kota israfı önlenir.
- **Gerçek Dosya Düzenleme ve Test Koşturma (`Agent (Edit)` modu):** Sohbetteki ajan doğrudan repo içinde çalıştığı için dosyaları düzenler, `pytest` / `ruff` / `mypy` / `vitest` / `tsc` testlerini çalıştırır ve hataları kendi kendine düzeltip sonucu yazar.

**Sohbet modunda otomatik ÇALIŞMAYAN (sadece sağ panelden tetiklenen) kısım:**
- Üstteki `1. Project → 2. Goal & Plan → 3. Coding → 4. Testing → 5. Ready` çubuğu ve sağdaki `Plan & Review` çekmecesi, **Otonom Modül Pipeline'ı** (`Orchestrator`) içindir. Siz sadece sohbetten yazıştığınızda o 5 aşamalı otonom durum makinesi (FSM) kendi kendine devreye girmez; ajan sizin promptta istediğiniz kodlama ve testleri doğrudan sohbette yapar.

---

### B) Otonom Modül Pipeline Modu (Büyük Özellikler ve Sıfırdan Projeler İçin)
Bir projeyi veya büyük bir özelliği 5–15 alt modüle bölüp sistemin sırayla kodlamasını, izole `git worktree` sandbox'ında test etmesini ve doğrulamasını istediğinizde kullanılır:
1. Sağ üstten **`Plan & Review`** çekmecesini açın.
2. **`Project Inception & Spec`** sekmesine proje raporunuzu/isterlerinizi yapıştırın (veya `.md`/`.txt` yükleyin).
3. **`Decompose`** (veya 5 adımlı `Start Inception` sihirbazı: *1 Report → 2 Stack challenge → 3 Decisions → 4 Footprint & ADRs → 5 Plan*) ile işi modüllere bölün.
4. **`Plan Review`** sekmesinde üretilen modülleri ve kabul kriterlerini (`Acceptance Criteria`) onaylayın.
5. Sohbet kutusunun üstündeki **`Start / Resume`** butonuna basın.
   - **`Auto-Pilot (Turbo)`** açıksa modülleri sırayla kendi bitirir.
   - **`Manual Review`** seçiliyse her modül bittiğinde durup sizin **`Approve & next`** onayınızı bekler.

---

## 2. Sağ Üstteki 6 Buton Ne İşe Yarar? Hangilerini Kullanmalısınız?

| Buton | Ne İşe Yarar? | Ne Zaman Kullanmalısınız? |
| :--- | :--- | :--- |
| **`Re-Analyze`** | Projeyi baştan tarar; kod haritasını (Codemap), dil/dosya sayılarını ve `.gladron_brain/PROJECT_ANALYSIS.md` özetini günceller. | Projede çok sayıda yeni dosya/klasör oluşturduğunuzda veya büyük bir mimari değişiklik yaptığınızda **1 kez** basın. |
| **`Plan & Review`** | Sağda açılan planlama çekmecesidir. İki sekmesi vardır: `Plan Review` (modül listesi) ve `Project Inception & Spec` (rapor/spec yükleme, 5 adımlı mimari sorgulama ve altta *Feedback & Corrections Log*). | Sadece sohbetten gidiyorsanız **kullanmak zorunda değilsiniz** (`Close` ile kapatıp ekranı tam genişlik sohbet olarak kullanabilirsiniz). Büyük bir işi modüllere bölmek istediğinizde açın. |
| **`Pipeline`** | Otonom modül ağacını (DAG), hangi modülün çalıştığını/geçtiğini, kaçıncı denemede (`attempt`) olduğunu ve test kapısı (`gate`) sonuçlarını gösterir. | Sadece `Start / Resume` ile otonom modül çalıştırırken takip için kullanın. |
| **`Brain`** | Projenin hafızasıdır: `Rules.md` (kalıcı kurallar), `CONVENTIONS.md`, mimari kararlar (`ADRs`) ve kural önerileri burada görünür ve düzenlenir. | **Aktif kullanın.** Ajana her seferinde tekrar etmek istemediğiniz kuralları (ör. *"Çıktıları 200 karakter altında tut"*, *"Her zaman ruff çalıştır"*) buraya ekleyin; her sohbette otomatik uygulanır. |
| **`Code Map`** | Graphify / Tree-sitter tarafından çıkarılan modül ve sembol bağımlılık grafiğini, düğüm (`node`) ve kenar (`edge`) istatistiklerini ve etki alanını (`blast radius`) gösterir. | Projenin kod haritasının güncel (`OK`) olduğundan emin olmak veya bir dosyanın neleri etkilediğini görmek istediğinizde açın. |
| **`Radar`** | `tech-lock.json` içindeki kütüphanelerin sürüm, güvenlik açığı (CVE) ve güncelleme önerilerini (`TechIntel`) izler. | Haftada bir veya yeni kütüphane eklediğinizde bağımlılık sağlığını kontrol etmek için bakın. |

---

## 3. Alt Çubuk, Sol Menü ve Özel Paneller

- **Sohbet Kutusu Alt Çubuğu (Composer):**
  - **`+` Butonu:** `Plan & Review` (`Project Inception & Spec`) çekmecesini hızlı açar.
  - **Model Seçici (`Gemini 4 Neon` vb.) & Seviye (`Low / Medium / High / XHigh`):** Sohbetin hangi model ve düşünme derinliğiyle çalışacağını seçer.
  - **`Agent (Edit)` vs `Ask`:**
    - `Agent (Edit)`: Dosya oluşturabilir, düzenleyebilir, silebilir ve komut/test çalıştırabilir.
    - `Ask`: Salt-okunur (read-only) soru-cevap ve analiz modudur; dosyalara dokunmaz.
  - **`Turbo` (Auto-Pilot) vs `Manual Review`:** Otonom çalışmada onay politikasını belirler.
- **Mesaj Üzerinde Sağ Tık / Hover Aksiyonları:**
  - Herhangi bir mesaja sağ tıklayarak (veya üzerindeki butonlarla) **Copy selection**, **Copy message**, **Quote / Reply**, **Reuse / Edit prompt** ve **Share / Export (.md)** işlemlerini yapabilirsiniz. Kod bloklarının sağ üstündeki **Copy** butonuyla kodu tek tıkla kopyalayabilirsiniz.
- **Sol Menüdeki Özel Görünümler:**
  - **`Automations & Brain`:** Zamanlanmış görevler, iş akışı aşamaları ve hızlı `Rules.md` düzenleyicisi.
  - **`Gladron Core Update & Bug Fix` (`Self-Update`):** Uygulamanın kendi çalışma hatalarını (`Error Ledger`) yakalayan, **Analyze & Deep System Scan** ile kendi kaynak kodunu teşhis eden ve **Rebuild & Restart App** ile `GladronCore.exe`'yi canlı derleyip yeniden başlatan kendi-kendini-onarma merkezidir.

---

## 4. API Key vs CLI: Neyi Bağlamalısınız?

Gladron Core üç çalışma modunu (`Settings → Execution Mode`) destekler:
1. **`CLI-Only` veya `Hybrid` (Önerilen — En Ekonomik ve Güçlü Mod):**
   - Bilgisayarınızda kurulu olan **Antigravity CLI (`agy`)**, **Gemini CLI (`gemini`)** veya **OpenCode (`opencode`)** üzerinden çalışır.
   - `Agent (Edit)` modunda CLI kendi araçlarıyla doğrudan dosyaları okuyup düzenlediği için **ekstra API anahtarına ihtiyacınız yoktur**; mevcut CLI aboneliğiniz/kotanız kullanılır.
2. **`API-Only` veya `Hybrid` içinde Doğrudan API Anahtarları (`Settings → API Keys`):**
   - **Google Gemini API Key (`llm.gemini`)**, **Anthropic**, **OpenAI**, **OpenRouter**, **DeepSeek**, **Groq** veya yerel **Ollama** bağlayabilirsiniz.
   - **Ne işe yarar?** Doğrudan REST API üzerinden hızlı soru-cevap (`Ask` modu), model fiyat/katalog senkronizasyonu, `Inception / Decompose / Preflight / Summarize` gibi yapılandırılmış JSON şeması gerektiren arka plan adımlarında çok hızlı yanıt almanızı sağlar.

---

## 5. Yeni Bir Projeyi Sıfırdan veya Mevcut Kodla Geliştirme Akışı (En İyi Pratik)

1. **Projeyi Ekleyin:** Sol üstten **`+ New Project`** ile mevcut klasörünüzü seçin (veya yeni klasör oluşturun).
2. **Otomatik Analizi Bekleyin (10–20 sn):** Sistem otomatik olarak kod haritasını çıkarır ve `.gladron_brain/` dosyalarını oluşturur.
3. **`Brain` Çekmecesinden Kurallarınızı Kontrol Edin:** Projeye özel kurallarınız varsa `Brain` çekmecesinden ekleyin.
4. **Geliştirmeye Başlayın:**
   - **Hızlı/Doğrudan Geliştirme (Full Sohbet):** Sağdaki `Plan & Review` çekmecesini `Close` ile kapatın. `Agent (Edit)` modunda doğrudan ne istediğinizi yazın.
   - **Büyük Mimari Geliştirme:** `Plan & Review` çekmecesini açıp spec dosyanızı yükleyin, `Decompose` ile modüllere bölün ve `Start / Resume` ile adım adım ilerleyin.
5. **Büyük Değişikliklerden Sonra:** Çok sayıda yeni dosya eklendiyse sağ üstten **`Re-Analyze`** butonuna basarak kod haritasını tazeleyin ve düzenli olarak `git commit` alın.
