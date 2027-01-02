# Changelog

## Unreleased
### Fixed

- New validation projects from `jforge project create` accept Python 3.10. Their example record required Python 3.11, so it was blocked on a supported interpreter.
- Runs started with `jforge --config FILE` keep their effective parameters and file digest with recent Typer versions.

## 1.2.15 — 2027-01-01
### Added

**Records and scientific validation**

- Import a Calculator recipe from a record. Run ordered commands with separate working directories, environments, streams and time limits. Each step records its own evidence and can reuse verified outputs across runs.
- Calculator integrations can validate scientific file bindings against Portal V2, use private templates and require named results. Numeric inputs support arithmetic and approved Jarvis-Operas functions by their full names.
- Import read-only Calculator inputs with `command: []`. Large Portal reads run in isolated processes within the existing concurrency limit.
- Pass nested lists and dictionaries as record parameters. Select typed values by key and index in parameters, static composite inputs and `foreach` items.
- Run a module once per static input with `foreach` and gather its outputs in declaration order with `${call[*].port}`. Independent members can reuse verified results after a sibling fails.
- Reuse archived event samples, check weighted file and process totals against the analysis output, and compare signal regions, cut paths and binned distributions with declared references. Export a Jarvis-PLOT report from frozen receipts.
- Compare observations with versioned expectations and review earlier runs in case reports. Basic Sampling checks four samplers against saved HDF5 data and plots per-point residuals. Project history rebuilds a local SQLite index from verified evidence.

**Playlists and reports**

- Play individual records from a project shelf. Each record has its own readable report and Jarvis-PLOT PDF with test methods, expectations, observations and timing. Playlist jobs link to the original record reports.
- Export a checked playlist with `jforge show RUN_ID --report`. Project report templates can present criteria and measurements from archived JSON outputs while keeping the execution scope unchanged.
- Track each selected pytest parameter instance as a case with its original assertions, outcome and timing. The Jarvis-HEP source shelf includes the complete pytest inventory alongside the installed-product checks.
- Pytest groups can use `isolate: workspace` to write logs in a private directory while importing the reviewed source.
- Full checker plans can travel with a verified source archive and their declared external fixtures. The HEP example checks both the project and the original checker receipts for acceptance and release.
- The Jarvis-HEP validation project now checks packaging, sampler compatibility, task validation, subprocess timeouts, numerical scans, plot generation, interrupted runs and worker throughput.

**Commands**

- Use `jforge --config FILE` to load a command, arguments and options from YAML. Explicit command-line options override the file. Configured runs retain the effective parameters and file digest for review.
- `profile list` and `profile current` show the available profiles and the saved selection. Test and benchmark commands accept `--plan` alongside their existing plan selectors. Test and playlist runs accept `--redo`. Benchmark runs accept `--no-install`.
- `jforge playlist cancel JOB --abandon` and `jforge bench cancel RUN_ID --yes --abandon` close a submission or job that Slurm cannot confirm. The run keeps a record of it, and a worker that arrives later cannot write.

### Changed

- Pytest groups fail on zero selected tests unless the group declares `allow_empty: true`. Empty file shards still skip pytest. For sharded runs `jforge test summarize` applies this rule to the whole group.
- A required observation now fails its case and the CLI when a producer cannot confirm a pass. Event references accept `required: true` for the items that decide `/comparison/required_status`. Both CBS validation records require the published counts and report the complete physical comparison without claiming a pass.
- Record modules inherit the job timeout, subject to the remaining job budget. Frozen plans record the effective limit and its source for local and queued execution, including the 60-second fallback when no limit is declared.
- Bench, Record and event comparisons share finite numeric checks and explicit `combine` policies (`all`, `any`, `sum`). Existing cards retain their combination defaults.
- Unsupported `--dry-run` requests now exit with code 2 before execution, including when the flag precedes the command. Invalid global software profile names are rejected before a test can start.
- The CBS build uses a fixed snapshot of the upstream Colliderbit-solo-development-preset branch. An existing GAMBIT build tree stays intact.

### Fixed

**Interrupted changes and full disks**

- A killed `apt install`, `apt remove`, `apt upgrade` or `apt autoremove` no longer blocks the profile. The next command that changes the profile restores the earlier packages, Spack records and activation. It waits until the Spack process of the killed command has stopped. A preview asks for `jforge env repair` first.
- A killed Homebrew change is undone in the same way. The next command that uses the Homebrew installation, from any profile, restores the earlier kegs, links and ownership. Packages that you selected with `brew` in the meantime stay selected.
- A package change that fills the disk is undone by the same command. Forge keeps about 8 MB, plus the size of the Spack database, free for this before it changes the first package, and stops if that is not possible. When another program uses this space too, the backup stays and the next command finishes the rollback. Before, such a change could stay half undone.
- An error message names the original failure when a full disk also prevents Forge from saving its records.
- `jforge build install` works again after an extraction that was killed or ran out of disk space. A source tree appears only when it is complete, and abandoned files are removed.
- `apt autoremove` is recorded as passed only after the packages are removed.
- Foreground commands handle SIGINT, SIGTERM and SIGHUP through the same cleanup path as cancellation and timeout. Forge waits for writers in each owned process group before releasing locks, including nested checker runs and parallel Bench tasks.
- Shared directory and build locks retry contended acquisitions without relying on blocking wakeups. Nonblocking requests still report conflicts immediately.

**Resume and reuse**

- `jforge run --resume ID` continues a cancelled local run. A new run takes over the finished steps with their files and origin, and the cancelled archive stays unchanged. The message after Ctrl-C gives the command. Ordinary runs can also reuse a producer with `reuse: true` from a cancelled run in which no case failed.
- A repeated run with `reuse: true` checks each earlier run once instead of once for every step. Records with hundreds of `foreach` members no longer take longer to reuse than to calculate. Each step still compares its own files with that check.
- Playlist playback detects a lost runner, drains its managed commands and releases the queue. Waiting, cancellation and repeated requests can recover without starting another album.

**Slurm**

- Bench and Record reconnect to Slurm submissions by a unique job name or a matching worker receipt, so missing scheduler evidence no longer causes a second submission. Resume retries a refused batch without repeating confirmed work. Quota, time limit and resource refusals are recognized behind policy names and site banners.
- A finished job that Slurm no longer lists is settled from accounting or closed with a cancel command, and `playlist cancel` prints the cancelled Slurm job. Requeued workers retain completed results and reject stale restart counts.
- Bench saves each confirmed job before submitting the next batch and isolates concurrent repeat writers.
- Slurm watchers allow shared storage to catch up with a completed job. When evidence remains unavailable, the job can be checked again without resubmitting it.

**Checks and comparisons**

- Calculator checks optional packages and the active Portal adapter before launching commands. Diagnostics identify missing packages, unsupported actions and incomplete read or write interfaces. File-only steps and arithmetic without function calls avoid unused integrations.
- Event collection checks independent cross-section estimates before publishing a process. It preserves the chosen normalization, reports per-shard pulls and requires an explicit retained count for filtered samples.
- Native and migrated Bench commands use the active card and case directories even when a caller supplies only repeat bindings. Migrated Bench steps export the same `SEED` as the original runner, including zero and subsequent repeat values.
- Scientific validation closes scan log files before removing temporary data on shared filesystems and checks installed code and data against the reviewed package.
- Test runs can read a Git project's version on Python 3.10.

### Compatibility and upgrade notes

- The `calculator` extra requires Jarvis-HEP-Portal 1.6.0, the first release with the typed replacement and event readers used by the example recipes.
- Run a pytest group again before you use its earlier evidence for acceptance. An earlier run could pass without selecting any test.

## 1.2.14 — 2026-12-27
### Changed

- Within a Linux profile, the toolchain and application stores can reuse verified copies of GNU patch and Spack's bootstrap tools. Each store keeps its own packages, signing keys and trust settings.

### Fixed

- Nested builds keep the profile's compiler selection even when a dependency sets or unsets compiler variables.
- Project verification now recognizes applications made up of native packages, including MG5 with Pythia8. It verifies the package set and checks each tool's version against the selected member.
- `jforge profile create` and its dry run reject a CPU target that conflicts with an existing profile.
- Library diagnostics identify the broken link in a chain of aliases.
- Spack can refresh its runtime adapter when Forge is installed in a read-only directory.
- Archive checks disable Python bytecode writes by default so imports leave the extracted files unchanged.

### Compatibility and upgrade notes

- The official recipes are published separately. On Linux, run `jforge apt update`, `jforge build update` and `jforge env update` to refresh all three catalogs. Use `jforge env upgrade --dry-run` to preview changes to installed environments.
- The ROOT recipe checks for Git before downloading Clad. The CBS recipe loads the bundled RestFrames setup and catches ROOT startup errors even when CBS exits successfully.
- GAMBIT 2.7.0 requires `pybind11>=2.13.6,<3` to compile ScannerBit under C++17. Install it in the selected Python environment before building. CBS also supports pybind11 3.x.

## 1.2.13 — 2026-12-27
### Added

- Preview how environments and application builds will share native packages. When requirements conflict, the plan identifies the applications that need different installations. Use `jforge env install --reselect PACKAGE` to reconsider an environment-owned package while respecting other installations that still need it.
- Build recipes can pin additional source archives by SHA-256 and expose native headers and libraries to nested build tools.
- Official package, build and environment catalogs now share a revision. Each environment lists the exact package and build revisions it needs, so you can check compatibility before installing it.

