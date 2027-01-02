# Releasing

Releases are driven by the **Auto Release** workflow
(`.github/workflows/auto-release.yml`).

## Trigger

The workflow fires on any of:

- A push to `main` that bumps `pyproject.toml` `project.version`.
- A push of a `vX.Y.Z` or `X.Y.Z` tag.
- A manual `gh workflow run auto-release.yml` dispatch.

The `detect-bump` job short-circuits if there's no version change on a
branch push, or if a GitHub Release already exists for the version, so
re-triggering is safe.

## One-time prerequisites

These need to exist on the repo *before* the first real release runs:

- **PyPI trusted publisher** registered on the running-process PyPI
  project. Set it to:
  - Owner: `zackees`
  - Repository: `running-process`
  - Workflow: `auto-release.yml`
  - Environment: `pypi`
- **GitHub environment `pypi`** with `id-token: write` allowed. The
  workflow's `publish` and `resume-pypi` jobs opt into it via
  `environment: pypi`.
- **Repo secret `CARGO_REGISTRY_TOKEN`** containing a crates.io API
  token authorized to publish all six Rust packages, in their release order:
  `running-process-protocol`, `running-process-platform-internal`,
  `running-process-probe`, `running-process`,
  `running-process-probe-daemon`, and `running-process-py`. Without it the
  `publish-crates` job hard-fails before doing anything destructive.

## Cutting a release

