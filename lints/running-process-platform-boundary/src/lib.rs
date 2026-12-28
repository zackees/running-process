#![feature(rustc_private)]
#![feature(default_field_values)]

extern crate rustc_ast;
extern crate rustc_errors;
extern crate rustc_span;

use std::collections::{HashMap, HashSet};
use std::fs::OpenOptions;
use std::io::Write as _;
use std::marker::PhantomData;
use std::sync::LazyLock;

use rustc_ast::token::TokenKind;
use rustc_ast::tokenstream::TokenTree;
use rustc_ast::visit::{self, Visitor};
use rustc_ast::{
    Attribute, Crate, Expr, ExprKind, Item, ItemKind, MetaItem, MetaItemInner, MetaItemKind, Path,
    UseTree, UseTreeKind,
};
use rustc_errors::DiagDecorator;
use rustc_lint::{EarlyContext, EarlyLintPass, LintContext};
use rustc_session::Session;
use rustc_span::{FileName, RemapPathScopeComponents, Span};

dylint_linting::declare_pre_expansion_lint! {
    /// ### What it does
    ///
    /// Enforces the running-process#965 source boundary: host-platform selection and
    /// native OS APIs may only appear inside the `running-process-platform-internal` leaf
    /// crate. Every other production source denies host cfg/cfg_attr/cfg!,
    /// native imports, and direct concrete-module references.
    ///
    /// The lint runs **pre-expansion**, so inactive host branches (Windows
    /// code compiled on Linux CI, and vice versa) are inspected too. The
    /// pre-expansion driver delivers the crate root through `check_crate`
    /// and every nested module file through the `check_attribute` /
    /// `check_item` / `check_expr` hooks; paths are scanned per item subtree
    /// because the early walker has no path delegation.
    ///
    /// ### Why is this bad?
    ///
    /// Host mechanics are selected throughout the workspace instead of at one
    /// boundary. One selector in `crates/running-process-platform-internal/src/lib.rs` plus
    /// five neutral facades keeps that decision in one place.
    ///
    /// ### Known problems
    ///
    /// The workspace still contains pre-migration host code; those exact
    /// occurrences are temporarily accepted by `src/baseline.txt` (ratcheting:
    /// new occurrences fail even in grandfathered files; entries are deleted
    /// in the PR that migrates their code; the all-source companion checker
    /// rejects stale entries without mistaking a host-local module graph for
    /// the cross-host union).
    ///
    /// ### Example
    ///
    /// ```rust,ignore
    /// #[cfg(windows)]
    /// use std::os::windows::process::CommandExt;
    /// ```
    ///
    /// Use instead: move the native code behind a neutral
    /// `crate::platform::…` facade in running-process-platform-internal.
    pub ENFORCE_PLATFORM_BOUNDARY,
    Deny,
    "confine host-platform selection and native APIs to running-process-platform-internal"
}

/// Host predicate names that select the host platform. These are forbidden
/// outside running-process-platform-internal even when spelled inside `any`/`all`/`not`.
const FORBIDDEN_KEYS: &[&str] = &[
    "windows",
    "unix",
    "target_os",
    "target_family",
    "target_arch",
    "target_env",
    "target_abi",
    "target_vendor",
    "target_endian",
    "target_pointer_width",
];

/// Native API roots forbidden outside running-process-platform-internal.
const NATIVE_ROOTS: &[&str] = &["libc", "windows_sys"];

/// Concrete platform module names — private to running-process-platform-internal.
const CONCRETE_MODULES: &[&str] = &["platform_win", "platform_linux", "platform_macos"];

