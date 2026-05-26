# Meeting Open Questions — SME Answers from the SOOs

Cross-referenced to the two Sequence of Operation documents you just downloaded (RMU SOO and MV Switchgear SOO).

---

## Q1. Voltage sensing integration feasibility for REX640 / "voltage presence indicators instead"

**The RMU SOO already commits to full 3-phase voltage sensing — not presence indicators.** (RMU SOO §2.1, §2.3)

- **6× ABB Combisensors (KEVCY 36, p/n 1VDC001023R0001)** on B1 and B2 (3 per breaker, one per phase).
- Voltage outputs feed **2× ABB AR5 merging units** → **3× RJ45** into **REX640 SIM1903**.
  - AR5 #1 = B1 (Source A) voltage + transformer secondary winding 1 current
  - AR5 #2 = B2 (Source B) voltage + transformer secondary winding 2 current
- Transformer **primary** KECAs go direct to SIM1903.

**REX640 is NOT channel-limited here — the AR5 merging units are the workaround.** Three RJ45s per AR5, two AR5s; SIM1903 has the capacity. Ahmer's "up to four voltage sensing points, previously implemented" recollection is consistent with this scheme.

**⚠ If we drop to voltage presence indicators only we lose:**
- The §13.4 **±10% 27OU** threshold capability (the entire ATS source-failure trigger).
- The §11.2 analog plausibility watchdog on AR5 voltage inputs.
- 3-phase imbalance / single-phasing detection.

That has to be a conscious design downgrade, not a default.

The Combisensor **current** outputs are intentionally terminated in 10 Ω resistors — that's **physical compartment fit** (elbow + surge arrestor + sensor stack), not a REX640 limitation.

---

## Q2. VIP relay output compatibility with REX640

**Already specified and confirmed.** (RMU SOO §1.4, §3.1, §3.6, §11.1)

- VIP410A 3 output relays: **O1 = phase fault trip, O2 = earth fault trip, O3 = watchdog** (control power + relay health).
- **Trip Indication contact at TBX-341/342** is the hardwired feedback to REX640 (aggregate of VIP-driven Mitop trips).
- **VIP410A O3 watchdog contact** wires direct to a REX640 BI; loss → Level 3 alarm + Lockout.
- VIP410A reports separately to SCADA via **Modbus RTU through the DMP3 gateway**. **REX640 does not read VIP Modbus data — by design.**

Jeff's statement matches the SOO. **No new design decision required.**

---

## Q3. RF3Q fault communication and ATS inhibition implementation

**Fully designed in the MV Switchgear SOO §3, §4, §6, §9.** Hardwired, not GOOSE — deliberate.

**Sequence:**
1. IS limiter operates (~2 ms) → **Short-Circuit Detection bus** (X16-2, pre-existing per BA0035E) to all feeders + H07.
2. Local **RF3Q** latches K3 if its feeder current crossed threshold within K1's 0.3 s window → **fault localization**.
3. Local RF3Q operated → REX615 BI2 → PCM600 asserts:
   - **X105 SO1** → cross-switchgear lockout to paired feeder (~25–50 ms)
   - **X105 SO2** → **RF3Q operate bus** (X16-4) to all other feeders' BI4
   - **X110 SO1** → drops the **+125 VDC ATS Transfer Permissive** to the 5 served RMUs
4. RMU REX640 sees permissive low → inhibit transfer to that source (RMU SOO §3.4 / §7.4).
5. **Unlocalized** (IS limiter operated, no RF3Q latched) → all 6 permissives drop; **H07 REX615 raises Level 4 "Unlocalized IS limiter operation"**.

PCM600 logic (MV SOO §9.2) is explicit:
```
ISL_UNLOCALIZED  := IS_LIMITER AND NOT ANY_RF3Q
INHIBIT_LOCAL    := LOCAL_RF3Q OR LOCKOUT_86 OR ISL_UNLOCALIZED
XFER_PERMISSIVE  := NOT INHIBIT_LOCAL AND IRF_OK AND BKR_AVAIL
```

**Two hardwired interfaces ABB and ITI must accept on the RMU side:**
- **+125 VDC ATS transfer permissive INPUT** — two per RMU (one per source); both high to permit transfer; wire-as-heartbeat (RMU SOO §3.4 / §7.5.1).
- **+125 VDC source trip OUTPUT** — two per RMU; diode-OR'd (1N5408) onto a daisy-chain back to the MV feeder REX615; driven by B1/B2 50BF (immediate) or 63L (after B3 opens) per RMU SOO §10 / §10A.

**Open piece:** SO terminals on the RMU side and BI assignment on the MV side are TBD pending drawing review. That is the only unresolved item — the *protocol* and *logic* are fully baked.

---

## Q4. RMU config files availability for FAT (escalation justification)

The SOO defines **what FAT must demonstrate**, which is the escalation lever:

- **HSTD ATS license** loaded and configured (RMU SOO §3.4, §13.3 — procured with REX640 or via PCM600 license upgrade).
- **27OU** ±10% per §13.4.
- **87T** three-winding differential per breaker coordination study (§4.3).
- **50BF** breaker failure on B1/B2/B3, ~100–200 ms (§10A).
- **DPDT interposing relay** wiring on B1/B2 LV compartments (§3.3).
- All hardwired DVCAS I/O at TBX terminals (§3.1, §3.2, §13.1).
- The two ATS permissive inputs + two source trip outputs (§3.4).
- Stagger timing N × 150 ms by RMU position on feeder (§13.4).
- Watchdog/lockout logic (§11) — DPDT discrepancy, FTC/FTO, VIP O3, Trip Indication coherence, AR5 plausibility.
- Mode logic — Test / Manual / Auto / Transfer Inhibit / Lockout (§7).

**That config has to exist now to be testable in <2 weeks.** Ahmer's escalation aligns with SOO scope.

---

## Q5. Need for additional vendor / engineering support

The SOOs suggest support is needed at three vendor boundaries plus one upstream design item:

- **ABB (REX640 + AR5 + REX615):** HSTD config, AR5 channel mapping, new PCM600 logic in MV SOO §9.2, X105/X110/X130 wiring, RF3Q operate bus tie-in.
- **Schneider (DVCAS + VIP410A):** TBX-341/342 Trip Indication, VIP O3 repurposed to watchdog, Modbus to DMP3 gateway.
- **ITI:** Acceptance of the +125 VDC permissive input architecture, the diode-OR'd source trip bus output, and the DPDT interposing relay arrangement.
- **Substation / Owner:** **MV SOO UNRESOLVED-01** (arc flap action — A/B/C/D options at H08 X105-B3) and **UNRESOLVED-02** (whether IS limiter operated and/or arc flap signals go upstream to the substation feeder breaker). Both require Owner direction; D-options require substation engineering.

---

## Bottom-Line for the Call

| Question | Status |
|---|---|
| Q1 — voltage sensing | **Decision needed.** SOO commits to full sensing via Combisensor + AR5; downgrading to presence indicators kills 27OU ATS and watchdog. Don't silently default. |
| Q2 — VIP/REX640 compatibility | **Already resolved in SOO.** Documentation/communication issue, not design. |
| Q3 — RF3Q → RMU ATS inhibition | **Already resolved in SOO.** Only open detail is TBD terminal assignments at the SO/BI ends. |
| Q4 — RMU config files | **Real schedule risk.** SOO scope drives FAT scope; configs must exist this week. Escalate. |
| Q5 — vendor support | **Yes, at 3 vendor boundaries + Owner.** Two unresolved items in MV SOO need Owner direction (arc flap action, upstream substation signaling). |
