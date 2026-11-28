# Two free Render services: backend + Arduino compiler

```text
Existing frontend → existing WireUp backend → new wireup-compiler
                       AI + database           Arduino CLI only
```

This small/free configuration supports **Arduino Uno, Nano (ATmega328P), and Mega 2560**. It does **not** install ESP32, Pico, or QEMU. Those boards return a clear unsupported-board error rather than a broken artifact. Compilation is remote; AVR simulation remains in the browser. A cloud server cannot access USB devices attached to your computer.

**All dependency/toolchain installation happens during the Render Docker build, not on your laptop or in this workspace.** No local Docker/Arduino installation is needed.

## 0. Make the changes available to Render

Push the prepared changes to GitHub before deploying. Both the backend and compiler must deploy code containing this update. For this Arena session the branch is `arena/095f8ddc-wireup`; select it on both services after it is pushed, or deploy `main` after merging these changes there. Do not point Render at an unchanged `main` and expect these files to exist.

The steps below use the dashboard and **keep your existing backend**. Do not create a second backend through a new Blueprint. The repository-root `render.yaml` has also been updated for remote compilation, but existing manually configured services still need their dashboard settings changed.

## 1. Choose one compiler secret

Generate a random secret with your password manager, or with existing Python:

```sh
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Use the exact same value for `REMOTE_COMPILE_TOKEN` on the two services below. It must be 32–256 printable ASCII characters with no spaces. Keep it server-only: do not commit it, paste it in chat, put it in a URL, or use a `VITE_` variable. It is separate from `WIREUP_ACCESS_TOKEN` and user JWT secrets.

## 2. Create ONLY the new compiler service

Render dashboard → **New → Web Service** → connect this same repository.

| Setting | Value |
| --- | --- |
| Name | `wireup-compiler` (or any available name) |
| Branch | The pushed branch containing these changes |
| Region | Same as the existing backend |
| Language / runtime | **Docker** |
| Root Directory | **Leave blank** |
| Dockerfile Path | `deployment/remote-compile/Dockerfile` |
| Docker Build Context | `.` (repository root) |
| Docker Command | **Leave blank**; the image supplies it |
| Instance Type | **Free** |
| Health Check Path | `/health` |
| Environment | `REMOTE_COMPILE_TOKEN` = the secret from step 1 |

Deploy. The first build installs the pinned CLI, AVR core and two small libraries; subsequent wake-ups reuse that image. Do not add database credentials, AI API keys, frontend tokens, or an environment group containing them to this service. No disk is needed.

Wait until it is live, copy its **actual public HTTPS URL** from Render, and open `<compiler-url>/health`. Expect `status: "ok"`, `arduino_cli: true`, and the three board IDs. This verifies startup/CLI presence, not a real firmware compile. `/compile` requires the secret and only accepts POST requests; it is not a browser page.

Free services cannot receive private-network traffic, so use the public `https://...onrender.com` URL, not Render's internal hostname.

## 3. Update the EXISTING backend

Keep its current domain, region, plan, database/auth configuration and AI provider keys. Deploy the updated code, then set:

**Root Directory:** blank (repository root)

**Build Command:**

```sh
pip install --no-cache-dir -r backend/requirements.txt
```

**Start Command:**

```sh
python -m backend.run
```

**Environment:**

```dotenv
REMOTE_COMPILE_URL=https://YOUR-ACTUAL-COMPILER-SERVICE.onrender.com
REMOTE_COMPILE_TOKEN=THE-SAME-SECRET-FROM-STEP-1
```

Use the compiler URL with **no `/compile` suffix**, query string, or token in it. The backend appends `/compile` and adds the authentication header.

Remove the old backend `INSTALL_ARDUINO_CLI`, `INSTALL_ESP32_CORE`, `ARDUINO_CLI_PATH`, and `ARDUINO_DIRECTORIES_*` values: they are not needed in remote mode. Most importantly, **replace the old build command**, not just those variables. Do not remove unrelated environment variables. Keep the backend's existing `/api/health` health-check path.

Save and redeploy the backend. With `REMOTE_COMPILE_URL` configured, it does not need any Arduino executable. The old CLI-path error should no longer be reached for supported boards.

## 4. Frontend and first use