/// Crates registered as specialized artifacts under #974.
///
/// Keep in step with `ARTIFACT_ZONES` in `ci/platform_boundary.py`, which owns
/// what each of these may actually reference. A path here only says "this is
/// not ordinary production code"; it does not say "anything goes", and the
/// contract on the Python side is what makes that true.
const SPECIALIZED_ARTIFACT_PREFIXES: &[&str] = &[
    "crates/running-process-win-gnu-bridge/",
    "crates/running-process-probe-interposer-linux/",
    "crates/running-process-probe-interposer-macos/",
    "crates/running-process-probe-interposer-windows/",
    "crates/test-watchdog/",
    "crates/running-process-probe/src/crash/",
    "crates/running-process-probe/src/snapshot/mod.rs",
    "crates/running-process-probe/src/snapshot/linux.rs",
    "crates/running-process-probe/src/snapshot/macos.rs",
    "crates/running-process-probe/src/snapshot/windows.rs",
    "crates/running-process-probe/src/inject_unix.rs",
    "crates/running-process-probe/src/inject_windows.rs",
    "crates/running-process-probe/src/lib.rs",
];

/// The transitional exact-occurrence baseline. Format per row:
/// `path<TAB>kind<TAB>normalized<TAB>ordinal`.
const BASELINE_TEXT: &str = include_str!("baseline.txt");

/// Environment variable naming a dump DIRECTORY: when set, every
/// baseline-scope occurrence is appended to `<dir>/<pid>.dump` (one file per
/// compiler invocation — concurrent crates must not share a file handle).
/// Bootstrap-only — regenerate `baseline.txt` from the concatenated dump
/// after a migration.
const DUMP_ENV: &str = "RUNNING_PROCESS_PLATFORM_BOUNDARY_DUMP_DIR";

#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    AttrCfg,
    CfgMacro,
    NativeImport,
    ModuleRef,
}

impl Kind {
    fn as_str(self) -> &'static str {
        match self {
            Kind::AttrCfg => "attr_cfg",
            Kind::CfgMacro => "cfg_macro",
            Kind::NativeImport => "native_import",
            Kind::ModuleRef => "module_ref",
        }
    }
}

/// A compiled file's position relative to the platform boundary.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Scope {
    /// The one cfg_select! host selector in the platform crate root.
    Selector,
    /// A concrete host tree (platform_win/platform_linux/platform_macos):
    /// host cfg and native APIs live here.
    Concrete,
    /// A registered specialized artifact (#974): a component whose host
    /// selection is its purpose rather than an accident, so it keeps it.
    ///
    /// This lint stops at "not ordinary production code". What the artifact
    /// is then allowed to reference is the contract in
    /// `ci/platform_boundary.py`'s `ARTIFACT_ZONES`, which checks host keys,
    /// host values and native crates per artifact. Splitting it that way keeps
    /// the per-artifact contract in one place instead of two that can
    /// disagree; what must stay in step is only the list of paths, which
    /// `zone_manifest_alignment_violations` and this arm both derive from the
    /// same crate names.
    SpecializedArtifact,
    /// Neutral facade files inside running-process-platform-internal: no host cfg, no native
    /// imports, no concrete names; `platform_imp` is the only bridge.
    Facade,
    /// The lint's own fixtures: full checks, no baseline.
    Ui,
    /// Ordinary production source: full checks, exact-occurrence baseline.
    Production,
    /// Tests, benches, vendored trees, and anything outside the repo.
    OutOfScope,
}

/// (path, kind, normalized) — one baseline identity. `count` is the number
/// of grandfathered occurrences (contiguous ordinals 0..count).
type Key = (String, String, String);

struct Baseline {
    counts: HashMap<Key, u32>,
}

impl Baseline {
    fn parse(text: &str) -> Self {
        let mut counts: HashMap<Key, u32> = HashMap::new();
        for line in text.lines() {
            let line = line.trim();
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            let fields: Vec<&str> = line.split('\t').collect();
            if fields.len() != 4 {
                continue;
            }
            let key = (
                fields[0].to_string(),
                fields[1].to_string(),
                fields[2].to_string(),
            );
            *counts.entry(key).or_insert(0) += 1;
        }
        Baseline { counts }
    }
}

