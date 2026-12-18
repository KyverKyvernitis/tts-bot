//! Contrato de aplicação dos campos já validados pelo painel (#34 e #35).
use osaka_store::{
    DashboardBatch, DashboardDocuments, DashboardUpdate, DashboardUpdate::*, Error, GuildDocument,
    GuildId, Store,
};
use serde_json::{json, Value};

const GUILD: &str = "123456789012345678";
const CONTROL: &str = "123456789012345679";
const MIXED: &[DashboardUpdate] = &[
    TtsEnabled(false),
    GeneralTimezone("UTC"),
    BirthdayAnnounceHour(9),
];

fn documents(id: &str) -> DashboardDocuments {
    DashboardDocuments {
        guild: GuildDocument::from_records([json!({
            "guild_id": id, "type": "guild", "dashboard_revision": 7,
            "bot_prefix": "!", "timezone": "America/Sao_Paulo",
            "tts_enabled": true, "future": {"items": [1, null]}
        })])
        .unwrap(),
        birthday: Some(json!({
            "guild_id": id.parse::<u64>().unwrap(), "type": "birthday_config",
            "announce_hour": 8, "announce_minute": 45, "options": {"show_age": false}
        })),
    }
}

fn batch<'a>(updates: &'a [DashboardUpdate<'a>]) -> DashboardBatch<'a> {
    DashboardBatch {
        guild_id: GUILD.parse().unwrap(),
        expected_revision: 7,
        updates,
    }
}

fn authorized(id: GuildId) -> bool {
    id == GUILD.parse().unwrap()
}

fn no_second_write(_: &Value) -> Result<(), Error> {
    panic!("não deveria gravar birthday_config")
}

#[test]
fn timezone_refreshes_the_calendar_without_a_second_document() {
    // mixed-valid e mixed-reversed preservam a ordem dos campos do painel.
    for (updates, expected) in [
        (
            [TtsEnabled(false), GeneralTimezone("UTC")],
            ["tts", "general", "birthday"],
        ),
        (
            [GeneralTimezone("UTC"), TtsEnabled(false)],
            ["general", "tts", "birthday"],
        ),
    ] {
        let mut docs = documents(GUILD);
        let mut store = Store::default();
        store.observe(docs.guild.clone()).unwrap();
        let original = docs.clone();
        docs.apply_batch(batch(&updates), authorized, no_second_write)
            .unwrap();
        assert_eq!(docs.birthday, original.birthday);
        assert_eq!(docs.guild.extra["timezone"], "UTC");
        assert_eq!(docs.guild.dashboard_changed_sections, expected);
        assert_eq!(docs.guild.dashboard_revision, 8);
        assert_eq!(docs.guild.tts_last_disabled_revision, 8);
        assert!(!docs.guild.tts_enabled);
        let keys = store.observe(docs.guild.clone()).unwrap();
        assert_eq!(keys.len(), 3);
        for section in expected {
            assert_eq!(docs.guild.dashboard_section_revisions[section], 8);
            assert!(keys
                .iter()
                .any(|key| key.section == section && key.revision == 8));
        }
        assert!(store.observe(docs.guild).unwrap().is_empty());
    }
}

#[test]
fn failure_in_birthday_config_never_publishes_a_partial_change() {
    let mut docs = documents(GUILD);
    let original = docs.clone();
    let result = docs.apply_batch(batch(MIXED), authorized, |staged| {
        assert_eq!(staged["announce_hour"], 9);
        Err(Error::Unavailable)
    });
    assert_eq!(result, Err(Error::Unavailable));
    assert_eq!(docs, original);

    docs.apply_batch(batch(MIXED), authorized, |_| Ok(()))
        .unwrap();
    let mut expected = original.birthday.unwrap();
    expected["announce_hour"] = json!(9);
    assert_eq!(docs.birthday, Some(expected));
    assert_eq!(docs.guild.dashboard_revision, 8);
    assert_eq!(
        docs.guild.dashboard_changed_sections,
        ["tts", "general", "birthday"]
    );
    assert_eq!(docs.guild.tts_last_disabled_revision, 8);
    assert!(!docs.guild.tts_enabled);
    assert_eq!(docs.guild.bot_prefix(), "!");
    assert_eq!(docs.guild.extra["future"], original.guild.extra["future"]);
    assert_eq!(docs.guild.extra["timezone"], "UTC");
    assert_eq!(
        serde_json::to_value(&docs.guild.dashboard_section_revisions).unwrap(),
        json!({"general": 8, "birthday": 8, "tts": 8})
    );
}

#[test]
fn revoked_or_cross_guild_access_cannot_write_either_document() {
    let mut docs = documents(GUILD);
    let mut control = documents(CONTROL);
    let request = batch(MIXED);
    // Na leitura o ator gerenciava o servidor. Na aplicação só pode expulsar membros.
    let can_manage = std::cell::Cell::new(true);
    let check = |id| authorized(id) && can_manage.get();
    assert!(check(request.guild_id));
    can_manage.set(false);
    assert_eq!(
        docs.apply_batch(request, check, no_second_write),
        Err(Error::Unauthorized)
    );
    assert_eq!(docs, documents(GUILD));
    assert_eq!(
        control.apply_batch(request, |_| true, no_second_write),
        Err(Error::Unauthorized)
    );
    assert_eq!(control, documents(CONTROL));

    docs.birthday = control.birthday.clone();
    let before = docs.clone();
    assert_eq!(
        docs.apply_batch(request, authorized, no_second_write),
        Err(Error::InvalidDocument)
    );
    assert_eq!(docs, before);
}

#[test]
fn conflict_requires_rereading_the_effective_state_and_rechecking_access() {
    let mut docs = documents(GUILD);
    let stale = batch(MIXED);
    docs.apply_batch(batch(&[TtsEnabled(false)]), authorized, no_second_write)
        .unwrap();
    let committed = docs.clone();
    assert_eq!(
        docs.apply_batch(stale, authorized, no_second_write),
        Err(Error::Conflict)
    );
    assert_eq!(docs, committed);

    let reread = DashboardBatch {
        expected_revision: docs.guild.dashboard_revision,
        ..stale
    };
    assert_eq!(
        docs.apply_batch(reread, |_| false, no_second_write),
        Err(Error::Unauthorized)
    );
    assert_eq!(docs, committed);
    docs.apply_batch(reread, authorized, |_| Ok(())).unwrap();
    assert_eq!(docs.guild.dashboard_revision, 9);
    assert_eq!(docs.guild.tts_last_disabled_revision, 8);
    assert_eq!(docs.guild.dashboard_section_revisions["tts"], 9);
    assert_eq!(docs.birthday.unwrap()["announce_hour"], 9);
}

#[test]
fn repeated_disable_of_a_legacy_disabled_guild_records_no_cut() {
    let mut docs = documents(GUILD);
    docs.guild = GuildDocument::from_records([
        json!({"guild_id": GUILD, "tts_enabled": false}),
        json!({"guild_id": GUILD, "type":"guild", "dashboard_revision":7}),
    ])
    .unwrap();
    for expected_revision in [7, 8] {
        let request = DashboardBatch {
            expected_revision,
            ..batch(&[TtsEnabled(false)])
        };
        docs.apply_batch(request, authorized, no_second_write)
            .unwrap();
        assert!(!docs.guild.tts_enabled);
        assert_eq!(docs.guild.dashboard_revision, expected_revision + 1);
        assert_eq!(docs.guild.tts_last_disabled_revision, 0);
        assert_eq!(
            serde_json::to_value(&docs.guild).unwrap()["tts_last_disabled_revision"],
            0
        );
    }
}

#[test]
fn birthday_only_can_create_its_document_without_a_tts_revision() {
    let mut docs = documents(GUILD);
    docs.birthday = None;
    docs.apply_batch(batch(&[BirthdayAnnounceHour(9)]), authorized, |_| Ok(()))
        .unwrap();
    assert_eq!(
        docs.birthday,
        Some(json!({
            "type":"birthday_config", "guild_id": GUILD, "announce_hour":9
        }))
    );
    assert_eq!(docs.guild.dashboard_changed_sections, ["birthday"]);
    assert_eq!(docs.guild.dashboard_section_revisions["birthday"], 8);
    assert!(!docs.guild.dashboard_section_revisions.contains_key("tts"));
    assert_eq!(docs.guild.tts_last_disabled_revision, 0);
    assert!(docs.guild.tts_enabled);
}

#[test]
fn empty_or_inconsistent_input_never_partially_applies() {
    let mut docs = documents(GUILD);
    docs.apply_batch(batch(&[]), authorized, no_second_write)
        .unwrap();
    for updates in [
        [TtsEnabled(false), BirthdayAnnounceHour(24)],
        [TtsEnabled(false), GeneralTimezone("")],
        [TtsEnabled(false), TtsEnabled(true)],
    ] {
        assert_eq!(
            docs.apply_batch(batch(&updates), authorized, no_second_write),
            Err(Error::InvalidUpdate)
        );
    }
    assert_eq!(docs, documents(GUILD));
}
