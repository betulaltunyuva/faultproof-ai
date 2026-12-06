# Feature 11 – Self-Recovery Reliability Raporu

Amaç: platformun kendi altyapı arızalarını (takılan ajan çalıştırmaları, bağımlılık kesintileri, yeniden başlatmalar) güvenli yönetmesi. Feature 5 (Crash-Proof Orchestration) yeniden yazılmadı; üzerine eklendi.

## 1. Feature 5'ten kullanılan mekanizmalar (değişmedi)
- Kalıcı run kayıtları (lease, heartbeat, sahip), LangGraph düğümleri etrafında checkpoint'ler.
- Recovery Action Ledger (`ACT-…`), servis kilitleri, `plan_resume` ve belirsiz eylemlerin `_settle_unresolved` ile çözümü, `max_resumes` sınırı.
- Yeniden başlatmada resume watcher; belirsiz Docker eylemi asla otomatik tekrarlanmaz (executor `action_status` salt-okunur sorgusu karar verir).

## 2. Feature 11 yeni eklemeler
Yeni paket `backend/app/reliability/`:
- `config.py` – tüm limitler/zaman aşımları (`FAULTPROOF_*` ortam değişkenleriyle ayarlanır).
- `runtime.py` – `ProgressTracker` (ilerleme sinyali), `DependencyTracker` + devre kesici (circuit breaker), `bounded_retry`, `scrub` (gizli bilgi temizleme).
- `store.py` – `reliability_events`, `watchdog_flags`, `reliability_probe` tabloları (düz SQL).
- `core.py` – `Admission` (kabul/geri basınç), `Reliability`, `Watchdog`.
- `health.py` – `HealthMonitor`.
- `api/reliability.py` – `/api/reliability/health|watchdog|events|breakers`.
- `scripts/supervise.py` – harici denetçi (ölü backend için yeniden başlatma).
- Frontend: `Reliability.tsx` sekmesi.

## 3. Değişen dosyalar
Yeni: `backend/app/reliability/*`, `backend/app/api/reliability.py`, `scripts/supervise.py`, `backend/tests/test_self_recovery.py`, `frontend/src/Reliability.tsx`, bu rapor.
Değişen: `agents/orchestrator.py`, `agents/durable_nodes.py`, `agents/diagnosis_agent.py`, `agents/verification_agent.py`, `tools/prometheus.py`, `tools/executor_client.py`, `llm/metered.py`, `main.py`, `api/routes.py`, `tests/conftest.py`, `frontend/src/api.ts`, `frontend/src/App.tsx`, `docs/zero_code_declared_changes.json` (çekirdek değişiklikler orada bildirildi; `zero_code_check.py verify` temiz).
Mevcut deney raporlarına dokunulmadı; commit/push yapılmadı.

## 4. Sağlık izleme mimarisi
Durumlar: HEALTHY / DEGRADED / UNAVAILABLE / UNKNOWN. Telemetri yoksa asla HEALTHY değil (UNKNOWN). Bileşenler: backend, veritabanı (gerçek yazma + geri okuma probu), orkestratör (resume/watchdog döngüsü canlı mı), ajan çalıştırmaları (çalışan/takılı), Gemini (gerçek çağrı sonuçlarından; mock hiçbir zaman sağlıklı gösterilmez; hiç istek yapılmadıysa UNKNOWN), Prometheus (`/-/ready` probu), executor (health). Özet: degraded mode ve nedenleri, bekleyen onaylar, reconcile gereken run'lar, çalışan/takılı/zaman aşımına uğrayan görevler, kabul durumu. Sonuç kısa süre önbelleğe alınır.

