use osaka_discord::*;

const ID: Identity = Identity {
    bot_id: 10,
    guild_id: 123456789012345678,
    channel_id: 20,
    actor_id: 30,
    event_id: 9007199254740993,
};

fn access() -> Authorization<'static> {
    Authorization {
        identity: ID,
        dashboard_revision: 7,
        deadline_ms: 5_000,
        prefix: "_",
        permissions: Permissions {
            utility: true,
            panel: true,
            music: true,
            ..Permissions::default()
        },
        voice_channel_id: Some(40),
        evidence: Evidence::None,
    }
}

fn message(content: &str) -> Input<'_> {
    Input::Message {
        content,
        reply_to: None,
    }
}

fn route<'a>(input: Input<'a>, auth: Authorization<'a>) -> Result<Destination<'a>, Refusal> {
    Dispatcher::default()
        .dispatch(ID, input, auth, 10)
        .map(|d| d.destination)
}

#[test]
fn utility_keeps_source_visibility_subject_and_prefix_boundaries() {
    for (name, subject) in [("ping", None), ("help", None), ("help", Some("Música BR"))] {
        let text = format!(
            "  !{}   {} ",
            name.to_uppercase(),
            subject.unwrap_or_default()
        );
        let auth = Authorization {
            prefix: "!",
            ..access()
        };
        for (input, ephemeral) in [
            (message(&text), false),
            (Input::Slash { name, subject }, true),
        ] {
            let expected = match name {
                "help" => Destination::Help { subject, ephemeral },
                _ => Destination::Ping { ephemeral },
            };
            assert_eq!(route(input, auth), Ok(expected));
        }
    }
    for text in [
        "ping",
        "_ping extra",
        "_helpX",
        "_play",
        "_perfil",
        "_p\tbusca",
        "!p",
    ] {
        assert_eq!(
            route(message(text), access()),
            Err(Refusal::Unsupported),
            "{text}"
        );
    }
}

#[test]
fn p_has_one_owner_even_with_an_argument_and_a_reply() {
    let panel = Destination::TtsPanel {
        member_id: ID.actor_id,
    };
    assert_eq!(route(message(" _P  "), access()), Ok(panel));
    let reply = Input::Message {
        content: "_p",
        reply_to: Some(51),
    };
    for media in [
        Media::Audio(61),
        Media::Video(62),
        Media::None,
        Media::Multiple,
        Media::Inaccessible,
    ] {
        let mut auth = access();
        auth.evidence = Evidence::Reply {
            channel_id: 20,
            message_id: 51,
            media,
        };
        let expected = match media {
            Media::None => Ok(panel),
            Media::Multiple => Err(Refusal::MultipleMedia),
            Media::Inaccessible => Err(Refusal::InaccessibleMedia),
            _ => Ok(Destination::Voice {
                channel_id: 40,
                intent: VoiceIntent::Attachment {
                    message_id: 51,
                    media,
                },
            }),
        };
        assert_eq!(route(reply, auth), expected);
        let search = Input::Message {
            content: "_p   Minha Música",
            reply_to: Some(51),
        };
        assert_eq!(
            route(search, auth),
            Ok(Destination::Voice {
                channel_id: 40,
                intent: VoiceIntent::Search("Minha Música")
            })
        );
    }
}

const ANA: Member = Member {
    id: 80,
    names: &["Ana", "Lívia"],
};
const OTHER: Member = Member {
    id: 81,
    names: &["Ana"],
};
const ANABELA: Member = Member {
    id: 82,
    names: &["Anabela"],
};

fn staff<'a>(query: &'a str, members: &'a [Member<'a>]) -> Authorization<'a> {
    let mut auth = access();
    auth.permissions.kick_members = true;
    auth.evidence = Evidence::Members {
        guild_id: ID.guild_id,
        query,
        members,
    };
    auth
}

#[test]
fn only_a_matching_id_mention_or_unique_exact_name_authorizes_editing() {
    for query in ["80", "<@80>", "<@!80>", "Ana", "líVIA"] {
        let text = format!("_p {query}");
        let auth = staff(query, &[ANA, ANABELA, ANA]);
        assert_eq!(
            route(message(&text), auth),
            Ok(Destination::TtsPanel { member_id: 80 }),
            "{query}"
        );
    }
    let auth = staff("<@81>", &[ANA, OTHER, ANABELA]);
    assert_eq!(
        route(message("_p <@81>"), auth),
        Ok(Destination::TtsPanel { member_id: 81 })
    );
}

