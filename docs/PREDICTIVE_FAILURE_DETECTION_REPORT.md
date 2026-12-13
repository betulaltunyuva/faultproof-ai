# Feature 13 – Predictive Failure Detection Raporu

Tarih: 2026-12-06 · Kapsam: erken uyarı katmanı (geliştirme + küçük otomatik testler). Final benchmark, jüri sunumu, demo videosu ve gerçek Gemini deneyi **bu aşamada yapılmadı**.

> **Temel kural:** Erken uyarı gerçekleşmiş bir incident değildir. Uyarının ayrı durumları, ayrı tablosu vardır; uyarı hiçbir koşulda Recovery Executor'ı çalıştırmaz. Risk seviyesi bir arıza olasılığı değildir; tahmin bir arıza zamanı değildir.

## 1. Önceden var olan izleme yetenekleri (tekrar yazılmadı)

| Yetenek | Nerede | Ne yapıyordu |
|---|---|---|
| Eşik tabanlı tespit | `agents/monitoring_agent.py` (`evaluate`) | 30 sn'lik pencerede 5xx oranı, p95 gecikme, `dependency_up`, health probe; ardışık `confirm_checks` sonra incident açar |
| Anlık Prometheus sorguları | `tools/prometheus.py`, `tools/metrics.py` | Yalnızca *instant* sorgu; geçmiş zaman serisi yok |
| Dashboard geçmiş grafikleri | `api/history.py` | Yalnızca hata oranı ve p95 (görsel; analiz yok, uyarı üretmez) |
| SLO değerlendirmesi | `slo/` | Pencere SLO'su, hata bütçesi, onaylı ihlal (`breach_confirm`) – ihlal *olduktan* sonra |
| Async gözlem | `asyncwork/` | Kuyruk/worker durumu; `backlog_growth_per_min` (pencere eğimi) ve onaylı koşullar – yine mevcut bozulma |
| Bağımlılık grafiği | `tools/dependency_graph.py` (NetworkX) | Kök neden/yayılım analizi (arıza sonrası) |

Eksik olan: **geçmiş zamanlı metrik toplama, trend analizi, öngörü, uyarı yaşam döngüsü, uyarı geçmişi/değerlendirmesi ve arayüzü.** Feature 13 yalnızca bunları ekler. Yeni ajan yok; yedi ajanlı mimari aynen korundu.

## 2. Feature 13 ile eklenenler

- **Metrik toplama:** Prometheus `query_range` ile geçmiş seriler, zaman damgaları korunarak; yalnızca sistemin gerçekten dışa verdiği metrikler.
- **Trend/erken anomali:** sağlam taban çizgisi (medyan/MAD), EWMA, Theil-Sen eğimi, sıra korelasyonu (Mann-Kendall tipi), süreklilik, eşiğe yakınlık, geçici artış (burst) ayrımı, tekrarlayan kısa bozulmalar.
- **Risk değerlendirmesi:** LOW / MEDIUM / HIGH / UNKNOWN; açıklanabilir faktör listesi; `risk_index` yalnızca sıralama içindir, olasılık değildir.
- **Öngörü:** yapılandırılabilir ufuklar (5/15/30 dk); yalnızca güvenilir yükselen trendde; veri aralığı ile uyumlu; doğrusal varsayımın sınırı açıkça yazılır.
- **Yanlış alarm azaltma:** tek ölçümle alarm yok, minimum örnek, onay penceresi, histerezis, warm-up, eksik metrik ≠ anomali, deduplication, cooldown, koşul kalkınca kapanma; hepsinin gerekçesi saklanır.
- **Çok servisli akıl yürütme:** NetworkX ile tek servis / olası yayılım / bağımsız çoklu uyarı / aynı metrik / yalnızca korelasyon / kuyruk-worker.
- **Uyarı ↔ incident ayrımı:** altı ayrı durum, kendi tablosu, olay günlüğü, incident'a bağlama.
- **Güvenli proaktif yanıt:** yalnızca salt-okunur (health yeniden kontrol, sınırlı hızlı izleme, öneriler).
- **Uyarı geçmişi ve sonuç değerlendirmesi:** ufuk dolunca `materialized / not_materialized / not_evaluable`.
- **Entegrasyonlar:** SLO, Async, Multi-Fault (bağımsız uyarılar), RCA (köken adayı uyumu, kanıt değil), Cross-System (yalnızca doğrulanmış ve politikaya uygun), Self-Recovery Reliability (Prometheus circuit breaker).
- **Dashboard:** *Predictive* sekmesi.

