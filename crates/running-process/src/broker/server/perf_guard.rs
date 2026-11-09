//! Hello latency budget enforcement for the v1 broker.

use std::time::Duration;

/// Minimum sample count for the CI Hello perf guard.
pub const HELLO_PERF_SAMPLE_COUNT: usize = 10_000;

/// Environment variable that enables the real local-socket Hello perf gate.
pub const HELLO_PERF_GUARD_ENV: &str = "RUNNING_PROCESS_BROKER_HELLO_PERF_GUARD";

/// Frozen Hello P50 latency budget.
pub const HELLO_P50_BUDGET: Duration = Duration::from_micros(200);

/// Frozen Hello P99 latency budget.
pub const HELLO_P99_BUDGET: Duration = Duration::from_millis(1);

/// Percentile summary for one Hello latency run.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct HelloLatencySummary {
    /// Number of samples summarized.
    pub sample_count: usize,
    /// P50 latency.
    pub p50: Duration,
    /// P99 latency.
    pub p99: Duration,
}

/// Errors returned when a perf run violates the v1 budget.
#[derive(Clone, Copy, Debug, PartialEq, Eq, thiserror::Error)]
pub enum PerfGuardError {
    /// No samples were supplied.
    #[error("hello perf guard received no samples")]
    EmptySamples,
    /// The sample set is too small for CI gating.
    #[error("hello perf guard needs at least {required} samples, got {actual}")]
    TooFewSamples {
        /// Required sample count.
        required: usize,
        /// Actual sample count.
        actual: usize,
    },
    /// P50 exceeded the frozen budget.
    #[error("hello P50 budget exceeded: actual {actual:?}, budget {budget:?}")]
    P50Exceeded {
        /// Actual percentile.
        actual: Duration,
        /// Frozen budget.
        budget: Duration,
    },
    /// P99 exceeded the frozen budget.
    #[error("hello P99 budget exceeded: actual {actual:?}, budget {budget:?}")]
    P99Exceeded {
        /// Actual percentile.
        actual: Duration,
        /// Frozen budget.
        budget: Duration,
    },
}

/// Summarize one non-empty latency sample set.
pub fn summarize_hello_latencies(
    samples: &[Duration],
) -> Result<HelloLatencySummary, PerfGuardError> {
    if samples.is_empty() {
        return Err(PerfGuardError::EmptySamples);
    }

    let mut sorted = samples.to_vec();
    sorted.sort_unstable();
    Ok(HelloLatencySummary {
        sample_count: sorted.len(),
        p50: percentile_nearest_rank(&sorted, 50),
        p99: percentile_nearest_rank(&sorted, 99),
    })
}

/// Enforce the frozen v1 Hello latency budget.
pub fn enforce_hello_latency_budget(
    samples: &[Duration],
) -> Result<HelloLatencySummary, PerfGuardError> {
    let summary = summarize_hello_latencies(samples)?;
    if summary.sample_count < HELLO_PERF_SAMPLE_COUNT {
        return Err(PerfGuardError::TooFewSamples {
            required: HELLO_PERF_SAMPLE_COUNT,
            actual: summary.sample_count,
        });
    }
    if summary.p50 > HELLO_P50_BUDGET {
        return Err(PerfGuardError::P50Exceeded {
            actual: summary.p50,
            budget: HELLO_P50_BUDGET,
        });
    }
    if summary.p99 > HELLO_P99_BUDGET {
        return Err(PerfGuardError::P99Exceeded {
            actual: summary.p99,
            budget: HELLO_P99_BUDGET,
        });
    }
    Ok(summary)
}

/// Host load per CPU above which the Hello perf budget is not evaluated.
///
/// A 1-minute load average above the number of available CPUs means runnable
/// work is queueing for a core, so a latency miss measures the host rather
/// than the tree (#1324). The budgets themselves stay frozen.
pub const HELLO_PERF_MAX_LOAD_PER_CPU: f64 = 1.0;

/// Host load observed before a Hello perf run.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct HostLoad {
    /// 1-minute load average.
    pub load1: f64,
    /// CPUs available to this process.
    pub cpus: usize,
}

impl HostLoad {
    /// Whether the host is too busy for the budget to mean anything.
    pub fn is_oversubscribed(&self) -> bool {
        let cpus = self.cpus.max(1) as f64;
        self.load1 / cpus > HELLO_PERF_MAX_LOAD_PER_CPU
    }
}

/// Outcome of a Hello perf run that accounts for host load.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum HelloPerfVerdict {
    /// The run met the frozen budget.
    WithinBudget(HelloLatencySummary),
    /// The run missed the budget on an oversubscribed host; the budget was
    /// not evaluated and the miss must be reported, not hidden.
    HostTooBusy {
        /// Summary of the measured run.
        summary: HelloLatencySummary,
        /// Load observed before measuring.
        load: HostLoad,
        /// The budget violation that was not enforced.
        miss: PerfGuardError,
    },
}

/// Enforce the frozen budget unless the host was oversubscribed when the run
/// started. A quiet host, or an unknown load, is always held to the budget.
pub fn evaluate_hello_perf_run(
    samples: &[Duration],
    load: Option<HostLoad>,
) -> Result<HelloPerfVerdict, PerfGuardError> {
    match enforce_hello_latency_budget(samples) {
        Ok(summary) => Ok(HelloPerfVerdict::WithinBudget(summary)),
        Err(miss @ (PerfGuardError::P50Exceeded { .. } | PerfGuardError::P99Exceeded { .. })) => {
            match load {
                Some(load) if load.is_oversubscribed() => Ok(HelloPerfVerdict::HostTooBusy {
                    summary: summarize_hello_latencies(samples)?,
                    load,
                    miss,
                }),
                _ => Err(miss),
            }
        }
        Err(err) => Err(err),
    }
}

fn percentile_nearest_rank(sorted: &[Duration], percentile: usize) -> Duration {
    debug_assert!(!sorted.is_empty());
    debug_assert!((1..=100).contains(&percentile));

    let rank = sorted.len() * percentile;
    let index = rank.div_ceil(100).saturating_sub(1);
    sorted[index.min(sorted.len() - 1)]
}