static BASELINE: LazyLock<Baseline> = LazyLock::new(|| Baseline::parse(BASELINE_TEXT));

fn baseline_count(key: &Key) -> u32 {
    BASELINE.counts.get(key).copied().unwrap_or(0)
}

fn classify(path: &str) -> Scope {
    // Fixtures are compiled with paths relative to the lint crate (ui/…)
    // or through the repo root (lints/running-process-platform-boundary/ui/…).
    if path.starts_with("ui/") || path.starts_with("lints/running-process-platform-boundary/ui/") {
        return Scope::Ui;
    }
    if path.starts_with("crates/running-process-platform-internal/src/platform_win")
        || path.starts_with("crates/running-process-platform-internal/src/platform_linux")
        || path.starts_with("crates/running-process-platform-internal/src/platform_macos")
    {
        return Scope::Concrete;
    }
    if SPECIALIZED_ARTIFACT_PREFIXES
        .iter()
        .any(|prefix| path.starts_with(prefix))
    {
        return Scope::SpecializedArtifact;
    }
    if path == "crates/running-process-platform-internal/src/lib.rs" {
        return Scope::Selector;
    }
    if path.starts_with("crates/running-process-platform-internal/src/") {
        return Scope::Facade;
    }
    if path.starts_with("crates/") {
        // Dev-only test helpers are a non-production target.
        if path.starts_with("crates/zccache-test-support/") {
            return Scope::OutOfScope;
        }
        if path.contains("/tests/") || path.ends_with("_tests.rs") || path.ends_with("/tests.rs") {
            return Scope::OutOfScope;
        }
        if path.contains("/benches/") {
            return Scope::OutOfScope;
        }
        return Scope::Production;
    }
    Scope::OutOfScope
}

/// Normalizes a source filename to its repo-relative form (`crates/…` or
/// `dylints/…`) with forward slashes, or `None` when the file is outside the
/// repo (registry deps, vendored trees).
fn repo_relative_path(filename: &str) -> Option<String> {
    let normalized = filename.replace('\\', "/");
    for marker in ["crates/", "lints/"] {
        if let Some(index) = normalized.rfind(marker) {
            return Some(normalized[index..].to_string());
        }
    }
    // UI fixtures are compiled with paths relative to the lint crate root.
    if normalized.starts_with("ui/") {
        return Some(normalized);
    }
    None
}

fn source_filename(sess: &Session, span: Span) -> Option<String> {
    match sess.source_map().span_to_filename(span) {
        FileName::Real(real) => Some(
            real.local_path()
                .map(|path| path.to_string_lossy().into_owned())
                .unwrap_or_else(|| {
                    real.path(RemapPathScopeComponents::DIAGNOSTICS)
                        .to_string_lossy()
                        .into_owned()
                }),
        ),
        name => Some(
            name.display(RemapPathScopeComponents::DIAGNOSTICS)
                .to_string(),
        ),
    }
}

fn message(kind: Kind, normalized: &str) -> String {
    match kind {
        Kind::AttrCfg | Kind::CfgMacro => format!(
            "host-platform cfg selection ({normalized}) is not allowed here; \
             host selection belongs in crates/running-process-platform-internal/src/lib.rs cfg_select!"
        ),
        Kind::NativeImport => format!(
            "native path ({normalized}) is not allowed here; move native code into a \
             concrete platform tree (platform_win, platform_linux, platform_macos)"
        ),
        Kind::ModuleRef => format!(
            "reference to concrete platform module ({normalized}) is not allowed here; \
             concrete modules stay private to running-process-platform-internal"
        ),
    }
}

/// Per-compiler-invocation counters. The pass struct itself is generated by
/// `declare_pre_expansion_lint!` as a stateless unit struct, so the ratchet
/// state lives in a process-global (each rustc invocation compiles one crate).
struct PassState {
    counts: HashMap<Key, u32>,
    files_seen: HashSet<String>,
    dump: Option<std::fs::File>,
}