### Changed

- Tests, discovery, benchmarks and playlist workers protect the software they use from removal or replacement. Queued benchmarks recheck the selected environment when the worker starts.
- Environment recipes check the required build and package revisions before installation. Catalog updates verify cached recipes again. An unedited copy from `jforge env fetch` retains its original requirements.
- Project records run command-line tools with their own runtime dependencies, even when another application in the same project needs different libraries.

### Fixed

- On Linux, benchmark steps now check the variants recorded by Spack and pass the selected package's runtime libraries to its child processes. This lets MadGraph and Pythia8 run without adding their libraries to unrelated steps.
- Rechecking a cleaned benchmark restores verified inputs in temporary storage. The bundled CBS benchmark selects the named HepMC weight for both fixed and generated events.
- Spack can import public cache keys under long shared filesystem paths on compute nodes that lack a short login runtime directory.

### Compatibility and upgrade notes

- The new build and environment catalogs require Jarvis-Forge 1.2.13 or later. Once the catalogs are published, upgrade Forge first, then run `jforge apt update`, `jforge build update` and `jforge env update`. Refreshing catalogs leaves existing installations in place.
- The updated MadGraph recipe requires Pythia8 with gzip support. The HiggsTools 1.4.0 recipe includes both GMFit bridges and uses HBDataSet 1.8 and HSDataSet 1.2.

## 1.2.12 — 2026-12-20

### Added

- Play a local `jarvis.forge.yaml` from the CLI or Dashboard. Preview a plan, queue a playlist or one record, follow individual cases and cancel work after reconnecting. Dashboard edits check the manifest revision and preserve the record files.
- Prepare software and data with `jforge project install`. The same plan powers `check` and `run`. Preview changes with `--dry-run`, stage data with `--inputs-only` or require a prepared environment with `--no-install`. Records can share installed software while keeping their activation and variables separate.
- Register local and Slurm executors with `jforge project executor`. Submit a frozen record with `run --executor NAME --detach`, reconnect with `show JOB --watch` and verify the returned evidence with `project verify`.
- List selected cases with `project list --cases CARD`. Add `--discover` to inspect a prepared CTest or pytest inventory without running its tests. Select by tag or feature, split an acceptance plan with `--batch K/N --acceptance-id ID` and check the complete set with `status CARD --acceptance-id ID`.
- Pass verified JSON files between modules, run independent modules concurrently within declared limits and reuse deterministic upstream results with `reuse: true`. Use `run --full` for a fresh execution. Reports preserve native per-test results, skip reasons, runtime, child memory and module provider versions.
- Inspect measurements with `history --record NAME`, compare keyed tables and track trends against daily or golden references. Use `compare --rules FILE` for explicit bounds and `--bytes` for declared output files. New rules leave earlier acceptance decisions intact.
- Read per-case logs, reports and verified attachments in the Dashboard or through the record API. Export verified reports with `show RUN_ID --report` in Markdown, CSV, JSON or JarvisPLOT format. PDF export requires a separate JarvisPLOT installation.
- Preview imports from checkers, catalogs, suites, benchmark projects and saved playlists with `project create NAME --from FILE --dry-run`. Apply a reviewed conversion with `--digest`, protect a required selection with `project register TARGET` and inspect original evidence with `history --legacy ID`. Imported checkers still require the original source tree.
- Use `project audit` to inventory tests, fixtures, inputs and CI references, copy a reviewed snapshot outside the source tree or pin a complete playlist for CI. The source distribution includes tools for building independent validation catalogs for Jarvis projects and the original Eggbox archive.
- The standalone `examples/cbs-test-atlas` project includes a fixed HepMC smoke check and a physics plan with separately seeded W and Z channels. The physics plan records yields and efficiencies without applying a default tolerance.

### Changed

- Large discovery inventories and completed record jobs use rebuildable page indexes. Live jobs continue to show current progress.
- Status and resume verify the original environment binding and the contents of explicitly required Python modules, including changes under the same version number. An explicit `--env` selection stays unchanged.
- Standalone CLI help and interruptions support JSON output without requiring Jarvis-HEP.

### Fixed

- Parallel acceptance shards share prerequisite checks and checks named directly in a profile. Other shards can reuse a report only after its files and evidence are complete. Interrupted groups produce an incomplete result.
- Preserve timeout and cancellation results when a process group disappears during shutdown on macOS. Persistent permission errors remain visible.
- Verification previews, offline installation and execution check the same runner dependencies. Plain Python cases work without pytest, and Forge's queue helper no longer shadows imports in the target process.
- Python interpreters without Rich or Typer can read the shared shell environment registry.

## 1.2.11 — 2026-12-20
### Added

- Local verification projects use `jarvis.forge.yaml` for the playlist and independent records in `bin/`. Use `jforge project create`, `fetch` or `list` with a local catalog, then `jforge validate`, `check` and `run` with an already prepared environment.
- `jforge status` checks complete acceptance or release plans separately from diagnostic selections. `compare --check` pairs playlist members and cases, and exposes changes in assertions and observations. `history`, `show` and `logs` also work for standalone records.
- `jforge run --resume ID` verifies the frozen plan, dependencies, logs and output files. Each configured retry has its own evidence. Recovery stops when the outcome of a previous command is uncertain.

### Changed

- The Dashboard uses smaller offline covers and renders Demo reports on demand. Existing report links, attempt selection and HTML downloads are preserved.

### Fixed

- The Demo loads its case catalog and displays reports inside the reader. Reports with an example plot include the image so it also works offline.

## 1.2.10

### Added

- `profile create` and the `install` and `upgrade` commands for `apt`, `build` and `env` print a `tail -f` command before work starts. One log covers the entire operation, including nested builds. JSON results include its path in `install_log`. Dry runs skip this log.
- Installation plans and previews show every package by default. Long lists use columns that fit the terminal and preserve the original order. Each entry starts with a middle dot. Color terminals show names in Jarvis blue and versions in bold Jarvis yellow.
- Interactive CMake builds display elapsed time and progress reported by Make or Ninja. When no counter is available, the bar shows activity. It reaches 100% only after a successful build.
- `jforge profile check` reports problems with the selected environment separately from the profile's own status. `jforge profile remove NAME` and its preview list affected environments and saved profile selections.
- Projects can use `jarvis_forge.env_service` to declare, inspect, plan, install and use an environment without changing the shell selection.
- Active runs protect the packages and apps they use. Conflicting rebuilds and removals identify the run holding the files. Protection ends when the process exits, even if it was killed.
- Test catalogs, playlists and discovery requests accept `script:NAME` to select a registered script explicitly.

### Fixed

- Fixed a 1.2.9 regression that stopped test discovery from playlists and step lists before collection started.
- Test discovery now tracks the selected recipe environment, default environment or registered script. Changes invalidate saved results and stop queued discovery before it loads a replacement.
- Playlist runs and test discovery reject cards edited after submission, including changes from an inherited environment to a shell script.
- Reading discovery status no longer recreates missing activation entries or starts Python to check a profile. Cards pinned to a script revision keep tracking that revision.
- `jforge env list --available` shows `available` for environments that are not installed.

## 1.2.9

### Upgrade notes

- Use `jforge env use NAME` in place of `jforge env switch NAME`. Use `jforge env use default` to return to the selected profile's direct packages and apps.
- Start with a local `env.yaml`. The client supports a separate environment catalog, but this release does not publish official environment recipes.
- Apps built before Forge recorded their dependencies need a one-time rebuild. Check `jforge build list` and preview changes with `jforge build install APP --dry-run`.
- Resubmit queued tasks that specified an environment without recording its identity. Their old results remain readable.

### Added

- `build list` and `build show` report `ready`, `stale`, `broken`, or `building` with the reason, the dependency path, and the last failed or interrupted build. `build show` also lists required apps, consumers, and packages.
- `build install --dry-run` and `build upgrade --dry-run` list the action and reason for every app, and resolve packages only for apps that will be built.
- `apt install --dry-run` lists the packages to install, rebuild, or remove in text output.
- Install a local environment with `jforge env install ./env.yaml` and select it with `jforge env use NAME`. It loads its declared packages, apps and variables. Direct apt and build requests stay on the profile default.
- Bench and test runs that name an environment resolve software from that environment's bindings. The run identity includes the environment identity.

### Fixed