## 5. Watchdog ve takılı run yönetimi
- Aşama başına zaman aşımı; "takılı" = zaman aşımından uzun süre içeride hiçbir yaşam sinyali (LLM, Prometheus, executor, doğrulama probu) olmaması. Uzun ama ilerleyen iş takılı sayılmaz (yanlış alarm testi var).
- Onay bekleme izlenmez.
- Takılı durum `watchdog_flags` içinde kalıcıdır; watchdog görevi iptal eder, Feature 5 resume yolu devralır. `max_stuck_cancels` aşılırsa run `needs_attention` olur (sonsuz tekrar yok).
- Başka işçiye ait run'a dokunulmaz, yalnızca kaydedilir.
- Sahipsiz onaylar geçersiz kılınır.
- Yarım kalan recovery tekrar çalıştırılmaz; ledger ve executor karar verir.

## 6. Bağımlılık kesintilerinde davranış
- Gemini: mevcut AI dayanıklılığı; plan yoksa eylem yok; quota ile kesinti ayrı ele alınır (quota breaker'ı açmaz).
- Prometheus: bayat metrik sunulmaz; hata metninde son başarılı okuma zamanı; teşhis INCONCLUSIVE.
- SQLite: gerçek eylemden önce kalıcılık ön kontrolü; başarısızsa `recovery_refused`, `needs_attention`, eylem başlamaz.
- Executor: breaker açık/erişilemezse plan "uygulandı" diye kaydedilmez (`not_applied`), `needs_attention`.
- Birden fazla bağımlılık düşerse: durum korunur, başarı raporlanmaz, degraded mode nedenleriyle gösterilir.

## 7. Kalıcı durum ve checkpoint entegrasyonu
Watchdog yeni bir checkpoint mekanizması eklemez; iptal edilen run, Feature 5 lease'i süresi dolmuş sayılıp checkpoint'ten sürdürülür. Olaylar (`run_resumed`, `run_held_for_reconciliation`, `backend_started`, `watchdog_stuck`, `recovery_refused`, `analysis_deferred`, `analysis_rejected`) SQLite'ta tutulur.

## 8. Kendini iyileştirme mekanizmaları
Yeniden başlatma sonrası reconcile ve checkpoint'ten devam (Feature 5), takılı aşama iptali + sınırlı resume, devre kesici (3 ardışık hata → open, bekleme sonrası tek deneme, başarısız denemede bekleme ikiye katlanır), okuma işlemleri için sınırlı retry (eylemler için yok), incident başına çakışan analiz/recovery engeli. Tamamen ölen backend için `scripts/supervise.py` (sınırlı yeniden başlatma, crash-loop'ta çıkış kodu 3).

## 9. Geri basınç ve kaynak limitleri
Eşzamanlı analiz (4), sistem başına (3), bekleme listesi (100), LLM eşzamanlılığı (3), recovery slotları (2, bekleme süresi 30 sn) — hepsi yapılandırılabilir. Sistemler arası adalet: en az çalışan analizi olan sistemin bekleyeni önce başlar. Reddedilen/ertelenen görevler nedenle birlikte olay olarak kaydedilir; reddedilen incident'lar DB'de açık kalır ve süpürülür; sessiz kayıp yok. Mesaj kuyruğu altyapısı eklenmedi.

## 10. Güvenlik kontrolleri
Safety Agent, ActionGate, executor allow-list'leri ve insan onayı değişmedi. Fail-open yok (kayıt tutulamıyorsa kritik eylem yok). Bilinmeyen eylemler tekrar çalıştırılmaz. Watchdog Docker'a dokunmaz, yalnızca asyncio görevi iptal eder. Olay/hata metinleri `scrub` ile temizlenir; API yanıtında anahtar yok (test var).

## 11. Frontend değişiklikleri
Yeni "Reliability" sekmesi: bileşen durumları, degraded mode, çalışan/takılı görevler, bekleyen onaylar, reconcile gereken run'lar, kabul durumu, devre kesiciler, son olaylar. Backend'e ulaşılamazsa UNKNOWN gösterilir. `npm run build` (tsc + vite) başarılı.