impl Default for PassState {
    fn default() -> Self {
        let dump = std::env::var_os(DUMP_ENV).and_then(|dir| {
            std::fs::create_dir_all(&dir).ok()?;
            let path = std::path::PathBuf::from(dir).join(format!("{}.dump", std::process::id()));
            OpenOptions::new()
                .create(true)
                .append(true)
                .open(&path)
                .ok()
        });
        PassState {
            counts: HashMap::new(),
            files_seen: HashSet::new(),
            dump,
        }
    }
}

static PASS_STATE: LazyLock<std::sync::Mutex<PassState>> =
    LazyLock::new(|| std::sync::Mutex::new(PassState::default()));

/// Per-hook state borrowing the pass's counters. `'m` is the short mutable
/// borrow of the pass state; it never outlives the hook invocation.
struct State<'ecx, 'm> {
    ecx: &'ecx EarlyContext<'ecx>,
    counts: &'m mut HashMap<Key, u32>,
    files_seen: &'m mut HashSet<String>,
    dump: &'m mut Option<std::fs::File>,
}

/// Records one occurrence against the shared counters. Acceptable when out
/// of scope, in an allowed zone, or grandfathered by the baseline.
#[allow(clippy::too_many_arguments)]
fn record_with(
    ecx: &EarlyContext<'_>,
    counts: &mut HashMap<Key, u32>,
    files_seen: &mut HashSet<String>,
    dump: &mut Option<std::fs::File>,
    span: Span,
    kind: Kind,
    normalized: &str,
) {
    let Some(path) = source_filename(ecx.sess(), span).and_then(|name| repo_relative_path(&name))
    else {
        return;
    };
    let scope = classify(&path);
    match scope {
        Scope::OutOfScope
        | Scope::Concrete
        | Scope::Selector
        | Scope::SpecializedArtifact => return,
        Scope::Facade => {
            if kind == Kind::ModuleRef && normalized == "platform_imp" {
                return;
            }
            emit_lint(ecx, span, kind, normalized);
            return;
        }
        Scope::Ui => {
            emit_lint(ecx, span, kind, normalized);
            return;
        }
        Scope::Production => {}
    }
    // Production scope: exact-occurrence ratchet.
    files_seen.insert(path.clone());
    let key = (path, kind.as_str().to_string(), normalized.to_string());
    let ordinal = counts.get(&key).copied().unwrap_or(0);
    counts.insert(key.clone(), ordinal + 1);
    if let Some(dump) = dump.as_mut() {
        // Bootstrap mode: record instead of judging; the dump is sorted
        // and deduplicated into baseline.txt by its consumer.
        let _ = writeln!(dump, "{}\t{}\t{}\t{}", key.0, key.1, key.2, ordinal);
        return;
    }
    if ordinal >= baseline_count(&key) {
        emit_lint(ecx, span, kind, normalized);
    }
}

fn emit_lint(ecx: &EarlyContext<'_>, span: Span, kind: Kind, normalized: &str) {
    // Keep the substring "ui" out of these messages: compiletest
    // normalizes fixture paths and rewrites "ui" to `$DIR` mid-word.
    let text = message(kind, normalized);
    ecx.opt_span_lint(
        ENFORCE_PLATFORM_BOUNDARY,
        Some(span),
        DiagDecorator(move |diag| {
            diag.primary_message(text);
        }),
    );
}

impl<'ecx, 'm> State<'ecx, 'm> {
    /// Records one occurrence. Returns `false` when the construct is
    /// acceptable (out of scope, allowed zone, or grandfathered).
    fn record(&mut self, span: Span, kind: Kind, normalized: &str) {
        record_with(
            self.ecx,
            self.counts,
            self.files_seen,
            self.dump,
            span,
            kind,
            normalized,
        )
    }