- Keep Bench steps and verification inside the selected environment. They no longer load unrelated default packages or build missing apps outside the recipe. Saved cards with an implicit default plan can resume.
- Pass declared recipe and package variables to test commands without copying unrelated shell variables into test records.
- Pin the selected environment when queuing Playlist commands and tests. Workers, failed test retries and saved Bench runs reject changed bindings before running. Editing a recipe description or installing unrelated software leaves those jobs usable.
- Write `profile.yaml` when an environment or package commit updates a profile that does not yet have the readable projection. Direct package roots stay separate from installed environments.
- Preserve replaced build and install directories during rebuild and removal. Recovery verifies generated scripts before restoring them, restores ownership of the original outputs, and respects a later decision to disable every version of an app.
- Check the generated tool entry before handing a profile to the shell. `env repair` restores missing workspace entries and damaged managed tool entries while preserving unfamiliar files and links.
- Refuse undeclared package paths in recipe settings, CMake discoveries, and resumed configurations. Recheck library links through `lib` and `lib64` directory aliases before reusing an app.
- Keep Homebrew installations when the recorded receipt identity is absent or has changed. Restore the original ownership record after a failed reinstall.
- Let `bench plan` check local build recipes against the selected profile and follow the requested rebuild policy when a matching installation is missing or stale.
- Keep a selected profile available on compatible hosts. Selection follows platform and CPU architecture, so a newer glibc or a different distribution name still resolves it. An older glibc is reported, and two saved choices for one machine require an explicit `profile use`.
- Select a built-in profile when `profile create` finishes and the machine has no usable choice, including a choice whose profile directory is gone. An existing usable choice stays selected. The command and `--dry-run` both name `profile use` when they do not select. A create that selects the profile sources its activation in the current shell.
- Require `--yes` before `profile remove` deletes a profile. `--dry-run` reports the removal without deleting it.
- Retry a failed recipe-index download up to four times from the start of the file. Archive downloads keep their existing resume behavior.
- Show the five newest profile history records, the total count, and the history directory.
- Allow `apt list`, `apt search`, `apt show`, and read-only `apt sources` when the selected profile's Python or package backend is unhealthy. Package installation, upgrade, and removal still validate that profile.
- Recheck installed macOS tool binaries before `profile create` reuses a ready tool suite.
- Start the CLI on Python 3.10 and 3.11 again. A generated shell path edit used an f-string form that only newer Python versions parse. Values with spaces or quotes still pass as one argument.
- Never take over files in a new app workspace because the same app version is installed elsewhere. Forge records each workspace output it creates in `.jforge-outputs.json`. `build install` and its preview stop with exit code 2 before moving anything, and name an existing path that is not proven to be Forge's.
- Keep the installed app when a rebuild cannot create or move a backup. Each path is restored only from its own verified backup, and an interrupted rebuild is recovered by the next `build` command. Recovery removes only content that the interrupted build recorded. A file, directory, or link that the user put at a vacated path stays, and recovery continues after the user moves it. Packages and other apps committed meanwhile stay in the profile, including other versions of the same app and their enabled state.
- Report backups that `build remove` and `build autoremove` could not delete without undoing the removal.
- Keep installed apps valid when another app or package is installed. Forge checks each output against its recorded packages, upstream apps, compilers and Python.
- Load only an app's own packages from its activation script. The script no longer starts Spack, so later package commits or a moved Forge installation do not change it.
- Stop a build before publication when one of its packages or required apps changes while it runs, and when a consumer would load two builds of one library.
- Reuse an installed app after unrelated package, app, activation, or preset changes. `build install` compares the recipe, scripts, parameters, sources, and Python with those of the installed app, then reuses, enables, resumes, or rebuilds it. Values given with `--set` stay in effect until a new value is given.
- Rebuild unusable required apps before their consumer. `build show --path` and consumer builds refuse an app whose files or dependencies changed.
- Resume an interrupted or failed installation after other commits, a killed process, or a compiler or package change. Objects compiled against a replaced dependency at the same path are discarded.
- Install an app again after `build remove`.
- Protect the packages and apps that enabled apps were built with. Previews and commands stop before a rebuild, variant change, upgrade, removal, `--from` replay, or source fallback that would break one of them, and show every path, such as `cbs → root → openssl`. JSON errors list them in `error.blocked_by`.
- Protect a disabled app version that an enabled app uses through a pinned artifact, so it is not rebuilt. When a version constraint in `requires` would enable another installed version, the switch is checked while the request is planned. A conflict stops the request before a workspace is created, a package is installed, or an earlier app of the batch is built.
- Mark an app broken when a library link of one of its runtime packages is removed, dangling, pointed elsewhere, or looping. Restoring the link makes the app usable again without a rebuild.
- `apt autoremove`, `apt remove`, and `build autoremove` keep old versions that enabled apps still use, report them as `kept`, and reclaim the rest.
- Building an app against a pinned required version no longer switches the enabled version of that app.
- Check a whole `build install` or `build upgrade` request before anything is fetched, installed, or enabled. Host, profile, version, output, C++ standard, exclusion, and ownership problems of every app and dependency are reported together, with JSON details in `error.problems`. The `checks.before` steps of all apps to be built run before the first build.
- Build with the packages and apps that the recipe declares, whatever the calling shell has loaded. Other enabled apps, other profiles, and separately sourced workspaces no longer reach a build, also without `environment.outputs_off`. A script, variable, cache entry, or CMake result that points into another app stops the build and names its source.
- Report the whole path from an app to an output that it excludes. An exclusion concerns only the recipe that declares it.
- Build a required app with the C++ standard of its consumer, and reuse it when only helper tools such as pkg-config changed.
- Find a recipe's `environment.shell` script after the recipe is copied into a workspace.
- `jforge env repair` now repairs what shells load. Dead directories removed from the package settings stay removed when the profile entry is rewritten by a later app or package command, and workspace entries load the repaired settings too. Each repair starts from the settings of the last package commit, so a second repair changes nothing. A repair that fails keeps the previous record and entries.
- `profile use`, `profile show NAME --path`, `env current --path`, and `profile check` give the same answer for a profile. A missing profile or tool entry, a changed repair copy, a broken Homebrew `opt` link, or a broken enabled app stops the handoff and leaves the selection unchanged. JSON lists each item in `error.problems` or `profiles[].problems`. `env repair` rebuilds missing entries; missing software is reported with its recovery command, never dropped from the entry.
- Load every app once from a profile entry, also when another enabled app loads it.
- Check the whole Spack activation chain before a handoff: every script that the selected entry sources, and the files that the Spack adapter reads. `env repair` writes a repair copy that regenerates missing derived scripts and keeps a valid repair copy in use. When the original settings or adapter inputs are missing, the check and the repair name the command that recreates the profile. A repair that fails while writing keeps the previous records.
- Homebrew profiles commit the package record, runtime scripts, shared Cellar references, profile entry and definition together. `env repair` registers the kegs it selects, and a stale reference table alone counts as a repair, so another Forge home sharing the Cellar no longer rebuilds or collects a keg that this profile uses. Removing a profile releases only its own references.
- A failed Homebrew commit puts back the kegs and `opt` links that the native step changed. Kegs that a rebuild can overwrite are backed up and checked inside the Homebrew prefix before the native step, and stay there until the commit is done. A backup that fails stops the command first. A restore that cannot rename the backup copies it. New kegs stay recorded as Forge-owned. A cleanup failure after the commit, including a file-system error, no longer fails the command. `cleanup_error`, `note`, and `cleanup_pending` tell kegs still on disk apart from deleted kegs that are still recorded, and `jforge apt autoremove --yes` finishes the cleanup. Ownership records carry the keg's install receipt, so a retry never uninstalls a keg that the user installed again at the same path.
- `build install` lists the required apps that it built or enabled before the requested app, in `apps` and `runs` and in the text table. If the request fails later, the error names them as installed.
- `env current --path` now reports a selected profile that cannot be loaded, with exit code 2, instead of printing nothing. The shell hook still loads nothing in that case.
- Hints no longer name removed commands (`apt import`, `apt instances`, `apt check`, a bare `jforge profile`). Package state that Forge cannot restore in place names `jforge profile remove NAME --yes` and `jforge profile create NAME`.

## 1.2.8

### Added

- The standalone macOS setup script installs missing Homebrew through its official installer and makes it available after activation while preserving the selected pyenv Python. Initial system-prefix setup may require administrator authorization.

### Fixed

- Resolve Homebrew runtime dependencies to active, compatible kegs instead of requiring every historical version in an installation receipt to remain installed.
- Check native dependency links and declared startup probes before activating packages. Recover missing or damaged installations with bounded bottle-only repairs; failed repairs preserve the previous profile state and restore replaced target kegs and captured links.
- Refuse automatic repair that would downgrade an installation or replace kegs referenced by another profile or an enabled application. Native repair logs and runtime-check evidence are retained with the operation.

## 1.2.7

### Added

- Feature acceptance batches select named test cases, reuse unchanged evidence, and produce combined reports.

### Fixed

- Install the official Homebrew Node.js 24 bottle in the macOS profile without treating source-only Python build tools as runtime dependencies. Installation, upgrade and rebuild enforce bottle use, audit installed runtime dependencies, and keep Python under pyenv management.
- The standalone macOS setup script prepares missing Python build libraries automatically. Existing libraries are reused without upgrades or downgrades; no extra setup flag is required.

## 1.2.6 — 2026-11-24
### Added

- Build recipes can declare their supported built-in `profiles`. Catalog list/search results follow the current profile, installation rejects unsupported profiles before downloading or preparing dependencies, and `build show` lists profile requirements.
- CBS and GAMBIT support `ubuntu24` and `ubuntu26`; ubuntu22 pins CMake 3.22.6, below the presets' minimum of 3.24.

### Fixed

- Preserve installed packages when a previously reused build tool becomes a requested root or a link/runtime dependency. Incremental apt and build installs resolve the new use natively without rebuilding existing consumers; validated build-only tools remain reusable.
- Keep build-tool history across incremental installs and source fallbacks. Explain dependency-role changes, validate historical references during exact replay, and stop retries that cannot change the installation plan.
- Use one fixed-tool definition for solver requirements, package inventory and binding checks. Reject inconsistent GCC, CMake or other suite bindings before incremental solving, and identify the profile that needs checking or recreation.
- Use the selected profile's CMake for CBS and GAMBIT, checking its required version during preflight without adding a redundant package root. Explicit `jforge apt install cmake` remains supported.