1. Bump the version in **every** manifest. The root package manifest must pin
   `running-process-probe`, `running-process-platform-internal`, and
   `running-process-protocol` at the release version. `ci/version_check.py`
   enforces these stay in lockstep — running it locally is the fastest
   sanity check:
   ```
   uv run --module ci.version_check
   ```
   The current list (keep this in sync with `SOURCES` in that file):
   - Root `running-process` package manifest pin on
     `running-process-platform-internal`
   - Root `running-process` package manifest pin on
     `running-process-protocol`
   - `running-process-platform-internal` optional exact pin on
     `running-process-protocol` (independent broker wire)
   - `pyproject.toml` — `project.version`
   - `Cargo.toml` — `workspace.package.version`
   - `src/running_process/__init__.py` — `__version__` literal
   - `crates/running-process-py/Cargo.toml` internal path-dep version pin
     (`{ path = "../running-process", version = "X.Y.Z" }`)
   - `crates/running-process/Cargo.toml` pin on `running-process-probe`
   - `crates/running-process-probe-daemon/Cargo.toml` pins on
     `running-process` and `running-process-probe`
   - `crates/running-process-probe/Cargo.toml` pin on
     `running-process-platform-internal` (#974)

   Every path dependency of a *published* crate needs a version, including
   optional ones behind a feature. Missing one is not caught until
   `cargo publish` refuses the package.
   - `Cargo.lock` (regenerate via `soldr cargo check --workspace`)
   - `uv.lock` (regenerate via `uv lock`)
2. Open a PR with just the bump. Once it merges to `main`, the
   workflow detects the version change and fires.
3. Watch the workflow run. The job graph is:
   ```
   detect-bump -> preflight -> { lint, native tests, sidecars, wheels x6, binaries, signing }
     mode full:    publish-release -> publish      --+
     mode resume:  resume-release  -> resume-pypi  --+-> publish-crates -> mark-latest
   ```

## Publishing order

`ci/release_publish.py` holds the logic; the workflow calls one subcommand per
step.

1. **GitHub Release.** The files go to a draft. Once all of them are there and
   match `SHA256SUMS`, the release becomes public, but not "latest".
2. **PyPI.** The job downloads the release, checks every file with
   `sha256sum --check`, and uploads those wheels and that sdist.
3. **crates.io.** It runs only if a PyPI job succeeded. The ConPTY hashes come
   from the release's own `conpty-sidecar.sha256.toml`.
4. **Latest.** `install.sh` and `install.ps1` follow the latest release, so it
   moves last, and never back to an older version.

A published release is never changed. Nothing is built twice for one version,
so a retry cannot mix files from two builds.

## Recovery

If a job fails after the builds, use **Re-run failed jobs** first: it keeps the
built files. If that run cannot be repeated, dispatch the workflow again.
`preflight` looks at GitHub, PyPI and crates.io and picks the mode:

| State of the version | New run |
| --- | --- |
| Nothing published, or only a draft release | `full`: builds again and replaces the draft's files |
| GitHub Release public, PyPI empty or partial | `resume`: builds nothing; PyPI gets the missing files of the release |
| PyPI complete, crates.io partial | `resume`: PyPI gets nothing, the missing crates are published |
| Everything published, "latest" still older | `resume`: only "latest" moves |
| Everything published | Stops: already published |
| PyPI has a file with other bytes than the release | Stops: release the next version |
| PyPI or crates.io has the version, but there is no GitHub Release | Stops: release the next version |
| `dry_run: true` | Builds and signs everything, publishes nothing |

The second to last row is the state of 4.10.21 to 4.10.23. A rebuild has other
bytes, and its ConPTY sidecars would not match the hashes inside the crates
that are already public.

## Soldr release build architecture

Standalone binaries are cross-compiled by the `build-binaries` matrix on one
`ubuntu-24.04` runner family. The workflow installs the pinned
`SOLDR_VERSION` and invokes only Soldr's supported surface:

```
soldr build --release --target <triple>
```

The matrix covers Linux GNU and musl, macOS, and Windows targets. Each output
is checked for the expected machine type before it can be published; this is
the executable-format proof for artifacts that cannot run on the Linux build
host. `ci/cross_compiler_guard.py` enforces this boundary and rejects direct
Zig, cargo-zigbuild, cargo-xwin, and equivalent competing cross-compiler
paths.

Release wheels deliberately remain on their native platform runner families.
Soldr does not currently expose a wheel/maturin cross-build surface, and
reintroducing a forbidden cross-compiler merely to collapse those runners
would weaken the repository contract. Linux wheels use the manylinux2014
containers; macOS and Windows wheels use their native hosts. A future wheel
consolidation belongs in Soldr first, then can be adopted here through a
separate reviewed migration.

Manual dispatch with `dry_run: true` executes the full artifact matrix but
skips every publish step. Use it for release-workflow changes; a dry run is a
build validation, not a simulated upload.

## What gets published

- **PyPI**: `running-process` wheels for linux x86/arm, macOS x86/arm,
  Windows x86/arm, plus the sdist (built on the linux-x86 runner).
  Published via `pypa/gh-action-pypi-publish@release/v1` with
  `skip-existing: true` (OIDC, no static token).
- **crates.io**, in dep order (probe crates added per #651):
  1. `running-process-protocol` — generated broker and daemon protobuf types;
     it must exist before the platform's optional independent-spawn dependency
     and the root's optional client dependency can resolve.
  2. `running-process-platform-internal` — the published native implementation
     detail. The probe asks it which images are loaded (#974), so it must
     exist before the probe can resolve.
  3. `running-process-probe` — the probe protocol types and the
     all-thread snapshot. `running-process`'s `probe` feature depends on
     it, so it has to exist on the index before `running-process`.
  4. `running-process` (depends on the previous packages)
  5. `running-process-probe-daemon` — `rpprobed` and `rpprobe`. Depends
     on both of the above.
  6. `running-process-py` (depends on `running-process`)

  This order is a dependency constraint, not a preference: publishing out
  of it fails to resolve rather than merely being untidy. The one list is
  `PUBLISH_ORDER` in `ci/release_publish.py`.
  `cargo publish` already blocks on the sparse-index appearance before
  returning — the index is what the next `cargo publish` reads to
  resolve internal path-deps — so the loop trusts cargo's own wait and
  does **not** add a second poll against the JSON API at
  `/api/v1/crates/$name/$version` (that endpoint propagates separately
  and can lag the index by minutes).
- **GitHub Release**: wheels, sdist, standalone `runpm` and
  `running-process-daemon` archives (`.tar.gz` for unix, `.zip` for
  Windows), `install.sh`, `install.ps1`, and `SHA256SUMS`.

## Async platform implementation crate

`running-process-platform-internal` is a published implementation-detail
crate. Release automation publishes it immediately before `running-process`,
because the optional `async-process` feature resolves it from the registry.
Keep its version aligned with the workspace and do not document it as a
consumer-facing API surface.

`running-process-protocol` is also a published implementation-detail crate.
It owns the broker protobuf source and code generation at
`crates/running-process-protocol/proto/`. Release automation publishes it
before `running-process`, because the optional `client` feature resolves it
from the registry. Consumers use the client-gated `running-process` re-exports
instead of depending on it directly.

## Reproducible builds

Set `RUNNING_PROCESS_REPRODUCIBLE=1` to normalize timestamps, absolute
build paths, and incremental-compilation noise so two builds of the
same commit are byte-identical. The seam, the build-twice/compare-SHA256
verification recipe, and the Linux CI spot-check are documented in
[reproducible-builds.md](reproducible-builds.md).

## Failure modes & recovery

**Protocol ownership note.** The recovery-table language below that assigns
protobuf types to `running-process` is historical and superseded by #1144.
Current broker and daemon protobuf schemas and code generation live in
`running-process-protocol` at `crates/running-process-protocol/proto/`.

| Symptom | What it means | Fix |
| --- | --- | --- |
| `Trusted publishing exchange failure ... invalid-publisher` | PyPI doesn't have a trusted publisher row matching `repo:zackees/running-process:environment:pypi` + `workflow:auto-release.yml`. | Add/correct the row in PyPI project settings. Re-run the workflow. |
| `ERROR: CARGO_REGISTRY_TOKEN secret is not set` | Repo secret missing. | Add the secret with publish scope on all six Rust packages in the documented dependency order, then re-run. |
| `ci.version_check` ERROR | One manifest didn't get bumped. | Run `uv run --module ci.version_check` locally; fix the file it names; ensure `Cargo.lock` + `uv.lock` regenerated. |
| Partial crates.io publish (some crates uploaded, later ones not) | Almost always a transient cargo / network issue; the workflow is idempotent. | Re-run the failed jobs, or dispatch again. `publish-crates` skips crates that are already on crates.io. |
| `running-process` was published with a wire-format regression | The 3.2.x→3.3.0 wire change taught us this can happen (proto types now live inside `running-process` itself post-#165). | `cargo yank --version X.Y.Z -p running-process` to block new resolutions. Yank doesn't delete; existing lockfiles keep working. Then bump and publish a corrected version. |

## Per-platform fallback workflows

The `linux-x86-build.yml`, `windows-x86-build.yml`, and corresponding arm and
macOS files are manual wheel-collection entry points used by
`ci/publish.py`'s fallback path. They do not run on every push, build
standalone release binaries, or gate `auto-release.yml`. Keep their filenames
and artifact names stable: the fallback publisher maps one to the other.
