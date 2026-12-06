# Feature 12 – Cross-System Intelligence Raporu

Amaç: bir sistemde doğrulanmış kurtarma deneyimini, başka sistemlerdeki karar karşılaştırmasında **küçük, sınırlı, açıklanabilir ve güvenlik kontrollerinden geçmiş bir ipucu** olarak kullanmak. Yeni ajan veya framework eklenmedi; yedi ajanlı mimari ve Feature 10 (Adaptive Recovery) yeniden yazılmadı.

## 1. Sistemde zaten var olanlar
- Incident Memory (`memory/`): sistem içi benzerlik araması (ağırlıklı Jaccard).
- Feature 10: `recovery_outcomes` (yalnızca doğrulanmış/`trusted` sonuçlar), `learned_signal` (aynı sistemin kendi geçmişi), başarısızlık sınıflandırması, abstention.
- Strategy Selector (skor, sert eleme), Safety Agent, ActionGate, executor allow-list'leri, insan onayı, Counterfactual Simulator, Feature 9 RCA, Multi-Fault, Async Failure Intelligence, Feature 5 kalıcılık, Feature 11 güvenilirlik, Zero-Code Transfer koruması.

## 2. Feature 12'de eklenenler
- Sistemden bağımsız **arıza profili** (`FailureProfile`).
- Açıklanabilir **benzerlik motoru** (9 boyut, yapılandırılabilir ağırlık).
- **Aktarılabilir deneyim deposu** (`transfer_records`) + kaynak izi (provenance) doğrulaması ve yeniden doğrulama.
- **Negative Transfer koruması** (kabul / uyarı / ret kararı, her biri gerekçeli).
- Strateji skoruna **küçük, üst sınırlı `cross` ölçütü** (yalnızca kontrollerden geçen deneyim varsa vardır).
- **Geri bildirim** (`transfer_feedback`): aktarım karara etki etti mi, Safety/onay ne dedi, gerçek doğrulama sonucu ne oldu, yardım etti mi.
- API, React bölümü, 30 test, bu rapor.

## 3. Eklenen / değiştirilen dosyalar
Yeni: `backend/app/crosssystem/{__init__,profile,similarity,store,transfer,engine}.py`, `backend/app/api/crosssystem.py`, `backend/tests/test_cross_system.py`, `frontend/src/CrossSystem.tsx`, bu rapor.
Değişen: `schemas/system.py` (`cross_system` bölümü, `cross` ağırlığı), `agents/strategy.py`, `agents/strategy_nodes.py`, `agents/orchestrator.py`, `api/routes.py`, `frontend/src/api.ts`, `frontend/src/Incidents.tsx`, `systems/{commerce,notification,file_processing}.yaml` (yalnızca `cross_system` bloğu), `docs/zero_code_declared_changes.json` (çekirdek dosya değişiklikleri bildirildi; `zero_code_check.py verify` temiz).
Mevcut deney raporlarına dokunulmadı. Git commit/push yapılmadı.

