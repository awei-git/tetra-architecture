#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RecommendationMode {
    Advisory,
    Paper,
    ManualExecution,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RecommendationStatus {
    Proposed,
    PendingReview,
    Approved,
    Rejected,
    PaperOpen,
    PaperClosed,
    Archived,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Recommendation {
    pub id: String,
    pub symbol: String,
    pub thesis: String,
    pub mode: RecommendationMode,
    pub status: RecommendationStatus,
    pub conviction: u8,
    pub track_only: bool,
}

impl Recommendation {
    #[must_use]
    pub fn needs_review(&self) -> bool {
        matches!(
            self.status,
            RecommendationStatus::Proposed | RecommendationStatus::PendingReview
        )
    }
}