Keep the frontend's API URL pointing to the **existing backend**, not the compiler. Do not put `REMOTE_COMPILE_TOKEN` in frontend configuration.

Redeploy the frontend from the updated code to pick up the longer compile timeout for two possible Render cold starts. Its existing build script already runs `tsc -b` before Vite. No frontend environment changes are required.

Open the app, create an Uno project, compile a simple Blink sketch, then run the browser simulation. Syntax/library errors are returned as compiler diagnostics; a successful result contains real Intel HEX, not base64-encoded HEX.

## Limits and troubleshooting

- **Supported now:** Uno, Nano ATmega328P, Mega 2560. The image pre-bakes Arduino CLI 1.2.2, `arduino:avr@1.8.6`, the AVR core's bundled libraries (`Wire`, `SPI`, `EEPROM`, `SoftwareSerial`), and 25+ popular hardware libraries (`Adafruit GFX Library`, `Adafruit SSD1306`, `DHT sensor library`, `Adafruit NeoPixel`, `FastLED`, `LiquidCrystal`, `LiquidCrystal I2C`, `Servo`, `Keypad`, `OneWire`, `DallasTemperature`, `RTClib`, `U8g2`, `IRremote`, `TM1637`, `NewPing`, `AccelStepper`, `MPU6050`, `MFRC522`, `ArduinoJson`, etc.). Any other library from the 7,000+ Arduino Library Index can be searched/installed via `/libraries/*` (and MCP tools) or auto-resolved and installed automatically during `/compile` when a `#include <...>` header is missing.
- **One Uvicorn worker, one compile at a time, `--jobs 1`.** Busy requests are rejected, not queued indefinitely. Compilation has a 90-second limit, bounded source/output size and temporary-directory cleanup. On timeout/cancellation the compiler process group is killed. HTTP disconnects do not always cancel an ASGI handler, so the hard compile timeout still applies.
- **Cold starts:** Render Free sleeps after 15 minutes idle and may take around a minute per service to wake. The frontend now allows 270 seconds for an AVR compile request, including wake-up overhead. This is a waiting budget, not a predicted compile time or uptime guarantee. Ordinary project-list/chat requests retain their existing timeouts; if the backend is asleep, open its health URL and retry after it wakes.
- **Shared allowance:** the workspace's 750 free instance-hours/month cover all of its free web services combined. Two services running continuously use that quota in roughly 15.6 days. Avoid keep-alive pings; leave the compiler asleep when unused. Build minutes and bandwidth also have workspace limits.
- **Storage:** the baked-in toolchain survives wake-up; runtime build cache is disposable. This setup does not fix persistence for projects stored on the existing backend's local filesystem.
- **Still seeing `ARDUINO_CLI_PATH`:** verify the backend deployed the updated branch and has a nonempty `REMOTE_COMPILE_URL`. The compiler's CLI path is already defined in its Dockerfile.
- **Authentication failure:** check that the two `REMOTE_COMPILE_TOKEN` values match exactly. Never use the public frontend access token for this.
- **503 / 504:** inspect compiler deploy/runtime logs. It may be waking, have failed its build, or have hit a memory/time limit. Try a minimal Uno sketch. No automatic compile retries are made, to avoid duplicate builds.
- **Pico/ESP32:** deliberately not enabled in this lean deployment. They need additional toolchains, board-specific artifact handling and resource verification. Adding only a core to this image does not enable them. Existing ESP32 QEMU simulation is a separate concern; this compiler does not replace it.
- **Security boundary:** authenticated server-to-server access, board allowlist and include-path checks are not a hostile-code sandbox. The non-root compiler container has no AI/database credentials, but compiler vulnerabilities or preprocessor tricks require stronger isolation for a public multi-tenant production service. Do not add sensitive files or secrets beyond its compiler token.

Render references: [Free service limits](https://render.com/docs/free), [Docker deployment settings](https://render.com/docs/docker).

## Validation for this change

No packages/toolchains were installed locally, no tests were added or run, and no Docker image was built here. Python AST syntax checks, Docker shell/command syntax checks (parse-only), and `git diff --check` passed. `tsc -b` was attempted but could not run (`tsc: command not found`); neither TypeScript nor frontend dependencies are installed here, and the no-install instruction was respected. The Render build and first real firmware compile still need to be verified after deployment.