### Compatibility and upgrade notes

- Published recipes using `profiles` require Jarvis-Forge 1.2.6 or newer. Upgrade the client before refreshing the recipe catalog.

## 1.2.5 — 2026-11-23
### Added

- Add a GAMBIT recipe alongside CBS, using the upstream GNU configure and build presets. Both recipes automatically acquire the same checksum-pinned source archive in the current profile and share its canonical `build/` directory.
- Check shared Python development libraries and discover native CMake package directories from modules in the selected Python environment.
- Add profile-owned shared source archives with atomic extraction, identity checks and locking. Application removal preserves the shared source pool; different profiles own separate trees.

### Fixed

- Declare the full CBS feature set explicitly so a prior GAMBIT configure cannot leave CBS features disabled. Check Rivet/Contur Python prerequisites. Use the native preset, standard CMake variables and exit codes as the integration contract, archive upstream validation output, and keep the CBS post-build script focused on startup. Use the same zlib-ng compatibility provider as ROOT and declare required native build tools.
- Bind Python-module CMake packages to the checked interpreter and reject conflicting discovery. Keep default build and Matplotlib caches under the profile.
- Emit native CMake build-preset commands without a positional binary directory, resolve included user presets once, and respect the first parent's precedence in preset inheritance.
- Recheck installed app artifacts before reusing them. Shared preset trees reconfigure when another preset or an external configure changes their CMake cache, while preserving the build directory and dependency settings.

## 1.2.4 — 2026-11-23

### Fixed

- Spack build-tool reuse checks that the external specification preserves the installed patch hashes and application order. An unrepresentable tool stays native without invalidating other candidates. If a candidate fails the solve or validation, apt and build retry compatible subsets. Progress distinguishes candidates from tools actually referenced by the final dependency graph.
- Replanning after a stale historical tool can still reuse healthy tools. Only referenced candidates undergo final file validation. A required external tool that resolves to an unverified prefix is rejected.

## 1.2.3 — 2026-11-23

### Changed

- Present bootstrap patch readiness and pinned tool-suite versions as a styled status line and aligned version summary across profile, apt and build dependency installation; preserve original notices in detailed mode.

### Fixed

- Incremental Spack installs keep existing root specs and their concrete dependency graphs when trying build-tool reuse or falling back to native builds. An incompatible plan stops before replacing installed roots. Installation summaries list an in-place rebuild only once.
- Preserve previously installed packages and build-tool reuse records when an installation fails after replanning.
- Keep package progress live after displaying installation and fallback plans. Profile creation, apt installation and build dependencies share the active progress console; long plans use concise counts, and successful profile creation finalizes package progress.
- Preserve recipe summary tables when descriptions are long, and move long app installation paths below aligned summaries. Measure error panel contents by terminal cells so Unicode paths remain complete and copyable.
- Keep package inventories aligned on ordinary SSH terminals. When the Source column does not fit, group packages by source and retain the four-column table; narrow screens place package metadata on a separate line without truncating names or versions.

### Known issues

- Profile tool and application scopes still use separate bootstrap locations. Hosts without patch can build it twice within one profile; solver and signature-tool bootstrap dependencies may also be prepared separately. Consolidating bootstrap tools is tracked as PF-16 and is not implemented in this change.

## 1.2.2 — 2026-11-23

### Changed

- List all native packages in a profile, including base tools and bootstrap dependencies. Label their origins, merge references to the same physical installation, and preserve distinct builds at different prefixes. Base-only packages also support show and prefix lookup.
- Reuse installed executable build tools from the profile bootstrap store when the dependency graph keeps them outside application link/runtime closures. Verify exact package inputs and private runtime dependencies, re-resolve and validate the resulting graph, and fall back to native builds when optional reuse is unsuitable. Preserve exact history and binary-cache trust rules.

### Fixed

- Merge compiler runtime paths with typed CMake RPATH lists without converting lists to Python string representations. Preserve scalar CMake syntax and list escaping, preventing malformed linker arguments in ROOT and other CMake builds.

## 1.2.1 — 2026-11-22

### Changed

- Install or upgrade to the latest stable PyPI Jarvis-Forge release whenever the standalone pyenv setup runs, without a client version constraint.
- Keep per-package activity bars visible in narrow terminals and scale their width on larger screens, while retaining aligned completion records above the live progress area.
- Check all built-in profiles when `jforge profile check` is run without a name; a supplied name still checks only that profile.
- Replace the shared platform/profile model with four complete built-in profiles: `ubuntu22`, `ubuntu24`, `ubuntu26` and `macos`. Keep only profile check/create/use/show/remove; each profile owns its compiler tools, packages, applications and activation entry.
- Display native apt/build/profile plans and execute directly, including non-interactive and JSON operations. Dependency, ownership, host, Python and active-operation checks still apply.
- Separate the standalone pyenv installer's Python root and Forge data home. Preserve explicit home selection, use node scratch storage and automatic CPU budgets, and report missing Python development libraries before compilation.
- Keep the pyenv installer independent of env repair. Forge repairs its own runtime hooks and managed environments without taking over Python installation or installer startup blocks.

### Fixed

- Keep Spack stage ownership in a locked JSON registry outside source directories, so archive expansion and installer workers can recreate semantic stages without rejecting them as unregistered.
- Resume failed or interrupted profile creation without requiring manual removal, reuse completed compiler packages, and reuse an already-ready profile.
- Hold profile lifecycle locks outside the directory being removed and close internal lock descriptors before deletion. Preserve ownership and deletion records after partial failure, recover stale lock-only remnants, and protect unknown user files.
- Isolate node scratch by Forge home as well as profile name, avoiding collisions between independent installations. Release the global profile namespace lock during long compiler builds.

### Upgrade

- Use a fresh Forge home for the single-layer layout; the former two-layer layout is not migrated. Existing external pyenv installations can be reused.

## 1.2.0 — 2026-11-22

### Breaking changes

- Replace the old apt profile/toolchain and build run/resume interfaces with top-level `profile` and shared apt/build lifecycle verbs. Removed commands exit with usage errors and replacement guidance; no compatibility aliases are provided.
- Require a fresh Forge home for the semantic platform/profile layout. Existing installation directories are not migrated or deleted automatically. Python remains external and managed by pyenv.
- Require Jarvis-Forge 1.2.0 or newer for the refreshed build recipe catalog.

### Added

- Implement contract v1 for per-test inventories, persisted pytest phase events, authoritative progress, captured UTF-8 logs and deterministic HTML reports. Parameterized items retain independent identities and metadata snapshots; cancellation and fail-fast preserve unfinished states.
- Add explicit test discovery, static metadata validation and draft scaffolding, per-case CLI reports and independent report rebuilding. Instrumented observations and registered evidence remain separate from manual review and formal acceptance.
- Publish Forge-owned JSON Schema, OpenAPI and normative fixtures, and synchronize the complete Playlists v1.0.9 interface into the dashboard package. Authenticated report views allow same-origin embedding and capability-scoped relative resources while isolating test HTML.

### Changed

- Separate shared platform tool suites from project profiles. Use semantic name-version prefixes, ordered histories and JSON identities; remove allocated suffixes, implicit Linux profile creation and old command compatibility.
- Unify apt/build lifecycle verbs under top-level profile selection. Add exact history replay, managed-package export constraints, portable app recipe bundles, real native previews and explicit plan confirmation.
- Manage internal and external app workspaces, automatic unchanged-input resume, version reactivation, protected removal and original-prefix rebuilding with rollback. Preserve profile ownership and receipts on failure and serialize package/app mutations per profile.
- Reclaim unused native package prefixes and owned unreferenced Homebrew kegs while protecting shared, linked or natively required installations. Default compilation to node temporary storage with explicit stage overrides; keep persistent state under the Forge home.

- Choose native build parallelism from process CPU affinity and cgroup limits. Remove manual job flags from apt, build and profile preparation; use Spack's global jobserver and 16 concurrent packages, and cap CMake/Homebrew package builds at 16 CPUs. Save the actual policy in operation results.
- Prepare the Spack solver and signature tools during backend creation. Combine concretization, dependency-tree rendering and installation planning in one engine process; log actual engine calls and invalidate shared planning results when candidate inputs change.
- Use native Spack/Homebrew package names without Debian aliases. Route shell changes through one fd 9 handoff protocol and show unknown-command suggestions only once.
- Align completed package records into stable package, state, phase and timing columns. Narrow terminals place details beneath each package, preserving full names and permanent completion records.

### Fixed

- Honor explicit app versions independently of the current workspace. Include companion-only recipe changes in upgrades, protect local edits, and export the parameter values actually used by the build.
- Inspect local build recipes without requiring an installed app or a compatible default profile.
- Bind test metadata to the same acceptance inputs during execution and status queries, keeping fresh reports accepted and changed definitions stale.
- Roll back initial app publication and failed version reactivation without leaving an enabled installation, and retain resumable failed-build evidence. Check selected Python before app environment mutations and serialize profile selection with removal.

- Stop on binary-cache key import, empty-key and signature failures instead of silently falling back to source. Preserve ordinary missing-archive recovery and the original solver diagnostics.
- Read per-test progress from persisted snapshots and resume event pages by byte cursor. Recover lost indexes and incomplete final appends without duplicating completed cases; detect stale discovery inputs and dependency identities without collecting tests from GET requests.
- Preserve raw execution facts and cache reuse when rebuilding report presentation. Keep renderer or log-decoding errors separate from test outcomes, retain fixture XFAIL and strict XPASS policy, and leave unsupported command reuse outcomes unknown.
- Restore persisted progress on completed album cards after page reload, omit false conditional DOM children, and report full definition variant counts independently of filters or pagination. Keep list and detail report-generation status consistent and verify bundled frontend contracts and asset hashes in regression tests.

