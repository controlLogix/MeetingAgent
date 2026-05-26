# Draft Reply to Adam Johnson — MV Switchgear SOO §6.3 Cross-Switchgear Lockout

> **Adam:** "This would drop all RMUs in the ring. Not just the ones already connected to the faulted source. @ahmer FYI. This kind of makes the RMU inhibit pointless if the sources are already instantly gone."

---

## Suggested Reply

Hey Adam — two things:

**1. Scope of the cross-trip is one feeder pair (5 RMUs), not the ring.**

Per §13.5 of the RMU SOO, each MV feeder REX615 daisy-chains to exactly **5 RMUs**, and each RMU is served by **one specific feeder pair** (one A-side feeder + one B-side feeder in the paired switchgear). When H0x-A's RF3Q operates and cross-trips H0x-B, only the **5 RMUs** on that H0x feeder pair lose both sources. The other ~25 RMUs in the switchgear pair (served by H01–H06's other feeder pairs) keep both their A and B sources and continue operating normally. So it's a 5-RMU consequence, not a switchgear-wide one.

**2. The RMU permissive isn't pointless — it covers the cases where cross-trip *isn't* commanded.**

The cross-switchgear lockout only fires on **local RF3Q latched** (Case 1). The permissive does the work in three other scenarios where there is no instantaneous loss of source:

- **Case 3 — unlocalized IS limiter operation** (§8.3): IS limiter operates but no RF3Q latches. Source A drops at the breaker, but the paired switchgear is *not* tripped — B-side stays energized. The RMU permissive going low on A is what prevents the RMU from transferring onto the unlocalized fault path. Without the permissive logic the RMU would happily transfer to B and might be re-energized into an upstream issue when the IS limiter is reset.
- **RMU source trip bus received** (§6.4): A downstream RMU has commanded an upstream 86 on the feeder. That deliberately does **not** cross-trip the paired feeder (so the other 4 RMUs on the daisy keep B). Permissive drops on A only.
- **Race window during Case 1**: The cross-switchgear lockout takes ~25–50 ms to land at the paired feeder. The local permissive deasserts in <5 ms. That window is small but non-zero, and the permissive is what guarantees the RMU doesn't initiate a transfer in that interval.
- **Test / Manual / IRF / breaker unavailable**: Permissive also gates on `BKR_AVAIL AND IRF_OK` per §9.2. None of those conditions trip the breaker; they need the permissive path to inhibit transfer.

So for Case 1 specifically you're right that the permissive is redundant *with* the cross-trip — both go away. That's intentional belt-and-suspenders. But the permissive does the actual work in Cases 2 (cross-trip received), 3 (unlocalized), RMU-source-trip-bus, and the relay-health/breaker-availability inhibit conditions.

If your concern is "why trip the paired feeder at all on local RF3Q," that's a deeper question — happy to dig into it, but the short version is: a confirmed localized fault on Side A is treated as a sufficient reason to also clear Side B at the *common* feeder pair so the affected 5 RMUs sit cleanly de-energized for inspection rather than back-feeding through B into a possibly-shared fault path. We can revisit if the Owner wants a less-conservative behavior (RF3Q localized → trip only the local feeder, leave the paired side up for a single-source operation on the affected RMUs).

—Nick

---

## Backup talking points if it comes up live

- **Numerical sanity check:** With 4 paired switchgear sets (A/B/C/D series in §13.5) × 5 feeder pairs each × 5 RMUs per pair = ~100 RMUs total in the system. A single RF3Q event removes both sources from 5 of them, i.e. **~5%**, not "all RMUs in the ring."
- **The permissive's *killer feature* is Case 3** (unlocalized IS limiter). Without it, an unlocalized bus/main fault would let RMUs transfer to a healthy-looking but possibly-compromised switchgear before anyone has investigated.
- **Design lever, if Adam wants less-aggressive behavior:** Make the cross-switchgear lockout configurable — disabled would mean Case 1 leaves Side B feeding the affected 5 RMUs in single-source operation. Trade-off: the 5 RMUs keep power, but you've lost redundancy on a confirmed-faulted feeder pair until the fault is cleared, and the operator now has to remember to investigate while the system looks "fine" on B.
