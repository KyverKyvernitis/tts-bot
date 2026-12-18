//! Cancellation commands own their receipts, never the terminal result of a play.
use super::{check_id, Cancel, Comparator, Outcome};

#[derive(PartialEq, Eq)]
enum Scope {
    ClearQueue,
    Request(String),
    BeforePlay,
}

pub(super) struct Cancellation {
    scope: Scope,
    intent: Option<Cancel>,
    acknowledged: bool,
}

impl Comparator {
    pub(super) fn cancelled(&self, request: &str) -> bool {
        self.cancels.values().any(|c| {
            c.intent
                .as_ref()
                .is_some_and(|i| i.tts_request_id == request)
                || matches!(&c.scope, Scope::Request(id) if id==request)
        })
    }

    /// Repeating the command returns its original intent, never another cut.
    pub fn clear(&mut self, command_id: &str) -> Result<Option<Cancel>, String> {
        self.cancel(command_id, Scope::ClearQueue)
    }

    /// Cancel one request, including its remaining parts, preserving unrelated work.
    pub fn cancel_request(
        &mut self,
        request: &str,
        command_id: &str,
    ) -> Result<Option<Cancel>, String> {
        check_id(request, 80)?;
        self.cancel(command_id, Scope::Request(request.to_owned()))
    }

    fn cancel(&mut self, command_id: &str, scope: Scope) -> Result<Option<Cancel>, String> {
        check_id(command_id, 96)?;
        if let Some(prior) = self.cancels.get(command_id) {
            return if prior.scope == scope {
                Ok(prior.intent.clone())
            } else {
                Err("conflicting cancellation".into())
            };
        }
        if self.attempts.contains_key(command_id) || self.cancelling.is_some() {
            return Err("conflicting or outstanding cancellation".into());
        }
        let target_id = match &scope {
            Scope::ClearQueue => self.active.clone(),
            // Between two parts the previous play is already terminal. Send
            // its owner the request barrier as well, so even a late part on
            // the executor cannot start. There is no live source to settle.
            Scope::Request(request) => self
                .attempts
                .values()
                .map(|a| &a.sent)
                .filter(|d| &d.play.tts_request_id == request)
                .max_by_key(|d| (d.part.index, d.attempt))
                .filter(|d| {
                    self.active.as_ref() == Some(&d.play.command_id)
                        || self
                            .queue
                            .next()
                            .is_some_and(|t| self.queue.same_group(t, d.play.token))
                })
                .map(|d| d.play.command_id.clone()),
            Scope::BeforePlay => unreachable!(),
        };
        let intent = target_id.map(|id| {
            let a = self.attempts.get_mut(&id).expect("known play");
            if self.active.as_ref() == Some(&id) {
                a.outcome = Some(Outcome::Unknown);
                self.cancelling = Some(command_id.to_owned());
            }
            if matches!(scope, Scope::Request(_)) {
                self.queue.discard_group(a.sent.play.token);
            }
            Cancel {
                guild_id: self.guild_id,
                session: a.sent.origin.clone(),
                tts_request_id: a.sent.play.tts_request_id.clone(),
                command_id: command_id.to_owned(),
            }
        });
        if scope == Scope::ClearQueue {
            self.queue.clear();
        }
        self.cancels.insert(
            command_id.to_owned(),
            Cancellation {
                scope,
                intent: intent.clone(),
                acknowledged: intent.is_none(),
            },
        );
        Ok(intent)
    }

    pub fn cancel_outcome(&self, command_id: &str) -> Option<Outcome> {
        let command = self.cancels.get(command_id)?;
        Some(if command.acknowledged {
            Outcome::Completed
        } else {
            Outcome::Unknown
        })
    }

    /// A generic ACK also occurs for an absent task. It settles only c2.
    pub fn ack_cancel(&mut self, receipt: &Cancel) -> bool {
        let Some(command) = self.cancels.get_mut(&receipt.command_id) else {
            return false;
        };
        if command.intent.as_ref() != Some(receipt) || command.acknowledged {
            return false;
        }
        command.acknowledged = true;
        true
    }

    /// Call only with proof that the executor interrupted the targeted source.
    pub fn confirm_cancel(&mut self, receipt: &Cancel) -> bool {
        let ack = self.ack_cancel(receipt);
        if self.cancelling.as_ref() != Some(&receipt.command_id)
            || self.cancels[&receipt.command_id].intent.as_ref() != Some(receipt)
        {
            return ack;
        }
        let id = self
            .active
            .clone()
            .expect("pending cancellation has a play");
        self.resolve_for(
            receipt.guild_id,
            &receipt.session,
            &id,
            &receipt.tts_request_id,
            Outcome::Cancelled,
        )
    }

    /// An executor restart leaves the caller's cancellation barrier intact.
    pub fn cancelled_before_play(&mut self, cancel: Cancel) -> Result<(), String> {
        check_id(&cancel.command_id, 96)?;
        check_id(&cancel.tts_request_id, 80)?;
        if let Some(old) = self.cancels.get(&cancel.command_id) {
            return if old.scope == Scope::BeforePlay && old.intent.as_ref() == Some(&cancel) {
                Ok(())
            } else {
                Err("conflicting cancellation".into())
            };
        }
        if cancel.guild_id != self.guild_id
            || cancel.session != self.session
            || self.attempts.contains_key(&cancel.command_id)
            || self
                .attempts
                .values()
                .any(|a| a.sent.play.tts_request_id == cancel.tts_request_id)
        {
            return Err("cancellation does not target a pending request".into());
        }
        self.cancels.insert(
            cancel.command_id.clone(),
            Cancellation {
                scope: Scope::BeforePlay,
                intent: Some(cancel),
                acknowledged: true,
            },
        );
        Ok(())
    }
}