#[test]
fn homonyms_require_a_mention_and_never_choose_the_partial_match() {
    for members in [[ANA, OTHER, ANABELA], [ANABELA, OTHER, ANA]] {
        assert_eq!(
            route(message("_p Ana"), staff("Ana", &members)),
            Err(Refusal::AmbiguousTarget)
        );
    }
    for query in ["Ana", "bela", "https://example.org/80"] {
        let text = format!("_p {query}");
        assert_eq!(
            route(message(&text), staff(query, &[ANABELA])),
            Ok(Destination::Voice {
                channel_id: 40,
                intent: VoiceIntent::Search(query)
            })
        );
    }
}

#[test]
fn an_explicit_target_cannot_fall_back_to_music_with_missing_or_contradictory_proof() {
    for query in [
        "<@80>",
        "<@!80>",
        "80",
        "<@>",
        "<@80",
        "<@0>",
        "18446744073709551616",
    ] {
        let text = format!("_p {query}");
        for auth in [access(), staff(query, &[]), staff(query, &[OTHER])] {
            assert_eq!(
                route(message(&text), auth),
                Err(Refusal::InvalidTarget),
                "{query}"
            );
        }
    }
    let mut auth = staff("Bia", &[ANA]);
    assert_eq!(route(message("_p Ana"), auth), Err(Refusal::InvalidTarget));
    auth.evidence = Evidence::Members {
        guild_id: ID.guild_id + 1,
        query: "<@80>",
        members: &[ANA],
    };
    assert_eq!(
        route(message("_p <@80>"), auth),
        Err(Refusal::InvalidTarget)
    );
    auth = staff("<@80>", &[ANA]);
    auth.prefix = "!";
    assert_eq!(route(message("_p <@80>"), auth), Err(Refusal::Denied));
    assert_eq!(
        route(message("!p <@80>"), auth),
        Ok(Destination::TtsPanel { member_id: 80 })
    );
    auth.evidence = Evidence::None;
    assert_eq!(
        route(message("_p <@80>"), auth),
        Err(Refusal::InvalidTarget)
    );
}

#[test]
fn denied_or_revoked_member_edits_end_the_event_even_when_music_is_allowed() {
    for query in ["<@80>", "80", "Ana"] {
        let text = format!("_p {query}");
        let input = message(&text);
        let allowed = staff(query, &[ANA]);
        for (kick_members, panel) in [(false, true), (true, false), (false, false)] {
            let mut denied = allowed;
            denied.permissions.kick_members = kick_members;
            denied.permissions.panel = panel;
            let mut d = Dispatcher::default();
            assert_eq!(d.dispatch(ID, input, denied, 1), Err(Refusal::Denied));
            assert_eq!(d.dispatch(ID, input, allowed, 2), Err(Refusal::Duplicate));

            let mut d = Dispatcher::default();
            assert!(d.dispatch(ID, input, allowed, 1).is_ok());
            assert_eq!(d.dispatch(ID, input, denied, 2), Err(Refusal::Duplicate));
            denied.identity.event_id += 1;
            assert_eq!(
                d.dispatch(denied.identity, input, denied, 3),
                Err(Refusal::Denied)
            );
        }
    }
}

#[test]
fn music_uses_its_global_alias_and_never_opens_a_session_for_a_bad_reply() {
    let mut auth = access();
    auth.prefix = "!";
    assert_eq!(
        route(message("!p"), auth),
        Ok(Destination::TtsPanel { member_id: 30 })
    );
    assert_eq!(route(message("!p faixa"), auth), Err(Refusal::Unsupported));
    assert_eq!(
        route(message("_p faixa"), auth),
        Ok(Destination::Voice {
            channel_id: 40,
            intent: VoiceIntent::Search("faixa")
        })
    );
    let reply = Input::Message {
        content: "!p",
        reply_to: Some(51),
    };
    for (channel_id, message_id) in [(21, 51), (20, 52)] {
        auth.evidence = Evidence::Reply {
            channel_id,
            message_id,
            media: Media::Video(61),
        };
        assert_eq!(route(reply, auth), Err(Refusal::InaccessibleMedia));
    }
    auth.voice_channel_id = None;
    assert_eq!(
        route(message("_p faixa"), auth),
        Err(Refusal::VoiceUnavailable)
    );
}

