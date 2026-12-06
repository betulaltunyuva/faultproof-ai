# Gemini API anahtarı güvenlik denetimi

Tarih: 2026-12-03. Kapsam: yerel Git deposu, `origin` uzak deposu (erişilebildiği kadarıyla), çalışma dizini, Docker ve
frontend yapılandırması, paylaşım ZIP'i. Bu raporda **hiçbir anahtar değeri yoktur**; anahtar yalnızca bellekte
karşılaştırılmış, hiçbir çıktıya yazılmamıştır. Anahtar değiştirilmedi, silinmedi, iptal edilmedi; Git geçmişi yeniden yazılmadı; push yapılmadı.

## Sonuç

> Kontrol edilebilen Git ve GitHub kaynaklarında gerçek Gemini API anahtarının açığa çıktığına dair bulgu bulunmadı.
> Anahtarın sırf bu inceleme nedeniyle değiştirilmesi gerekmiyor.

Sınır: GitHub'ın sunucu tarafındaki görünürlük ayarı kimlik doğrulamalı olarak doğrulanamadı (aşağıda BLOCKED). Bu yüzden
"repo PRIVATE" ifadesi **kanıtlanmış değil, güçlü biçimde ima edilmiş** bir sonuçtur; anahtarın güvenliği buna dayandırılmadı.

## Kontroller

| # | Kontrol | Durum | Kanıt |
|---|---|---|---|
| 1 | Repo gerçekten PRIVATE mı (kimlik doğrulamalı) | **BLOCKED** | `gh` kurulu değil. Kimlik doğrulamasız istekler (`github.com/...` ve `api.github.com/repos/...`) HTTP 404 döndü: repo herkese açık değil (ya da yok). Bu, "private" ile "yok" arasını ayırmaz; ayarı github.com → Settings → General → Danger Zone'dan gözle teyit edin. |
| 2 | Yerel Git ↔ GitHub bağlantısı | PASS | Tek remote `origin` = `https://github.com/betulaltunyuva/faultproof-ai.git`. `git ls-remote` (saklı kimlik bilgisiyle) uzak `main` = yerel `HEAD` (aynı commit karması); uzakta başka dal/ref yok (`HEAD`, `refs/heads/main`). |
| 3 | `.env` Git tarafından takip ediliyor mu | PASS | `git ls-files --error-unmatch .env` → izlenmiyor. Takipte yalnızca `.env.example` var (değer içermiyor). |
| 4 | `.gitignore` | PASS | `.env` ve `.env.*` (`!.env.example` hariç), `*.db`, `*.sqlite*`, `.venv/`, `node_modules/`, `dist/`, `experiments/results/*` dışlanıyor (`git check-ignore` ile doğrulandı). |
| 5 | `.env` hiçbir commit'te var mı | PASS | Tüm geçmişte (16 commit, tüm dallar + reflog) `.env` adlı yol yok; yalnızca `.env.example`. |
| 6 | Gerçek anahtar geçmişte var mı | PASS | Anahtarın tam değeri, 16 commit'in her blob'unda ve commit mesajlarında arandı: **0 eşleşme**. |
| 7 | Anahtar başka dosyada açığa çıkmış mı | PASS | Çalışma dizininde (izlenmeyen/ignore edilen dosyalar, `__pycache__`, `.pytest_cache`, `dist`, veritabanları dahil; `.venv`/`node_modules` hariç) anahtar yalnızca `.env` içinde. |
| 8 | Anahtar-biçimli (secret-shaped) dizeler | PASS | Desenler: `AIza…`, `AQ.…` (bu hesabın anahtar biçimi), `sk-…`, özel anahtar blokları, `ghp_`/`github_pat_`. Tek eşleşen dosya `backend/tests/test_incident_memory.py` (+ `test_ai_resilience.py` ve onların `.pyc` dosyaları): bunlar **bilerek uydurulmuş sahte** test anahtarları (`AIzaSyA1B2…`, `sk-abcdefghij…`, `…DUMMYKEY…`); redaksiyon testleri içindir, gerçek değil. |
| 9 | Kimlik bilgisi atamaları (`API_KEY=`, `TOKEN=`, `SECRET=`, `PASSWORD=` + değer) | PASS | Geçmişte eşleşme yok. |
| 10 | Anahtar yalnızca backend'de mi kullanılıyor | PASS | `LLM_API_KEY` yalnızca `settings.py` (ortam değişkeninden okur) → `create_provider` → `GeminiProvider` (başlık `x-goog-api-key`; URL'ye konmaz). Kaynak kodda sabit değer yok. |
| 11 | Frontend'e / tarayıcıya sızıntı | PASS | `frontend/src`, `vite.config.ts`, `index.html` içinde `api_key`, `VITE_*`, `import.meta.env`, `process.env` kullanımı yok; üretim derlemesinde (`dist`) anahtar yok (madde 7). |
| 12 | Docker / Compose | PASS | `compose.yaml` ve `compose.chaos.yaml` `env_file` kullanmıyor, anahtar geçmiyor; build bağlamları (`demo-apps/*`) `.env` içermiyor. |
| 13 | Log / hata mesajı / HTTP yanıtı riski | PASS (not) | `GeminiProvider.__repr__` anahtarı göstermez; her hata mesajı anahtarı değeriyle maskeler; birim testleri sunucu anahtarı yansıtsa bile sızmadığını doğrular. `/api/llm/status` yalnızca sayaç ve maskelenmiş son hatayı döndürür. Küçük not aşağıda. |
| 14 | Git geçmişi ve uzak depo eksiksiz kontrol edilebildi mi | **BLOCKED** (kısmen) | Yerel geçmiş eksiksiz tarandı. Uzak `main` yerel `HEAD` ile aynı commit olduğundan uzaktaki içerik taranan içerikle aynıdır. Doğrulanamayanlar: GitHub tarafı önbellekleri, silinmiş ama erişilebilir eski nesneler, fork'lar, PR/issue metinleri, Actions günlükleri (`gh` yok, depoya web erişimi yok). |
| 15 | Harici tarama servisi | PASS | Hiçbir veri dışarı gönderilmedi; tarama yerel, kendi yazdığım betikle yapıldı (gitleaks/trufflehog kurulu değil). |
| 16 | Güvenli ZIP | PASS | `scripts/make_share_zip.py` eklendi (aşağıda). Çıktı: 204 dosya, 361 KiB; `.env` yok, veritabanı/log/arşiv/`.venv`/`node_modules` yok, anahtar değeri yok. Betik, `.env` ve anahtar-biçimli dize içeren kasıtlı kötü bir arşivi reddettiği bir olumsuz testle de sınandı. |

