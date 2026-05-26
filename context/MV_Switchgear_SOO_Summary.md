# MV Switchgear SOO — SME Talking Points

**Document:** ABB SONEPAR MV Switchgear Sequence of Operation
**Configuration:** ABB SONEPAR MV switchgear — 6 feeders + 1 spare + 1 main with **IS limiter**, ABB **REX615** protection on every cubicle, ABB **RF3Q** short-circuit detection on each feeder.

---

## 1. System at a Glance
- **8 cubicles** per switchgear:
  - **H01–H06:** Feeder breakers (600 A radial; each daisy-chains up to **5 RMUs**)
  - **H07:** Spare cubicle — REX615 used for **switchgear-wide monitoring** only
  - **H08:** Main incomer breaker; **IS limiter** is upstream of H08
- **Paired switchgear architecture:** Each MV switchgear is paired with one other at the site. The pair forms **Source A / Source B** for the RMUs they jointly serve.
- **Control power:** 125 VDC from two station batteries with a **common common** (shared return) — no isolation needed for cross-switchgear or RMU signaling.
- **Time sync:** NTP from same GNSS NTP server as the RMU REX640s.
- **SCADA:** HSR-ring redundant Ethernet to Ignition (same system as RMUs).

## 2. Per-Cubicle Protection
- **H01–H06 (each):**
  - **REX615 (BCF1)** — 50/51, 50N/51N, 27/27P (±15%), 86, plus all the bus / cross-switchgear / RMU-trip-bus logic.
  - **RF3Q (BA0035E)** — short-circuit detection coordinated with the IS limiter. **Two-phase (L1/L3) protection-class CTs (P5/P10).**
  - RF3Q logic: **K1** (local feeder current > ~10×I2N√2) AND **K2** (IS limiter operated bus) → **K3 latches**, within K1's 0.3 s window.
- **H07:** REX615 monitoring — IS limiter release-for-closing, IS limiter operated tap, RF3Q operate bus tap.
- **H08:** REX615 — main 50/51, 50N/51N, 27/27P (±20%), 86; monitors IS limiter operated, external blocked, IRF, UAUX2 failure, arc flap. **H08 86 also locks out H07** (existing interlock).

## 3. Three Internal Switchgear Buses (this is the heart of the design)
1. **Short-Circuit Detection Bus** (X16-2, pre-existing per BA0035E):
   - Source: IS limiter XDC-421/441 ("Tripped A").
   - Distributed to every feeder + H07 → arms each RF3Q (K2) and feeds REX615 BI3 for visibility.
2. **RF3Q Operate Bus** (X16-4, **new**):
   - Source: each H01–H06 REX615's **X105 SO2** (driven by local BI2 via PCM600 software latch, with operator-resettable release).
   - Distributed back to every feeder REX615 BI4 (and H07 BI) — gives each REX615 a global "any RF3Q operated" view; local-vs-other is discriminated by comparing BI4 to BI2.
3. **RMU Source Trip Bus** (one per source side, **new**):
   - **RMUs → MV.** Each of up to 5 RMUs contributes a +125 VDC SO through a series **1N5408** blocking diode onto a daisy-chain back to the serving feeder REX615.
   - Diodes prevent back-feed between RMUs sharing the bus.
   - Triggers from RMU side: **B1/B2 50BF (immediate)** or **B1/B2 63L (after B3 opens)** per RMU SOO §10/§10A.

## 4. Cross-Switchgear Lockout
- Each H01–H06 REX615 transmits via **X105 SO1 (X5-13/X5-11)** to its paired feeder's REX615 **X130 BI4** in the paired switchgear (~20 ft away, direct hardwired pair).
- Asserted on **local RF3Q operated** → trips and 86-locks **both** paired feeder breakers, removing both A and B sources from the affected RMUs (they go to RMU Lockout per RMU SOO §7.5).
- **Not** asserted on RMU-source-trip-bus events — the paired switchgear stays available so the other 4 RMUs on the daisy-chain keep their alternate source.

## 5. ATS Transfer Permissive (replaces GOOSE — talking point)
**Single hardwired +125 VDC signal per feeder to all 5 served RMUs.** High = transfer permitted; Low = inhibit.

PCM600 logic per H01–H06 REX615:
```
LOCAL_RF3Q       := BI2
IS_LIMITER       := BI3 (X2-65)
ANY_RF3Q         := BI4 (X2-66)
MATE_TRIP_RX     := X130 BI4
RMU_TRIP_RX      := BI (TBD)
BKR_AVAIL        := breaker_closed OR breaker_ready_to_close
IRF_OK           := REX615 internal fault negated
LOCKOUT_86       := local 86 (any cause)

ISL_UNLOCALIZED  := IS_LIMITER AND NOT ANY_RF3Q
INHIBIT_LOCAL    := LOCAL_RF3Q OR LOCKOUT_86 OR ISL_UNLOCALIZED
XFER_PERMISSIVE  := NOT INHIBIT_LOCAL AND IRF_OK AND BKR_AVAIL
                    → drives X110 SO1 (X5-12/X5-14)
```
- **Wire-as-heartbeat:** loss of voltage at the RMU = inhibit; no separate watchdog needed.
- The single failure mode that does **not** fail-safe is a wire shorted to +125 VDC (mitigated by routing in protected raceway and periodic SO contact testing in Test mode).

