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
| Gerçek backend süreç çökmesi / gerçek Docker kill | PASS (gerçek Docker, güncelleme 2026-12-12'ye bakın) |
| Gerçek Gemini ile kesinti denemesi | NOT TESTED (kural gereği) |
| İnsan onayı sırasında kesinti | Kısmen: Feature 5 testleri + sahipsiz onay geçersiz kılma; yeni uçtan uca gerçek test yok |

## 14. Gerçek Docker vs mock
Tüm yeni testler mock/sahte (sahte saat, sahte executor, sahte LLM, monkeypatch). Kısa Docker smoke testi çalıştırılmadı: NOT TESTED. Backend ve executor host üzerinde çalıştığı için container kill senaryosu doğrudan uygulanabilir değil.

## 15. Bilinen sınırlamalar
- İlerleme durumu süreç belleğinde; yeniden başlatmada sıfırlanır. Breaker durumu 2026-12-12'den beri kalıcıdır (aşağıya bakın).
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
- Breaker durumu bellekte, olaylar SQLite'ta. (2026-12-12: breaker durumu da SQLite'ta; aşağıya bakın.)
- Quota hatası breaker'ı açmaz.
- Salt-okunur uzlaştırma okumaları breaker tarafından engellenmez; yalnızca gerçek eylemler engellenir.
- Bekleme listesi dolunca incident reddedilir ama DB'de açık kalır ve sonra süpürülür.
- Harici denetçi için ek framework yerine küçük bir Python betiği.
- Çekirdek dosya değişiklikleri `zero_code_declared_changes.json` içinde bildirildi.

## Güncelleme 2026-12-12: kalıcı breaker ve gerçek süreç çökmeleri

**Breaker durumu yeniden başlatmada korunur.** `breaker_state` tablosu (`reliability/store.py`) her breaker'ın durumunu, ardışık hata
sayısını, açıldığı duvar saati zamanını ve bekleme süresini tutar. Yalnızca durum ya da hata serisi değiştiğinde yazılır (sağlıklı bir
bağımlılığın her başarılı çağrısı veritabanına yazmaz). Açılışta `Reliability` önceki sürecin breaker'larını geri yükler: açık bir
breaker, bekleme süresinin **kalanı** kadar açık kalır (kapalı geçen süre sayılır), sonra her zamanki gibi tek deneme çağrısına izin
verir; yapılandırılandan uzun bekleme süresi kabul edilmez. Olay günlüğüne `breaker_restored` yazılır. Testler: `test_self_recovery.py`
(yeniden başlatma boyunca açık kalma, kalan süre, yarım-açıkken ölen süreç, sağlıklı çağrıların yazmaması, üst sınır, backend'in kendi
veritabanından geri yükleme).

**Gerçek süreç çökmeleri (gerçek Docker, mock LLM, `scripts/acceptance.py --suite resilience`).** Var olan
`backend_killed_mid_recovery` ve `executor_down_during_recovery` durumlarına iki yenisi eklendi:

