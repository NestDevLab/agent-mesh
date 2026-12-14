# Registered follows: frozen day qualification

The fixture freezes 51 stopped child sessions and 28 parent sessions on
2026-12-14, through 14:38:03.017585 UTC. Selection used each child's latest turn
end that day, with no later start through that cutoff. IDs are aliases; bodies,
source paths and native IDs are excluded. QUESTION inputs are retained alongside
REPLY, NOREPLY and ERROR normalization (this day emitted no NOREPLY inputs).

The replay uses existing normalization and attribution helpers, exact native
spawn/source, completed bridge and live Mesh relationships. Registrations and
valid item ownership/group grants are counterfactual, present before the day;
observed source activity is retained. The graph snapshot was read at extraction,
not retained at the historical cutoff. This is a policy replay, not live proof.

At a 60-second polling phase of zero, with five-minute settling:

| Open-run grace | Wakes | Cohort woken | Cohort receipts | Still pending |
| --- | ---: | ---: | ---: | ---: |
| 0 seconds | 61 | 38 | 6 | 7 |
| 3600 seconds | 47 | 36 | 6 | 9 |

Across all 60 polling phases, totals are 60–61 and 46–47 wakes, respectively.
The six phase-zero cohort receipts are results from sessions that are themselves
responsibles under the assumed claims. Pending cases: six busy responsibles,
one settling result, plus two open-run holds in the one-hour scenario.
Every case's phase-zero reason is in `registered-follows-results.json`;
`follows-day-model.py` recomputes all cases and every normalized fact.

Known wakes for an already resumed child: zero, independently checked against
observed starts. **Useful versus already-collected wakes remains unclassified.**
There are 243 parent completion notices without a per-result collection binding;
they cannot prove a result was collected. All 61 or 47 wakes remain unknown on
that axis. Thus neither a noise-rule pass nor noise greater than usefulness is
established. Historical collection evidence or an agreed prospective acceptance
rule is required before activation; tests and CI do not close this decision.

A further bounded check paired parent call IDs with 2,816 tool outputs, child
identities, full normalized result bodies/hashes and return times. The 113 native
`wait_agent` outputs have no result binding; 25 `wait` calls address execution
cells. Eleven Bash body-match candidates concern cases already treated as
responsible-result receipts, so none classifies a simulated wake. Missing
matches stay unknown. This does not establish that historical measurement is
impossible; it records what the retained trace check did and did not prove.
