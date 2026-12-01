# WireUp release and update flow

The installer is now a **one-time download**. It installs the app and writes a
version marker (`wireup-version.json`) that is independent of the installer's
component `done` state. Every later release publishes a small update bundle;
the installed app downloads and applies it from the **Update** button.

## What the installed Update button does

1. Fetches `update-manifest-linux.json` / `update-manifest-windows.json` from
   the latest GitHub release.
2. Compares the manifest version with `wireup-version.json`.
3. Downloads the update bundle and verifies its SHA-256.
4. Stops the local backend/agent, replaces only code-bearing files:
   - frontend `dist`
   - backend Python source
   - LangGraph agent source
   - Electron `app.asar` (staged as `app.asar.next` and swapped on relaunch)
5. Runs `pip install` only when a `requirements.txt` changed. The Python
   environment, user projects, Arduino cores, `.env` files, and databases are
   never replaced.
6. Writes the new version marker and automatically relaunches WireUp.

The installed Agent dock still talks to the local agent on `127.0.0.1:4097`;
that agent keeps using hosted auth at `https://wireup-agent.onrender.com`.

## Publishing an update

1. Make the code change.
2. Bump the version in **both** `package.json` and `installer/package.json`.
3. Commit and push to `main`.
4. Tag and push the tag:

   ```bash
   git tag -a vX.Y.Z -m "vX.Y.Z"
   git push origin main
   git push origin vX.Y.Z
   ```

5. The release workflows build and publish, for each platform:
   - the one-time installer
   - `wireup-update-<platform>.tar.gz|zip`
   - `update-manifest-<platform>.json`

Existing users click **Update** in the app. They never need a new installer.

## CI inputs

- `AGENT_ENV_FILE` (repo secret): optional agent `.env` baked into installers.
  It is excluded from update bundles so user secrets are never overwritten.
- `VITE_AGENT_BASE_URL`: keep empty for the standard installed-app layout.

## Local verification

```bash
python3 scripts/build_update.py \
  --platform linux --version 0.0.0-test --stage /path/to/staged/payload --out /tmp/wireup-update-test
```

The script prints the archive and generated manifest paths.
