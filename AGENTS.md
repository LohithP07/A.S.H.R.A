# A.S.H.R.A — agent instructions

## Start here

Read `README.md` before exploring, planning, or changing code. It covers
installation, configuration, the API, tools, connectors, and the architecture.

## Verify before claiming done

```powershell
python -m compileall -q ashra build.py server.py tests
python -m pytest -q        # only after: python -m pip install -e ".[dev]"
python build.py            # only when the graph artifact changed
```

Report the real output. If tests could not run, say so and why. CI is
`windows-latest` on Python 3.11–3.13; the local interpreter may be newer.

## Non-negotiables

- Privacy boundary: no cloud fallback for `private`/`sensitive`; `secret` refuses the
  model entirely (`ashra/router.py`).
- Credentials are references only. Never put a key/token in `config.json`, source, or
  local notes. Use `python -m ashra.credentials set <ref>`.
- State-changing tools require approval; subagents get the lower permission ceiling and
  never receive approval-gated tools.
- Gmail stays read-only (`BODY.PEEK[]`; no `STORE/APPEND/EXPUNGE/COPY/MOVE/DELETE`).
- Filesystem tools stay inside the notes root; reject `..` and blocked names.
- Viewer code uses `textContent`/`createElement`; never `innerHTML` for untrusted data.
- Bind `127.0.0.1` only; serve only `viewer/`.
- Keep API errors in the `{"error", "detail"}` envelope and deletes behind
  `confirm: true`.
- Do not reset, revert, or "tidy" unrelated user changes.