#[test]
fn access_must_match_the_whole_envelope_and_be_current() {
    let input = message("_p busca");
    let mut d = Dispatcher::default();
    for id in [
        Identity { bot_id: 11, ..ID },
        Identity {
            guild_id: 123456789012345679,
            ..ID
        },
        Identity {
            channel_id: 21,
            ..ID
        },
        Identity { actor_id: 31, ..ID },
        Identity {
            event_id: ID.event_id + 1,
            ..ID
        },
    ] {
        assert_eq!(d.dispatch(id, input, access(), 10), Err(Refusal::Denied));
    }
    let denied = Authorization {
        permissions: Permissions::default(),
        ..access()
    };
    for input in [
        input,
        message("_p"),
        message("_ping"),
        message("_help"),
        Input::BuckshotOpening,
    ] {
        assert_eq!(route(input, denied), Err(Refusal::Denied));
    }
    assert_eq!(
        d.dispatch(ID, input, access(), 5_000),
        Err(Refusal::Expired)
    );
}

#[test]
fn a_replay_cannot_redirect_and_a_new_occurrence_is_independent() {
    let input = message("_p busca");
    let mut d = Dispatcher::default();
    let event = d.dispatch(ID, input, access(), 10).unwrap();
    assert_eq!(event.identity, ID);
    assert_eq!(event.dashboard_revision, 7);
    assert_eq!(event.deadline_ms, 5_000);
    let moved = Authorization {
        voice_channel_id: Some(41),
        ..access()
    };
    assert_eq!(d.dispatch(ID, input, moved, 11), Err(Refusal::Duplicate));
    assert_eq!(
        d.dispatch(ID, message("_p"), moved, 11),
        Err(Refusal::Conflict)
    );
    for id in [
        Identity {
            event_id: ID.event_id + 1,
            ..ID
        },
        Identity {
            guild_id: ID.guild_id + 1,
            ..ID
        },
    ] {
        let grant = Authorization {
            identity: id,
            ..moved
        };
        let next = d.dispatch(id, input, grant, 12).unwrap();
        assert_eq!(next.identity, id);
        assert_eq!(
            next.destination,
            Destination::Voice {
                channel_id: 41,
                intent: VoiceIntent::Search("busca")
            }
        );
    }
}

#[test]
fn legacy_help_search_is_bound_to_owner_card_and_interaction() {
    let custom_id = "help:v1:prefix:30:1:search";
    let button = Input::Button {
        message_id: 70,
        custom_id,
    };
    let auth = Authorization {
        evidence: Evidence::HelpCard {
            message_id: 70,
            owner_id: 30,
            custom_id,
        },
        ..access()
    };
    let mut d = Dispatcher::default();
    let other = Identity {
        actor_id: 31,
        event_id: ID.event_id + 1,
        ..ID
    };
    assert_eq!(
        d.dispatch(
            other,
            button,
            Authorization {
                identity: other,
                ..auth
            },
            10
        ),
        Err(Refusal::Denied)
    );
    assert_eq!(
        route(
            Input::Button {
                message_id: 71,
                custom_id
            },
            auth
        ),
        Err(Refusal::Denied)
    );
    assert_eq!(
        d.dispatch(ID, button, auth, 11).unwrap().destination,
        Destination::HelpIndex { message_id: 70 }
    );
    assert_eq!(d.dispatch(ID, button, auth, 12), Err(Refusal::Duplicate));
}

#[test]
fn different_interactions_cannot_decide_the_same_pending_action_twice() {
    let approve = Input::Button {
        message_id: 71,
        custom_id: "chatbot:action:r1:approve",
    };
    let reject = Input::Button {
        message_id: 71,
        custom_id: "chatbot:action:r1:reject",
    };
    let mut auth = access();
    auth.evidence = Evidence::PendingAction {
        message_id: 71,
        request_id: "r1",
    };
    assert_eq!(route(approve, auth), Err(Refusal::Denied));
    auth.permissions.decide_action = true;
    assert_eq!(
        route(
            Input::Button {
                message_id: 71,
                custom_id: "chatbot:action:r2:approve"
            },
            auth
        ),
        Err(Refusal::InvalidTarget)
    );
    let mut d = Dispatcher::default();
    let decision = d.dispatch(ID, approve, auth, 10).unwrap();
    assert_eq!(
        decision.destination,
        Destination::DecideAction {
            message_id: 71,
            request_id: "r1",
            approve: true
        }
    );
    auth.identity.event_id += 1;
    auth.identity.actor_id += 1;
    assert_eq!(
        d.dispatch(auth.identity, reject, auth, 11),
        Err(Refusal::Duplicate)
    );
}