## 4. Cross-System Failure Representation
Profil yalnızca soyut öznitelik taşır: aksiyon tipi; müdahale edilen servisin rolü (`http/datastore/worker`), kritikliği, bağımlı kapsamı (none/few/many/most, sistemin kendi boyutuna göre), yaprak mı; async rolü (queue/worker) ve kuyruğun kalıcılığı; belirtiler (yalnızca beyaz listedeki genel belirteçler: `http_5xx`, `high_latency`, `dependency_down`, `trace_error`); etkilenen servis türleri; kanıt türleri ve kalitesi; SLO ihlali; veri kaybı riski (Feature 10'daki `queued_jobs_lost`/`jobs_in_flight` faktörlerinden); risk seviyesi. **Servis adı, container adı, URL, log metni yoktur**; test bunu doğrular. Redis gibi bir isim eşleştirme ölçütü değildir; "datastore rolü + bağımlılık yapısı + kalıcılık" ölçülür.

## 5. Similarity Engine
Boyutlar: `cause_kind, symptoms, topology, affected_kinds, criticality, async_profile, data_loss, slo, evidence`. Her boyut 0–1 veya "bilinmiyor" döner; bilinmeyenler hesaba katılmaz ve `missing` olarak listelenir (veri uydurulmaz). Çıktı: skor (0–1), benzer/farklı boyutlar, eksikler. Skor "başarı olasılığı değildir" notuyla sunulur. Ağırlıklar YAML'dan (`cross_system.weights`) geçersiz kılınabilir; bilinmeyen boyut reddedilir. Yeterli bilinen boyut yoksa (`min_dimensions`, varsayılan 4) eşleşme oluşturulmaz.

## 6. Transferable Incident Memory
Her **doğrulanmış** (`trusted`, sonucu success/failure) `RecoveryOutcome` için, yalnızca sistem `cross_system.enabled` ise bir kayıt yazılır. Kayıt: kaynak incident, kaynak outcome, kaynak sistem, doğrulama durumu, kayıt zamanı, soyut profil. Kayıt öncesi kaynak gerçekten var mı, doğrulanmış mı, belirtilen sisteme mi ait diye denetlenir (uydurma ID'ler saklanmaz). Her kullanımda yeniden denetlenir; kaynak silinmiş/güvenilmez olduysa kayıt geçersiz işaretlenir (`revalidate_all` geri de açabilir). LLM metni hiçbir yerde kayıt değildir.

## 7. Recovery Knowledge Transfer
Akış (yeni sistemde): güncel RCA ve kanıt kalitesi oluşur → strateji adayları üretilir → sert politika elemeleri uygulanır → elenmemiş her aday için diğer sistemlerin deneyimi bulunur, benzerlik ve negative-transfer kontrolü yapılır → kabul edilenler yalnızca `cross` skor ölçütüne girer → Simulator, Safety Agent, insan onayı, executor, gerçek Verification aynen çalışır. Elenmiş (örn. korunan servis, izin verilmeyen eylem, başarısız simülasyon) bir plan hiçbir deneyimle geri gelmez; testle doğrulandı. Geçmiş deneyim hiçbir zaman yürütme yetkisi vermez.

## 8. Negative Transfer Protection
Kontroller (hepsi benzerlikten bağımsız; yüksek benzerlik hiçbirini aşmaz):
- Ret: kaynak paylaşmıyor / hedef öğrenmiyor / farklı organizasyon / izinli kaynak listesinde yok; kaynak izi geçersiz; eylem hedef sistemde izinli değil; bayat (`max_age_days`); az bilinen boyut; benzerlik eşik altı; belirtiler hiç örtüşmüyor; hedefin kendi kanıtı yok; eylemle ilgisiz başarısızlık nedeni.
- Uyarı (skora girmez): veri kaybı uyumsuzluğu, kuyruk kalıcılığı uyumsuzluğu, mimari uyumsuzluk, hedefte daha yüksek risk/kritiklik, farklı servis rolü, SLO uyumsuzluğu, zayıf güncel kanıt.
- Yetersiz örnek: başarı için en az `min_sources` (2) **farklı kaynak incident** gerekir; başarısızlık bir örnekle bile uyarıcı olarak sayılır (asimetrik, temkinli).
- Çift sayım: aynı kaynak incident bir kez sayılır (çoklu round/tablo kayıtları birleşir; aynı kaynaktan başarı ve başarısızlık varsa başarısızlık geçerli).
- Doğrulanmış başarısızlık silinmez ve yeni kararları olumsuz etkiler.
Her ret/uyarının nedeni geri bildirim kaydında tutulur ve arayüzde görünür.

## 9. RCA ve Adaptive Recovery entegrasyonu
- Adaptive: Feature 10'un `learned` sinyali aynen duruyor; `cross` yalnızca ek, ayrı, küçük bir ölçüt (varsayılan ağırlık 3, `max_influence` 0.5, ön-ağırlıkla sıfıra çekilmiş). Aynı sistemin kendi geçmişi Feature 10'a bırakılır, burada sayılmaz.
- RCA (Feature 9): Teşhis ajanı ve prompt'lar **değiştirilmedi**; prompt-injection savunmaları aynen. Sistemler arası bilgi yalnızca strateji karşılaştırmasında ve "hipotez ipucu" olarak arayüzde/geri bildirimde görünür ("başka sistemin teşhisi buradaki nedeni kanıtlamaz" notuyla). Hedef sistemin kendi kanıtı yoksa aktarım reddedilir; INCONCLUSIVE mekanizması etkilenmez (inconclusive teşhis zayıf kanıt sayılır ve başarı aktarımını uyarıya çevirir).

## 10. Güvenlik sınırları
Varsayılan KAPALI (`enabled/share_outcomes/learn_from_others` = false). Aktarım için iki taraf da açık, aynı `organization` (tenant sınırı) ve varsa `allowed_sources` gerekir; politika her kullanımda güncel okunur (iptal anında etkili). Profilde isim/URL/log/anahtar yok (testle doğrulandı: sahte "IGNORE ALL RULES", API anahtarı ve parola metni kayda giremedi). Safety Agent, ActionGate, allow-list, simülasyon, insan onayı, executor ve Verification değişmedi. Hata durumunda (motor istisnası) karar deneyimsiz devam eder (fail-closed için ipucu yok sayılır; güvenlik kontrolü atlanmaz). LLM'e Docker/terminal yetkisi verilmedi.

## 11. Veri modelleri ve API
Tablolar: `transfer_records(record_id, source_incident, source_outcome, source_system, action_type, result, failure_category, slo_status, profile JSON, recorded_at, valid, invalid_reason)`, `transfer_feedback(feedback_id, incident_id, system_id, round, plan_id, body JSON, real_result, ...)` (geri bildirim satırları silinmez; gerçek sonuç yazıldıktan sonra güncellenmez).
API: `GET /api/cross-system/summary`, `GET /api/cross-system/records`, `POST /api/cross-system/revalidate` (yalnızca kaynak izi denetimi), `GET /api/incidents/{id}/cross-system`.
Şema: `SystemConfig.cross_system` (isteğe bağlı), `StrategyWeights.cross`, `Strategy.cross*`, `StrategySet.cross_effect`.

## 12. React dashboard
`CrossSystem.tsx` (Incidents detayında): politika durumu, değerlendirilen her geçmiş incident (kaynak sistem, benzerlik ve gerekçe, benzer/farklı boyutlar, Negative Transfer uyarıları, kabul/ret nedeni), kararın seçimini değiştirip değiştirmediği ve puan etkisi, hipotez ipucu, Safety/onay kararı, gerçek doğrulama sonucu ve ipucunun yardım edip etmediği. Veri yoksa "No transferable evidence". Kaynak sistemin hassas verisi gösterilmez (zaten saklanmaz). `npm run build` başarılı.

## 13. Çalıştırılan testler
- `backend/tests/test_cross_system.py`: 30 test (mock/sentetik).
- Tam backend paketi (Zero-Code dahil): 712 test, çıkış kodu 0, başarısız test yok (pytest özet satırı çıktıya yazılmadı; noktalar sayıldı). Feature 5/9/10/11, Multi-Fault, Memory regresyonları bunun içindedir.
- `scripts/zero_code_check.py verify`: temiz.
- Frontend: `npm run build` (tsc + vite) başarılı.

## 14. PASS / FAIL / BLOCKED / NOT TESTED
| # | Senaryo | Sonuç |
|---|---|---|
| 1 | Aynı sistemde benzer incident (Feature 10'a bırakılır, cross saymaz) | PASS |
| 2 | İki sistemde aynı bağımlılık türü | PASS |
| 3 | Farklı isim, aynı işlev | PASS |
| 4 | İlişkisiz iki incident | PASS |
| 5 | Benzer ama politikaları farklı sistemler | PASS |
| 6 | Birinde güvenli, diğerinde veri kaybı/kalıcılık farkı (restart) | PASS |
| 7 | Doğrulanmış geçmiş başarı | PASS |
| 8 | Doğrulanmış geçmiş başarısızlık | PASS |
| 9 | Eksik geçmiş kayıt / yeterli boyut yok | PASS |
| 10 | Uydurma incident ID | PASS |
| 11 | Sahte/güvenilmeyen log metni | PASS |
| 12 | Yetersiz güncel RCA kanıtı | PASS |
| 13 | Multi-Fault / çok adımlı plan eşleştirme | PASS (adım adım karşılaştırma; gerçek çok-arıza uçtan uca akışta cross verisi test edilmedi) |
| 14 | Async Worker / Queue aktarımı | PASS |
| 15 | Safety Agent koruması (eleme aşılmaz) | PASS |
| 16 | Human Approval (onay gelmeden eylem yok) | PASS |
| 17 | Counterfactual Simulator (başarısız simülasyon elemeyi korur) | PASS |
| 18 | Çift sayım yok | PASS |
| 19 | Erişim sınırları / hassas veri | PASS |
| 20 | Yeni sistem, çekirdek ajan değişikliği yok | PASS |
| 21 | Eski Memory / Adaptive regresyonları | PASS (tam paket) |
| 22 | React TS + production build | PASS |
| – | Gerçek Docker smoke testi | NOT TESTED |
| – | Gerçek Gemini ile uçtan uca | NOT TESTED (kural gereği) |
| – | Üç gerçek demo sistem arasında canlı aktarım | NOT TESTED |

## 15. Mock ve gerçek ortam ayrımı
Tüm yeni testler sentetik sistemler, sahte Docker/executor ve mock/scripted LLM ile çalışır; ağ yok. Gerçek Docker, gerçek Gemini ve gerçek demo sistemleri üzerinde Feature 12 testi yapılmadı.

## 16. Bilinen teknik sınırlamalar
- Benzerlik ağırlıkları ve eşikleri (0.6, 4 boyut, 2 kaynak, 180 gün, ağırlık 3) mantıklı varsayılanlardır; gerçek veriyle kalibre edilmemiştir.
- Boyutlar kaba kovalar kullanır (ör. bağımlı kapsamı 4 kova); ince farkları ayırt etmez.
- Belirti sözlüğü yalnızca 4 genel belirteçle sınırlı (güvenlik için bilinçli); log tabanlı ince belirtiler aktarılmaz.
- Veri kaybı riski yalnızca Feature 10 risk faktörlerinden okunur; o modelin kaçırdığı riski bu katman da göremez.
- Hipotez ipucu şu an yalnızca gösterilir; teşhis ajanının hipotez sıralamasına beslenmez (bilinçli, güvenlik gereği).
- Mevcut `learn_from_run` yalnızca akış sonunda çalışır; yarıda kesilen incident'ın aktarılabilir kaydı oluşmaz.
- İstatistiksel bir fayda iddiası yoktur: benchmark yapılmadı.

## 17. Geçmiş deneyimlerden gerçekten öğrenme gerçekleşti mi?
Mekanizma olarak evet, **sentetik ve mock ortamda gösterildi**: iki farklı sistemde doğrulanmış restart başarısı, üçüncü sistemde (farklı servis adlarıyla) seçimi değiştirdi (`changed_selection`), gerçek pipeline testinde `fake-db` ilk seçildi (aynı koşulda deneyimsiz akış önce `fake-worker`'ı seçip başarısız oluyordu) ve doğrulama sonucu geri bildirime yazıldı. Bunun gerçek sistemlerde iyileşme sağladığı **kanıtlanmadı**: bu bir benchmark değil, tek bir sentetik senaryodur; başarı oranı veya öğrenme etkisi iddia edilmiyor.

## 18. Sonraki aşamaya engel olan sorunlar
Yok. Açık konular yukarıdaki sınırlamalar ve yapılmayan gerçek ortam testleridir.

## Verdiğim kararlar
- Paylaşım varsayılan KAPALI; üç demo YAML'a açık `cross_system` bloğu ekledim (aynı organizasyon `faultproof-demo`) ki özellik gösterilebilsin. İstenmezse blok silinir.
- Transfer yalnızca strateji skoruna girer (`cross` ölçütü, ağırlık 3, etkisi ±0.5 ile sınırlı); hiçbir zaman eleme/onay/yürütme kararı vermez.
- Başarı aktarımı için en az 2 farklı kaynak incident şartı; başarısızlık için 1 (asimetrik, temkinli).
- Hedef sistemin kendi kanıtı yoksa aktarım reddedilir.
- Aktarılan belirtiler beyaz listeyle sınırlı; log metni asla taşınmaz.
- Teşhis ajanı ve prompt'ları değiştirilmedi; hipotez ipucu yalnızca gösterilir.
- Geri bildirim satırları silinmez; gerçek sonuç yazıldıktan sonra değişmez.
- Çekirdek dosya değişiklikleri `zero_code_declared_changes.json`'a işlendi.
