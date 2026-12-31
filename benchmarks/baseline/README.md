# Baseline benchmark (original architecture)

Results and method: `docs/PHASE0_AUDIT.md`. These are the scripts as run, on **Linux only**
(`run.py` reads `/proc` and uses `taskset`); they are not yet portable to macOS.

`run.py` expects a work folder containing `bench/` (these scripts), `app/` (a copy of the repo),
`venv312/` (Python 3.12 with backend requirements), `k6` (v1.4.2 binary) and an empty `out/`.

    venv312/bin/python bench/run.py 100:60s 500:60s 1000:60s 2000:60s

- `results/baseline.jsonl`, `repeat.jsonl`: unmodified app
- `results/wal.jsonl`: diagnostic, database file switched to WAL mode
- `results/ram.jsonl`: diagnostic, database in RAM (not durable)
- `bugs.py`, `race.py <repo>/backend`: reproduce the audit findings