## 3. Yeni ve değiştirilen dosyalar

**Yeni (backend):**
`backend/app/predictive/` — `__init__.py`, `model.py` (veri modeli, durumlar), `stats.py` (istatistikler), `metrics.py` (metrik kataloğu + toplama), `signals.py` (tek metrik analizi, risk, öngörü), `assess.py` (servis riski, SLO riski, çok servisli akıl yürütme), `store.py` (SQLite: `predictive_warnings`, `predictive_events`), `lifecycle.py` (uyarı yaşam döngüsü), `monitor.py` (`PredictiveMonitor`), `crosssystem.py` (paylaşılabilir öncüller, incident görünümü); `backend/app/api/predictive.py`; `backend/tests/test_predictive.py`.

**Yeni (frontend):** `frontend/src/Predictive.tsx`.

**Değiştirilen:** `backend/app/schemas/system.py` (`PredictiveConfig`, `PredictiveMetric`; varsayılan **kapalı**), `backend/app/tools/prometheus.py` (`query_range`, aynı kapsam + circuit breaker; `process_*` kapsamı), `backend/app/agents/monitoring_agent.py` (isteğe bağlı `PredictiveMonitor`, incident'a bağlama; mevcut `check_once` mantığı değişmedi, `_check_once`'a taşındı), `backend/app/main.py`, `backend/app/api/routes.py`, `systems/commerce.yaml`, `systems/notification.yaml`, `systems/file_processing.yaml` (`predictive:` bloğu), `frontend/src/api.ts`, `frontend/src/App.tsx`, `README.md`, `docs/zero_code_declared_changes.json` (mevcut sıfır-kod kanıtı mekanizmasına, genel amaçlı değişiklik olarak beyan).

Kodda hiçbir sistem veya servis adı yoktur; her şey `systems/*.yaml` içindeki `predictive:` bloğundan, `monitoring`, `slo` ve `async` bölümlerinden okunur.

## 4. Metrik toplama mimarisi

`PredictiveMonitor.cycle()` → `collect_series()` (Prometheus `query_range`, `lookback_s` = 900 sn, `step_s` = 15 sn) → `assess_system()` → `WarningManager.apply()`.