## 1.1.17 — 2026-11-21
### Fixed

- Recognize package completion events mixed into concurrent build output, including events joined to configure prompts. Completed packages now leave the in-flight count promptly.
- Install Jarvis-Forge into the standalone pyenv setup's selected base Python. The stable launcher uses that same interpreter, so `python -m pip install --upgrade Jarvis-Forge` updates the CLI it runs. Rerunning the setup script replaces the former separate client-environment launcher.

### Changed

- Use short semantic instance directories such as `ubuntu24-U1`, `root-A1` and `zlib-A1`. Full versions, host/CPU/Python identities, checksums and timestamps are stored in JSON. Profile activation is published at the instance's `activate.sh`; native toolchain stores, Spack stages, caches, build outputs and repair histories follow the short-path policy. Existing long installations are not migrated.
- Keep completed package rows in terminal scrollback with package/version, final status and timing. New packages appear separately below them; duplicate completion events are suppressed. Aggregate progress shows completed, running and queued counts, while active rows show phase and total time without inventing compilation percentages.

## 1.1.16 — 2026-11-20
### Added

- `jforge dashboard config` stores the library path and port in the selected Forge home's `dashboard/config.json`, so `start` works from any directory. Explicit start options override saved values for one invocation. `jforge dashboard restart` validates saved settings before restarting the service. All dashboard commands support JSON output.

### Changed

- The pyenv setup script installs into the directory where it is run and creates a top-level `activate.sh`. It reuses Python versions in that installation, stores Forge data and caches alongside them, and offers `--shell-config` to register the activation script in Bash or Zsh startup files.
- On Linux, the standalone pyenv setup checks and locally builds missing ncurses/panel, Readline and SQLite development libraries before building Python. It pins source checksums, embeds runtime library paths, validates the corresponding Python modules, and rebuilds an incomplete interpreter when retried.

### Fixed

- Build fixed Ubuntu tool suites when Spack marks a pinned version deprecated. Permit only the suite's exact versions inside each operation's configuration, preserve that permission for bound profiles, and reject any other deprecated source package across the full DAG, cache fallback and final publication. Original profile versions and persistent Spack settings remain intact.
- Package-change summaries publish and display the stable environment activation entry and a short source command instead of the backend revision script. Transaction JSON retains `activation` for the backend revision and adds `environment_activation` and `source_command`. Plain `apt env` output keeps backend paths in JSON metadata.
- Link the bootstrapped Readline shared library to its terminal library so CPython can import its extension during installation. Check local shared libraries with immediate dynamic symbol resolution before building Python and when reusing dependencies, without preloaded libraries or shell library paths concealing failures.

## 1.1.15 — 2026-11-20
### Added

- Browse and search the playlist dashboard by project, album, or run. Follow live test results and preview output files from the dashboard, or explore the standalone demo. The source distribution includes a JarvisPLOT example library.

### Fixed

- Preserve tar archive file timestamps during extraction so GNU patch builds can use the generated files shipped in its release archive.
- Preserve acceptance and release profiles when playlists queue a complete test profile, and show logs and artifacts from reused results. Prevent duplicate queued or running albums.

## 1.1.14 — 2026-11-20
### Fixed

- Fix the first-time GNU patch download in Linux Spack profiles. Show download progress by bytes in interactive terminals, report configuration, compilation, and verification, and keep progress messages on stderr in JSON mode.

## 1.1.13 — 2026-11-20
### Fixed

- Linux Spack profiles can build on hosts without `patch`. When an installation allows source builds, Forge verifies and builds GNU patch if needed and stores it in the profile for reuse across compatible nodes. `apt profile check` can now report these hosts as buildable.

## 1.1.12 — 2026-11-20
### Added

- Create and select versioned compiler environments with `apt profile check`, `apt profile build`, and `apt profile global`. Built-in Ubuntu LTS and macOS presets provision native tools through Spack or Homebrew and validate the Python selected by pyenv.
- Track ROOT, GAMBIT and other project build outputs by their managed profile. Switching profiles changes the visible builds and activation paths, while resuming a build keeps its saved profile.
- List and toggle installed build outputs with `apt profile apps`. Build recipes can declare `environment.outputs_off` for build-only exclusions. The CBS recipe prepares ROOT and excludes Rivet before configuring GAMBIT.
- Install Fira Code, Liberation Sans, Inter and Noto Sans SC with `jforge apt` on Linux. Forge discovers installed TrueType and OpenType fonts and keeps the Fontconfig configuration and cache in the active Spack profile. Nodes sharing the profile can use its fonts without administrator access or user font directories.
- Use `jforge playlist` to browse project cases, save selections, and queue verification jobs. The local dashboard shares the CLI library and lets you filter cases, edit playlists, watch runs, and inspect output. A demo library connects to the arithmetic cases in SARAH-Jarvis.
- Run a complete gate with `jforge test accept`. Test status checks current inputs, named environment revisions, Python dependencies, and benchmark evidence. Acceptance cards can bind to a pinned release archive and verify its extracted files.
- Add acceptance examples for the official Eggbox release and for CBS, with a fixed HepMC smoke test and a MadGraph-to-CBS physics comparison.
- Initialize and fetch versioned bench projects with `jforge bench init` and `jforge bench fetch`. Resolve installed software from the selected apt profile and keep reports, logs and reusable step results in the workspace. The bundled `cbs-test-atlas` project provides smoke and physics cards.

### Fixed

- Apt validates the selected profile's CPU and pyenv Python before operating and preserves the selection if backend files are damaged. Spack enforces the CPU target throughout its concrete package graph, including cached and source plans.
- New Spack profiles keep their package store, compiler toolchain, metadata, and activation scripts in a private instance directory. Existing profiles keep their original paths.
- Environment repair detects missing Fontconfig files in managed shell settings.
- Use the latest complete test result for the same evidence. Changing inputs, benchmark reference values, or the recorded outputs invalidates earlier acceptance.

### Changed

- Use app names such as `root`, `cepc`, `cbs` and `higgstools` for build recipes and profile switches. The old `-build` names still resolve. Existing JSON IDs are preserved and inventory entries include the short `app` name.
- `build fetch <app>` defaults to an editable workspace at `./<app>`; `build run <app>` reuses it. Build help groups commands by purpose, plans summarize dependency order, and `build env` accepts an unambiguous installed app name.
- The build recipe catalog now requires Jarvis-Forge 1.1.11 or newer. Upgrade the client before refreshing recipes.

## 1.1.10 — 2026-11-17

### Added

- Test catalogs with `jforge test validate` and `jforge test plan`. Schema 2 checker cards define pytest groups by file globs, markers and `omit`, named profiles with a `default_profile`, a `coverage` rule, and the gate profiles `acceptance` and `release`, which require `skip_allow` on every pytest group. A `kind: test-catalog` file lists cards across repositories. `plan --batch k/n` shows stable hash-based file shards. Neither command runs pytest, imports the project or creates the Forge home.
- `jforge test run` runs schema 2 cards and catalogs. Forge builds the pytest command, reads the JUnit XML for counts, skip reasons and per-case results, and fails a group on an unlisted skip, a collection error, unreadable evidence or a signal. Each run records the Git source identity, the installed packages and the environment. Unchanged groups are reused by fingerprint; gate profiles reuse only results from the same source tree. Shards of one group can run in parallel processes (`--batch k/n --acceptance-id ID`), and a step that is already running exits 1 with "Test step is busy".
- `isolate: installed` groups run pytest outside the checkout against the installed distributions and fail on editable installs or imports from the source tree. The `package` standard check probes an installed distribution, imports its modules and runs smoke commands.
- `jforge test summarize` combines the runs of one acceptance ID; `jforge test status` exits 0 only when an accepted report matches the current committed source tree; `jforge test history` (with `--case`) and `jforge test report` read the records.
- `jforge test run --rerun-failed RUN_ID` runs again only the tests that failed in that run, with its selection and shard. Steps that passed are kept as reused. The run is marked partial and never counts toward an acceptance.
- Tests receive `JFORGE_RUN_DIR` and `JFORGE_STEP_DIR` for their own artifacts.

- `jforge bench` runs benchmark cards on the local executor or through Slurm. The commands are `validate`, `plan`, `prefetch`, `run`, `verify`, `status`, `watch`, `cancel`, `resume`, `report`, `compare`, `trend`, `history`, and `data list` / `data prune`.
- Finished steps with `reuse: true` stay in `.jforge/done.json`. `--redo` and `--keep` cannot be combined. `--baseline` pins a comparison, and `bench compare` and `bench trend` read archived numbers.
- `jforge bench executor add`, `list`, and `show` store local and Slurm settings outside the card. A Slurm run submits array jobs, reconciles from `state.json`, and can detach, watch, resume, and cancel.
- A test card can declare `uses: bench`. `jforge test status` reads that recorded acceptance.
- Build cards can select a CMake preset, build in place, and lock a source tree. `build run --source` selects a checkout. The Spack package `jforge-mg5amc` provides MadGraph5_aMC 3.6.3.