    fn check_attribute(&mut self, attr: &Attribute) {
        let Some(meta) = attr.meta() else {
            return;
        };
        self.touch(attr.span);
        self.check_meta(&meta);
    }

    /// Marks a Production-scope file as seen so fully-migrated files still
    /// trip the stale-baseline check.
    fn touch(&mut self, span: Span) {
        let Some(path) =
            source_filename(self.ecx.sess(), span).and_then(|name| repo_relative_path(&name))
        else {
            return;
        };
        if classify(&path) == Scope::Production {
            self.files_seen.insert(path);
        }
    }

    /// Walks a MetaItem tree and flags every leaf whose path selects the host
    /// platform. Host-independent leaves (`test`, `feature = "…"`,
    /// `debug_assertions`, …) are allowed everywhere.
    fn check_meta(&mut self, meta: &MetaItem) {
        let first = meta.path.segments.first();
        match &meta.kind {
            MetaItemKind::Word | MetaItemKind::NameValue(_) => {
                if let Some(segment) = first {
                    let name = segment.ident.name.as_str();
                    if FORBIDDEN_KEYS.contains(&name) {
                        self.record(meta.span, Kind::AttrCfg, name);
                    }
                }
            }
            MetaItemKind::List(items) => {
                for item in items {
                    if let MetaItemInner::MetaItem(nested) = item {
                        self.check_meta(nested);
                    }
                }
            }
        }
    }

    /// Flags `cfg!(…)` invocations whose tokens name a host predicate.
    /// Ident tokens are matched (not string literals), so
    /// `cfg!(feature = "windows")` stays legal.
    fn check_cfg_macro(&mut self, expr: &Expr) {
        let ExprKind::MacCall(mac) = &expr.kind else {
            return;
        };
        let Some(first) = mac.path.segments.first() else {
            return;
        };
        if first.ident.name.as_str() != "cfg" {
            return;
        }
        self.check_tokens(expr.span, &mac.args.tokens);
    }

    fn check_tokens(&mut self, span: Span, tokens: &rustc_ast::tokenstream::TokenStream) {
        for tree in tokens.iter() {
            match tree {
                TokenTree::Token(token, _) => {
                    if let TokenKind::Ident(name, _) = token.kind {
                        let name = name.as_str();
                        if FORBIDDEN_KEYS.contains(&name) {
                            self.record(span, Kind::CfgMacro, name);
                        }
                    }
                }
                TokenTree::Delimited(_, _, _, inner) => self.check_tokens(span, inner),
            }
        }
    }

    /// Flags native roots, `std::os::{windows,unix}`, and concrete module
    /// names anywhere a path appears in the pre-expansion source.
    fn check_path(&mut self, path: &Path) {
        let segments: Vec<&str> = path
            .segments
            .iter()
            .map(|segment| segment.ident.name.as_str())
            .collect();
        if segments.len() >= 3
            && segments[0] == "std"
            && segments[1] == "os"
            && (segments[2] == "windows" || segments[2] == "unix")
        {
            self.record(
                path.span,
                Kind::NativeImport,
                &format!("std::os::{}", segments[2]),
            );
            return;
        }
        if let Some(first) = segments.first() {
            if NATIVE_ROOTS.contains(first) {
                self.record(path.span, Kind::NativeImport, first);
                return;
            }
        }
        for segment in &segments {
            if CONCRETE_MODULES.contains(segment) {
                self.record(path.span, Kind::ModuleRef, segment);
                return;
            }
        }
        if segments.contains(&"platform_imp") {
            self.record(path.span, Kind::ModuleRef, "platform_imp");
        }
    }

    fn check_use_tree(&mut self, tree: &UseTree) {
        self.check_path(&tree.prefix);
        match &tree.kind {
            UseTreeKind::Simple(_) | UseTreeKind::Glob(_) => {}
            UseTreeKind::Nested { items, .. } => {
                for nested in items {
                    self.check_use_tree(&nested.inner);
                }
            }
        }
    }

