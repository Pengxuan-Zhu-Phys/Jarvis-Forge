# Jarvis-Forge

Forge prepares native packages and source-built scientific applications in isolated project profiles. Python installation and version selection belong to pyenv.

Run `jforge -h` for the command list and `jforge COMMAND -h` for one command. Release history is in [CHANGELOG.md](https://github.com/Pengxuan-Zhu-Phys/Jarvis-Forge/blob/main/CHANGELOG.md).

## Run a Calculator recipe

A record imports a YAML file with `kind: calculator` and binds each tool slot to a verified executable. Each step prepares its inputs, runs an ordered list of commands and publishes named outputs. Commands take an argument array and an explicit working directory. No shell expansion is performed.

The example uses `cp`, `cat`, Jarvis-Operas and Jarvis-HEP-Portal 1.6.0 or later. The `calculator` extra installs Portal and Operas. The `dev` extra includes both. Forge checks each requested input and output against the active adapter before running commands. Use the existing Python environment selected for Forge.

Check the installation with `jforge validate examples/calculator-validation` before running the recipe.

```bash
jforge run examples/calculator-validation/bin/roundtrip.yaml
```

The example prepares one template and reads back five independently generated integer seeds in the declared order. See `examples/calculator-validation/recipes/roundtrip.yaml` for the recipe. Use only trusted tools and inputs. Private working directories isolate files between attempts but do not sandbox external programs. Keep credentials out of record inputs, arguments and program output.

## Save a command in YAML

Save a repeatable request in a separate YAML file. For example, save this as `study.yaml` and run it from the Forge checkout.

```yaml
command: run
args: [examples/forge-validation/bin/arithmetic.yaml]
options:
  plan: daily
  no_install: true
  json: true
```

```bash
jforge --config study.yaml --dry-run
jforge --config study.yaml
jforge run --config study.yaml --plan check
```

The same format works for public commands such as `test run`, `bench run`, `suite run`, `project install` and `env install`. Set `command` to the full command without `jforge`. Optional `args` holds positional arguments in order. Use long option names without leading dashes in `options`. Hyphens and underscores are interchangeable. Use YAML booleans for switches and lists for repeated options such as `case`. A CLI value replaces the configured value, including the entire list. Use `--no-install=false` to turn off the configured switch above. Conflicting CLI settings for the same switch are rejected.

Paths follow the working directory just as on the command line. Forge reads a request only with explicit `--config`. Review the file before running it, including any confirmation flags. The file can select a command that changes installed software. Keep credentials out of requests. Configuration cannot include another configuration, select hidden workers or change an explicitly named command.

Use `plan` for a test or benchmark plan, `profile` for the software profile and `env` for a named environment. Existing `test` and `bench` CLI selectors named `--profile` still work. A command with its own primary `profile` option can select the software profile through `globals: {profile: ubuntu24}`. With a configured run, the JSON response includes the file digest and effective parameters. Run directories preserve this information in `invocation.json`. Inspect an archived run with `jforge show RUN_ID --json`.

Check the command's help for preview support. Unsupported previews exit with code 2 before execution. For older workflows use `jforge test plan`, `jforge bench plan` or `jforge suite plan`. A successful `run` records execution. Use `status` with the same formal plan and approved digest to verify acceptance.

## Install and select a profile

Select an existing pyenv Python first, then install the client into that interpreter:

```bash
python3 -m pip install --upgrade Jarvis-Forge
jforge --home /shared/path/forge init
jforge profile check ubuntu24
jforge profile create ubuntu24
jforge profile use ubuntu24
jforge profile list
jforge profile current
```

The built-in profiles are `ubuntu22`, `ubuntu24`, `ubuntu26` and `macos`. Each owns its compiler tool suite, packages and applications. Linux compiler builds can take a long time; repeating `create NAME` resumes an interrupted setup. macOS uses Apple Clang and audited existing Homebrew formulae, without sudo or Homebrew Python.

Use `profile list` to see the built-in profiles and `profile current` to see the saved selection for this host. Run `profile check [NAME]` to check prerequisites, `profile create NAME` to prepare a profile and `profile use NAME` to select it. Use `profile show [NAME]` for details and `profile remove NAME` to remove a profile. Commands that support previews list `--dry-run` in their help.

`jforge apt list` includes base tools, bootstrap dependencies and application packages in the selected profile. Its Source column identifies their roles; references to one physical installation are shown once.

The standalone `tools/jforge-pyenv-setup.sh` prepares pyenv and installs Forge from PyPI into its base interpreter. Forge itself never creates a Python environment. Select Python before creating a profile; use a separate Forge home when a preset needs another Python identity.

On macOS, prepare Xcode Command Line Tools first. Run the setup script from a dedicated directory; it installs missing Homebrew through the official installer, then prepares native Python build libraries. Initial Homebrew prefix provisioning may require administrator authorization. After sourcing `./activate.sh`, create and select the `macos` profile, then run `jforge apt install node@24`. Node uses the official Homebrew bottle and keeps the selected pyenv Python. Native dependency links and startup checks are verified before activation; affected installations are repaired within the package transaction.

## Packages and applications

The package and application commands share these verbs: `list`, `search`, `show`, `install`, `remove`, `autoremove`, `update`, and `upgrade`. `list` defaults to installed items. `--available` lists recipes. `update` refreshes recipes without upgrading installed software.

```bash
jforge apt search gsl
jforge apt install gsl --yes
jforge apt list
jforge apt show gsl --path
jforge apt upgrade --dry-run

jforge build update
jforge build fetch root
jforge build install root --yes
jforge build list
jforge build show root --path
```

`build fetch APP DIR` creates an external editable workspace. `build install DIR` builds there; the profile records its location but does not load or delete its files. Without DIR, sources, builds and installations belong to the profile. The install command prepares required applications, validates the host and Python, builds and checks outputs, and enables successful installations. Unchanged failed inputs resume automatically.

```bash
jforge build install gambit
jforge build install cbs
jforge build install root@6.40.04
jforge build install root --rebuild --yes
jforge build remove root --yes
jforge build autoremove --yes
```

Reinstalling an intact installed version enables it without rebuilding. Changing a version leaves the old installation until autoremove. Same-version rebuilding keeps the original absolute prefix and restores it on failure. Enabled dependent applications prevent conflicting version switches and deletion. External in-place source builds cannot restore modified source binaries.

The Linux GNU GAMBIT and CBS recipes download checksum-pinned source and backend archives into `profiles/NAME/sources/gambit-2.7.0/` and share its `build/` tree through upstream presets. Each app keeps its own receipt and startup check. The source pool belongs to the profile and remains available when an individual app is removed. Python stays in the user's pyenv environment.

`apt install --dry-run` performs native dependency resolution and saves a history record. It changes no installed software or profile selection. `apt install --from 0001 --yes` replays that exact lock. Preview operations may create planning evidence, download verified recipe assets and write logs. Homebrew previews use native dependency and dry-run commands.

## Install an official environment

On Linux x86-64, select `ubuntu24` or `ubuntu26` to install `cbs-analysis` with CBS and MG5 with Pythia8. The `gambit-dev` environment can reuse a compatible ROOT installation. On `macos`, use `node-dev` for Node.js 24.

For the Linux example below, make sure Git is available on the build host. Use a shared-library Python with development headers. Install the Python dependencies in your selected pyenv environment, then refresh the three catalogs together. The pybind11 range below works for both CBS and GAMBIT 2.7.0. If you only build CBS, you can also use pybind11 3.x.

```bash
python -m pip install numpy 'PyYAML>=6' 'pybind11>=2.13.6,<3' Cython configobj pandas matplotlib six
jforge apt update
jforge build update
jforge env update
jforge env list --available
jforge env install cbs-analysis --dry-run
jforge env install cbs-analysis
jforge env use cbs-analysis
```

## Use a local environment recipe

After selecting `ubuntu24`, create a file named `env.yaml` in a project directory.

```yaml
schema_version: 1
kind: environment
name: study
profiles: [ubuntu24]
packages: [tree]
variables:
  OMP_NUM_THREADS: 8
```

Run these commands in an interactive Bash or Zsh shell. If the setup script's `activate.sh` already loaded the shell hook, skip the first line.

```bash
eval "$(jforge shell-init)"
jforge env install ./env.yaml --dry-run
jforge env install ./env.yaml
jforge env use study
jforge env current
tree --version
echo "$OMP_NUM_THREADS"
jforge env use default
```

The profile stores installed software. Each recipe selects the packages, apps and variables to load. Installation preserves the current selection and reuses compatible builds. Edit a local recipe and run `jforge env install ./env.yaml` again to update it. With a verified catalog, `jforge env fetch NAME DIR` creates an editable copy. Give it a new name to keep both versions. Preview catalog upgrades with `jforge env upgrade --dry-run`. Local edits stay under your control.

Use `--env study` with `jforge test run` or `jforge bench run` for one run. Test discovery, tests, benchmarks and playlist workers protect their managed software during execution. Queued jobs recheck the selected environment at startup. If it changed, review the change and resubmit. Concurrent Forge operations can still work on unrelated software.

Use `jforge env show study --path` to print the activation path. If the entry is missing, inspect `jforge env repair study --dry-run` and repeat without `--dry-run` to regenerate it from the installed records. Preview `jforge env remove study --dry-run` to see which references would be released. Removal keeps the source YAML and shared installations. Wait for any listed runs to finish before reclaiming their software.

Forge solves the native requirements of the selected applications and environments together before installation. If an existing Spack root blocks an environment, inspect the preview and its owners. Use `jforge env install ./env.yaml --reselect NAME --dry-run` to preview changing an environment-owned root. Repeat without `--dry-run` to apply the plan. Explicit package selections and protected prefixes stay in place.

## Activation and storage

```bash
eval "$(jforge shell-init)"
jforge profile use ubuntu24
source "$(jforge profile show ubuntu24 --path)"
```

Add the hook to your own Bash/Zsh startup configuration to activate successful changes in the calling terminal. Without the hook, source the stable profile entry explicitly. Activation preserves pyenv's interpreter and shell options. Named user scripts remain under `jforge env`; use `jforge env repair` to inspect and repair managed entries without executing arbitrary scripts.

Each Linux profile has `metadata.json`, `profile.yaml`, `activate.sh`, one current `spack/` environment, and `pkg/name-version`, `src/app-version`, `build/app-version`, `apps/app-version`. The compiler suite lives in `tools/`. Within a profile, the toolchain and application stores reuse verified bootstrap tools in `bootstrap/`. Across profiles, only the Spack engine in `spack/spack-version` and verified download caches are shared.

Runs and histories use ordered directories such as `0001-install`. Hashes, host identities and timestamps belong in JSON, never allocated directory suffixes.

Compilation defaults to node-local `SLURM_TMPDIR`, `TMPDIR` or the system temporary directory. `profile create --stage DIR` chooses another writable compilation root. Prefixes, downloads, logs and persistent metadata remain under the Forge home. Forge does not write packages into compute-node home directories.

Old commands and old layouts are unsupported. They report errors; there are no compatibility aliases or automatic migrations. Use a fresh Forge home for this development layout.

Native apt/build/profile commands choose parallelism automatically and have no `--jobs` option. Signed-cache trust failures stop immediately. Missing binary archives can fall back to validated source builds.

When you create a profile, install software or upgrade it, copy the printed `tail -f` command into a second terminal. The same file follows the plan, package installation and nested builds. Its path is also available as `install_log` in JSON results. A dry run skips this combined log.

Installation plans and previews show every dependency by default. Long lists use columns that fit your terminal. Add `--verbose` to see commands and raw output. Interactive CMake builds show elapsed time and use the progress reported by Make or Ninja. The original per-command logs stay available.

## Run one module for each input

From the Forge checkout, run the [ordered samples record](examples/forge-validation/bin/foreach.yaml).

```bash
jforge validate examples/forge-validation/bin/foreach.yaml
jforge run examples/forge-validation/bin/foreach.yaml
```

The record runs the same command for five seeds. Each invocation writes its own `sample.json`. One assertion receives all five returned seed values in declaration order, even when workers finish out of order.

Record parameters can contain nested lists and dictionaries. Pass an entire object with `${parameters.batch}` or select a value with `${parameters.batch.samples[0].seed}`. Indices start at zero. Use a JSON string key for punctuation, as in `${parameters.settings["a.b"]}`. A reference fills a whole value and preserves its type. Quote numeric text in YAML when a command expects a string.

The example uses `foreach: {sample: "${parameters.batch.samples}"}` and reads `${item.sample.seed}` in each call. The list must be nonempty and known at compile time. A composite module may use an array supplied through `${inputs.seeds}`. Reference a public output with `${generate[*].stdout}` to gather it as an array. A consumer with `needs: [generate]` waits for the whole group. Use a regular consumer as the case target. A failure blocks the gather. On a new run, an eligible producer with `reuse: true` can recover verified outputs from successful siblings of the failed member.

## Try the acceptance workflow

These commands create a private Forge user directory under the current directory and write a smoke-suite YAML. The demo's `init` also remembers that directory as your default. The demo uses Python only; it does not download software or start services.

```bash
jforge --home .forge-home init
jforge suite example --output smoke.yaml
jforge suite validate smoke.yaml
jforge suite plan smoke.yaml
jforge --home .forge-home suite run smoke.yaml
jforge --home .forge-home suite run smoke.yaml
jforge --home .forge-home history --suite forge-smoke
```

Copy the run IDs printed by `suite run` or listed by `history`:

```bash
jforge --home .forge-home show <run-id>
jforge --home .forge-home logs <run-id> --step calculate
jforge --home .forge-home suite compare <older-run-id> <newer-run-id>
```

Text results use standalone headings and record summaries suitable for SSH terminals. Paths and commands are emitted as complete lines; the terminal may visually wrap them without inserted line breaks. `apt update` refreshes the selected backend's recipe metadata. Full structured fields remain available with `--json`.

`--json`, `--home` and `--debug` work before or after the command. `--json` emits one JSON object on stdout, while progress goes to stderr. `suite compare --check` fails on changed, missing, corrupted or unsuccessful evidence; ordinary comparison only describes differences. Comparison uses exact artifact bytes; scientific equivalence and performance regression policies remain outside the current comparison mode.


## Acceptance suite format

Suites use `schema_version: 1`, a stable `id`, and ordered command steps. Each step chooses either `argv` or an explicit Bash `script`, with optional `needs`, `cwd`, `timeout_seconds`, `expect_exit_code` and required `artifacts`. Commands and scripts are trusted user code.

The default working directory is the run's shared `workspace/`. Declared artifacts are relative file paths within the step's working directory; each is copied into the run archive. Supported placeholders are `${python}`, `${suite_dir}`, `${run_dir}`, `${step_dir}` and `${input:name}`. Inputs are declared as named file paths relative to the suite file and copied before execution.

Use `environment.name: cbs` to select a registered environment, optionally pinned with `environment.revision`. A CLI `--env` explicitly overrides the suite selection and uses the named environment's current revision. Alternatively, `environment.shell` points to a Bash script, relative to the suite file. These two YAML selections are mutually exclusive. It is snapshotted and sourced before each command, in the same shell. `environment.variables` supplies string-valued variables. The recorded plan and raw logs may include values supplied by the user; keep credentials out of suite files and command arguments.

The script must initialize your selected environment in a noninteractive Bash; login shell startup files are not loaded. Different suites may select different scripts. For example:

```yaml
schema_version: 1
id: cbs-environment
environment:
  shell: ./cbs-env.sh
steps:
  - id: python
    argv: [python, --version]
```

Use `${project_python}` to run `python3` from the activated suite environment. `${controller_python}` selects the interpreter running Forge. Existing suites can continue to use `${python}` for the controller. In build and checker recipes, `${python}` retains its project interpreter meaning and the two explicit names are also available. Each executed step saves `activation.json` and includes its environment report in `show --step`. Reports contain actual tool versions and target Python package inventories. Comparisons include these activated environments, so changing a compiler or Python environment is visible even when commands and script contents are unchanged. Missing activation records make the affected comparison not comparable. Version probes inspect the environment without compiling a project.

Every run has a new ID and saves configuration, environment observations, actual commands, activation details, logs, exit status, elapsed time, and declared output files. Source code and arbitrary undeclared outputs are not archived automatically. These records support comparison; they are not a complete machine image or automatic source backup. Failed prerequisites block dependent steps; independent steps continue. Foreground execution does not promise survival after SSH disconnection.


## Independent validation projects

A project uses `jarvis.forge.yaml` for the playlist and `bin/*.yaml` for individual records. From the Forge source tree, build a local catalog outside the checkout. Add `--eggbox PATH` to the catalog command to include a verified copy of the official archive.

```bash
work="$HOME/forge-validation"
mkdir -p "$work"
python3 tools/build_validation_catalog.py --output "$work/catalog"
cd "$work"
jforge project fetch hep-validation --catalog ./catalog
jforge project audit ./hep-validation --plan acceptance
```

Review the scope and keep its digest with your CI configuration. Run the installed product against that fixed selection. Use `jforge run ./hep-validation/bin/feedback.yaml` to exercise only the worker failure path.

```bash
jforge run ./hep-validation --plan acceptance --digest "$APPROVED_DIGEST"
jforge status ./hep-validation --plan acceptance --digest "$APPROVED_DIGEST"
```

### Jarvis-HEP example

#### Play records and export a report

Keep the fetched project in a stable directory. Build the catalog once per revision in an empty destination. Use an initialized Forge home and put the product environment's `bin` first on `PATH`. For the independent checks use the installed HEP stack without pytest, a local Redis executable and a headless plotting backend. Keep `jforge` and `jplot` available on the same path.

```bash
cd "$work/hep-validation"
jforge playlist list
jforge playlist run sampling --plan acceptance --wait
jforge playlist run --plan acceptance --wait
jforge status . --plan acceptance --digest "$APPROVED_DIGEST"
jforge dashboard start
```

The installed-product shelf includes CLI, sampling, feedback, Basic Sampling and runtime records. Select a cover to preview that record. To play the full selection, open the project and choose **Run playlist**. Choose **acceptance**, review the cases and choose **Queue run**. Dependency installation is opt-in. Use `jforge playlist use "$work/hep-validation"` to select this library outside the project directory.

Choose **Report** under a cover to read that record's latest completed run. Each case explains the procedure, expected behaviour and observed result, with UTC times and active duration. Shared steps count once toward the record's elapsed time. **Download PDF** exports that record through Jarvis-PLOT. A playlist job links to the original report for each member, even after a later run.

From the project directory, use `jforge show RUN_ID --report --format pdf` with the run ID from the job. A playlist report follows the original member order and checks every child archive. Use a record run ID to filter by case or add a comparison. The report describes that execution. Verify current acceptance separately with `status` and match the returned record run IDs.

Forge reads the project's optional `report.yaml` for export. A template can name sections and criteria, rename observations and select measurements by JSON pointer from an archived output of the case's target attempt. Use `--template FILE` to override it. Use `--format jplot` to create a portable report card without rendering. The card, layout, input digests and rendered PDFs are saved under `.jforge/reports/` without modifying the run.

#### Include the original pytest cases

From the Forge checkout, build a separate local shelf in a new directory. Use the reviewed Jarvis-HEP checkout beside its example inputs. Select a Python with Forge, the matching HEP version and its test dependencies, including pytest. Put this Python first on `PATH`. The runtime record also needs an existing installed-product prefix without pytest. Set `JFORGE_PRODUCT_PREFIX` to that prefix for playback. Keep Redis available and use matplotlib and Jarvis-PLOT for the illustrated reports.

```bash
work=$(mktemp -d)
python3 tools/validation/pytest_records.py ../Jarvis-HEP "$work/hep-source"
cd "$work/hep-source"
jforge playlist list
jforge run bin/basic.yaml --plan acceptance --redo
jforge history --record hep-basic --case grid-physics
jforge history --project .
jforge show RUN_ID --report --format pdf
```

The builder checks each collected pytest node ID against the ownership rules in `tools/validation/hep/pytest.yaml`. Every parameter instance belongs to one record. Select **acceptance** to include slow cases. Each record batches its selected tests and retains the outcome, duration and node ID of each case. An approved skip stays visible with its reason. The original CI and release checks remain available.

Basic Sampling runs Grid, Random, CSV and Bridson. Each scan supplies both a sampling check and a separate check of the saved observables. Versioned expectations are frozen with the plan. The report shows earlier measurements for context. Use `--case grid-physics` on the run command to repeat one check without replacing the latest full run. Project history rebuilds a local SQLite index from verified archives.

#### Run the same CI checks on each host

HEP owns the `ci` profile in `tests/jforge-tests.yaml`. In the HEP checkout, use a clean environment with a non-editable install of that checkout, pytest 9 or later, fakeredis, colorlog and tomli on Python 3.10. Provide Redis, Fira Code (including Regular and Bold) and a headless plotting backend. Put the product Python first on `PATH`. With an initialized Forge home, run `jforge test run --profile ci`. GitHub Actions runs that profile on pushes and pull requests. The profile checks dependencies, the installed CLI, source tests, rendering and a real Redis scan with spawned workers. Only the full acceptance and release profiles can establish formal acceptance.

For cross-host comparison, use a new directory outside the checkout on each host. Keep the report with its evidence.

```bash
work=$(mktemp -d)
jforge --home "$work/forge" init
jforge --home "$work/forge" --json test run --profile ci > "$work/ci.json"
```

From the Forge checkout, compare the two run directories and the extracted GitHub `hep-ci` artifact with `python3 tools/validation/compare_ci.py "$local_run" "$cluster_run" "$github_run"`. The comparison requires a fresh pass, the same card and ordered steps, matching input hashes and matching pytest cases in both the case log and JUnit. It reports platform and interpreter differences separately. To use a registered Slurm executor, import the checker as described below and run `jforge run --plan ci --executor thread` inside the generated project. Query it with `jforge status --plan ci`.

#### Run the full product gates

Keep the product checkout clean. Install the current Forge controller, the product wheel and its test dependencies in a reference environment. Set `HEP` to the reviewed checkout and `REFERENCE` to that environment. Prepare the catalog and fetch the validation project as above. The full plans require the neighboring example cards and sampler plugins listed in the policy. Run them sequentially on a host because several fixtures reserve the same scan names.

```bash
policy=tools/validation/hep/reference.yaml
python3 tools/validation/reference.py "$policy" "$HEP" "$work/hep-validation" "$work/gates" \
  --python "$REFERENCE/bin/python" --plan acceptance --plan release
```

This imports the product checker, checks its selection against the reviewed source and runs both plans. Each proof links the project run to the matching checker report and JUnit records. Release also exercises the installed wheel. To check a plan again, use the same environment and Forge home with `jforge status --plan release` inside the generated `gates` project.

For a cluster without the source repositories, use `python3 tools/validation/prepare.py "$policy" "$HEP" "$work/hep-validation" "$work/gates.tar.gz"`. Transfer the archive and `tools/validation/gates.py` once to shared storage and verify their checksums. Extract the archive in a fresh directory per job. Run `python gates.py` beside `bundle/` using the reference environment. This runs all bundled gates in order. On separate nodes use `python gates.py acceptance` and `python gates.py release` in separate directories. Keep the shared inputs read-only. Keep research results and credentials out of the transfer.

To compare full gates, keep each extracted `bundle/`, `forge/`, `gates/` and the top-level JSON reports together. For example, run `python3 tools/validation/compare_ci.py "$local_run/release.status.json" "$cluster_run/release.status.json"`. This checks both fresh executions against their original reports, including non-pytest checks and permitted skips.

For pytest groups, `isolate: workspace` keeps source imports and project settings while running discovery and tests in a private step directory. This keeps logs and temporary files out of the verified archive. Any change to the extracted source still invalidates the gate.

#### Compare the independent validation project

Use the Forge controller to prepare the catalog. Put the product environment first on `PATH` when running the project, keeping the controller executable available. The product needs its runtime dependencies, a local `redis-server` and a headless plotting backend. Keep pytest in a separate reference environment. The `check` plan includes a rendered Bridson scan. Both full plans also check the Grid lattice, seeded Random points, worker throughput and checkpoint recovery. The release comparison additionally verifies a non-editable installation.

From the Forge checkout, use the catalog and fetched project from the previous example. Set `HEP` to the reviewed HEP checkout, `REFERENCE` to a Python environment with the original test dependencies, and `SOURCE` and `WHEEL` to product-only virtual environments containing an editable installation from clean source and a built wheel. Each command needs a new output directory.

```bash
policy=tools/validation/hep/reference.yaml
python3 tools/validation/reference.py "$policy" "$HEP" "$work/hep-validation" "$work/original" --python "$REFERENCE/bin/python"
python3 tools/validation/verify.py "$policy" "$work/catalog" "$SOURCE" "$WHEEL" "$work/independent"
```

Omit `--python` for a static review. Use `--workflow smoke` to replay the shared CI profile. The independent plans verify the imported package contents, check numerical results and compare the recovered samples with an uninterrupted run. Point `TMPDIR` at node-local scratch space when available. Keep the declared evidence on shared storage.

The manual `Verify the HEP validation project` workflow builds the product, replays both original GitHub test selections, exercises the installed CLI and compares independently verified source and wheel outputs. It has read-only repository access. Review the workflow files, product commit, behavioral pairs and both plan digests before updating the policy. The reference report lists tests that still rely on the original gate. Keep that gate enabled until equivalence is approved.

The workflow checks archive ownership in both environments. Reproduce it with `"$WHEEL/bin/python" -I tools/validation/hep/live_read.py`. After each batch the writer waits for a second process to try reading the active file. Only `ArchiveBusyError` passes this check. After the writer closes, the reader must recover the exact UUID set and every original record, including variable-length text. Use `Jarvis monitor SCAN --json` for progress during a scan.

To preview an existing checker, use `jforge project create trial --from "$CARD" --dry-run` outside the source repository. Repeat with `--digest "$REVIEWED_DIGEST"` in place of `--dry-run`. Imported checker records still need their original checkout. Inside the resulting project, `jforge history --legacy ID` looks up original evidence. These independent checks can run alongside the existing development gate.

## Development

```bash
python3 -m pip install -e '.[dev]'
python3 -m pytest
jforge test accept tests/checker.yaml --profile acceptance
```

The opt-in Spack integration tests require an explicitly disposable native store. Local mocked-backend and CMake tests do not install a compiler or contact remote nodes. The UI and per-test reports are separate components described below.

## Per-test reports

The dashboard serves the synchronized Playlists interface and test-report API v1. It requires the new capability contract; no adapter for older dashboard services is provided. Existing execution-step fields retain their meaning and are counted separately from actual pytest items and final-only command checks.

```sh
jforge test discover tests/checker.yaml --profile acceptance --json
jforge test metadata validate tests/metadata/index.yaml --json
jforge test metadata validate tests/metadata/index.yaml --strict --inventory /path/to/inventory.json --json
jforge test metadata scaffold . --output /path/to/new-drafts --json
jforge test report RUN_ID --case INSTANCE_ID --format html
jforge test report RUN_ID --case INSTANCE_ID --rebuild --format json
```

Discovery imports tests only when explicitly requested. Static plan, catalog and metadata-format validation do not collect pytest items. Cached discoveries track selected inputs, metadata, interpreter and installed-distribution identities; incomplete environment observations remain unknown. Reads never rerun collection. Runs use their actual selected inventory. Metadata documents are frozen at run preparation and included in group inputs and reuse identity. Missing metadata is reported explicitly; drafts are never automatically marked reviewed.

Pytest captures exact final per-case call output, phase failures, current-item progress, parameter values, and original reuse references. Fixture setup/teardown captures are marked as shared step evidence. The optional `jforge_evidence` pytest fixture registers a step-owned file or directory bundle with a case and optional criterion/expected-evidence ID. `jforge_observe` records an explicitly instrumented automated criterion; it cannot complete manual review. Existing unregistered outputs remain step artifacts.

Reports and events live under each run step's `test-report-v1/`. A renderer failure leaves the raw outcome unchanged; rebuild preserves the previous presentation revision and execution reuse. Progress reads a persisted snapshot; lost indexes can be rebuilt, and event pagination resumes by byte cursor rather than reloading the complete history. HTTP views are authenticated, script-free reports can be embedded by the same-origin app, and registered relative resources remain restricted to their report capability. Downloading HTML does not bundle linked evidence. CLI and Web read the same persisted facts.

The versioned contract is in `src/jarvis_forge/schemas/test-report.schema.json` and `test-report.openapi.json`; canonical fixtures are in `tests/fixtures/test_reports/v1/`. CTest/CI examples demonstrate data representation, not implemented execution adapters. An automatic retry engine and complete JarvisPLOT metadata authoring are not included.