### Changed

- The root command list is `apt`, `env`, `build`, `test`, `bench`, `suite`, `history`, `show`, `logs`, `init`, and `doctor`.
- Schema 1 checker cards are listed and run with `jforge test list` and `jforge test run --group`. Schema 2 cards stay on `jforge test plan`, `validate`, and `run`. A schema 1 card that uses schema 2 fields is rejected with their names.
- `jforge history` lists suite runs. Bench runs stay on `bench history`, and test runs stay on `test history`.

### Removed

- Remove the root commands `paths`, `list`, `info`, `example`, `validate`, `plan`, `run`, `compare`, `checker`, `toolchain`, and `executor`.
- Use `doctor --paths`, `apt instances`, `apt prefix`, `suite`, `apt toolchain`, `bench executor`, and `test` in their place.

## 1.1.9 — 2026-11-16

### Added

- Give each environment a stable entry at `<home>/env/<name>/activate.sh` with metadata in `env.json`. `jforge apt env --path` and `jforge env list` print this short path. The revision script stays in its operation directory.
- Select the environment loaded by new shells with `jforge env switch <name>`, show it with `jforge env current`, and unload it with `jforge env detach`. The shell hook applies the change in the current interactive shell. `jforge env drop <build-id>` removes one attached build from the apt environment without deleting its installation.
- After a successful `root-build`, source that build's activation script from the apt environment entry. A ready root-build already on disk is added the next time the entry is published. A failed build does not change that entry.
- Show one environment's metadata file with `jforge env metadata [name]`. The default name is the selected environment. The command reads `env/<name>/env.json` and leaves that file unchanged.

- Manage user-local GCC, G++ and GFortran suites with `jforge toolchain`. Install into a dedicated Spack profile, bind a toolchain to a project profile, and verify compilers and runtime libraries on a compute node.

- Register an existing macOS Homebrew installation with `apt profile NAME --create --backend homebrew`. Audit native formula dependencies, reuse shared kegs, and activate their CMake and pkg-config paths while preserving pyenv Python.
- Add `higgstools-build` for HiggsTools 1.1.3 with the GMFit assignment-trace bridge v2 and HS measurement-breakdown bridge v1. The build installs the Python package into the `python3` on `PATH`.
- Install pinned HBDataSet v1.7 and HSDataSet v1.1 with `higgstools-build`, and export their paths for Jarvis-Operas and GMFit.
- Allow `higgstools-build` on macOS and Linux.

### Changed

- Select a host package profile at initialization and refresh both package metadata and OS-compatible build recipes with `apt update`. Include the selected profile in initialization output and build-catalog results in update JSON.

- Default `apt list` and `build list` to installed items. Use `--available` for the previous catalog view and its JSON records. `env list` also includes configured Spack profiles.
- Use `apt profile` to list Spack profiles, `apt profile NAME` to select one, and `apt profile NAME --create` to create and select one. Keep `apt switch` as a hidden compatibility command.
- Group `jforge -h` so apt, env, and build stay in the main command list and acceptance commands stay under Acceptance runs. `env list` names the next command for an environment and for a package profile. `env switch` and `env detach` say whether this shell changes.

- Make `jforge env repair` discover and repair managed environments from any directory. Keep references to known workspaces usable across same-path rebuilds.
- Activate a successful build or resume in the calling interactive Bash or Zsh session when the Forge shell hook is loaded. Use `--no-activate` to opt out.
- Restore registered shell hook loaders during managed environment repair. Use `jforge env repair --hook` to register the hook in Bash or Zsh startup files.

### Fixed

- Bind builds to the selected apt profile and resolved package graph, preserve that selection across resume, and fingerprint the effective CMake environment across attempts.
- Use the native package backend for fresh apt commands, recover from missing profile selections, and keep build-catalog update logs and per-phase results.
- Reject unsupported build platforms and apt backends before execution, including for dependent recipes. Show host requirements in build inspection and planning.
- Rebuild a deleted workspace installation at the original path without manually removing its old artifact record.
- Omit missing search directories when generating build runtime activation scripts.

## 1.1.8 — 2026-11-09
### Added

- Add `jforge env repair` to preview or remove invalid activation paths, with a per-setting JSON report for workspaces, named environments, and apt profiles.

### Changed

- Show the number of packages in flight and a separate progress row for each active package during interactive installs.
- Reuse existing pyenv installations in the standalone setup script and offer `--upgrade` for the isolated JForge launcher.

### Fixed

- Use an available system `python3` for new Spack profiles when pyenv selects `system` and its `python` shim has no matching executable.
- Generate the APT shell hook even when the selected profile is unavailable. Keep JSON output and package command exit codes intact when shell activation fails.
- Isolate Forge control subprocesses from the selected project Python, validate Python dependencies against the build environment, and keep package activation working across bootstrap launcher upgrades.
- Respect each dependency's pinned artifact and include linked source contents in build fingerprints.
- Keep build activation from enabling strict shell options in the calling terminal, including when a workspace reuses an older build artifact.
- Stream build step logs while commands run and publish recipe cache files atomically so interrupted updates can be retried.

## 1.1.7 — 2026-11-09
### Added

- Add `CEPC-build` for the 240 GeV WW parton-level baseline, with pinned WHIZARD and MadGraph packages and the CEPC handoff's physics checks.

### Changed

- Show concise recipe summaries in `build list` and `build update` and highlight installation paths and artifact IDs in `build artifacts`. Use `--json` for complete metadata.
- Show concise build progress and results, with the failed stage, log paths and a resume command on step failures. Use `--verbose` for command lines and raw output.

### Fixed

- Resolve dependencies against the current environment and fall back to source when `--cache auto` cannot install binaries listed in the Spack cache index.

## 1.1.6 — 2026-11-09

### Changed

- Select Python with pyenv or your shell before running Forge. Named environments now register shell scripts only. The `env set-python` command and `apt switch --python` option have been removed. Re-register scripts with `env add --replace` to retire a saved Python override.
- New Spack profiles use the active Python as an external dependency. Forge rejects installation plans that need a different Python or a Spack-managed virtual environment. Use a fresh apt profile if an existing lock depends on either.
- The ROOT recipe uses the interpreter, headers and library verified in its Python preflight.

## 1.1.5 — 2026-11-06

### Changed

- Give new build instances readable package-and-version directories, or recipe names for builds with multiple outputs. Keep the full build identity in a JSON record and assign numbered directories to distinct configurations with the same name. Existing hash-named builds still support reuse and resume.
- Show source download progress in interactive build runs while retaining the raw downloader logs.

### Fixed

- Retry package installation plans that conflict with the current environment's installed `gcc-runtime`.

## 1.1.4 — 2026-11-06
### Changed

- Show `jforge build` package installation with the same phase and package progress as `jforge apt install`. Raw Spack commands and logs stay in the operation files unless `--verbose` or `--debug` is set.
- Summarize `jforge build show` instead of printing the raw card. `--expanded` adds the resolved steps. `--json` still prints the card data.
- Configure the ROOT recipe with `-Dall=ON` again. fcgi, dcache, R, Qt6Web, CUDA, and the GPU TMVA options stay off. Acceptance still requires pyroot, roofit, opengl, mathmore, arrow, davix, vecgeom, and pythia8.

### Fixed

- After a binary install leaves packages unbuilt in a package-name store, install the remaining binaries before building anything from source. The one-build-per-name plan keeps a single copy of each build tool, including autoconf, gettext, and zlib-ng.

## 1.1.3 — 2026-11-06

### Changed

- Install `jforge build` recipe dependencies into the active apt Spack environment. With no `apt switch`, that environment is `spack-default`. Builds no longer create a private `spack-build-*` profile.
- Build the ROOT recipe from its declared dependencies. `all=ON` also enabled XRootD, VDT, Clad, and RooFit MultiProcess, and ROOT downloads those during configuration when they are not installed. The recipe now enables the checked features directly, keeps the copies that ship in the ROOT tarball, and fails configuration when a declared package is missing.

### Fixed

- Keep a package-name Spack store to one `gcc-runtime`. Reused binaries for the host microarchitecture, such as `zen2`, were planned beside generic `x86_64_v3` packages, and each target brought its own runtime into the same prefix. New plans require the runtime already in the store, or the host's generic target when none is installed.

## 1.1.2

### Fixed

- Fix apt operations failing with "There is no active click context" when Typer uses its bundled Click implementation. Reuse the context supplied to each command for progress reporting, including update, install, import, profile switching, mirror management and compiler discovery.
- Handle the Click exceptions used by Typer so usage errors, aborts and explicit exits retain their intended messages and exit codes across both external and bundled Click implementations.

## 1.1.1

### Changed

- Show concise apt installation progress and results by default, with phase and package progress bars in interactive terminals. Pipes, JSON, dumb terminals and `NO_COLOR` use plain text. Add `--verbose` before or after commands to stream native Spack commands, the full dependency tree and raw output; `--debug` also enables this detail.
- Keep complete dependency trees and original stdout/stderr in operation logs in every display mode. Show complete errors, hints and copyable paths once, without truncated duplicate summaries.
- Make `apt check` describe the initial installation plan and indicate when source fallback still needs validation through its note and JSON `source_fallback_requires_validation` field. Save the full graph in `dag.json`, the initial plan and cache policy in `plan.json`, the readable tree in `command-dependency-tree.stdout.log`, and any source fallback plan in `source-plan.json`.

### Fixed

