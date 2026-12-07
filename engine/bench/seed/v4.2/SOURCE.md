# v4.2 seed

`v4.2_run/` and `v4.2_set/` are byte-for-byte copies of `runs/v4.2_run` and `runs/v4.2_set` from
https://github.com/t0ni082/KLASS at commit `94f1931` (2026-10-29, "Update release file references").
The files keep their CRLF line endings; `v4.2_set/data/manifest_v4.2.json` lists their SHA-256.

The importer reads only the data files. `v4.2_run/` is the reference implementation the parity tests
compare against (bench/tests/refs.py).
