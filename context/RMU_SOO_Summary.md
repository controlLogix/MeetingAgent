# RMU SOO — SME Talking Points

**Document:** DVCAS RMU Sequence of Operation — 3-Breaker Open Transition MV RMU with ABB REX640
**Configuration:** Schneider Electric DVCAS 3-breaker RMU + ABB REX640 (HSTD ATS + 87T transformer differential)

---

## 1. System at a Glance
- **3 vacuum breakers** on the RMU:
  - **B1** — Source A incomer (34.5 kV)
  - **B2** — Source B incomer (34.5 kV)
  - **B3** — Transformer feeder
- **Open-transition ATS** between B1/B2 (never paralleled).
- Each RMU feeds **one three-winding step-down transformer** (1 primary, 2 secondaries).
- Sources A and B come from **two separate 34.5 kV MV switchgears** (paired). RMUs are split evenly across them for load balance.
- **Control power:** 125 VDC from station battery, dual feeders w/ best-source auctioneering diodes.

## 2. Protection & Control Architecture
- **Primary relay: ABB REX640** (with **HSTD** license = ATS function)
  - **27OU** — under/over voltage on B1/B2 (±10%) for ATS triggering
  - **87T** — three-winding transformer differential
  - **63L** — coordinated SF6 low-density lockout across all three breakers
  - **50BF** — breaker failure on B1, B2, B3
  - Hardwired trip outputs to the **two transformer secondary main breakers**
- **Primary overcurrent: Schneider VIP410A** (one per breaker, inside DVCAS)
  - 50/51, 50N/51N
  - O1 = phase trip, O2 = earth trip, **O3 = watchdog** (control power / relay health → REX640)
  - Reports separately to SCADA via Modbus RTU through **DMP3 gateway** (REX640 does NOT read VIP data)
- **Time sync:** NTP from GNSS NTP server.

## 3. Sensor Architecture (talk crisply on this)
- **6× ABB Combisensors (KEVCY 36)** on B1/B2 — **voltage used for ATS**, current outputs **terminated in 10 Ω resistors** (not used). Done because the cable compartment must accommodate elbow + surge arrestor + sensor.
- **9× KECA 80** current sensors for **87T** (3 primary + 3 each secondary winding).
- **2× ABB AR5 merging units** — pin remap voltage + current to RJ45 for REX640 SIM1903.
  - AR5 #1 = B1 voltage + Sec winding 1 current
  - AR5 #2 = B2 voltage + Sec winding 2 current
- Transformer primary KECAs go **direct** to REX640 SIM1903.

## 4. Key Hardwired Interfaces (not GOOSE — by design)
- **ATS Transfer Permissives (MV → RMU):** Two +125 VDC inputs to REX640, one per source. Driven by the upstream **MV switchgear feeder REX615 X110 SO1**. **Both must be high to permit transfer.** Wire-as-heartbeat (loss of voltage = inhibit, no separate watchdog).
- **RMU Source Trip Bus (RMU → MV):** Two SOs (one per source) **diode-OR'd (1N5408)** with up to 4 other RMUs onto a daisy-chain that drives the MV feeder REX615 into 86 lockout. Asserted on **B1/B2 50BF (immediate)** or **B1/B2 63L (after B3 opens)**.
- **DPDT interposing relays** on B1 and B2 LV control compartments:
  1. Hardwired mutual-exclusion close interlock between B1/B2
  2. Clean 52B status feedback to REX640
  - B3 doesn't need it — uses DVCAS TBX-54/55 directly.

## 5. Breaker Open Paths (REX640 → DVCAS)
| Path | Terminals | Use |
|---|---|---|
| **Close** | TBX-217/218 (500 ms pulse) | Normal |
| **Open (no lockout)** | TBX-219/218 (500 ms pulse) | ATS, scheduled, manual SCADA |
| **86 Trip (lockout)** | TBX-86/87 (maintained) | Protection events; blocks reclose until manual reset |

**Trip Indication TBX-341/342** tells REX640 the DVCAS tripped from its own internal protection (e.g., VIP410A through Mitop) → enables proper alarming + Lockout mode.

## 6. RMU Modes
- **Test** — all 3 disconnected; full HMI control for commissioning
- **Manual** — auto-transfer disabled, interlocks remain; Level 2 alarm
- **Automatic** — normal HSTD ATS operation
- **Transfer Inhibit** — transfer paused but breakers still operable (B3 open, transformer alarm, both sources dead, or **either** MV permissive low)
- **Lockout** — REX640 takes remote close control away on the affected breaker; manual 86 reset required at RMU. Causes: any local 86, Trip Indication, FTC/FTO, VIP watchdog fault, DPDT interlock fault.