- Prevent valid package-name environments from rejecting installs because of duplicate historical build dependencies. Check the dependencies required for the current installation, retain runtime dependencies, and include build tools when rebuilding from source. External packages no longer compete for managed store directories.
- For automatic caching in package-name stores, first attempt a validated binary-only install, then refresh installation state and check remaining source dependencies before permitting fallback. Keep genuine directory conflicts blocked and stop on timeouts, interruptions or command launch failures.

## 1.1.0 — 2026-11-05

### Added

- Add `jforge build` for dependency preparation, source downloads, CMake configuration, compilation, installation and acceptance checks. Reuse verified installation outputs across dependent projects and resume interrupted builds with their original inputs.
- Add independently distributed build recipes with checksum-verified YAML and companion Python scripts, editable local copies and offline cached execution. The initial Linux ROOT 6.40.04 recipe includes explicit dependencies, CMake options, feature checks and PyROOT, file I/O and RooFit acceptance.
- Support complete project workspaces through `build fetch/run --directory`, keeping recipe scripts, source archives, extracted sources, build trees and installed outputs together. Update the workspace activation script only after acceptance succeeds.
- Add `jforge checker` for full, selected and declared-input regression checks. Reuse successful unchanged evidence, invalidate dependent checks and archive commands, environment observations and logs.
- Provide structured Python, module and tool checks with version constraints. Run probes in the selected Python without requiring Forge in that environment; keep custom checks in companion scripts.
- Download native Spack extension recipes from a separate, checksum-verified Release. The initial extension recipe provides neofetch 7.1.0; cached recipe snapshots remain usable offline.

### Changed

- Simplify APT list/search output to one row per package with version, requested/dependency kind and state. Sort requested packages before dependencies; keep full paths and instance metadata in `apt show` and unchanged JSON records. Installation summaries show selected roots and package counts, while `apt check` retains the complete dependency plan.
- New Spack environments install directly into `apps/<environment>/<package>`, without version/hash suffixes, architecture directories or padding. Spack's own metadata and database retain the full build identity.
- Enforce one concrete build per package name in new environments. Reject duplicate-name dependency plans and conflicting occupied directories before installation. Reuse matching builds; select a fresh environment for changed versions, compilers or dependency combinations.
- Use concise project cards with `dependencies`, `build` and `checks`, and bundled defaults for ordinary build policy and logging. Reserve the `workflow` command namespace for future orchestration.

### Fixed

- Export `EIGEN3_INCLUDE_DIR` and `EIGEN3_ROOT` from the selected Eigen installation so existing header probes can locate it.
- Pass selected package prefixes and explicit header/library paths to CMake and nested builds. Include ROOT's libbsd/libmd, OpenGL/GLU and fontconfig paths, matching OpenSSL discovery and runtime paths, and build/install RPATH settings.
- Preserve raw stdout/stderr and structured JSON while using consistent process-log headers. Archive resolved dependency search paths and CMake configuration evidence.
- Resume bounded retries for interrupted large source downloads.

### Compatibility and upgrade notes

- Existing Spack environments retain their installation layout and upgrade policy. No existing package or ROOT installation is moved or renamed. Choose a previously unused environment name to adopt package-name directories.
- New name-only environments preserve occupied package directories rather than replacing them with a different build. Explicit same-spec `reinstall` retains native Spack overwrite semantics and can modify files referenced by history.
- Build and extension recipes have independent Release catalogs; installing or updating the Python package does not publish those resources. New build recipes require Jarvis-Forge 1.1.0 or newer.
- The supplied ROOT recipe is Linux-only and uses `all=ON` with explicit CPU/site exceptions. Full target-machine build and runtime acceptance remain necessary; `all=ON` does not guarantee every optional feature.

## 1.0.11

- Activate successfully installed binary packages by verifying the requested roots and their transitive link and run dependencies. Build-only tools remain in the full plan and lockfile.

## 1.0.10

### Fixed

- Prevent Spack installs launched from interactive SSH terminals from failing with `Inappropriate ioctl for device`. Detached package commands now receive closed input instead of inheriting a terminal owned by another session; live stdout/stderr logs and process-group timeout cleanup remain enabled.
- Record the noninteractive input mode in command evidence. Existing package stores, cached archives, profiles and Python selections remain usable; retry failed installs without resetting the Forge home.

## 1.0.9

### Added

- Use managed Spack as the only package backend, with checksum-pinned engine/recipe archives, native dependency solving, compiler discovery, signed binary-cache reuse and live installation logs.
- Add `apt import spack`, named `apt switch spack` environments, `apt compilers`, `apt check`, and binary mirror/key management through `apt sources`. Accept native Spack specs and common Debian development-package aliases.
- Save concrete dependency lockfiles, configuration snapshots, package hashes, installation logs and reversible shell activation for each successful environment revision. Read package lists directly from a local name cache.
- Query retired source installations with `list --archived`, `info --archived`, `apt list --archived`, and `apt switch --archived` without executing old recipes or shell scripts.

### Removed

- Remove the Ubuntu/Debian source backend, custom dependency resolver, source-recipe generation and build adapters, bundled package YAML recipes and recipe schema. Remove the `python-debian` and `packaging` runtime dependencies.
- Remove source-specific import/switch/edit options. `apt import` and `apt switch` accept Spack; `apt sources` manages Spack mirrors and `apt edit-sources` displays them. Old source backend modules are no longer importable.

### Compatibility and upgrade notes

- Existing source prefixes, shell files, manifests and operation logs stay on disk as read-only history. Package commands resolve an old source selection to the default Spack profile and save the new selection after successful preparation. Packages must be installed through Spack before they can satisfy its dependencies; old source environments cannot be activated, upgraded or removed through the package CLI.
- Existing Spack profiles and direct Spack homes retain their data. Explicitly run `jforge apt import spack` to prepare/select the default profile. User-selected pyenv Python remains an external dependency.
- Spack normally uses the host glibc and requires host build tools when compatible binaries are unavailable. This backend does not create an Ubuntu user space. `--cache only` requires binary packages; `auto` may build from source.
- Package names/versions follow Spack recipes. `upgrade` updates the entire locked environment; use `install SPEC` to change a root. Offline dry runs preview requests, while `apt check` concretizes dependencies without running project acceptance tests. `list --upgradable` directs users to dependency planning.
- Removing Spack roots retains prior environments and store entries; garbage collection preserves saved environment revisions. Reinstall uses native Spack overwrite semantics and can modify prefixes used by historical revisions.
- Reload existing Bash/Zsh integration once with `eval "$(command jforge apt shell-init)"`. The hook refreshes environments after successful imports, switches and package changes; Forge does not edit startup files.

## 1.0.8

### Fixed

- Keep Forge package names, exact versions and Debian constraints in a Forge-owned requirement record. Parse Python constraints through public packaging APIs without adding or changing attributes on third-party Requirement objects.
- Send real line breaks to Tcl during generated source-tool and timezone checks; avoid double-escaped input that prevents valid Tcl installations from passing verification.
- Let explicit native contracts provide their documented CLI, library and header aliases together. Reuse an existing Tcl development provider for SQLite's Tcl interpreter requirement without claiming unsupported library ABIs.
- Remove rejected automatic recipes from available candidates when metadata refresh determines that their output needs an adapter.
- Retain obsolete automatic discovery branches as inactive metadata once all known user roots resolve. Preserve explicit requests, installed packages and history; reactivate a saved branch on later explicit installation using the current source keyring.

### Compatibility and upgrade notes

- Existing Ubuntu source selections and user directories remain active. After upgrading, run `jforge apt update`, then retry `jforge apt install sqlite3`.
- Automatic adapter revisions refresh cached schema 2 recipes and can rebuild affected packages. Historical unrelated pending entries can become inactive once the complete root graph resolves; unresolved explicit requests remain reported.

## 1.0.7

### Fixed

- Read unified-diff structure without decoding patch bodies as UTF-8. Preserve original patch bytes, including legacy translations, and retain path-escape checks. Invalid quilt-series filenames produce a contextual error.
- Give SQLite and its Readline, ncurses, Tcl 8.6 and zlib prerequisites explicit native build contracts. Keep actual library and source-generation dependencies while excluding distribution-only documentation, packaging and multilib steps; retain SQLite CLI Readline support.
- Build narrow and wide ncurses libraries, install Tcl's bundled timezone data, and check SQLite with a real SQL command after installation. Record every dependency adaptation; unknown prerequisites remain required.
- Regenerate cached automatic recipes after adapter-policy changes, including existing schema 2 recipes. Accept structured official version constraints during dependency discovery and tolerate non-UTF-8 tool-version output.

### Compatibility and upgrade notes

- Run `jforge apt update` after upgrading, then retry `jforge apt install sqlite3`. Existing installation history and source environments remain available. Automatic adapter changes can cause affected packages to rebuild.
- Native contracts build user-prefix upstream outputs. They do not reproduce Debian packaging, documentation, extra architectures or SQLite's Tcl extension; Tcl remains a required source-generation tool. Availability on a particular HPC still depends on its selected compiler and build tools.

## 1.0.6

### Added

