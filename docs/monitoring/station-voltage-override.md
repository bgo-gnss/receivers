# Station-specific voltage limits

Some receivers sit **below their supply**: a long cable, or a logger or regulator in
the feed. Their PowerStatus value is the battery voltage minus a steady drop, so
the fleet `power_type` limits (`database.cfg [voltage_*]`) misjudge them.

These stations carry their own limits in `stations.cfg`:

```ini
[SVIN]
voltage_thresholds = 10.2, 10.6, 13.6, 14.6   # crit_low, warn_low, warn_high, crit_high — RECEIVER side
voltage_offset     = 1.38                     # battery ≈ receiver + offset (display only)
voltage_basis      = cable-corrected; … (vitjun 6022) …
```

| Where | What it does |
|---|---|
| `health/voltage_override.py` | Parses the override. A malformed value is logged and the fleet limits are used. |
| `load_thresholds(voltage_override=…)` | The override replaces all four voltage limits and wins over `power_type`. |
| PolaRx5 TCP, RxTools fallback, Trimble and G10 extractors | Judge the voltage with the station limits. |
| `live_health` | Adds `thresholds_source='station'`, `battery_equiv_voltage`, `voltage_offset` and `voltage_basis` to `metrics.power`. |
| `db_writer._sync_voltage_override` | Copies the override into the `stations` columns as a separate guarded UPDATE. Removing the override clears the columns. A config file that fails to load leaves them as they were. |
| migration 082 `station_dashboard_data` | Uses the station limits for `voltage_status` and for the overall and details correction. Appends `voltage_thresholds_source`, the four limits, `voltage_offset`, `battery_equiv_voltage` and `voltage_basis`. |
| Icinga `send_voltage_check` | Judges the voltage with the station limits. |
| Grafana | Overview "Volt (stn)" column (receiver value coloured by the station's own limits, plus `batt~`). Station detail: a neutral "Receiver" gauge, a "Battery est. (rx + offset)" gauge, and the basis in the history title. |

Limits apply to the **receiver** reading. `battery_equiv_voltage` is an estimate
for people to read and never decides a status.

## SVIN (Svínafellsheiði, neðri): the evidence (December 2026)

**Feed:** six 100 Ah AGM batteries, then a 200 m 10 mm² cable (about 0.69 Ω round
trip), then the instrument box. In the box, the PolaRx5 is powered through the
Campbell CR6. The diodes were removed on 2026-12-09.

Field readings, 2026-12-10 around 10:30 UTC (TOS vitjun 6022):

| Point | V |
|---|---|
| Battery terminals | 12.92 (at 0.50 A) |
| Campbell CR6 | 12.58, which matches a cable drop of 0.34 V |
| Receiver PowerStatus | 11.45–11.55 |

**CR6 against receiver over 100 hours, 10–14 Dec 2026**
([`data/svin_cr6_vs_receiver_2026-12-10_14.csv`](data/svin_cr6_vs_receiver_2026-12-10_14.csv)):
- CR6 minus receiver is **1.037 ± 0.021 V** (min 0.976, max 1.119). This pairs each CR6
  hourly record, stamped at the end of its hour, with the receiver mean over that hour.
- The slope against voltage is **−0.004 V/V** across 12.24–13.04 V. The charge event
  on 12 Dec covers that whole range, so the drop is a **constant offset, not a function
  of battery voltage**.
- The 0.34 V cable drop comes from one reading at 0.5 A. It scales with current,
  which is nearly constant at this site.

**Offset:** battery ≈ receiver + 0.34 + 1.04 = **receiver + 1.38 V**. This agrees
with the 1.37–1.47 V gap measured in the field.

**Limits:** receiver 10.2 / 10.6 / 13.6 / 14.6 V, which is battery ≈ 11.6 / 12.0 /
15.0 / 16.0 V.
- 12.0 V is about 50 % charge for AGM.
- 11.6 V is close to empty under load. It is also where the SVIN–SVIE fixed
  ratio fell to 0.73 (against 0.89) while the receiver read under 10.2 V.

**Voltage before 2026-12-10 is not a reference.** Until 2026-12-09 the feed had
diodes and a failing regulator, and the receiver went as low as 9.5 V.

**Cross-check:** CR6 `U_batt` / hourly `volt` over PakBus at
`tcp:10.4.2.22:6785` (no password; `pycampbellcr1000`). The logger itself only keeps
data from 2026-12-10 12:00 onward. IMO's LoggerNet holds the long history.
