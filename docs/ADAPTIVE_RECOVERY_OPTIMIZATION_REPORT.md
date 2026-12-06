# Feature 10 – Adaptive Recovery Optimization: Raporu

Kapsam: kurtarma kararlarının doğrulanmış geçmiş sonuçlardan, güncel kanıttan, risk/SLO/simülasyon verisinden yararlanarak **güvenli ve açıklanabilir** biçimde uyarlanması. Final benchmark ve gerçek Gemini deneyi **yapılmadı** (istenmedi).

## 1. Mevcut recovery sisteminin başlangıç durumu

Feature 10'a başlarken zaten vardı (yeniden yazılmadı):

| Yetenek | Nerede |
|---|---|
| Aday stratejileri sert kurallarla eleme (politika, korumalı servis, kök neden adayı değil, riskli, çakışan) + şeffaf karşılaştırma skoru (0–100, "olasılık değildir") | `agents/strategy.py` (Feature 4) |
| Aynı incident içinde başarısız eylemi, teşhis değişmedikçe tekrarlamama (`adaptive` eleme) | `strategy.py`, `StrategyStore.failed_actions` |
| Counterfactual simülasyonun skora katılması, başarısız simülasyonun elenmesi | `strategy_nodes.fold_simulation` |
| Incident Memory'den sınırlı ipucu (`history`, doğrulanmamış ise yarı ağırlık) | `strategy._history` |
| SLO kanıtının skora girmesi, SLO-duyarlı doğrulama (FULLY_RECOVERED / SLO_DEGRADED / INCONCLUSIVE …) | `strategy._slo_relevance`, `slo/verify.py` |
| Çok-arıza planı, arıza başına doğrulama, "hepsi doğrulanmadan FULLY_RECOVERED yok" | `multi_fault_nodes.py`, `state_reconcile.py` |
| Safety → insan onayı → ActionGate → executor zinciri, tekrar-deneme kapısı, kalıcı eylem defteri | `safety_agent.py`, `security/gate.py`, `durability/` |

Eksik olan (bu özellikte eklenenler): doğrulanmış sonuçlardan **çapraz-incident öğrenme**, kanıtla değişen kararın **farkının kaydı**, **başarısızlık nedeni sınıflandırması**, **"müdahale etmeme" kararının açık ve kayıtlı olması**, planın **güncel teşhise ait olduğunun kontrolü**, **gereksiz model çağrısının önlenmesi** ve tüm bunların **tek açıklanabilir kayıtta** toplanması.

## 2. Feature 4'ten farklı olarak eklenen yeni yetenekler

1. **Recovery Outcome Learning** – her müdahale adımı için `RecoveryOutcome` kaydı (Incident ID, kök neden adayı, seçilen eylem, alternatifler, önce/sonra durum, gerçek doğrulama, SLO önce/sonra, süre, yan etkiler, Safety kararı, insan onayı, gerekçe). Sadece `trusted` (doğrulanmış, veriye dayalı) kayıtlar karar mekanizmasına girer.
2. **Öğrenilmiş sinyal (`learned`)** – benzer koşullarda doğrulanmış sonuçlar skora küçük ve sınırlı bir bileşen olarak eklenir; önsel ile sıfıra doğru küçültülür (tek bir geçmiş başarı baskın olamaz). Karşılaştırılabilir sonuç yoksa bileşen **hiç yoktur** (eski skorlar değişmez).
3. **Başarısızlık nedeni sınıflandırması** – `WRONG_DIAGNOSIS`, `INEFFECTIVE_ACTION`, `NOT_APPLIED`, `INTERRUPTED`, `SECOND_FAULT_PERSISTS`, `SLO_VIOLATION_PERSISTS`, `INSUFFICIENT_VERIFICATION_DATA`, `UNKNOWN`. Her kategori kayıtlı bir olguya dayanır; yoksa `UNKNOWN`.
4. **Güvenli çekimserlik (abstention)** – gerekçeli `NEEDS_ATTENTION` / `INCONCLUSIVE`.
5. **Karar değişikliği kaydı** – önceki ve yeni seçim, farkın gerekçeleri (teşhis sırası/neden değişti, yeni kanıt, tekrarlanmayan eylem, öğrenilmiş sonuç).
6. **Plan geçerliliği** – karar bir `basis` parmak iziyle (kök neden adayları + atıf yapılan kanıt + arıza kimlikleri + inconclusive) damgalanır; Safety'ye ve çalıştırmaya gitmeden önce güncel teşhisle karşılaştırılır; eskimiş plan çalıştırılmaz.
7. **Gereksiz model çağrısı yok** – Diagnosis "kanıt değişmedi" diyip modeli tekrar çağırmıyorsa, Planning de aynı teşhis + atıf yapılan kanıt parmak izi için önceki seçenekleri yeniden kullanır (yeni Gemini çağrısı yok).
8. **Açıklanabilir karar kaydı** – `GET /api/incidents/{id}/adaptive-recovery` ve dashboard bölümü.

