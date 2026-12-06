#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RunStatus {
    Running,
    Completed,
    Failed,
}

#[derive(Clone, Debug, PartialEq, Eq, Default)]
pub struct RunRetryState {
    pub retryable: Option<bool>,
    pub retry_exhausted: bool,
    pub attempt_number: Option<u32>,
    pub max_attempts: Option<u32>,
    pub backoff_seconds: Option<u32>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RunState {
    pub status: RunStatus,
    pub started_at_epoch_seconds: i64,
    pub completed_at_epoch_seconds: Option<i64>,
    pub records: u64,
    pub error_type: Option<String>,
    pub error_message: Option<String>,
    pub retry: RunRetryState,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RunLifecycleError {
    AlreadyTerminal,
    CompletionBeforeStart,
    MissingFailureMessage,
    InvalidRetryAttempt,
}

pub struct RunStateMachine;

impl RunStateMachine {
    #[must_use]
    pub fn start(started_at_epoch_seconds: i64) -> RunState {
        RunState {
            status: RunStatus::Running,
            started_at_epoch_seconds,
            completed_at_epoch_seconds: None,
            records: 0,
            error_type: None,
            error_message: None,
            retry: RunRetryState::default(),
        }
    }

    pub fn complete(
        current: &RunState,
        completed_at_epoch_seconds: i64,
        records: u64,
    ) -> Result<RunState, RunLifecycleError> {
        if current.status != RunStatus::Running {
            return Err(RunLifecycleError::AlreadyTerminal);
        }
        if completed_at_epoch_seconds < current.started_at_epoch_seconds {
            return Err(RunLifecycleError::CompletionBeforeStart);
        }
        Ok(RunState {
            status: RunStatus::Completed,
            started_at_epoch_seconds: current.started_at_epoch_seconds,
            completed_at_epoch_seconds: Some(completed_at_epoch_seconds),
            records,
            error_type: None,
            error_message: None,
            retry: RunRetryState::default(),
        })
    }

    pub fn fail(
        current: &RunState,
        completed_at_epoch_seconds: i64,
        error_type: Option<String>,
        error_message: String,
        retryable: Option<bool>,
        attempt_number: Option<u32>,
        max_attempts: Option<u32>,
        backoff_seconds: Option<u32>,
    ) -> Result<RunState, RunLifecycleError> {
        if current.status != RunStatus::Running {
            return Err(RunLifecycleError::AlreadyTerminal);
        }
        if completed_at_epoch_seconds < current.started_at_epoch_seconds {
            return Err(RunLifecycleError::CompletionBeforeStart);
        }
        if error_message.trim().is_empty() {
            return Err(RunLifecycleError::MissingFailureMessage);
        }
        if let (Some(attempt), Some(max)) = (attempt_number, max_attempts) {
            if attempt == 0 || max == 0 || attempt > max {
                return Err(RunLifecycleError::InvalidRetryAttempt);
            }
        }
        let retry_exhausted = matches!(retryable, Some(true))
            && matches!((attempt_number, max_attempts), (Some(attempt), Some(max)) if attempt >= max);
        Ok(RunState {
            status: RunStatus::Failed,
            started_at_epoch_seconds: current.started_at_epoch_seconds,
            completed_at_epoch_seconds: Some(completed_at_epoch_seconds),
            records: 0,
            error_type,
            error_message: Some(error_message),
            retry: RunRetryState {
                retryable,
                retry_exhausted,
                attempt_number,
                max_attempts,
                backoff_seconds,
            },
        })
    }
}
