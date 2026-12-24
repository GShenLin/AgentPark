//! Connection generations are owned by a tray, not by its asynchronous callbacks.
//! All transitions run under the TrayState mutex alongside the channel handles.
#[derive(Default)]
pub(super) struct ChannelOwnership {
    active: u64,
    candidate: Option<u64>,
    sequence: u64,
}

impl ChannelOwnership {
    pub(super) fn active(&self) -> u64 {
        self.active
    }

    pub(super) fn begin_handoff(&mut self) -> u64 {
        self.sequence += 1;
        self.candidate = Some(self.sequence);
        self.sequence
    }

    pub(super) fn is_candidate(&self, generation: u64) -> bool {
        self.candidate == Some(generation)
    }

    pub(super) fn promote(&mut self, generation: u64) -> bool {
        if !self.is_candidate(generation) {
            return false;
        }
        self.active = generation;
        self.candidate = None;
        true
    }

    pub(super) fn cancel_handoff(&mut self) {
        self.candidate = None;
    }

    pub(super) fn owns_events(&self, generation: u64) -> bool {
        self.active == generation && self.candidate.is_none()
    }
}

#[cfg(test)]
mod tests {
    use super::ChannelOwnership;

    #[test]
    fn old_auth_rejection_cannot_remove_pending_or_promoted_replacement() {
        let mut owner = ChannelOwnership::default();
        let old = owner.active();
        assert!(owner.owns_events(old));
        let next = owner.begin_handoff();
        assert!(!owner.owns_events(old));
        assert!(!owner.owns_events(next));
        assert!(owner.promote(next));
        assert!(!owner.owns_events(old));
        assert!(owner.owns_events(next));
    }

    #[test]
    fn superseded_candidate_cannot_promote_or_clear_newer_candidate() {
        let mut owner = ChannelOwnership::default();
        let first = owner.begin_handoff();
        let second = owner.begin_handoff();
        assert!(!owner.is_candidate(first));
        assert!(!owner.promote(first));
        assert!(!owner.owns_events(first));
        assert!(owner.is_candidate(second));
        assert!(owner.promote(second));
        assert!(!owner.promote(first));
        assert!(owner.owns_events(second));
    }

    #[test]
    fn failed_handoff_preserves_active_channel_and_rejects_late_ready() {
        let mut owner = ChannelOwnership::default();
        let active = owner.active();
        let failed = owner.begin_handoff();
        owner.cancel_handoff();
        assert!(owner.owns_events(active));
        assert!(!owner.owns_events(failed));
        assert!(!owner.promote(failed));
        let retry = owner.begin_handoff();
        assert_ne!(failed, retry);
        assert!(owner.promote(retry));
    }
}