## 12. Çalıştırılan testler
- `test_self_recovery.py`: 27 test.
- Tüm backend paketi (`test_zero_code_transfer.py` hariç): 682 test noktası, hata yok (pytest özet satırı çıktıya yazılmadı; sonuç noktalar sayılarak doğrulandı).
- `test_zero_code_transfer.py` (15) ve `test_crash_proof.py` ayrıca geçti.
- `zero_code_check.py verify`: temiz.
- Frontend: `npm run build` başarılı.

## 13. PASS / FAIL / BLOCKED / NOT TESTED
| Konu | Sonuç |
|---|---|
| Breaker aç/kapat, bounded retry | PASS |
| Gemini timeout / quota / kesinti | PASS (mock) |
| Prometheus kaybı, bayat veri yok | PASS (mock) |
| SQLite yazma hatası → recovery yok | PASS (monkeypatch) |
| Executor erişilemez / breaker açık | PASS (mock) |
| Takılı ajan tespiti, yanlış alarm yok | PASS |
| Takılan teşhis → iptal → tek recovery | PASS |
| Takılan recovery çift çalışmaz | PASS |
| Çift schedule / yinelenen recovery engeli | PASS |
| Eşzamanlı yük, adalet, dolu liste reddi | PASS |
| Sağlık görünümü, degraded mode, API, anahtar sızıntısı yok | PASS |
| Supervisor (sahte süreçle) | PASS |
| Multi-Fault, Adaptive Recovery, rca regresyonları | PASS (tam paket) |
| React TS + production build | PASS |
| Gerçek backend süreç çökmesi / gerçek Docker kill | NOT TESTED |
| Gerçek Gemini ile kesinti denemesi | NOT TESTED (kural gereği) |
| İnsan onayı sırasında kesinti | Kısmen: Feature 5 testleri + sahipsiz onay geçersiz kılma; yeni uçtan uca gerçek test yok |

## 14. Gerçek Docker vs mock
Tüm yeni testler mock/sahte (sahte saat, sahte executor, sahte LLM, monkeypatch). Kısa Docker smoke testi çalıştırılmadı: NOT TESTED. Backend ve executor host üzerinde çalıştığı için container kill senaryosu doğrudan uygulanabilir değil.

## 15. Bilinen sınırlamalar
- Breaker ve ilerleme durumu süreç belleğinde; yeniden başlatmada sıfırlanır (olaylar ve bayraklar kalıcı).
- Backend kendini yeniden başlatamaz; `scripts/supervise.py` kendisi denetlenmez. Kalıcı çözüm işletim sistemi/servis yöneticisi veya Docker restart policy.
- Watchdog iptali Feature 5 resume yoluna dayanır; iptale yanıt vermeyen bloklayıcı (thread) çağrılar durdurulamaz.
- Sağlık probları yalnızca mock ile test edildi.
- Stage zaman aşımı değerleri varsayılan tahminlerdir; gerçek yükle ayarlanmalı.
- Onay aşaması bilerek izlenmiyor.

## 16. Engeller
Yok. Gerçek ortam testleri (süreç çökmesi, Docker) kapsam gereği yapılmadı.

## Verdiğim kararlar
- Watchdog yalnızca durumu "running", yaşayan lease'i olan ve zaman aşımı tanımlı aşamaları izler; yabancı işçinin run'ı sadece kaydedilir.
- Stuck tespiti süre değil ilerleme sinyaline dayanır (`beat()` hook'ları LLM, Prometheus, executor, doğrulama probunda).
- Breaker durumu bellekte, olaylar SQLite'ta.
- Quota hatası breaker'ı açmaz.
- Salt-okunur uzlaştırma okumaları breaker tarafından engellenmez; yalnızca gerçek eylemler engellenir.
- Bekleme listesi dolunca incident reddedilir ama DB'de açık kalır ve sonra süpürülür.
- Harici denetçi için ek framework yerine küçük bir Python betiği.
- Çekirdek dosya değişiklikleri `zero_code_declared_changes.json` içinde bildirildi.
