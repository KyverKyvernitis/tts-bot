use super::*;
use serde_json::json;

fn initial() -> GuildDocument {
    serde_json::from_value(json!({"guild_id": "123456789012345678", "dashboard_revision": 7}))
        .unwrap()
}

#[test]
fn typed_preferences_win_in_either_order_without_erasing_legacy_fields() {
    let legacy = json!({
        "guild_id": "123456789012345678", "bot_prefix": "?", "tts_enabled": false,
        "tts_access": {"voice_required": true}, "future": {"nullable": null}
    });
    let typed = json!({
        "type": "guild", "guild_id": 123_456_789_012_345_678u64,
        "dashboard_revision": 7, "bot_prefix": "!"
    });
    let control = GuildDocument::from_records([json!({
        "guild_id": "123456789012345679", "bot_prefix": ""
    })])
    .unwrap();
    let first = GuildDocument::from_records([legacy.clone(), typed.clone()]).unwrap();
    let reversed = GuildDocument::from_records([typed, legacy]).unwrap();
    assert_eq!(first, reversed);
    let mut cache = Store::default();
    cache.observe(first.clone()).unwrap();
    cache.observe(control.clone()).unwrap();
    let doc = cache.get(first.guild_id).unwrap();
    assert_eq!(doc.bot_prefix(), "!");
    assert!(!doc.tts_enabled);
    assert_eq!(doc.extra["tts_access"], json!({"voice_required": true}));
    assert_eq!(doc.extra["future"], json!({"nullable": null}));
    assert_eq!(
        serde_json::to_value(doc).unwrap()["guild_id"],
        123_456_789_012_345_678u64
    );
    let other = cache.get(control.guild_id).unwrap();
    assert_eq!(other.bot_prefix(), "_");
    assert_eq!(other.extra["bot_prefix"], "");
    assert!(other.tts_enabled);
}

#[test]
fn never_mix_guilds_or_profiles_in_a_reload() {
    let typed = json!({"guild_id": "123456789012345678", "type": "guild"});
    for invalid in [
        json!({"guild_id": "123456789012345679"}),
        json!({"guild_id": "123456789012345678", "user_id": 1}),
        json!({"guild_id": "123456789012345678", "type": "user"}),
    ] {
        assert_eq!(
            GuildDocument::from_records([invalid, typed.clone()]),
            Err(Error::NotGuild)
        );
    }
}

#[test]
fn ids_never_pass_through_floats_or_wrap_signed_bson() {
    for raw in [
        json!("0"),
        json!(0),
        json!(-1),
        json!("+15"),
        json!("1.5"),
        json!(1.0),
        json!("18446744073709551616"),
    ] {
        assert!(serde_json::from_value::<GuildId>(raw).is_err());
    }
    let max: GuildId = serde_json::from_value(json!(u64::MAX)).unwrap();
    assert_eq!(max.get(), u64::MAX);
    assert_eq!(max.to_bson_long(), Err(Error::InvalidGuildId));
    let signed: GuildId = i64::MAX.to_string().parse().unwrap();
    assert_eq!(signed.to_bson_long(), Ok(i64::MAX));
}

#[test]
fn rejects_profile_documents_even_when_the_guild_id_matches() {
    let mut store = Store::default();
    let mut profile = initial();
    profile
        .extra
        .insert("user_id".into(), json!("123456789012345679"));
    assert_eq!(store.observe(profile.clone()), Err(Error::NotGuild));
    assert!(store.get(profile.guild_id).is_none());
    profile.extra.remove("user_id");
    profile.extra.insert("type".into(), json!("user"));
    assert_eq!(profile.advance(7, "tts", Some(false)), Err(Error::NotGuild));
}

#[test]
fn simulated_writes_check_scope_and_revision_before_advancing() {
    let mut doc = initial();
    assert_eq!(doc.advance(6, "tts", Some(false)), Err(Error::Conflict));
    assert_eq!(
        doc.advance(7, "birthday", Some(false)),
        Err(Error::InvalidUpdate)
    );
    assert_eq!(doc.advance(7, "", None), Err(Error::InvalidUpdate));
    doc.dashboard_revision = u64::MAX;
    assert_eq!(
        doc.advance(u64::MAX, "tts", Some(false)),
        Err(Error::InvalidRevision)
    );
}

#[test]
fn missing_section_stamp_allows_a_corrected_read_at_the_same_revision() {
    let mut store = Store::default();
    let seven = initial();
    let eight = seven.advance(7, "birthday", None).unwrap();
    let nine = eight.advance(8, "forms", None).unwrap();
    store.observe(seven.clone()).unwrap();
    for (old, next) in [(seven, eight.clone()), (eight, nine)] {
        let mut incomplete = old.clone();
        incomplete.dashboard_revision = next.dashboard_revision;
        assert_eq!(store.observe(incomplete), Err(Error::InvalidRevision));
        assert_eq!(store.get(old.guild_id), Some(&old));
        let keys = store.observe(next.clone()).unwrap();
        assert_eq!(keys.len(), 1);
        assert_eq!(keys[0].revision, next.dashboard_revision);
    }
}

#[test]
fn invalid_section_and_cut_do_not_touch_cache_or_pending_receipts() {
    let mut store = Store::default();
    let seven = initial();
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    store.observe(seven).unwrap();
    let pending = store.observe(eight.clone()).unwrap();
    let nine = eight.advance(8, "birthday", None).unwrap();
    for (tts, cut) in [(10, 8), (7, 7), (8, 9), (8, 0)] {
        let mut broken = nine.clone();
        broken.dashboard_section_revisions.insert("tts".into(), tts);
        broken.tts_last_disabled_revision = cut;
        assert_eq!(store.observe(broken), Err(Error::InvalidRevision));
        assert_eq!(store.get(eight.guild_id), Some(&eight));
        assert_eq!(store.pending(eight.guild_id), pending);
    }
}

#[test]
fn skipped_disable_must_be_newer_than_the_previous_snapshot() {
    let mut store = Store::default();
    let seven = initial();
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let mut nine = eight.advance(8, "tts", Some(true)).unwrap();
    store.observe(seven).unwrap();
    nine.tts_last_disabled_revision = 6;
    assert_eq!(store.observe(nine), Err(Error::InvalidRevision));
    let mut missing = eight;
    missing.tts_last_disabled_revision = 0;
    assert_eq!(store.observe(missing), Err(Error::InvalidRevision));
}

#[test]
fn unapplied_key_is_superseded_but_lost_receipt_is_recoverable() {
    let mut store = Store::default();
    let seven = initial();
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(true)).unwrap();
    let ten = nine.advance(9, "tts", Some(false)).unwrap();
    store.observe(seven).unwrap();
    let stale = store.observe(eight).unwrap().remove(0);
    let current = store.observe(nine).unwrap().remove(0);
    assert_eq!(
        store.apply(&stale, |_| panic!("estado substituído")),
        Err(Error::UnknownReceipt)
    );
    assert_eq!(
        store.apply(&current, |doc| {
            assert_eq!(doc.tts_last_disabled_revision, 8);
            assert!(doc.tts_enabled);
            2
        }),
        Ok(2)
    );
    let newest = store.observe(ten).unwrap().remove(0);
    assert_eq!(store.apply(&current, |_| panic!("já aplicado")), Ok(2));
    store.confirm(&current).unwrap();
    store.confirm(&current).unwrap();
    assert_eq!(store.pending(current.guild_id), [newest]);
}
