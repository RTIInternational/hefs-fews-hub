# Container Image Overview

Provides the HEFS-FEWS Hub container image, designed for use on TEEHRHub and similar JupyterHub deployments, to support the exploration of HEFS ensembles using FEWS. Part of a CIROH-supported project.

The image is based on AlmaLinux 8.10 (chosen for official FEWS support), and includes:
- **JupyterLab** for interactive Python development and dashboarding
- **XFCE desktop environment** and **TurboVNC** for a full-featured remote desktop, allowing users to run FEWS in a graphical environment
- Pre-installed FEWS binaries, and AWS CLI for data access
- **Java 21 headless runtime** (`java-21-openjdk-headless`) for the Spark driver, plus `which` to locate executables. FEWS retains its bundled runtime.
- **TEEHR v0.8.0**, installed into the default `notebook` conda environment. Use `import teehr` directly in Python or the default Jupyter kernel; no activation or extra installation is required. Override `TEEHR_VERSION` with a tag or commit using `--build-arg TEEHR_VERSION=<ref>` when building.
- The `hefs-fews-hub` python package (also part of this repository)

This setup enables users to analyze hydrologic ensemble forecasts and interact with FEWS in a cloud-hosted desktop environment.

**Warning! This is currently highly experimental!**

## Signing in to HEFS-FEWS at TEEHR-Hub
1. Go to `https://teehr-hub.rtiamanzi.org/hub/spawn`
2. Sign in with your github account (you'll need to create one if you don't have it)
3. From the list, select `HEFS-FEWS Evaluation System`. Click `Start`
4. In the JupyterLab Launcher, open **Desktop** and **HEFS FEWS Dashboard**.
5. Select an RFC and a source (**Releases** (default), **Staging candidates** or the deprecated **Legacy**). For staging and releases, pick a package and review its manifest summary. Confirm the resolved base destination; choose a different writable directory if needed.
6. Click **Download Configs**. Once setup is complete, click **Launch FEWS** or use the generated FEWS shortcut in Desktop.
7. Check Desktop to confirm FEWS opened the selected configuration. You can provision another RFC from the same dashboard.

Things to watch out for:
* If the remote desktop is idle for too long, you may get logged out and may need to restart TEEHRHub!

## Download destination and retry behavior

The first non-blank setting wins:

1. **Base download directory** entered in the dashboard.
2. `download_dir` in `hefs_fews_dashboard.json` in the directory reported by `jupyter --config-dir`:
   ```json
   {"download_dir": "/path/to/writable/storage"}
   ```
3. `HEFS_FEWS_DOWNLOAD_DIR` in the dashboard process environment (for local Compose, set it in `.env`).
4. The running user's home directory (`/home/jovyan` in the supplied container). The Compose example persists this home via `.user_home`.

Use a path visible inside the running environment. Prefer an absolute path or `~/...`; no alternate mount is selected automatically. The dashboard previews the resolved location and available space. Before downloading, it checks writability and estimates required space from the S3 listing, plus the larger of 64 MiB or 5% for working space. Unknown object sizes result in a lower-bound estimate and a setup warning if provisioning can otherwise finish.

Each download is staged under the selected base directory, verified, and published to `<base>/<RFC>`. Normal errors discard that attempt's staged files; a retry starts fresh. There is no Cancel action. A forced server stop can leave a hidden `.hefs-<RFC>-*` staging directory. Inspect it before removing it and only do so after confirming no operation is running.

## Configuration sources and shared resources

All S3 access is read-only. The dashboard reads from bucket `ciroh-rti-hefs-data-use1` and never modifies or deletes objects.

| Source | S3 location | Notes |
| --- | --- | --- |
| Releases | `configs/<rfc>/releases/<version>/{config.zip,manifest.json}` | Default; shows a message if none exist |
| Staging candidates | `configs/<rfc>/staging/<candidate-id>/{config.zip,manifest.json}` | |
| Legacy | `HEFS_FEWS/<RFC>/` (per-file copy) | **Deprecated, removal planned February 2027** |

`<rfc>` is the lowercase RFC identifier. Packages are discovered by listing S3: only folders containing both `config.zip` and `manifest.json` are offered, newest id first. `latest.json` is not used.

For the separate validation, release publication, activation and rollback utilities, and the local release dashboard, see [release administration](docs/release-administration.md).

For a package, the dashboard:

1. Reads and validates `manifest.json`. It requires schema version 1, a matching RFC, a matching candidate id (staging only), `artifact.filename` of `config.zip` with a SHA-256, and a ZIP package format.
2. Downloads `config.zip` and verifies its SHA-256 against the manifest.
3. Checks that the archive contains `Config/`, `Import/`, `Models/`, `clientConfig.xml` and `sa_global.properties` at its root. It rejects an extra top-level directory, unsafe paths, links, and archives that cannot be extracted. Before extraction, it checks the expanded size against free space.
4. Extracts the archive directly into `<base>/<RFC>` with no extra directory level, then deletes the downloaded ZIP.

If any manifest `validation` flag is not `true`, provisioning finishes as **completed with warnings**.

The shared OHD plugins (`shared/ohd/ohdPlugins_25.1.zip`) and FEWS patch JAR (`shared/fews/fews-NA-202402-611181617-patch.jar`) are downloaded separately from the RFC package for every source, including legacy.

- **Cache location.** They are cached once under `<base>/.fews-shared/`, in a folder named from the S3 key, size and ETag. Switching RFCs or reinstalling reuses the cache. A changed S3 object gets a new cache folder, so older RegionHomes keep working.
- **Links in each RegionHome.** `<base>/<RFC>` gets `ohdPlugins` and `fews-NA-202402-611181617-patch.jar` links into the cache, and `Models/ohd` links to `../ohdPlugins`. This is the layout FEWS already uses. Any `Models/ohd/**`, `ohdPlugins/**` or patch JAR shipped inside an RFC source is skipped.
- **Damaged cache.** If a cache folder is incomplete, provisioning stops and names it. Move it aside and retry. Do not remove `.fews-shared` while any installed RegionHome still uses it.

If `<base>/<RFC>` already exists, provisioning stops before any download and asks for confirmation. Tick **Replace the existing local RFC configuration** and click **Download Configs** again. The existing folder is renamed to `<RFC>.backup-<UTC timestamp>` and is never deleted. If the new setup fails, the original is restored.

Shortcuts are named `~/Desktop/<RFC>.desktop`; a matching shortcut is reused. If it points elsewhere, move it out of the way before retrying. Launch uses the server's display or its single active TurboVNC desktop; if there is no unambiguous display, open Desktop and use the shortcut there. A started process does not prove FEWS loaded the RegionHome.

The timestamped technical log is at `~/.local/state/hefs-fews-hub/hefs_fews_config_panel.log`. It records phases, file counts, and exception types and stack locations, without raw AWS output or exception payloads.

## Provisioning verification

Run the automated provisioning suite from the repository root after installing the dashboard dependencies:

```bash
PYTHONPATH=src python -m unittest discover -v
```

The tests use temporary directories, fake S3 data, and a fake FEWS executable. To verify the real application in the target environment:

1. Start a clean dashboard session and open **Desktop** in JupyterLab.
2. Confirm the resolved destination and available storage.
3. Select a small test RFC that is not already installed.
4. Click **Download Configs**.
5. Confirm the entries under **Setup stages** advance in order.
6. Confirm the displayed file counters and the verified total.
7. Confirm setup completes only after the shortcut exists and **Launch FEWS** is enabled.
8. Inspect the downloaded directory tree under `<base>/<RFC>`.
9. Inspect `~/Desktop/<RFC>.desktop` and the referenced `start_fews_standalone.sh`: check `Exec`, `Path`, the FEWS runtime target and `-Dregion.home` argument.
10. Click **Launch FEWS** from the dashboard.
11. Confirm in Desktop that FEWS opens the selected configuration; the dashboard cannot confirm this.
12. Return to the dashboard without restarting it.
13. Select a different RFC.
14. Provision it in the same session.
15. Verify independent paths, file counts, and shortcut for the second RFC.
16. For a controlled failure, specify an existing regular file as the destination and start provisioning. Confirm the destination error, no success, and disabled launch.
17. Restore a writable destination, select an RFC not already installed, and retry without restarting.

### NWRFC staged package acceptance check

1. Select **NWRFC** and change the source to **Staging candidates**. Confirm `legacy-nwrfc-20261224T141415Z` is listed and its manifest summary shows the SHA-256 and validation status.
2. Click **Download Configs**. Expect about 680 MiB to download and about 2.1 GB after extraction. Confirm checksum verification passes.
3. Confirm `<base>/NWRFC` contains `Config/`, `Import/`, `Models/`, `clientConfig.xml` and `sa_global.properties` directly.
4. Confirm that `ohdPlugins` and the patch JAR in `<base>/NWRFC` link into `<base>/.fews-shared/`, and that `Models/ohd` resolves to `../ohdPlugins`.
5. Launch FEWS and confirm it opens the NWRFC configuration and loads the OHD models.
6. Provision another RFC. Confirm the setup notes say the shared resources were reused from the cache.