## 3. Değiştirilen / eklenen dosyalar

Yeni: `backend/app/agents/adaptive.py`, `backend/app/database/outcomes.py`, `backend/app/api/adaptive.py`, `backend/tests/test_adaptive_recovery.py`, `frontend/src/AdaptiveRecovery.tsx`, bu rapor.

Değişen: `agents/strategy.py` (learned bileşeni, simülasyona güvenmeme, yeni alanlar), `agents/strategy_nodes.py` (karar farkı, çekimserlik, basis kontrolü, sonuç öğrenme), `agents/orchestrator.py` (stale-plan kontrolü, başarısızlık analizi, run sonunda outcome kaydı, planning yeniden kullanımı, `diagnosis_reused`), `agents/planning_agent.py` (parmak izi + yeniden kullanım), `agents/multi_fault_nodes.py` (stale-plan, çekimserlik sonucu), `schemas/system.py` (`strategy.adaptive` + `weights.learned`), `main.py`, `api/routes.py`, `frontend/src/api.ts`, `frontend/src/Incidents.tsx`, `docs/zero_code_declared_changes.json` (sıfır-kod-transfer korumasının gerektirdiği açık beyan).

Veritabanı: yeni tablo `recovery_outcomes` (düz SQL, `sqlite3`; diğer store'larla aynı kalıp, tembel `CREATE TABLE IF NOT EXISTS`).

## 4. Recovery decision engine mimarisi

```
planning ─► StrategySelector.build   (Feature 4: sert eleme + skor)
              + learned_signal       (doğrulanmış çapraz-incident sonuçlar; sert elemeyi AŞAMAZ)
              + simülasyon güvensizliği (gerçek sistem simülasyonu yalanladıysa kredi yok)
           ─► _finalize_set          basis damgası, önceki↔yeni karar farkı, evaluate_abstention
           ─► (çekimserlik?) ─ evet ─► NEEDS_ATTENTION / INCONCLUSIVE, hiçbir şey çalışmaz
           ─► simulation ─► fold_simulation (değişiklik kaydı)
           ─► safety (önce plan_staleness) ─► approval ─► recovery ─► verification
           ─► (başarısız) classify_failure ─► retry_gate ─► diagnosis (Feature 9 öz-düzeltme)
           ─► run sonu: build_outcomes ─► recovery_outcomes (yalnız trusted olanlar öğrenmeye girer)
```

Değişmeyenler: Safety Agent, insan onayı, ActionGate ve executor yetkileri; LLM'e Docker/terminal erişimi yok; yeni ajan yok (7 ajan korunur).

## 5. Geçmiş sonuçlardan yararlanma mekanizması

- **Güvenilir (trusted)** = eylem gerçekten çalıştı + doğrulama kaydı veri içeriyor + sonuç `success` veya analizle `failure`. `INCONCLUSIVE`, `INTERRUPTED`, `not_executed` kayıtları saklanır ama öğrenmeye girmez.
- **Karşılaştırılabilir** = aynı sistem + ortak kök neden servisi + etkilenen servis kümesi benzerliği ≥ `strategy.history_min_similarity`. Farklı kök neden / çok farklı durum "yok sayıldı" diye gerekçesiyle listelenir.
- **Eyleme karşı sayılan** başarısızlıklar yalnız `INEFFECTIVE_ACTION`, `SLO_VIOLATION_PERSISTS`, `WRONG_DIAGNOSIS`. İkinci arıza, kesinti, eksik veri, uygulanamama eylemi suçlamaz.
- `net = (başarı − karşı) / (kullanılan + prior)` → tek başarı hiçbir zaman baskın değil. Skor bileşeni `0.5 + 0.5·net`, ağırlığı `weights.learned` (varsayılan 6/100).
- Her not "ipucudur, güvenlik onayı değildir" der. Politika elemesi (`policy`) sonrasında hiçbir öğrenilmiş başarı bir eylemi geri getiremez (test 4).
- Incident Memory (`history`) ile birlikte çalışır; ikisi de skor kırılımında ayrı görünür.

## 6. Strateji yeniden sıralama mantığı

- Her turda/analizde set yeniden kurulur; önceki set (aynı kapsam) ile `compare_sets` karşılaştırır: `first_decision`, `selection_changed`, `unchanged`, `simulation_changed`, `abstained` ve gerekçeler (teşhis sırası/nedeni değişti, yeni atıf yapılan kanıt, tekrar edilmeyen eylem, öğrenilmiş sonuç). Kayıt `StrategySet.changes` içinde kalıcıdır.
- Başarısız eylem, teşhis değişmedikçe elenir (mevcut); aynı eylem **aynı incident'ta** `repeat_limit` (varsayılan 2) kez başarısız olduysa otomatik kurtarma sona erer (`REPEATED_FAILURES`).
- Redis→Inventory örneği: kök neden sırası değişirse (Plan B kanıtı artarsa) skor yeniden hesaplanır, değişiklik gerekçesiyle birlikte kaydedilir. Plan, Safety'den **mutlaka** yeniden geçer.
- Yeni kanıt yoksa model çağrılmaz (bölüm 2.7). Bu, "Diagnosis kanıtı değişmedi" kararına bağlıdır; böylece mevcut regresyon davranışı (model her turda yeniden sorulur) kanıt değiştiğinde aynen sürer.

## 7. Başarısız kurtarma analizi

`classify_failure` (saf, deterministik) iki yerde çalışır: doğrulama düğümünde **ön okuma** (doğrulama kaydına `failure_analysis` olarak yazılır) ve run sonunda **nihai okuma** (sonraki turlar da bilindiği için). Kural özeti:

| Kategori | Dayanak (kayıtlı olgu) |
|---|---|
| NOT_APPLIED | recovery kaydında hata / eylem çalışmadı |
| INTERRUPTED | sonuç bilinmiyor (`executing`/`unknown`, reconciliation) |
| INSUFFICIENT_VERIFICATION_DATA | doğrulama INCONCLUSIVE / ölçüm yok |
| SLO_VIOLATION_PERSISTS | sistem cevap veriyor ama SLO sağlanmıyor |
| WRONG_DIAGNOSIS | **yalnız pozitif kanıtla**: sonraki turda başka hedefte doğrulanmış kurtarma, ya da hedef eylemden önce sağlıklıydı ama belirtiler sürdü |
| SECOND_FAULT_PERSISTS | hâlâ başarısız servisler başka kayıtlı bir arızaya ait, hedef sağlıklı |
| INEFFECTIVE_ACTION | eylem uygulandı, hedef hâlâ başarısız (teşhis yine doğru olabilir, `wrong_diagnosis_proven=false`) |
| UNKNOWN | atfedilemiyor |

Başarısız kurtarma otomatik olarak "yanlış teşhis" sayılmaz. `return_to_diagnosis` işareti Feature 9'daki self-correcting diagnosis'e dönüşü kaydeder; mevcut `retry_gate → diagnosis` yolu zaten her turda yeniden teşhis yapar (kanıt aynıysa model çağrılmaz).

## 8. SLO entegrasyonu

Outcome kaydındaki `slo`: `met / violated / partially_met / insufficient_data / not_defined`. Sistem SLO tanımlıyor ama doğrulama SLO ölçümü üretmediyse **sonuç üretilmez** (`insufficient_data`). Doğrulama "healthy" dese bile SLO `violated` ise kayıt `failure` (`SLO_VIOLATION_PERSISTS`) olur. Önce: tanı anındaki SLO ihlal kanıtları; sonra: doğrulamanın hata oranı, p95, istek sayısı, stabilizasyon durumu, hedefler. Süre: eylem kaydı → doğrulama kaydı (ölçülen, stabilizasyon beklemesini içerir). **Ölçülmeyen alanlar uydurulmaz** ("not measured"): error-budget etkisi ve işlem tamamlanma oranı için ayrı bir ölçüm kaynağı bu çalışmada eklenmedi (bkz. sınırlamalar).

## 9. Multi-Fault ve Async desteği

- Outcome kayıtları **adım/arıza başına** (`OUT-<inc>-R<n>-<step>`); `fault_ids` taşır. Bir arızanın başarısı diğerinin başarısızlığını "yanlış teşhis" yapmaz (çok-arızada sonraki-tur kanıtı kullanılmaz).
- `overall = FULLY_RECOVERED` yalnız her adımın son sözü başarı **ve** tüm arızalar `recovered` ise.
- Aynı servise çakışan müdahale: mevcut `busy`/eleme mekanizması korunur.
- Async: kuyruk temizleme/silme/yeniden çalıştırma eylem türü olarak **yoktur** (`purge_queue` vb. şemada geçersiz; testle doğrulandı). Kuyruk verisi kaybı faktörü (`queued_jobs_lost`, `jobs_in_flight`) yüksek riskte ve **insan onayı mümkün değilse** `DATA_LOSS_RISK` ile çekimserliğe yol açar; onay yolu varsa mevcut onay mekanizması karar verir.
- Üç sistemde (Commerce, Notification, File Processing) sistem adı kodda yok; yeni ayarlar yalnız `strategy.adaptive` (varsayılanlı) altında.

## 10. Frontend geliştirmeleri

Yeni bölüm **Adaptive recovery decision** (`AdaptiveRecovery.tsx`, Incidents ekranında Strateji karşılaştırmasının altında): tur başına seçilen plan, risk, Safety/onay durumu, alternatifler (sıra, skor "olasılık değildir", eleme gerekçeleri, öğrenilmiş sinyal ve Incident Memory etkisi), counterfactual sonuç (simülasyon olduğu belirtilerek), önceki→yeni karar ve gerekçesi, outcome (doğrulama, SLO önce/sonra, süre, yan etkiler), başarısızlık nedeni, sonraki karar, otomatik müdahale etmeme gerekçesi, arıza durumları. Veri yoksa "not measured / not enough data" yazar; sahte metrik yok. Mevcut tasarım dili (Badge, kart, renk tonları) korundu.

## 11. Çalıştırılan testler

Yeni dosya `backend/tests/test_adaptive_recovery.py` (37 test). İstenen 17 maddeye karşılık:

| # | Madde | Test(ler) |
|---|---|---|
| 1 | Doğru strateji seçimi | `test_the_best_supported_strategy_is_selected_…` |
| 2 | Alternatif sıralaması | aynı test (rank/skor sırası) |
| 3 | Önceki başarısızlığın etkisi | `test_a_failed_plan_changes_the_next_decision_…`, `test_verified_failures_of_the_action_lower_the_score_…`, `test_a_single_past_success_is_shrunk_…` |
| 4 | Geçmiş başarı güvenliği atlayamaz | `test_a_learned_success_cannot_lift_a_policy_elimination`, `…_still_meets_safety_and_the_executor_in_the_pipeline` |
| 5 | Yeni kanıtla strateji değişimi | `test_new_evidence_re_ranks_…` |
| 6 | Aynı başarısız planın tekrarlanmaması | `test_the_same_failed_action_is_not_repeated_…` |
| 7 | Failure classification | 11 parametreli `test_failure_classification_separates_the_causes`, `…_not_called_a_wrong_diagnosis_without_evidence` |
| 8 | Yetersiz kanıtta müdahale etmeme | `test_no_evidence_for_the_target_…`, `test_an_unknown_action_outcome_…`, `test_abstention_is_recorded_and_runs_nothing` |
| 9 | SLO sağlanmazsa başarı sayılmaz | `test_a_healthy_container_that_misses_its_slo_…`, `test_without_slo_data_…` |
| 10 | Multi-Fault | `test_multi_fault_outcomes_are_per_fault_…`, `test_a_plan_decided_on_an_older_diagnosis_is_stale` |
| 11 | Async Worker / Queue | `test_queue_clearing_and_job_deletion_do_not_exist_as_actions`, `test_losing_queued_work_…` |
| 12 | Human Approval | `test_an_approval_that_is_denied_leaves_a_not_executed_outcome_…` |
| 13 | Counterfactual entegrasyonu | `test_a_simulated_success_that_the_real_system_contradicted_earns_no_credit` |
| 14 | Prompt injection | `test_model_text_never_becomes_evidence_in_an_outcome_or_the_explanation` |
| 15 | Incident Memory entegrasyonu | `test_incident_memory_and_verified_outcomes_are_both_visible_in_the_score` |
| 16 | Eski sistem regresyonu | tüm `backend/tests` (aşağıda) |
| 17 | Frontend TS + build | `npm run build` (`tsc -b && vite build`) |

Ek: model çağrısı tasarrufu (`test_unchanged_diagnosis_and_evidence_do_not_cost_another_model_call`), tüm döngü + açıklama (`test_the_explanation_answers_…`), API (`test_the_explainable_record_and_the_outcomes_are_readable_through_the_api`).

## 12. PASS / FAIL / BLOCKED / NOT TESTED

| Alan | Sonuç |
|---|---|
| Yeni testler (`test_adaptive_recovery.py`) | PASS (37/37) |
| Backend regresyon (tüm `backend/tests`) | PASS: 654 testin 653'ü tek koşuda geçti (hata yok); son eklenen API testi ayrıca geçti. Koşu sırasında 4 eski testin başarısız olduğu ilk tur, gerçek nedenleri düzeltilerek giderildi (aşağıya bkz.) |
| `scripts/zero_code_check.py verify` | PASS (değişiklikler beyan edildi, sabit kodlu tanımlayıcı yok) |
| Frontend `tsc -b && vite build` | PASS |
| Frontend `oxlint` | PASS, 1 eski uyarı (`Orchestration.tsx`, bu özellikle ilgisiz) |
| İzole Docker smoke testi | NOT TESTED |
| Gerçek Gemini ile deney | NOT TESTED (istenmedi) |
| Tarayıcıda görsel kontrol (dashboard) | NOT TESTED (yalnız derleme/tip kontrolü) |
| Final benchmark / jüri hazırlığı | NOT TESTED (kapsam dışı) |

Gerçek nedenleri düzeltilen ilk-tur hataları: (a) planlama yeniden kullanımı her turda model çağrısına dayanan 3 eski testi bozmuştu → yeniden kullanım yalnız Diagnosis "kanıt değişmedi" derse devreye girecek şekilde daralttı; (b) `DATA_LOSS_RISK` genel `stateful_component` faktörünü de saydığı için normal bir db restart'ını engelliyordu → yalnız kuyruk/yarım iş faktörleriyle sınırlandı; (c) sıfır-kod-transfer koruması yeni çekirdek dosya değişikliklerinin beyanını istedi → `zero_code_declared_changes.json` güncellendi.

## 13. Gerçek ve mock testlerin ayrımı

Hepsi **mock**: `MockProvider`/`ScriptedLLM`, sahte Docker (`RecoveringDocker`), `httpx.MockTransport`, geçici SQLite. Gerçek Gemini, gerçek Docker/executor, gerçek Prometheus kullanılmadı. Dolayısıyla "gerçek sistemde şu başarı oranı" iddiası **yoktur**; mekanizmanın doğru çalıştığı kanıtlandı, gerçek dünya etkinliği ölçülmedi.

## 14. Kalan teknik sınırlamalar

1. **Error-budget etkisi ve işlem tamamlanma oranı** outcome kaydında yok: doğrulama bu alanları üretmiyor; uydurmak yerine boş bırakıldı (SLO: hata oranı, p95, istek sayısı, stabilizasyon var).
2. **Yeniden kullanım kapsamı**: planlama yeniden kullanımı yalnız Diagnosis kanıtı değişmediğinde devreye girer (mevcut kanıt parmak izine bağlı). Başarısızlık sonrası geri bildirim kanıtı eklendiğinde Diagnosis çoğunlukla yeniden sorulduğundan Planning de sorulur.
3. **WRONG_DIAGNOSIS** yalnız pozitif kanıtla verilir; bu yüzden birçok başarısızlık `INEFFECTIVE_ACTION`/`UNKNOWN` kalır (kasıtlı muhafazakârlık). Çok-arıza turlarında "sonraki başarı → yanlış teşhis" çıkarımı kapalıdır.
4. **Öğrenme alanı tek sistem içindir**; sistemler arası aktarım yok. Az veri olduğunda etkisi bilerek küçüktür (prior); gerçek faydası biriken geçmişe bağlıdır ve ölçülmedi.
5. `learned` ile Incident Memory aynı geçmiş incident'lardan beslenebilir; çift sayımı sınırlamak için ikisi de küçük ve sınırlı ağırlıktadır, ama tamamen bağımsız değillerdir.
6. **Süre** ölçümü eylem kaydından doğrulama kaydına kadardır (stabilizasyon beklemesi dahil); saf "iyileşme süresi" değildir.
7. Plan geçerlilik kontrolü kök neden adayları/atıf yapılan kanıt/arıza kimlikleri üzerinedir; kanıt metni değişse de kimlik değişmediyse plan "güncel" sayılır.
8. İnsan onayı reddi/zaman aşımı `not_executed` outcome olarak saklanır, öğrenmeye girmez (bir reddin eylemin işe yarayıp yaramadığı hakkında bilgisi yoktur).

## 15. Sonraki aşamaya geçmeye engel var mı?

**Engel yok** (yeni testler, regresyon ve frontend derlemesi geçti — ayrıntı bölüm 12). Final benchmark öncesi önerilen, bu özelliğin kapsamı dışında kalan adımlar: kısa izole Docker smoke testi, dashboard'un tarayıcıda görsel kontrolü ve ölçüm kaynağı varsa error-budget/işlem tamamlanma oranının outcome'a eklenmesi.

## Verdiğim kararlar

- `RecoveryOutcome` ayrı tabloda (`recovery_outcomes`) saklandı; öğrenmeye yalnız `trusted` ve `success|failure` kayıtlar girer.
- Öğrenilmiş sinyal skorda yeni, küçük (varsayılan 6) bir bileşen; veri yoksa bileşen tamamen çıkarılır (mevcut skorlar aynı kalır).
- Çekimserlik mevcut `needs_attention` yolunu kullanır; `INSUFFICIENT_EVIDENCE`, `STATE_UNCERTAIN`, `SIMULATION_MISMATCH`, `DIAGNOSIS_NOT_SUPPORTED` → `inconclusive`; diğerleri → `needs_attention`. `DATA_LOSS_RISK` yalnız onay mekanizması yokken (onay varsa onay karar verir; genel `stateful_component` faktörü bilerek hariç).
- Planning yeniden kullanımı Diagnosis'in `reused` sinyaline bağlandı (eski testlerin "her turda model sorulur" davranışını kanıt değişince korumak için).
- Başarısız doğrulamada `failure_analysis` doğrulama kararının çıktısına eklendi (yeni karar/ajan türü açılmadı).
- Stale plan Safety'ye girmeden reddedilir ve `needs_attention` döner; güvenlik olayı `stale_plan` kaydedilir.
- `docs/zero_code_declared_changes.json` güncellendi (çekirdek koruma, değişiklikleri açıkça beyan etmeyi gerektiriyor); `zero_code_baseline.json` değiştirilmedi.
- Git commit/push yapılmadı.