    fn check_item(&mut self, item: &Item) {
        self.touch(item.span);
        if let ItemKind::ExternCrate(orig, ident) = &item.kind {
            for name in [
                orig.as_ref().map(|symbol| symbol.as_str()),
                Some(ident.name.as_str()),
            ] {
                if let Some(name) = name {
                    if NATIVE_ROOTS.contains(&name) {
                        self.record(item.span, Kind::NativeImport, name);
                    }
                }
            }
        }
        if let ItemKind::Use(tree) = &item.kind {
            self.check_use_tree(tree);
        }
        // Paths are not delegated by the walker, so scan this item's own
        // subtree here. Nested items are skipped: the walker delivers them
        // through check_item separately, so every path is visited once.
        let mut scanner = PathScanner {
            ecx: self.ecx,
            counts: &mut *self.counts,
            files_seen: &mut *self.files_seen,
            dump: &mut *self.dump,
            marker: PhantomData,
        };
        visit::walk_item(&mut scanner, item);
    }
}

/// Scans an item's subtree for paths without descending into nested items
/// (which arrive through their own `check_item` call).
struct PathScanner<'a, 'ast> {
    ecx: &'a EarlyContext<'a>,
    counts: &'a mut HashMap<Key, u32>,
    files_seen: &'a mut HashSet<String>,
    dump: &'a mut Option<std::fs::File>,
    marker: PhantomData<&'ast ()>,
}

impl<'a, 'ast> Visitor<'ast> for PathScanner<'a, 'ast> {
    fn visit_item(&mut self, _item: &'ast Item) {}

    fn visit_path(&mut self, path: &'ast Path) {
        State {
            ecx: self.ecx,
            counts: self.counts,
            files_seen: self.files_seen,
            dump: self.dump,
        }
        .check_path(path);
    }
}

/// Runs `f` with a `State` borrowing the per-compiler-invocation counters.
fn with_state<'ecx>(cx: &'ecx EarlyContext<'ecx>, f: impl FnOnce(&mut State<'ecx, '_>)) {
    let mut guard = PASS_STATE.lock().unwrap();
    let PassState {
        counts,
        files_seen,
        dump,
    } = &mut *guard;
    let mut state = State {
        ecx: cx,
        counts,
        files_seen,
        dump,
    };
    f(&mut state);
}

impl EarlyLintPass for EnforcePlatformBoundary {
    fn check_attribute(&mut self, cx: &EarlyContext<'_>, attr: &Attribute) {
        with_state(cx, |state| state.check_attribute(attr));
    }

    fn check_item(&mut self, cx: &EarlyContext<'_>, item: &Item) {
        with_state(cx, |state| state.check_item(item));
    }

    fn check_expr(&mut self, cx: &EarlyContext<'_>, expr: &Expr) {
        with_state(cx, |state| state.check_cfg_macro(expr));
    }

    fn check_crate_post(&mut self, _cx: &EarlyContext<'_>, _krate: &Crate) {
        // The independent all-source checker owns stale-row validation. A
        // compiler invocation sees only the modules selected for its current
        // host/features, so treating an unseen union row as stale here would
        // reject a legitimate Linux/macOS-only ledger entry on Windows.
    }
}

#[test]
fn ui() {
    // dylint_testing builds this library with a nested `cargo build` and then
    // loads it from `<target-dir>/debug/`. On Windows `soldr cargo` exports
    // CARGO_BUILD_TARGET (its MSVC-default policy), which the nested build
    // inherits and which moves the library to `<target-dir>/<triple>/debug/`,
    // so the fixture failed with "could not read ...dll". The lint library is
    // a host cdylib, so building it for the host is always correct.
    std::env::remove_var("CARGO_BUILD_TARGET");
    dylint_testing::ui_test(env!("CARGO_CRATE_NAME"), "ui");
}
