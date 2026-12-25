# Signal ranges, rolling test over 70 days (position cost 0.1%)

80 BingX perpetuals, 1-minute data, 70 days, 48 scored days. Indications: the ranged signal
sources plus the CTS-G (`Stable-02-01-03#`) families. Each day the sets are chosen only from
results already settled in the previous 7, 14 or 21 days (`scripts/roll.py`); PF is after cost.

| Range  | Sets   | PF of all sets | Best selection rule      | Its PF | First / second half | Days up / down |
| ------ | -----: | -------------: | ------------------------ | -----: | ------------------- | -------------- |
| Short  | 22,464 |          0.593 | 21 days, PF at least 1.25 |  0.795 | 0.763 / 1.161       | 7 / 6          |
| Medium | 14,976 |          0.884 | 14 days, PF at least 1.5  |  0.979 | 0.959 / 1.032       | 24 / 24        |
| Long   | 11,232 |          0.959 | 14 days, PF at least 1.5  |  0.973 | 0.932 / 1.075       | 22 / 26        |

**No range and no selection rule reached PF 1.0.** A stricter entry bar raises PF, but not above 1.
The second half of some rules is above 1 while the first half is below, so this is not a stable
edge. No minimum PF can be recommended from this data, and no set is marked as performing.
The ranges and CTS-G families are therefore research tools only; the live engine does not trade them.
