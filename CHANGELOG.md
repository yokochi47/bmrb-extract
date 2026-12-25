# Changelog

## 1.1.1 (changes since 1.1.0)

Range: `5ccf101e` .. `30a99e2b`, plus this version bump and changelog.

### npm build packages

- Packages flagged by Dependabot are updated: `tar`, `minimatch`, `glob`, `domutils` and `css-what`
  in the frontend, and `esbuild` in `pdf/`. They are used only at build time, and the frontend
  build output is unchanged by the update. (`30a99e2b`)
- Angular 21 still requires the vulnerable versions, so `frontend/package.json` replaces them with
  npm `overrides`. Remove these when moving to Angular 22. `tar` 8 does not work with the archive
  extraction in `pacote` and `node-gyp`, so check that override first if `ng add` or `ng update`
  fails. (`30a99e2b`)

### Frontend (1.1.0 -> 1.1.1)

- **Terms and Conditions** (updated December 25th, 2026) link to the wwPDB policies and the
  recommendations of the wwPDB NMR Validation Task Force, mention the NEF Working Group, and state
  that the generated report must not be used for journal peer review. (`5ccf101e`, `952c29cc`)
- Updated service logo, also used in the PDF report, and shown slightly larger in the top bar.
  (`835cdb20`)

### To do at each production site

1. Run `./reload_wfe.sh` to put frontend 1.1.1 live.
2. Run `./pdf/build.sh` to rebuild the PDF-report image with the new logo and `esbuild`.

There is no backend, flow, configuration or schema change.

## 1.1.0 (changes since 1.0.0)

Range: `db9ddaac`..`63a675bf`, plus this version bump and changelog.

### Security (GHSA-2393-8qv2-cxhx)

Reported and fixed by Jon Wedell. Affects 1.0.0 and earlier; upgrading is strongly recommended.

- **Prefect API (critical).** Port 4200 was published on all interfaces without authentication,
  which allowed remote command execution on the worker. It now listens on loopback only, and the
  API requires the credentials in `PREFECT_SERVER_API_AUTH_STRING` / `PREFECT_API_AUTH_STRING`.
  (`db9ddaac`)
- **Chart tooltips.** Text from uploaded files is HTML-escaped. (`c6e3a5eb`)
- **Conversion containers** see only their own run's directories and the conversion's `cache/`,
  with capabilities dropped and memory and process limits set. maxit and the PDF report run
  without network access. Symlinks are never served as results. (`ae72538a`)
- **Logs and errors.** SQL parameters are no longer logged, and unexpected errors return a
  reference to the backend log instead of the exception text. (`594089d8`)
- **Rate limits and audit records** use the real client address from nginx. (`a8202f5f`)
- **Limits.** Anonymous mail endpoints are rate-limited, and at most `MAX_CONCURRENT_RUNS`
  (default 4) flow runs execute at once. (`fd967191`, `ccf6a8a6`)
- **Tokens and peer data.** Archive directories always use the canonical token, and data from the
  peer site is validated before use. (`521e8a3f`)
- **npm packages** with known vulnerabilities are updated. (`4f970dc2`)

### Annotators