## ZIP oluşturma

```powershell
backend\.venv\Scripts\python.exe scripts\make_share_zip.py          # -> ..\faultproof-ai-share.zip
```

Dosya listesi `git ls-files --cached --others --exclude-standard` ile alınır (yani `.gitignore` geçerlidir); ayrıca `.env*`
(`.env.example` hariç), `.claude/`, günlükler, veritabanları, arşivler, önbellekler ve `experiments/results/` her zaman dışlanır.
Oluşan ZIP taranır; sorun varsa ZIP silinir ve çıkış kodu 1 olur. Tarama: `.env` girdisi, yasak dosya türü, yerel anahtarın tam değeri,
test klasörü dışındaki anahtar-biçimli dizeler.

## Bulgular ve önerilen düzeltmeler

Gerçek bir güvenlik sorunu (FAIL) bulunmadı. İyileştirme önerileri:

1. **Düşük:** `MeteredProvider` ve `app/memory/signature.py` içindeki maskeleme desenleri `AIza…` biçimine göre yazılmış; bu hesabın anahtarı
   `AQ.…` biçiminde olduğundan **desenle** yakalanmaz. Bugün risk yok (anahtar bu yollardan geçmiyor; Gemini hata mesajları anahtarı zaten
   tam değerle maskeliyor), ama savunmayı derinleştirmek için `AQ.…` desenini eklemek iyi olur. İstenmediği için kod değiştirilmedi.
2. **Orta/süreç:** Repo görünürlüğünü GitHub arayüzünden gözle doğrulayın ve `gh` kurup (`gh repo view --json visibility`) kimlik doğrulamalı teyit edin.
3. **Süreç:** Paylaşım ZIP'lerini yalnızca `scripts/make_share_zip.py` ile üretin; elle sıkıştırmayın.
4. **Süreç:** `.git` klasörünü ZIP'e koymayın (betik koymaz); geçmiş gerekiyorsa taranmış bir `git bundle` kullanın.
5. **Not:** Denetim sırasında terminale yalnızca anahtarın uzunluğu ve ilk/son 2 karakteri (maskeli) yazıldı; bu bir sızıntı sayılmaz, ama bilmeniz için belirtilir.

## Yeni geliştirmelere geçiş

Güvenlik açısından geçilebilir: bilinen bir sızıntı yok, anahtar yalnızca `.env` içinde ve `.gitignore` ile korunuyor. Geçmeden önce yalnızca
madde 1'in (GitHub'da görünürlük teyidi) elle yapılması önerilir; bu, anahtarın değiştirilmesini gerektirmez.