| Durum | Ne yapılır | Beklenen | Sonuç |
|---|---|---|---|
| `executor_killed_mid_action` | Redis durur; backend kurtarmayı başlattığı anda executor süreci öldürülür (istek cevapsız kalır), 5 s sonra aynı denetim veritabanıyla yeniden başlatılır | hiçbir eylem iki kez yapılmaz; ya doğrulanmış kurtarma ya da dürüstçe bir insana devir; sonunda temiz | PASS (2 koşu: ikisinde de istek executor'da `received` durumundaydı, yani Docker çağrısı sürerken öldü; sonuç `reconciliation_required`, eylem tekrarlanmadı, sistem salt-okunur kontrol edildi ve hâlâ bozuk olduğu için bir insana bırakıldı) |
| `database_locked_during_incident` | Olay açılır açılmaz başka bir süreç backend veritabanını 30 s `EXCLUSIVE` kilitler | kilit sürerken hiçbir eylem yok, backend ayakta, sonunda temiz | PASS (kilit boyunca 0 eylem; kilit kalkınca olay kurtarıldı ve doğrulandı) |

Bir sınırlama olarak not edildi: sonucu bilinmeyen bir eylem tasarım gereği **asla tekrarlanmaz**. Executor'un kendi kaydı `received`
gösteriyorsa Docker'ın işi yapıp yapmadığı bilinemez; sistem hâlâ bozuksa platform tahmin yürütmez, bir insana bırakır. Kilit
sırasında bazı arka plan okumaları (`predictive` döngüsü, onay listesi) "database is locked" hatası verip günlüğe yazar; backend
çökmez ve kilit kalkınca normale döner.

**Soğuk başlangıçta bulunan hata (düzeltildi).** Yeni başlatılmış bir yığında, doğrulanmış bir kurtarmadan sonra Monitoring hâlâ hata
gördüğü için (servisler ısınıyordu) çok-arızalı yeniden analiz turu başladı. Bu tur hiçbir eylem planlamadı, ama olayın
`recovery_status` alanını `failed` yaptı: tur, önceki turda yapılmış onarımı "deneme" sayıyordu. Artık hiçbir şey yürütmeyen bir tur,
önceki doğrulanmış onarımı "failed" yapmaz; başarısız bir onarım ise önceki bir başarının arkasına saklanmaz
(`multi_fault_nodes.py`, test: `test_a_round_that_carries_nothing_out_does_not_turn_an_earlier_repair_into_failed`, düzeltme olmadan
başarısız olduğu doğrulandı).

## Güncelleme 2026-12-13: tam gerçek Docker kabul koşusu ve bulduğu dört hata

`scripts/acceptance.py` (41 durum, gerçek Docker, gerçek executor, mock LLM) baştan sona çalıştırıldı: ilk geçişte 37 PASS, 3 FAIL,
1 SKIP (108 dk). Betik artık `--resume` ile kesintiden sonra kaldığı yerden devam edebiliyor (dizüstü bilgisayar oturumları için);
başarısız ve atlanan durumlar düzeltmelerden sonra yeniden çalıştırıldı. Son durum: **41/41 PASS** (`docs/ACCEPTANCE_REPORT.md`).
Bulunan ve düzeltilen hatalar:

| Durum | Neden | Düzeltme | Test |
|---|---|---|---|
| `fileproc_worker_crash` (blocked_by_safety) | Çökmüş worker istek almadığı için hata oranı %0 görünüyordu; kanıt tutarlılık kontrolü bunu "metrikler sağlıklı" sayıp teşhisi "kesin değil" yaptı, Safety onarımı durdurdu. | `security/integrity.py`: durmuş/eksik konteyner veya ölçülmüş arka plan iş koşulu (durmuş worker, ulaşılamayan kuyruk) "sağlıklı değil" sayılır. | `test_a_stopped_container_or_worker_is_not_healthy_although_its_error_rate_reads_zero` (düzeltmesiz başarısız) |
| `executor_killed_mid_action` (insan uzlaştırmasından sonra yine "reconciliation_required") | Executor cevap vermeden öldüğünde çalıştırma `recovery` çıkışında "uzlaştırma gerekli" durumuyla kontrol noktası yazıyordu. Bir insan "uygulanmadı" dedikten sonra devam eden çalıştırma bu eski durumu okuyup hemen bitiyor ve yine insana soruyordu: onarım hiç ilerleyemiyordu. | `agents/durable_nodes.py`: eylem artık çözülmüşse (insan ya da executor denetim kaydı), çalıştırma o cevaptan devam eder: "uygulandı" → doğrulama (tekrar yok), "uygulanmadı" → Safety yeniden değerlendirir. Kabul betiği bir operatörün yapacağını yapar (konteynere bakar, `POST /api/orchestration/runs/{run}/reconcile`). | İki yeni test `test_crash_proof.py` (ikisi de düzeltmesiz başarısız). Gerçek Docker: insan "uygulanmadı" dedi, yeni bir eylem kimliğiyle Redis onarıldı, doğrulama geçti, hiçbir eylem iki kez yapılmadı. |
| `bad_deploy_order` (needs_attention) | Demo inventory servisinin `/health` Redis havuzu 2 bağlantılık ve beklemeyen türdeydi: aynı anda gelen sağlık sorgularında "Too many connections" verip bir anlığına "unhealthy" görünüyordu. Simülasyon gerçek durumu tam o anda okudu, sandbox'ta yeniden üretemediği bu "arıza" yüzünden (doğru biçimde) otomatik eylemden kaçındı. | `demo-apps/commerce/inventory-service/app.py`: bekleyen (`BlockingConnectionPool`, en çok 4) havuz. | Konteyner içinde 12 eşzamanlı ping: eski ayar 10 hata ("Too many connections"), yeni ayar 0. Gerçek `/health` üzerinden 60/60 HTTP 200. |
| `database_locked_during_incident` (kurtarılamadı) | Bir önceki durumun (executor öldürme) çözülmemiş eylemi demo-redis üzerindeki kilidi tutuyordu; tasarım gereği o servis için yeni eylem reddedildi. Ürün hatası değil, testler arası sızıntı. | Kabul betiğinde operatör uzlaştırması (yukarıda). | Yeniden koşu: kilit boyunca 0 eylem, kilit kalkınca kurtarıldı ve doğrulandı. |

Diğer notlar:
- `phase4_d` bir kez "sağlıklıyken olay açılmamalı" kontrolünde başarısız oldu (12/13), yeniden koşuda 13/13 geçti. Neden kesin
  bulunamadı (daha önce soğuk yığında da görülmüştü); test artık ısınma sırasında açılan bir olayın belirtilerini yazdırır.
- `subtle_latency_inventory` Docker yeni başlatıldığında atlanır: öğrenen dedektörün inventory için en az 60 sağlıklı örneği yoktur.
  Veri biriktikten sonra geçti (+250 ms yakalandı, yapılandırma geri alındı).
- Veritabanı kilitliyken onay listesi uç noktası ve tahmin döngüsü günlüğe "database is locked" yazar; backend çökmez.
- Çok-arızalı yolda (`multi_execute`) insan uzlaştırmasından sonra devam bu güncellemede ayrıca test edilmedi; düzeltme tek eylemli
  yolun `recovery` aşamasına aittir.