- **All sessions** gets a **Download** button next to Open. It saves the conversion's workspace
  (`cache/` plus every run's input/output/log) as `<conversion_id>_WHOLE.zip`. Each run's `work/`
  is left out because it can contain `AUTH_SECRET` during a run. The new endpoint is
  `GET /api/admin/workspace_zip`: annotators only, login cookie, audited. (`d5dab682`)
- Annotators who open a session via its administrative handle (All sessions -> Open) now see
  the uploaded-file tables on the summary page and in the download page's statistical report.
  `GET /api/files` and `GET /api/upload_files` used to filter `upload_file` by the request token,
  which never matched the `token_admin`, so these tables were empty. (`d5dab682`)

### Frontend (1.0.0 -> 1.1.0)

- **Terms and Conditions** (updated December 24th, 2026) state when a NEF file is provided
  (Section 9). The download page's note on a missing NEF file links there. (`106b55c0`, #142)
- The upload page's notice on CYANA restraint files lists more of the standard file extensions.
  (`c1e8dd59`, `6b55ac6e`, #124)
- New service logo, also used in the PDF report (`63a675bf`), and shown slightly larger in the top
  bar.

### To do at each production site

1. If port 4200 is still published on all interfaces, close it first: with this version's
   `compose.yml`, run `docker compose up -d --no-deps prefect-server` while no conversion is
   running.
2. Back up `.env`, then re-run `./config.sh`. It generates the Prefect credentials, keeps them on
   later runs, and picks up version 1.1.0. Compare the result with the backup, because hand edits
   to template defaults are reset. Delete the backup afterwards.
3. While no conversion is running, run `./setup.sh`, then `./start.sh`. This rebuilds the
   frontend, nginx and PDF-report images, recreates the services with the new credentials, and
   redeploys the flows.
4. Consider deleting old backend logs, which contain session tokens.

The Prefect UI now asks for the credentials in `.env` and is reachable only from the host:
`ssh -L 4200:127.0.0.1:4200 <host>`. There is no schema change.

## 1.0.0 (changes since 1.0.0-rc3)

Range: `be6f6c28`, plus this version bump and changelog.

### PDF report: acknowledged warnings (Sections 10 and 11)

- **Section 10, Model warnings**, lists the geometry-outlier metrics of the converted coordinate
  that the user acknowledged on the summary page. If neither a `co-cif` nor a `co-pdb` file was
  uploaded, it says that no coordinate file was uploaded. (`be6f6c28`)
- **Section 11, NMR data warnings**, lists the NMR warning types of level 1–4 that the user
  acknowledged, colored by severity as on the summary page, with active rows in red. Errors and
  level-0 (ignorable or corrected) warnings are not listed. (`be6f6c28`)
- Each group shows at most 30 items. Longer groups end with a notice that points to the JSON
  report file (NMR) or the converted `C_<id>_model.cif` (model) for the full list. These tables
  use smaller type than the rest of the report. (`be6f6c28`)

### Backend and flow

- The coordinate-validation and NMR-validation parsers move unchanged from `app.py` to the shared
  `backend/app/core/validation.py`. `GET /api/coordinate_validation` and
  `GET /api/nmr_validation` return the same output as before. (`be6f6c28`)
- `process_session` uses the same module to write `warnings.json` and passes it to the PDF image
  with `--warnings`. This step is best-effort: if it fails, the PDF still renders and says the
  warnings are unavailable. (`be6f6c28`)

### Frontend (1.0.0-rc3 -> 1.0.0)

- Version bump only.

### To do at each production site

1. Run `./pdf/build.sh` to rebuild the PDF-report image with Sections 10 and 11.
2. Redeploy the flows:
   `docker compose exec prefect-worker sh -c "cd /flows && prefect deploy --all"`.
3. Re-run `./config.sh` to pick up version 1.0.0.
4. Run `./reload_wfe.sh` to put frontend 1.0.0 live.

The backend change takes effect without a restart, because `./backend/app` is bind-mounted.
There is no schema change.

## 1.0.0-rc3 (changes since 1.0.0-rc2)

Range: `9d86ccbd` .. `bcedece6`, plus this version bump and changelog.

### New upload file type `nm-res-st2`

- **NMR restraints (NMR-STAR V2 format)** can now be uploaded for OneDep deposition. These are
  NMR-STAR V2.1 restraint files (`distance_constraints` saveframes), which py-wwpdb_utils_nmr
  supports from 5.5.0. The flow sends them to NmrDpUtility as atypical restraint files with their
  type unchanged. The value is added to the `upload_file_type` enum (ordered `nm-res-sch` <
  `nm-res-st2` < `nm-res-syb`), the ORM enum, the frontend file-type catalogue, the PDF report
  labels and the served report JSON schema. (`bcedece6`)
- The `nm-shi-st2` / `nm-csp-st2` labels drop ", seq+cs loop" and now read "(NMR-STAR V2 format)".
  (`bcedece6`)

### Report JSON schema

- `nmr-data-processing-report-schema.json`, offered on the download page, is updated for the v5
  report, including `nm-res-st2`. (`9d86ccbd`, `bcedece6`)

### Frontend (1.0.0-rc2 -> 1.0.0-rc3)

- The new file type and relabelled types in `file-types.ts`, and the updated report schema.

### To do at each production site

1. Run `./postgres/alter_upload_file_type.sh` to add `nm-res-st2` to the live `upload_file_type`
   enum (idempotent).
2. Check that the Swarm `py-wwpdb_utils_nmr` image is 5.5.0 or later.
3. Run `./pdf/build.sh` to rebuild the PDF-report image with the new labels.
4. Re-run `./config.sh` to pick up version 1.0.0-rc3.
5. Run `./reload_wfe.sh` to put frontend 1.0.0-rc3 live.

The `models.py` change takes effect without a restart, because `./backend/app` is bind-mounted.
There are no flow changes, so no redeploy is needed.

## 1.0.0-rc2 (changes since 1.0.0-rc1)

Range: `3343b323` .. `df42e70f`, plus this version bump and changelog.

### Processing dialog

- **No longer stuck on "Processing…" after a file is edited following a run.** First seen on
  C_8000409. Changing a file's type or selection after a run (`PATCH`/`POST /api/upload`) puts the
  session back to `uploading`. `GET /api/progress` only reported `done` when the session was
  `completed`/`failed`, so reopening the dialog from the banner polled forever. After a reload, the
  banner also said "A conversion is in progress". `done` now only requires that the session is not
  `processing`. The finished tasks are still not reported as done while their outputs are being
  registered. (`df42e70f`)
- **When a run fails, the footer offers "See upload summary for blocker details"** instead of a
  disabled "Proceed to upload summary" button. (`21eaafde`)

### Info page

- "Steps for NMR data conversion" is now a numbered list. (`3343b323`)

### Frontend (1.0.0-rc1 -> 1.0.0-rc2)

- The dialog footer and info-page changes above (`page.upload.html`, `page.info.html`).

### To do at each production site

1. Re-run `./config.sh` to pick up version 1.0.0-rc2.
2. Run `./reload_wfe.sh` to put frontend 1.0.0-rc2 live.

The backend fix takes effect without a restart, because `./backend/app` is bind-mounted. There are no
schema, flow or PDF-report changes.

## 1.0.0-rc1 (changes since 0.10.1)

Range: `3f02fe0f` (Bump frontend to 0.10.1) .. the upload-page fix and this changelog. PR #133.

### OneDep with a unified NEF file (`nm-uni-nef`)

- **Fixed the `nmr-nef2str-deposit` configuration.** For NEF input, the deposit report is now passed to
  NmrDpUtility as `addOutput('report_file_path', …)` instead of `setLog()`. The NMR-STAR path keeps
  `setLog()`. Before this fix, these runs crashed while generating the conversion report, and content
  was missing from the download page and the report. (`b1df2c2a`)
- **The processed NEF is now part of the results.** `nmr-nef2str-deposit` writes the processed NEF to
  the run's `work/` folder, which is deleted when the flow finishes, so the file was lost. It is now
  copied to `output/C_<cid>_nmr-data.nef`.
  - It is recorded as an output file of type `nef` and included in `C_<cid>.zip`. The download page
    lists it and no longer says "An NMR Exchange Format (NEF) file is not included".
  - It is published whenever the conversion runs, like the NMR-STAR file.
  - The NMR-STAR→NEF release step never runs for these sessions, because it needs an NMR-STAR first
    input source, so the two can't both write the file. (`9a1808ed`)

### PDF conversion report

- **Fixed a crash with `'ec' is undefined`**, first seen on C_8000403. The clustering caption in §1
  used a variable that was only set when the report believed there was a model. (`8f2d2439`)
  - "Has a model" now means "a `pdbx` input source is present", as on the download page and in the
    backend. It used to depend on `output_statistics.model`, which can be null even when coordinates
    were uploaded. So such reports no longer say "This entry contains no model" or use the
    "assembly" wording by mistake.

### Upload page: default type for `.nef` files

- **OneDep:** a `.nef` file is guessed as **`nm-shi`** (assigned chemical shifts) when at least one
  other active file that is not a coordinate file is present. Otherwise it stays `nm-uni-nef`. Files
  named `*nmr-data-nef*` always stay `nm-uni-nef`. "Active" means the same as for `.str` in 0.10.1.
  (`93142abe`, `78c5fe8c`)
- **BMRBdep and Replacing-CS:** a `.nef` file is guessed as `nm-shi` under the same condition.
  Otherwise it stays `nm-uni-nef`, which Replacing-CS doesn't accept, so there it is left without a
  type. A `.str` file is `nm-shi` as before. (`78c5fe8c`)
- **Converted names keep their unified type in every mode.** `*nmr-data*.str` stays `nm-uni-str` and
  `*nmr-data-nef*` stays `nm-uni-nef`. So in Replacing-CS a `C_<cid>_nmr-data.str` is guessed as the
  `nm-uni-str` file the mode needs.

### Service logo

- **New PNG logo** `frontend/public/bmrb_extract_logo.png` (1255×501) in the topbar (90px wide) and
  the README. The old SVG is kept as `frontend/public/bmrb_extract_old_logo.svg`. (`b47fd042`,
  `98a22adf`)
- **The info page shows the logo** in the upper-right corner of its main card (160px wide), floated so
  the "Welcome to bmrb_extract" heading stays where it was and the text wraps around it. It is hidden
  on screens narrower than 640px. (`3e00e278`)
- **The PDF report uses the same logo.** `pdf/build.sh` now copies the frontend PNG into the image,
  and `pdf/report_logo.png` is removed. (`b47fd042`)
- Removed the commented-out `logo_2.png` placeholder in the topbar. (`0a86f58b`)

### Frontend (0.10.1 -> 1.0.0-rc1)

- The `.nef` defaults and the new logo described above (`page.upload.ts`, `app.topbar.html`,
  `page.info.html`). (`ea248c14`)

### To do at each production site

1. Re-run `./config.sh` to pick up version 1.0.0-rc1.
2. Run `./pdf/build.sh` to rebuild the PDF-report image with the template fix and the new logo.
3. Redeploy the flows so the `process_session` changes take effect:
   `docker compose exec prefect-worker sh -c "cd /flows && prefect deploy --all"`
4. Run `./reload_wfe.sh` to put frontend 1.0.0-rc1 live.

There are no schema or backend changes.

## 0.10.1 (changes since 0.10.0)

Range: `6d2b45c3` (Bump frontend to 0.10.0) .. `c4037ee3`, plus the upload-page change and version bump
committed with this release. PRs #128, #129, #130, #131.

### Upload page: default type for `.str` files in OneDep mode

- **A `.str` file now gets a default type in OneDep mode.** Before, a plain `.str` file such as
  `shifts.str` got none; only names like `*nmr-data*.str` were guessed (as `nm-uni-str`).
  - If at least one other active file that is not a coordinate file (`co-pdb` / `co-cif`) is present, the
    default is **`nm-shi`** (assigned chemical shifts). Otherwise it is `nm-uni-str` (NMR unified data).
  - "Active" means selected files already in the table plus every other file chosen in the same upload,
    other `.str` files and files with no recognised type included. So two `.str` files chosen together
    both become `nm-shi`.
  - Converted files named `*nmr-data-str*`, `*nmr-data.str` or `*nmr_data.str` always stay `nm-uni-str`.
  - The type is guessed once, at upload. Selecting or unselecting files later doesn't change it.
  - BMRBdep (`.str` is always `nm-shi`) and Replacing-CS behave as before.

### Help-desk attachment errors no longer echo exception text

- **Fixes code-scanning alerts 15-18 ("information exposure through an exception")** in
  `backend/app/features/auth.py`. (`edfec711`, `e539b619`, `39d87ef7`, `7de62a4b`, `83e0f2ab`)
  - A rejected attachment name returns `invalid attachment '<filename>'` without the validator's
    message.
  - An oversized attachment returns 413 `attachment exceeds the permitted size`.
  - Any other attachment failure returns 400 `invalid attachment`.

### Frontend (0.10.0 -> 0.10.1)

- The OneDep `.str` default described above (`frontend/src/app/pages/page.upload.ts`).

### To do at each production site

1. Re-run `./config.sh` to pick up version 0.10.1, then `./reload_wfe.sh` to rebuild the frontend.
2. Nothing else is needed. The backend change takes effect on the next request (`./backend/app` is
   bind-mounted), and there are no schema or flow changes.

## 0.10.0 (changes since 0.9.0)

Range: `60aaa1b6` (Bump frontend to 0.9.0) .. `6d2b45c3` (Bump frontend to 0.10.0). PR #120.
3 commits. 17 files changed: 856 lines added, 35 removed.

### Help-desk file attachments

- **Users and annotators can attach files** to a help-desk inquiry or reply. The limits are up to 3
  files per message and 10 MB each, and only these suffixes are allowed: `.txt .log .csv .json .pdf .png
  .jpg .jpeg .str .nef .star .cif .mmcif .pdb .mr .tbl .zip .gz .tgz .tar`. The server enforces these
  limits; the page checks them early only to give quicker feedback. (`53f22bd8`)
- **Storage:** `<WORKSPACE_BASE_PATH>/.helpdesk/<conversion_id>/<message>/<n>_<name>`. This is outside
  both the git upload archive and the per-conversion workspace, so conversion runs never see the files
  and the cross-site exchange never copies them (it doesn't copy help-desk messages either).
- **Access:** the new `GET /api/help/attachment` is the only way to fetch a file, and only the help desk
  page uses it.
  - It needs a signed-in browser. The `?token=` link doesn't work for attachments.
  - The session owner and TOTP-verified annotators can download; annotator downloads are recorded in
    `admin_access_audit`.
  - Files are always downloaded, never shown in the browser.
- **Mail:** inquiry and reply mails list attachments by name and size only, plus a link to `/help`.
  No file and no download link is ever in the mail.
- **Expiry:** each attachment expires `HELP_ATTACHMENT_VALIDITY_IN_DAYS` (default 30) days after upload,
  and never later than its session.
  - After that the API returns 410.
  - The nightly `cleanup-sessions` flow deletes the file but keeps its row (`expired_at` is set), so the
    thread still shows the name as "expired". The admin summary mail counts these files.
  - When a whole session expires, its attachments are removed with it.

### Database

- **New `help_attachment` table.** It has a foreign key to `communication` with `ON DELETE CASCADE`,
  plus a partial index on `expires_at` for files not yet expired. It has also been added to
  `reset-service.sql.template`.
- **Script for live databases:** `postgres/add_help_attachment.sh` creates the table and the index. It's
  safe to run more than once.

### Configuration

- **New `HELP_ATTACHMENT_VALIDITY_IN_DAYS`** (default 30) in `.env.template` and
  `site_config.py.template`. If an older `.env` lacks it, the code falls back to 30 days.

### Frontend (0.9.0 -> 0.10.0)

- **Help desk page:** an "Attach files" picker under the inquiry form and under each annotator reply box.
  Each message lists its attachments as download buttons showing name, size and expiry date; expired
  ones are greyed out. Server errors, such as a rejected file type or size, are now shown in the form.
  (`53f22bd8`)
- **Topbar:** the logo is narrowed from 140px to 125px. (`267d8068`)

### To do at each production site

1. Re-run `./config.sh` to regenerate `init.sql` and `site_config.py`. This adds
   `HELP_ATTACHMENT_VALIDITY_IN_DAYS` and picks up version 0.10.0.
2. Run `postgres/add_help_attachment.sh` to add the `help_attachment` table. Until it has run, sending a
   message with an attachment fails. Messages without attachments are unaffected.
3. Redeploy the flows so `cleanup-sessions` starts purging expired attachments:
   `docker compose exec prefect-worker sh -c "cd /flows && prefect deploy --all"`
4. Run `./reload_wfe.sh` to put frontend 0.10.0 live.

The backend changes need no restart: `backend/app` is bind-mounted into the container.

## 0.9.0 (changes since 0.8.10)

Range: `c892ff69` (Bump frontend to 0.8.10) .. `60aaa1b6` (Bump frontend to 0.9.0).
10 commits, including the 0.8.11 bump in the middle. 11 files changed: 109 lines added, 25 removed.

### Upload file types

- **New `nm-shi-dia`** (assigned chemical shifts, DIANA format). The `nm-res-cya` label now reads
  "CYANA/DIANA format." (`99ff9fb3`)
- **Script for live databases:** `postgres/alter_upload_file_type.sh` adds `nm-shi-dia`. Because
  PostgreSQL can't drop an enum value, it also rebuilds `upload_file_type` without the two removed
  values. Before that, it moves any existing rows over: `nm-shi-vie` -> `nm-shi-pip` and
  `nm-csp-vie` -> `nm-csp-pip`. It's safe to run more than once. (`636f2e37`, `abfcd394`)

### Backend fix

- **500 error on `/api/nmr_validation`:** NmrDpUtility sometimes writes the syntax-error marker with
  extra wording, e.g. `[Syntax error as a TOPSPIN spectral peak list file]`. The code only matched the
  exact `[Syntax error]` text, so the call crashed and the summary page showed "NMR data validation is
  not available." It now matches the start of the marker and falls back to plain escaped text.
  (`bc33fdfb`)

### Prefect flow (`process_session.py`)

- **Step 2 is skipped when step 1 writes no NMR-STAR.** This covers the bmrbdep, repl_cs and OneDep
  two-step drivers. When step 1 hits a blocking error (e.g. an NMR-STAR V2 file uploaded as V3), it
  writes nothing and step 2 used to crash in `setSource()`. The driver now exits cleanly, and the run
  is still marked failed.
- **The failed run now points at step 1's report** when the final report was never written, so the
  summary page shows the user-facing errors instead of "not available." (`ccfa3218`)

### Frontend (0.8.11 -> 0.9.0)

- **Processing dialog:** in bmrbdep mode with no coordinate file selected, the coordinate conversion
  row is hidden. Previously it showed an empty "Show log file" section. (`b0142be2`)
- **Upload page:** in bmrbdep mode, `.pdb` files now default to `nm-aux-pdb` (topology). Other targets
  still default to `co-pdb`. (`783e0f09`)

### To do at each production site

1. Run `postgres/alter_upload_file_type.sh` so the database matches the new enum (adds `nm-shi-dia`,
   drops the two NMRVIEW values).
2. Redeploy the flows so the `process_session` fix takes effect:
   `docker compose exec prefect-worker sh -c "cd /flows && prefect deploy --all"`
3. Run `./reload_wfe.sh` to put frontend 0.9.0 live.

The backend fix needs no action: `backend/app` is bind-mounted into the container, so it takes effect
on the next request.
