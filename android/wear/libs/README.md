# Samsung Health Sensor SDK — Local Binary Placement (`:wear`)

Place the official **Samsung Health Sensor SDK** Android archive downloaded from Samsung Developer Portal into this directory:

- Required file: `samsung-health-sensor-api-*.aar` (exact version downloaded from Samsung Developer Portal)

## Licensing & Git Policy

- Samsung Health Sensor SDK `.aar` binaries are proprietary to Samsung Electronics and are **NOT** licensed for standalone redistribution in source repositories.
- `.aar`, `.jar`, and `.zip` files in this folder are strictly excluded via `.gitignore` and must never be committed or pushed to Git.
- For local debugging on **Galaxy Watch8 Classic**, enable **Developer Mode** in *Settings → Apps → Health Sensor Service* (tap the title 10 times and accept Samsung's developer license). Production distribution requires Samsung Health Partner Program registration matching the release signing SHA-256 of `com.hai.aegis`.