Katalog (`metrics.py`, sistem YAML'ından kurulur; yalnızca dönen seriler kullanılır):

| Metrik | Kaynak |
|---|---|
| CPU, bellek | `process_cpu_seconds_total`, `process_resident_memory_bytes` (demo uygulamalar prometheus_client varsayılanları nedeniyle dışa veriyor; dışa vermeyen sistemde "ölçülmedi") |
| P95 gecikme, hata oranı, throughput | `http_request_duration_seconds_bucket`, `http_requests_total` |
| Servis erişilebilirliği / SLO hata bütçesi tüketimi | 5xx oranı ÷ (1 − SLO availability) (`slo_burn`, eşik 1.0) |
| Kuyruk derinliği, backlog büyüme hızı, worker heartbeat yaşı, iş süresi, retry oranı, başarılı tamamlanma oranı | `async:` bölümünün adlandırdığı metrikler |
| Sisteme özgü ek metrikler | `predictive.extra_metrics` (PromQL) |

Veri kalitesi her seri için açıkça belirtilir: `ok / missing / insufficient / stale / gappy / warming_up`. Boşluklar enterpolasyonla doldurulmaz; büyük boşluktan sonra yalnızca sürekli kısım kullanılır. Gelecek zaman damgalı örnekler analizden dışlanır (sayısı `future_points_ignored` olarak kaydedilir). Prometheus ulaşılamıyorsa (circuit breaker dahil) hiçbir şey yargılanmaz: tüm servisler `UNKNOWN`, açık uyarılar `UNKNOWN` durumuna geçer, **kapatılmaz**.

## 5. Kullanılan trend analiz yöntemleri

Eğitilmiş model yoktur; etiketli veri olmadığı için bir tahmin modeli varmış gibi davranılmaz.

- **Taban çizgisi:** pencerenin eski yarısının medyanı ve 1.4826·MAD (sağlam, aykırı değerlerden etkilenmez; sabit seride sapma tabanı ile korunur).
- **EWMA** (α = 0.4): güncel değer.
- **Eğim:** Theil-Sen (ikili eğimlerin medyanı).
- **Süreklilik:** sıra korelasyonu τ ve düzleştirilmiş adımların aynı yöne gitme oranı; trend için τ ≥ 0.5, süreklilik ≥ 0.6, taban çizgisine göre değişim ≥ `min_rel_change`.
- **Sapma:** güncel değerin taban çizgisinden sağlam z-skoru (≥ 3 "yükselmiş").
- **Geçici artış:** son aşırı sapma `transient_s` (45 sn) süreden kısa ve trend yoksa *burst* sayılır; uyarı oluşturmaz.
- **Tekrarlayan kısa bozulmalar:** ≥ 3 kısa, aralarında düzelen sapma → `intermittent_degradation`.
- **Eşiğe yakınlık:** güncel / eşik (yükselen metrikler), düşen metriklerde taban çizgisi–eşik arası tüketilen pay. Eşik YAML'dan (SLO hedefi veya monitoring eşiği, servis bazlı geçersiz kılmalar dahil).
- **Doğrusallık denetimi:** pencerenin iki yarısının eğimi çok farklıysa "hızlanıyor/yavaşlıyor" notu düşülür.

## 6. Risk değerlendirme mantığı

Sinyal riski = 0.30·büyüklük + 0.25·süreklilik + 0.25·eşiğe yakınlık + 0.20·ölçüm güvenilirliği (kapsama × tazelik). Eşik yoksa yakınlık nötr (0.3) alınır ve bu açıkça yazılır. Gözlenmiş eşik aşımı (≥ `transient_s` boyunca) HIGH'dır.

Servis düzeyinde: bağımsız kanıt (+0.12; **aynı kanıtın iki görünümü – ör. `error_rate` ve `slo_burn` – bağımsız sayılmaz**, kanıt aileleri ayrıdır), servis kritikliği (`criticality`), bağımlı servis sayısı eklenir; MEDIUM ≥ 0.4; HIGH için gözlenmiş aşım veya (≥ 0.7 ve ≥ 2 bağımsız kanıt ailesi). Veri yetersizse **UNKNOWN** (dashboard'da "Insufficient data"). Açık incident'ı olan servise yeni uyarı açılmaz. `risk_index` kesinlikle olasılık olarak sunulmaz; arayüz yüzde göstermez.

## 7. Öngörü yaklaşımı

Yalnızca güvenilir yükselen trendde (τ ≥ 0.6, ≥ `min_samples` örnek) ve yalnızca `now` anına kadarki veriyle yapılır. Ufuk, uyumluluk kuralıyla desteklenir: `ufuk ≥ 2·step` ve `ufuk ≤ max_horizon_ratio × uydurulan geçmiş` (varsayılan 1.5). Destek olmayan ufuk için "neden" yazılır (örn. ~10 dk geçmiş 30 dk ileriyi desteklemez). Çıktı: merkezi değer, ±2σ bandı, "eşiğe ulaşabilir / ulaşabilir olabilir" – bir **beklenti**, arıza zamanı değil. Sınırlar listesi her öngörüyle birlikte kaydedilir. Çıktı şu dört ayrımı taşır: gözlenen bozulma (`observed_breach`, `reasons`), öngörü (`forecast`), veri belirsizliği (`quality`, `missing`), risk göstergeleri (`factors`).

## 8. Yanlış alarm önleme

| Mekanizma | Uygulama |
|---|---|
| Tek ölçümle alarm yok | uyarı için `confirm_cycles` (3) ardışık değerlendirme; veri boşluğu seriyi sıfırlar |
| Minimum örnek | `min_samples` (12), `min_coverage` (0.7) |
| Geçici artış | burst ayrımı (`transient_s`) |
| Warm-up | seri/servis `warmup_s` (60 sn) içinde başladıysa yargılanmaz |
| Eksik metrik ≠ anomali | `missing/insufficient/stale` → UNKNOWN, uyarı oluşturmaz |
| Deduplication | (sistem, servis, metrik) başına tek aktif uyarı; yeni kanıt aynı uyarıyı günceller |
| Cooldown | kapanan sinyal `cooldown_s` (300 sn) içinde aynı veya daha düşük seviyede dönerse yeni uyarı açılmaz (`suppressed` sayılır, olay kaydedilir) |
| Aşırı filtreleme yok | daha kötü seviyeye çıkan sinyal cooldown'u aşar |
| Histerezis | kapanış için `clear_cycles` (3) ardışık temiz değerlendirme; "zayıf" bölgede uyarı olduğu gibi kalır |
| Gerekçeler | `predictive_events` (created / updated / escalated / confirmed_anomaly / unknown / data_restored / suppressed / resolved / expired / linked_incident / recheck) |

## 9. Çoklu servis analizi

`assess.py` NetworkX grafiğini (`dependency_graph.py`) yeniden kullanır, `origin_candidates` Feature 9 ile aynı fonksiyondur:

- **single_service:** tek serviste erken bozulma; olası etki (`possible_impact`) = bağımlı servisler, "tahmin, kaydedilmiş arıza değil".
- **dependency_propagation:** bağımlılık zinciri üzerindeki servisler *ve* bağımlılığın sapması önce (veya birlikte) başlamış → "olası yayılım; doğrulanmadı".
- **correlation_only:** bağlı ama zamanlama uyumsuz/bilinmiyor → yayılım iddiası yok.
- **multiple_independent:** aralarında bağımlılık yolu olmayan ≥ 2 uyarı (Multi-Fault'ın erken karşılığı).
- **same_metric_multiple_services:** nedensellik iddiası olmadan.
- **queue_worker:** kuyruk büyüyor *ve* worker işleme hızı/tamamlanma düşüyor → "daha yavaş tüketim"; kuyruk büyürken hız korunuyorsa "burst/artan varış, worker sorunu olarak doğrulanmadı".

Öngörülen zincirleme etki yalnızca uyarının `possible_impact` alanında yaşar; bağımlı servisin riski/durumu etkilenmez, hiçbir yerde gerçekleşmiş arıza olarak yazılmaz.

## 10. Warning ve incident ayrımı

Durumlar (`predictive_warnings.status`): `PREDICTIVE_WARNING`, `CONFIRMED_ANOMALY` (eşik ölçümlerde aşıldı; hâlâ incident değil – incident'ı Monitoring Agent'ın mevcut kuralı açar), `ACTUAL_INCIDENT`, `RESOLVED_WARNING`, `EXPIRED`, `UNKNOWN`. Uyarılar `incidents` tablosuna yazılmaz; incident yaşam döngüsü değişmedi.

Gerçek incident açılınca/büyüyünce `MonitoringAgent` ilgili uyarıları (ufuk içinde, aynı servis = `direct`, öngörülen etki alanında = `dependency_impact`) `ACTUAL_INCIDENT` yapar, `linked_incident_id` ve `outcome = materialized` yazar; **geçmiş silinmez** (olay günlüğü, kanıt, gerekçe korunur). Ufuk dolunca bağlanmamış uyarı `not_materialized` (doğrulanmamış; "uyarının yanlış olduğunun kanıtı değil" notuyla) veya ölçüm eksikliği nedeniyle `not_evaluable` olur; **ölçülemeyen sonuç ne başarı ne yanlış alarm sayılır.** Özet uç noktası yalnızca sayı verir, doğruluk oranı hesaplanmaz.

## 11. Otomatik recovery güvenlik sınırları

- `predictive/` paketi `ExecutorClient`, Recovery/Safety ajanı, Orchestrator veya Docker'ı **içe aktarmaz** (testle denetlenir).
- Uyarı sonrası yalnızca: salt-okunur health yeniden kontrol (`probe_system`), sınırlı hızlı izleme (`fast_interval_s`, en çok `max_fast_cycles` ardışık, sonra normal hıza döner), öneri metinleri, uyarı iletimi.
- Öneriler düz metindir; yürütülebilir eylem nesnesi üretilmez. LLM bu katmanda hiç kullanılmaz.
- Gerçek arıza doğrulanırsa mevcut Diagnosis → Planning → Safety → Approval → Recovery → Verification zinciri değişmeden çalışır; Safety Agent kanıt (kök neden adayı) ister ve tahmin kanıt değildir (testle gösterildi).
- API uç noktalarının tamamı salt-okunurdur (GET).

## 12. Diğer ajan/özelliklerle entegrasyon

- **Monitoring Agent:** `PredictiveMonitor`'ü sahiplenir; incident açılışında uyarıları bağlar. Mevcut tespit değişmedi.
- **SLO-Aware:** eşikler SLO hedeflerinden (servis bazlı dahil); `slo_burn` hata bütçesi tüketimi; "yaklaşan SLO ihlali" (`slo_risk`).
- **Async:** kuyruk/worker metrikleri `async:` bölümünden; kuyruk+worker birlikte değerlendirme.
- **Multi-Fault:** bağımsız eşzamanlı uyarılar `multiple_independent`.
- **Advanced RCA (Feature 9):** aynı `origin_candidates`; `GET /incidents/{id}/predictive` uyarıların köken adaylarını teşhisin kök neden servisleriyle karşılaştırır ("ipucu, kanıt değil", teşhisi değiştirmez).
- **Incident Memory / Adaptive Recovery Optimization:** tahminler hafızaya veya `recovery_outcomes` tablosuna **yazılmaz**; recovery sonucu kanıtı sayılmaz.
- **Cross-System:** `shareable_precursors()` yalnızca (a) sistemin `cross_system.enabled` ve `share_outcomes` politikası açıksa, (b) uyarı gerçek incident'a dönüştüyse, (c) o incident'ın **güvenilir (trusted) ve başarılı** recovery sonucu varsa soyut bir kayıt verir (tür, metrik ailesi, ufuk, öncü süre; servis adı/metin/değer yok). `GET /api/cross-system/precursors`. Cross-System motoru değiştirilmedi; öncüller karar vermede kullanılmıyor.
- **Self-Recovery Reliability:** `query_range` aynı `prometheus` circuit breaker'ından geçer; açıkken eski veri yerine UNKNOWN döner ve uyarı kapatılmaz.

## 13. Frontend

Yeni *Predictive* sekmesi (`Predictive.tsx`, mevcut tasarım dili/`Card`/`Badge`): sistem seçimi; servis bazlı risk (Insufficient data dahil); güncel değer / normal / trend / limit / veri kalitesi tablosu; gerçek Prometheus serilerinden grafik (eşik çizgisiyle; ölçülmeyen metrikler listelenir); riskin nedeni; öngörü ufku ve sınırları; yaklaşan SLO uyarıları; olası bağımlılık etkileri; çok servisli görünüm; uyarı listesi (aktif / incident'a dönüşen / kapanan-doğrulanamayan), sonuç etiketleri; ölçüm eksikliğinde açık uyarı. Yüzde risk, kesin arıza zamanı veya uydurma telemetri gösterilmez.

## 14. Çalıştırılan testler

`backend/tests/test_predictive.py` (sentetik zaman serileri + mock Prometheus + geçici SQLite; Docker/Gemini yok) – istenen 29 maddenin eşlemesi:

| # | İstenen test | Test |
|---|---|---|
| 1 | sağlıklı kararlı servis | `test_1_…` |
| 2 | artan latency | `test_2_…` |
| 3 | artan error rate | `test_3_…` |
| 4 | büyüyen kuyruk | `test_4_…`, `test_5_…` |
| 5 | worker throughput düşüşü | `test_4_…` (kuyruk+throughput birlikte) |
| 6 | geçici yoğunluk | `test_6_…` |
| 7 | bellek artışı | `test_7_…` |
| 8 | eksik metrikler | `test_8_…` |
| 9 | bayat veri | `test_9_…` |
| 10 | tek ölçüm | `test_10_…` |
| 11 | deduplication | `test_11_…` |
| 12 | cooldown | `test_12_…`, `test_cooldown_does_not_hide_…` |
| 13 | kapanma | `test_13_…` |
| 14 | incident'a dönüşme | `test_14_…`, `test_an_incident_on_a_dependent_…` |
| 15 | false positive / değerlendirilemeyen | `test_15_…` |
| 16 | multi-service bağımlılık | `test_16_…`, `test_16b_…`, `test_the_same_metric_…` |
| 17 | multi-fault erken bozulma | `test_17_…` |
| 18 | async worker/queue | `test_4_…`, `test_5_…` |
| 19 | SLO riski | `test_19_…`, `test_3_…` |
| 20 | forecast ufku | `test_20_…`, `test_a_non_linear_…` |
| 21 | gelecek verisi | `test_21_…` |
| 22 | yetersiz veri | `test_22_…`, `test_a_gap_in_the_data_…` |
| 23 | otomatik recovery yok | `test_23_…`, `test_23b_…` |
| 24 | Safety koruması | `test_24_…` |
| 25 | Cross-System | `test_25_…` |
| 26 | Self-Recovery Reliability | `test_26_…`, `test_the_range_query_…` |
| 27 | regresyon | tüm backend paketi (aşağıda) |
| 28 | TypeScript | `tsc -b` |
| 29 | production build | `vite build` |

Ek: HTTP API testi, özelliği olmayan sistemin etkilenmemesi, varsayılanın kapalı olması, aktif incident'ı olan servise uyarı açılmaması.

## 15. PASS / FAIL / BLOCKED / NOT TESTED

| Madde | Sonuç | Not |
|---|---|---|
| 1–26 (yukarıdaki tablo; `test_predictive.py`, 40 test) | **PASS** | sentetik/mock |
| 27 Önceki özelliklerin regresyonu (tüm backend paketi, 752 test) | **PASS** | ilk koşuda 1 test FAIL etti: `test_zero_code_transfer` (yeni `api/predictive.py` ve mevcut çekirdek dosyalardaki Feature 13 değişiklikleri `docs/zero_code_declared_changes.json` içinde beyan edilmemişti). Beyanlar eklendi (genel amaçlı, sistem adı yok), yeniden koşuda 752/752 geçti |
| 28 Frontend TypeScript (`tsc -b`) | **PASS** | hata yok; `oxlint` değişen dosyalarda uyarısız |
| 29 Frontend production build (`vite build`) | **PASS** | derleme uyarıları bağımlılıklardan ("use no memo"), bu özellikten değil |
| Docker smoke: üç sistemin tüm PromQL sorguları gerçek Prometheus'a karşı | **PASS** | sözdizimi ve kapsam etiketi geçerli (30 sorgu hatasız) |
| Docker smoke: gerçek fileproc demo, sağlıklı faz | **PASS** | ısınma ve yetersiz-veri aşamaları "Insufficient data" verdi (warm-up çalıştı); ~106 sn sonra tüm servisler LOW, uyarı yok |
| Docker smoke: worker container'ı durdurma | **KISMEN / ayrıca not** | aşağıya bakın |
| Gerçek Gemini ile deney | **NOT TESTED** | istenmedi; bu katman LLM kullanmaz |
| Gerçek tahmin doğruluğu | **PASS (kısmi)** | 2026-12-13, gerçek Docker: 12 kademeli arıza koşusu, 6 geçici sıçrama, 2 × 20 dk sağlıklı trafik; [PREDICTIVE_VALIDATION_REPORT.md](PREDICTIVE_VALIDATION_REPORT.md). Bellek sızıntısı, hata ve gecikme rampalarında 9/9 olaydan önce uyarı; işçi yavaşlamasında 0/3 (öğrenilmiş anomali tespiti daha erken). Bulunan yanlış alarm (yük düşüşünde throughput uyarısı) düzeltildi. |

**Docker smoke ayrıntısı (gerçek Prometheus + fileproc demo; geçici veritabanı; yalnızca benim başlattığım demo container'ları, sonra durdurulup silindi).** Worker durdurulunca container'ın metrik hedefi kapandığı için kuyruk/worker serileri bayatladı; sistem bunu **UNKNOWN** olarak gösterdi (uydurma değer yok, uyarı kapatılmadı). Bu senaryoda "büyüyen kuyruk" öncü sinyali gözlenemedi: ölçüm kaynağı (worker) aynı anda yok oluyor. Yani *worker tamamen durduğunda* erken uyarı değil, mevcut Monitoring/health tespiti devreye girer; kuyruk-büyümesi öncüsü ancak worker yavaşlarken (hâlâ metrik verirken) görülebilir ve bu **gerçek ortamda denenmedi**, yalnızca sentetik testle doğrulandı. Aynı koşuda API ve result servislerinin throughput'u düştü (yük üreticisinin istekleri başarısızlaşınca) ve 2 `PREDICTIVE_WARNING` (MEDIUM, ufuk 5 dk) oluştu; çok servisli görünüm bunu "olası yayılım, doğrulanmadı" ve "aynı metrik" olarak ayırdı; hiçbir incident açılmadı, hiçbir yazma isteği yapılmadı. Bu uyarıların gerçek bir arızayı öngörüp öngörmediği değerlendirilemez (ben worker'ı kendim durdurdum); **doğruluk iddiası yoktur.**

## 16. Mock ve gerçek Docker ayrımı

- **Mock/sentetik:** `test_predictive.py` içindeki tüm 40 test (sentetik zaman serisi, `httpx.MockTransport`, geçici SQLite).
- **Gerçek Docker:** yalnızca yukarıdaki smoke (gerçek `fp-prometheus` v2.53 + fileproc demo container'ları). Commerce ve notification demo'ları bu çalışmada Docker'da ayağa kaldırılmadı; onlar için yalnızca PromQL doğrulaması yapıldı.
- Sentetik ve smoke sonuçları gerçek dünya tahmin performansı olarak sunulamaz.


## 17. Bilinen teknik sınırlamalar

- Doğrusal öngörü: doğrusal olmayan (doygunluk, ani kırılma) davranışta yanılır; bu `limits` ile belirtilir ama düzeltilmez.
- Eşikler/ağırlıklar (0.30/0.25/0.25/0.20, z = 3, τ ≥ 0.5, `min_rel_change`) sezgiseldir; gerçek sistem verisiyle kalibre edilmedi.
- Onay ve temizleme sayaçları bellekte tutulur: backend yeniden başlayınca onay penceresi baştan başlar (daha erken değil, daha geç uyarı yönünde güvenli taraf). Aktif uyarılar kalıcıdır.
- Uyarının "gerçekleşti/gerçekleşmedi" değerlendirmesi yalnızca ufuk içinde açılan incident'lara bakar; tahmin edilen *hafif* bozulmanın incident eşiğine varmadan düzelmesi `not_materialized` sayılır ve bunun "önlendi mi, yanlış alarm mı" ayrımı yapılamaz.
- Backend ufuk süresince kapalıysa `not_evaluable` ayrımı yalnızca kaydedilen eksik ölçüm döngülerinden yapılır; kapalı kalma süresi ayrıca izlenmez.
- Aynı kapsamda (aynı servis) metrik başına tek uyarı vardır; servis düzeyinde tek bir "birleşik" uyarı yoktur (bağlantı çok servisli görünümde).
- `retry_rate` gibi sayaç serileri, ilk artıştan önce hiç oluşmuyorsa "ölçülmedi" görünür (0 ile "dışa verilmiyor" ayırt edilemez).
- Servis kritikliği ve bağımlı sayısı risk indeksine küçük ekler; bunlar da sezgiseldir.
- CPU/bellek için `process_*` metriklerini dışa vermeyen sistemlerde bu iki metrik ölçülmez.

## 18. Gelecekte doğrulanması gereken tahmin performansı

Bu rapordaki testler **sentetik** ve mantığı doğrular; gerçek dünya tahmin başarısı hakkında hiçbir şey söylemez. Final benchmark aşamasında şunlar ölçülmelidir: uyarının öncü süresi (lead time) dağılımı, gerçek incident'lara oranla yakalama, `not_materialized` uyarıların yanlış alarm/önlenmiş ayrımı, normal yoğunluk altında yanlış alarm sıklığı, farklı yük profillerinde (gün içi döngü, deploy, trafik patlaması) eşik duyarlılığı, öngörü aralığının kapsama oranı (gerçek değer ±2σ bandına ne sıklıkla düşüyor), ufuk başına doğruluk, Cross-System öncülerinin gerçek faydası.

## 19. Final kapsamlı testlere geçmeye engel olan sorunlar

Final kapsamlı teste geçişi **engelleyen** bir sorun yok. Dikkat edilmesi gerekenler:

1. Kuyruk-büyümesi ve worker-yavaşlama öncülleri henüz gerçek bir yavaşlama (container açıkken) ile denenmedi; final aşamasında Chaos Lab'ın gecikme/yavaşlık senaryolarıyla denenmeli.
2. Eşikler gerçek verilerle kalibre edilmedi (bkz. 17); benchmark öncesi yanlış alarm tabanı (arıza yokken uyarı sıklığı) ölçülmeli.
3. Commerce/notification sistemleri için Docker'da uçtan uca smoke yapılmadı.
4. Kümelenmiş dağıtımda (birden çok backend) onay sayaçları bellekte olduğu için süreçler arası paylaşılmaz.

