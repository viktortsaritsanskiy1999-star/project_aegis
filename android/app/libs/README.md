# Samsung Health Data SDK — Local Debug Pilot Binary Placement (`:app`)

Place the official **Samsung Health Data SDK** Android archive downloaded from Samsung Developer Portal into this directory:

- Required file (debug diagnostic pilot): `samsung-health-data-api-*.aar` (currently `samsung-health-data-api-1.1.0.aar`)

## Licensing, Isolation & Git Policy

- Samsung Health Data SDK `.aar` binaries are proprietary to Samsung Electronics and are **NOT** licensed for standalone redistribution in source repositories.
- `.aar`, `.jar`, `.zip`, `*LICENSE*`, and `*EULA*` files in this folder (as well as `/1.1.0/`) are strictly excluded via `.gitignore` and must never be committed or pushed to Git.
- In HR-04 Phase 2, this SDK is wired strictly as a **debug-only** dependency (`debugImplementation`). Release builds (`:app:assembleRelease` / `:app:compileReleaseKotlin`) have **zero** dependency on this archive.
- For local read-only debugging on Galaxy S24+, enable **Developer Mode for Data Read** in *Samsung Health → Settings → About Samsung Health* (tap the version line 10 times).