## 7. Key Sequences (memorize the headline action)
- **Power-on:** REX640 boots Auto, 3 s inhibit, close B3, transfer to whichever source has voltage (A preferred).
- **Source A failure (8.5):** 27OU trips → 3 s Source Failure Timer → if Source B available & not locked out → commit transfer (open B1, **5 s pause**, B2 transfer delay 3 s, verify B side voltage, close B2).
- **Retransfer to A (8.6):** Default 3600 s timer once A is back; can be triggered earlier by B failure or operator.
- **Hung Transfer:** Both sources lost — sit with B1/B2 open, B3 closed; restore on first source returning.
- **Force Transfer:** Operator override; places RMU in Manual; ignores destination source health.
- **Stagger:** RMUs on same MV feeder stagger reclose by **150 ms × position** to avoid inrush.

## 8. Transformer 86 Lockout (Section 9)
**Triggers:** B3 VIP trip (via Trip Indication), B3 63L, **87T**, oil temp trip, oil low-level trip, PRD alarm.
**Actions:**
1. 86 trip B3 (maintained)
2. Normal-open B1 and B2 (NOT locked out — remain available)
3. Hardwired 86 trip both transformer secondary main breakers
4. Verify all 5 breakers open; FTO → Level 4 "Failure to Trip"

## 9. SF6 Low Density (63L) — Section 10
- **B1 63L:** 86 trip B2 + B3 + sec mains → when B3 open, **assert Source A Trip Output** to drive MV feeder to 86; once B1 dead → 86 trip B1. Failsafe 5 s.
- **B2 63L:** mirror; failsafe 10 s.
- **B3 63L:** 86 trip B1 + B2 + sec mains; once both source breakers open → 86 trip B3. (Stays internal — does NOT trip MV.)

## 10. Breaker Failure (50BF) — Section 10A
- **B1 50BF:** Immediately assert Source A Trip Output (kills MV feeder for A) + 86 trip B3 + cascade sec mains. **Do not** trip B2 (preserve alternate source).
- **B2 50BF:** Mirror.
- **B3 50BF:** 86 trip whichever of B1/B2 is closed (per mutual exclusion, only one is) + cascade sec mains. **Does not** assert source trip outputs (B3 fault is transformer-side from MV's view).

## 11. Watchdog / Loss-of-Comms (Section 11)
- 52A/52B discrepancy >2 s → DPDT relay fault → Level 4 + Lockout
- Command response check 500 ms → FTC/FTO + Lockout
- Trip Indication coherence (52B must follow within 500 ms)
- VIP410A watchdog (O3) loss → Level 3 + Lockout
- AR5 voltage / KECA current plausibility checks
- Permissive supervision: one low → Level 3 (source-side inhibit); both low → Level 4 ("Both MV permissives lost — RMU isolated")
- HSR/SCADA loss 30 s → Level 3 alarm; REX640 keeps running autonomously

## 12. SCADA Alarm Levels (Ignition convention 0–4)
- **L4 Critical:** 86 lockouts (87T, 63L, oil trip, PRD, FTC/FTO, DPDT fault, both permissives lost)
- **L3 High:** vacuum trip, oil temp alarm, oil low-level alarm, VIP watchdog, single permissive lost, SCADA comms loss
- **L2 Medium:** vacuum alarm, Manual / Transfer Inhibit active
- **L0 Diagnostic:** disconnected/earthed/manual breaker ops

## 13. Quick Reference — RMU/Feeder Mapping (§13.5)
- Each RMU has **two** ATS permissive inputs (one per source feeder).
- Each MV feeder REX615 daisy-chains its X110 SO1 to **5 RMUs**.
- Tables in §13.5 cover DVCAS, ITI, ABB-1B, ABB-1D series — each row = (Source A feeder / Source B feeder / 5 RMUs).
- Common return shared via station battery common.

## 14. Open Items / Things to Flag
- §13.4 — original "RMU2 30 ms" stagger appears to be a transcription typo; assumed N × 150 ms pattern.
- §13.5 last ABB-1D row "1D2 / MV-D2-2 (B2)" — confirm B2 vs B3 to match pattern.
- Several SO terminal assignments for the RMU source trip bus are **TBD pending drawings**.

---

## Cheat-Sheet Phrases for the Call
- "REX640 is the brain — HSTD does the ATS, 87T does transformer diff, plus it coordinates 63L SF6 lockouts and 50BF across all three breakers."
- "VIP410A handles overcurrent inside the DVCAS and reports to SCADA on its own Modbus path through the DMP3 gateway. REX640 only learns of VIP trips through the Trip Indication contact."
- "Combisensors are voltage-only here — current is shorted through 10 Ω because the elbow + surge arrestor + sensor stack-up doesn't leave room to use both."
- "MV–RMU coordination is fully hardwired: permissives down, source-trip bus up. No GOOSE between switchgear classes — the wire is the heartbeat."
- "For 50BF on a source breaker, we kill that MV feeder upstream via the source trip bus and 86-trip B3 — but we deliberately leave the *other* source breaker available so we can recover."