## 6. The Three Fault Cases (memorize these)
### Case 1 — RF3Q operates on a feeder (LOCAL fault localized)
- t≈0: IS limiter operates (~2 ms). SCD bus asserts.
- t<1 cycle: local RF3Q latches (K3). BI2 high.
- <5 ms: REX615 → INHIBIT_LOCAL → permissive drops. **All 5 RMUs on this feeder pair lose A-side permit.**
- Concurrent: cross-switchgear lockout to mate; RF3Q operate bus contribution.
- ~25–50 ms: paired feeder receives mate trip → 86 locks → B-side permit drops.
- **Result:** RMUs on this feeder pair lose **both** sources → enter RMU Lockout.

### Case 2 — Cross-switchgear lockout received
- BI4 on X130 asserts → REX615 86 locks the breaker → BKR_AVAIL drops → permissive low.
- Recovery requires originating side to be cleared and reset first.

### Case 3 — IS limiter operated, NO RF3Q latched (UNLOCALIZED — bus or main fault)
- SCD bus high, ANY_RF3Q low → ISL_UNLOCALIZED true on **all six** feeders → all 6 A-side permissives drop simultaneously.
- **No** mate trip commanded — paired switchgear unaffected; B-side permits stay high.
- RMUs primary on this switchgear → A-side off, B-side on; RMUs primary on the paired switchgear are unaffected.
- **H07 REX615 raises Level 4: "Unlocalized IS limiter operation."**
- Recovery: investigate bus and main **before** resetting IS limiter.

## 7. Feeder Response to RMU Source Trip Bus (Section 6.4)
When a feeder REX615's RMU-source-trip-bus BI asserts:
1. **Soft 86** locks out this feeder breaker.
2. Permissive → low (all 5 RMUs on the feeder lose source-side voltage).
3. **Does NOT** assert cross-switchgear lockout — paired feeder stays up so the other RMUs keep their alternate.
4. Level 5 SCADA: "MV Feeder Hxx 86 Lockout via RMU Source Trip Bus."
5. Reset: manual at REX615 HMI after originating RMU's trip condition is cleared and its SO has deasserted.

## 8. Modes
- **Test:** per-breaker via HMI; permissive forced low → all served RMUs inhibit transfer.
- **Manual:** operator direct control; permissive reflects only protection state.
- **Automatic:** normal — permissive driven by Section 9 logic.

## 9. SCADA Alarm Highlights (Ignition levels)
- **L5:** Local RF3Q operated, Cross-switchgear lockout received, RMU source trip bus received, H08 main 86 lockout
- **L4:** IS limiter operated, Arc flap operated (TBD per UNRESOLVED-01), feeder 50/51/50N/51N trip, REX615 IRF, **Unlocalized IS limiter operation (H07)**
- **L3:** IS limiter external blocked / IRF / UAUX2 failure, ATS permissive deasserted (any cause)
- **L2:** IS limiter release-for-closing condition changed

## 10. Unresolved Items (be ready to flag)
- **UNRESOLVED-01 — Arc flap operated:** Currently terminated at H08 X105-B3 but **action is undefined.** Candidates: (A) alarm only, (B) trip H08 only, (C) trip all H01–H08 + drop all permissives, (D) Option C + trip the upstream substation feeder breaker. Wiring options for distribution: spare H08 X115 SO1 OR a dedicated arc-flap bus through X16.
- **UNRESOLVED-02 — Signals to upstream substation feeder breaker:** Whether IS limiter operated and/or arc flap operated should be carried upstream for SCADA correlation or direct trip is **pending Owner direction.**
- Several terminal assignments for the **RMU source trip bus BI** at the MV side and the **RMU SO terminals** are **TBD pending drawing review** (DVCAS, ITI, ABB).

## 11. Recovery Cheat Sheet
| Scenario | Reset Path |
|---|---|
| Case 1 (RF3Q latched) | Repair fault → reset RF3Q at relay → reset 86 at REX615 → reset 86 at paired feeder REX615 |
| Case 2 (mate trip RX) | Originating side must reset first; then reset 86 here |
| Case 3 (unlocalized) | Investigate bus/main → reset IS limiter; SCD bus deasserts → permissives auto-restore |
| RMU source trip bus | Investigate originating RMU → clear its 50BF/63L → its SO deasserts → reset 86 at this feeder |
| H08 main 86 | Reset H08 (also clears H07 lockout) → restore main bus per ABB SONEPAR procedure |

---

## Cheat-Sheet Phrases for the Call
- "Each feeder has two protection devices that work together: REX615 for normal overcurrent and earth fault, and an RF3Q that's specifically there to localize an IS-limiter-operated fault."
- "We solved the GOOSE-vs-hardwired question by going fully hardwired between switchgear and RMU. The +125 VDC ATS permissive is also the heartbeat — if the wire dies, you inhibit, no separate watchdog logic."
- "There are exactly three fault cases the scheme is built around: local RF3Q, mate-trip received from the paired switchgear, and unlocalized IS-limiter operation. H07's REX615 is the one that raises the unlocalized-fault alarm."
- "Cross-switchgear lockout takes out the paired feeder so a localized fault yanks both sources from the affected RMUs — but the RMU source trip bus deliberately does NOT cross over, because we want the paired feeder to stay up for the other 4 RMUs on the daisy-chain."
- "The RF3Q operate bus carries each feeder's own SO2 contribution back through a software latch — the global OR view is on BI4, and we discriminate local vs other by also looking at BI2."
- "The big open items are arc-flap action (UNRESOLVED-01) and whether anything goes upstream to the substation feeder breaker (UNRESOLVED-02). Both need Owner direction."