- Add `apt switch` for persistent, source-isolated Debian and Ubuntu environments, with separate package prefixes, recipe catalogs, caches, installation histories and activation scripts. List saved environments with `apt switch`; return to the original store with `apt switch legacy`.
- Default new Ubuntu environments to Ubuntu 24.04 LTS (`noble`), main and universe. Refresh base, updates and security pockets together and select the highest full Debian package version.
- Support native source archives and named original-source components, including SQLite's separate `www` archive, mounted before quilt patches.
- Recognize nested CMake/configure layouts and Meson builds; add OpenSSL, dependency-metapackage and Boost development-header adapters, including modular Boost source trees.

### Fixed

- Restore the top-level installed-package list and keep package queries, `paths` and the reserved apt environment aligned with the selected source.
- Remove previous managed package paths and restore exported values when switching, upgrading or removing packages, while preserving user PATH additions. Refresh the Bash/Zsh hook after successful package changes and source switches.
- Fetch repository indexes by content hash when available to avoid mirror synchronization races; retain checksum verification and detect modified cached indexes without repeatedly hashing unchanged distribution indexes on list/search.
- Preserve full Debian revisions and epochs during dependency matching and upgrade selection, avoid downgrades, reuse validated installed recipes after catalog removal, and retain unrelated installed dependencies during ordinary installs.
- Roll back catalog metadata when updates fail; retain the previous source selection when a switch fails and preserve configured signature keyrings when returning to an environment.
- Accept safe internal archive links and valid source filenames while rejecting extraction escapes. Distinguish native source-build runtime requirements from the ABI minimums of distribution-built binaries.
- Show readable update summaries and pending reasons; preserve complete paths, commands and headings in narrow SSH terminals.

### Compatibility and upgrade notes

- Existing user directories remain the `legacy` environment and are not moved or deleted. New source environments live under the same user directory's `apt/profiles/`; named Python environments and acceptance histories stay shared. Custom recipes and recipe-source settings belong to each package environment.
- After upgrading, reload shell integration once with `eval "$(command jforge apt shell-init)"`, or start a new shell if that line is already in its startup file. Subsequent installs and switches activate automatically in that shell. Other already-open shells retain their environment until refreshed.
- Run `apt update` in each environment to refresh tracked recipes and dependency metadata. Source layouts and dependency translation do not establish that every repository package builds on every HPC host; compiled Boost components, system services, bootstrap cycles and unsupported provider mappings still need explicit adapters.
- Metadata trust remains official HTTPS plus checksums by default; pass a trusted `--keyring` to require archive-signature verification. Forge builds upstream sources and does not execute dpkg maintainer scripts or replace the host libc.

## 1.0.5

### Added

- Resolve dependency graphs before compilation, verify installed or reused providers, and block consumers until their dependencies are ready.
- Add recipe schema 2 with build/run dependencies, lightweight probes, consumer dependency checks and integrity checks for declared artifacts.
- Import native Linux binary dependency metadata alongside official source indexes; retain Debian version constraints and alternative dependencies, and map related binary outputs to source providers.
- Record dependency discovery, external provider probes, per-package readiness and blocked states in operation history.

### Fixed

- Skip missing documentation when building repacked Debian GSL sources and verify the installed development files.

### Changed

- Show package and command step progress with live build output on stderr while preserving separate stdout and stderr logs.

### Compatibility and upgrade notes

- Run `jforge apt update` after upgrading to refresh tracked recipes and download binary dependency metadata. Schema 1 recipes remain supported; schema 2 requires this release or newer.
- Dependency fingerprints now include resolution and provider evidence. Existing packages may rebuild once; reused instances run their probe, or their legacy check when no probe is declared.
- Official dependency discovery supports native Linux on amd64, arm64, ppc64el, s390x and riscv64. Cross-architecture requests, ambiguous virtual providers, source bootstrap cycles and unsupported package layouts require explicit adapters and stop before compilation.
- Native tool probes use documented upstream-version mappings; exact Debian binary equality requires a dedicated provider. Generic library probes check installed files; consumers can declare stronger compile/link checks.

## 1.0.4

### Added

- Add an opt-in Bash/Zsh hook to activate the package environment after installation.

### Changed

- Cache parsed official source metadata and print large package lists compactly.

## 1.0.3

### Fixed

- Accept Neofetch 7.1.0's expected version output when its `--version` command exits with status 1, while rejecting unexpected output or other exit statuses.
- Refresh tracked official recipes with `jforge apt update` after upgrading Forge to pick up the corrected Neofetch check.


## 1.0.2

### Added

- List supported Debian and Ubuntu sources with `jforge apt sources`, then import the chosen source with `jforge apt import debian` or `jforge apt import ubuntu`. Refresh the complete source index with `apt update` and query package names through `apt list/search/show`.
- Look up missing recipes in the configured official repository during installation, download verified source archives on demand and track generated recipes for future updates and upgrades.
- Generate user-prefix build recipes for standard CMake, configure and prefix-aware Makefile layouts, and install Neofetch through its Bash command layout.
- Accept Debian-style package names containing `+` or dots, including compiler and versioned Python package names.
- Provide `apt update --recipes-only` and `apt install --no-official` for recipe-only workflows. Dry-run reports pending official lookups without downloading files.

### Compatibility and upgrade notes

- Official repositories require explicit import. Debian defaults to bookworm/main and Ubuntu to noble/main; existing imported configurations are retained. Repository import downloads metadata; it does not install every package or fetch every source archive.
- Official index availability does not guarantee that every package has a supported source layout or satisfied build dependencies. Unsupported packages retain their metadata and adapter report; Debian Build-Depends is recorded without blindly installing system packages.


## 1.0.1

### Added

- Remember the directory selected by `jforge init --home PATH` as the user's default across terminals and Python environments.
- Show the default-location configuration file in `init` and `paths` output.

### Compatibility and upgrade notes

- Home selection now follows `--home`, `JFORGE_HOME`, the remembered default, then `~/.jarvis-forge`, in that order. An explicit `init` saves its successfully initialized directory; other commands do not change the remembered default.
- Default-location preferences are stored in the user configuration directory, independently of the selected data directory. Existing data is not moved. After upgrading from 1.0.0, run `jforge init --home /path/to/existing-store` once to remember your chosen store.

## 1.0.0

### Added

- Provide the independent `jforge` CLI for user-space package installation, environment inspection and command-based acceptance workflows, with structured JSON output.
- Keep software receipts, named environments and run history in one shared user directory, independent of the Python installation running Forge.
- Install, reinstall, remove and upgrade source packages under private user prefixes with `jforge apt`; include pinned Eigen and Redis recipes, version constraints, dependency resolution and activation scripts.
- Import Debian and Ubuntu source metadata and quilt patches through reviewed build adapters, then track upstream versions and packaging revisions with `apt update` and `apt upgrade`.
- Register, list and inspect named environments with `env add/list/show`; preserve private shell copies and immutable revisions, with explicit executable or pyenv selections through `env set-python`.
- Inspect compiler paths and versions, Python interpreters and packages, and selected pyenv/module variables with `doctor`; select a registered environment explicitly using `--env` or acceptance YAML.
- Run versioned YAML command suites with step dependencies, environment scripts, explicit working directories, timeouts, process cleanup and declared output checks.
- Archive suite configurations, inputs, commands, activated environments, stdout/stderr, exit status and output files for each run; query history and compare recorded evidence with `compare` and `compare --check`.

### Compatibility and upgrade notes

- Forge requires Python 3.10 or newer and a POSIX system with Bash. Use existing compiler tools, site modules and pyenv environments; target Python environments do not need Forge installed.
- Environment selection is explicit. `${python}` refers to Forge's own interpreter; use `python` or `python3` for the interpreter selected by an environment script or named environment.
- Existing prototype user directories remain in use. Comparisons include activated tool and Python versions; missing activation evidence makes a comparison not comparable.
- Package installation uses recipe-defined source builds. Bundled official-source adapters cover Eigen and Redis; other imports may require a reviewed recipe. Official metadata uses HTTPS and checksum verification by default; provide `--keyring` to require archive-signature verification.
- Commands run locally in the foreground. Slurm submission, SSH-disconnect recovery, automatic service management and scientific comparison policies are not included. Installing Redis does not start a server.

## 0.1.2

- Import and track source metadata from official Debian and Ubuntu repositories.
- Refresh tracked recipes with `apt update` and detect Debian patch/revision changes with `apt upgrade`.
- Preserve and apply quilt patch series before building source packages into user prefixes.
- Record repository origin, suite, source versions, index/archive checksums and signature-verification status.
- Keep unsupported imports pending and save standard CMake/configure drafts without activating them.

## 0.1.1

- Add the user-local `jforge apt` command group with catalog search, package details, installation, reinstall, removal, autoremove, source updates, upgrades and version constraints.
- Bundle pinned Eigen and Redis source recipes and support local and HTTPS recipe indexes.
- Verify archive checksums, reject unsafe archive entries, resolve recipe dependencies and record real installations under user prefixes.
- Generate versioned activation scripts and preserve working instances across failed builds and upgrades.
- Record source recipes, commands, stdout/stderr, checks and removed receipts for package operations.

## 0.1.0

- Create the independent Jarvis-Forge distribution and `jforge` CLI.
- Add private user-directory initialization, tool discovery and package-manifest queries.
- Validate versioned YAML command suites and preview execution without running commands.
- Execute local acceptance steps with dependency ordering, environment scripts, timeouts and process-group cleanup.
- Preserve configuration, commands, input snapshots, stdout/stderr, exit status and output artifacts for every run.
- Query run history and compare archived evidence without repeating tests.
- Bundle a Python-only smoke suite and a host CLI integration entry point.
