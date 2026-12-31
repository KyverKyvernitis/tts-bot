//! #56. O alias completo determina o destino. O argumento continua no texto original.
use osaka_discord::{
    Authorization, Destination, Dispatcher, Evidence, Identity, Input, Permissions, Refusal,
};

const ID: Identity = Identity {
    bot_id: 10,
    guild_id: 11,
    channel_id: 12,
    actor_id: 13,
    event_id: 14,
};

fn access(prefix: &str) -> Authorization<'_> {
    Authorization {
        identity: ID,
        dashboard_revision: 7,
        deadline_ms: 10,
        prefix,
        permissions: Permissions {
            utility: true,
            panel: true,
            music: true,
            ..Permissions::default()
        },
        voice_channel_id: Some(20),
        evidence: Evidence::None,
    }
}

fn message(content: &str) -> Input<'_> {
    Input::Message {
        content,
        reply_to: None,
    }
}

fn route<'a>(prefix: &'a str, text: &'a str) -> Result<Destination<'a>, Refusal> {
    Dispatcher::default()
        .dispatch(ID, message(text), access(prefix), 1)
        .map(|d| d.destination)
}

#[test]
fn compare_the_whole_alias_without_casefold_or_unicode_normalization() {
    for (prefix, text) in [
        ("ΟΣ", "ΟΣping"),
        ("ΟΣ", "οσPING"),
        ("Ος", "οςping"),
        ("Α.Σ", "α.σPing"),
        ("İΣ", "i\u{307}σping"),
        ("ping", "pingPING"),
    ] {
        assert_eq!(
            route(prefix, text),
            Ok(Destination::Ping { ephemeral: false }),
            "{prefix} / {text}"
        );
    }
    for (prefix, text) in [
        ("ΟΣ", "οςping"),
        ("Ος", "ΟΣping"),
        ("ß", "SSping"),
        ("é", "e\u{301}ping"),
        ("İ", "iping"),
        ("ping", "ping"),
        ("", "ping"),
        ("!", "!ping extra"),
    ] {
        assert_eq!(
            route(prefix, text),
            Err(Refusal::Unsupported),
            "{prefix} / {text}"
        );
    }
}

#[test]
fn python_strip_applies_only_at_edges_and_does_not_split_the_command() {
    for space in ['\u{1c}', '\u{1d}', '\u{1e}', '\u{1f}', '\t', '\u{a0}'] {
        assert_eq!(
            route("!", &format!("{space}!PING{space}")),
            Ok(Destination::Ping { ephemeral: false })
        );
        assert_eq!(
            route("!", &format!("!pi{space}ng")),
            Err(Refusal::Unsupported)
        );
        assert_eq!(
            route("!", &format!("!help{space}Música")),
            Err(Refusal::Unsupported)
        );
        assert_eq!(
            route("İΣ", &format!("i\u{307}σHELP {space}Música BR{space}")),
            Ok(Destination::Help {
                subject: Some("Música BR"),
                ephemeral: false
            })
        );
    }
}

#[test]
fn a_shared_suffix_never_confuses_help_panel_or_music() {
    let own = Ok(Destination::TtsPanel {
        member_id: ID.actor_id,
    });
    assert_eq!(route("!hel", "!help"), own);
    assert_eq!(
        route("!hel", "!helhelp"),
        Ok(Destination::Help {
            subject: None,
            ephemeral: false
        })
    );
    assert_eq!(route("Ος", "Οςp"), own);
    for text in ["ΟΣp", "οςp", "οσp", "ΟΣp <@80>"] {
        assert_eq!(route("ΟΣ", text), Err(Refusal::Unsupported));
    }
    // Mesmo com música e canal disponíveis, uma menção sem prova não vira busca.
    assert_eq!(route("ΟΣ", "_p \u{1c}<@80>"), Err(Refusal::InvalidTarget));
}

#[test]
fn replay_still_uses_the_original_message_and_the_receivers_permissions() {
    let mut auth = access("ΟΣ");
    let mut dispatcher = Dispatcher::default();
    let first = message("\u{1f}ΟΣping");
    auth.permissions.utility = false;
    assert_eq!(
        dispatcher.dispatch(ID, first, auth, 1),
        Err(Refusal::Denied)
    );
    auth.permissions.utility = true;
    assert_eq!(
        dispatcher.dispatch(ID, first, auth, 1),
        Err(Refusal::Duplicate)
    );
    assert_eq!(
        dispatcher.dispatch(ID, message("οσPING"), auth, 1),
        Err(Refusal::Conflict)
    );
    assert_eq!(
        Dispatcher::default().dispatch(ID, first, auth, 10),
        Err(Refusal::Expired)
    );
}
