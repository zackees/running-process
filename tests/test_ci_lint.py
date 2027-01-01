from __future__ import annotations

from ci import lint as ci_lint


def test_main_runs_lint_commands_through_running_process_cli(monkeypatch) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(
        ci_lint,
        "repo_python",
        lambda: ci_lint.ROOT / ".venv" / "Scripts" / "python.exe",
    )
    monkeypatch.setattr(ci_lint, "load_env_helpers", lambda: (lambda: None, lambda: {}))
    monkeypatch.setattr(
        ci_lint,
        "run",
        lambda cmd: commands.append(list(cmd)) or 0,
    )

    result = ci_lint.main([])

    python = str(ci_lint.ROOT / ".venv" / "Scripts" / "python.exe")
    timeout = str(ci_lint.DEFAULT_COMMAND_TIMEOUT_SECONDS)
    assert result == 0
    assert commands == [
        ["soldr", "lint", "--check", "--cross-dylint"],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.protocol_bindings",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.version_check",
        ],
        # #1189 added an ABI guard here and did not extend this list, so this
        # test has been red since. Restored as `ci.wheel_abi_guard`: it keeps
        # every published wheel ABI3 so one wheel per platform covers 3.10+.
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.wheel_abi_guard",
        ],
        # #1216: no workflow cache step may save from a pull_request run.
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.cache_save_guard",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.spawn_path_guard",
        ],
        # soldr#1176 added this guard between the spawn-path guard and the
        # platform boundary: it resolves every name `.config/nextest.toml`
        # mentions against the test targets that exist, so a filter orphaned
        # by a rename fails lint instead of silently matching nothing.
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.nextest_filter_guard",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.platform_boundary",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.async_compliance_guard",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.minimal_async_platform_graph",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.kernel_substrate_contract",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.backend_identity_contract",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.frame_v1_codec_contract",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.daemon_registration_contract",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.daemon_registration_v2_contract",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.parity_manifest",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.api_snapshot",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.sync_test_audit",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.docker_manifest_guard",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.jemalloc_guard",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.cross_compiler_guard",
        ],
        [
            python,
            "-m",
            "running_process.cli",
            "--timeout",
            timeout,
            "--",
            python,
            "-m",
            "ci.lint_python.keyboard_interrupt_checker",
            # Scoped to `src`: the rule is about library code, where an
            # interrupt on a worker thread has to reach the main thread to be
            # seen at all.
            "src",
            "--exclude",
            ".venv",
            "venv",
            "dist",
            ".build",
        ],
    ]


def test_merge_queue_runs_cancel_superseded_first_and_ends_with_janitor() -> None:
    """GEN-022 (forge-ci/ci.yml#405/#409): the queue's housekeeping shape."""
    main = (ci_lint.ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "  merge_group:\n    types: [checks_requested]\n" in main
    jobs = main.split("\n\n")
    cancel = next(j for j in jobs if "\n  cancel-superseded:\n" in j)
    assert "github.event_name == 'merge_group'" in cancel
    assert "\n    needs:" not in cancel
    assert "actions: write" in cancel
    assert "run: python3 -m ci.cancel_superseded" in cancel
    janitor = next(j for j in jobs if "\n  queue-cache-janitor:\n" in j)
    assert "fromJSON(needs.ci-mode.outputs.plan).queue" in janitor
    assert "group: cache-janitor\n      cancel-in-progress: false" in janitor
    assert "run: python3 -m ci_lint cache janitor --repo ." in janitor
    ids = {
        line.strip().rstrip(":")
        for line in main.split("\njobs:\n", 1)[1].splitlines()
        if line.startswith("  ") and not line.startswith("   ") and line.endswith(":")
    }
    needs = janitor.split("needs: [", 1)[1].split("]", 1)[0].split(", ")
    assert set(needs) == ids - {"queue-cache-janitor"}
    # Nothing else may wait on cancel-superseded.
    assert main.count("cancel-superseded") == janitor.count("cancel-superseded") + (
        cancel.count("cancel-superseded")
    )
