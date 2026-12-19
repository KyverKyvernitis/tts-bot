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
        // Só os carimbos faltam. A lista deve anunciar a seção desta escrita.
        incomplete.dashboard_changed_sections = next.dashboard_changed_sections.clone();
        assert_eq!(store.observe(incomplete), Err(Error::InvalidRevision));
        assert_eq!(store.get(old.guild_id), Some(&old));
        let keys = store.observe(next.clone()).unwrap();
        assert_eq!(keys.len(), 1);
        assert_eq!(keys[0].revision, next.dashboard_revision);
    }
}

#[test]
fn an_announced_change_cannot_be_dropped_by_a_different_section_at_the_same_revision() {
    let mut store = Store::default();
    let eight = initial().advance(7, "birthday", None).unwrap();
    let id = eight.guild_id;
    store.observe(eight.clone()).unwrap();
    let mut incomplete = eight.clone();
    // A lista anuncia aniversário em 9, mas o carimbo ainda é o da 8.
    incomplete.dashboard_revision = 9;
    assert_eq!(store.observe(incomplete), Err(Error::InvalidRevision));
    let forms = eight.advance(8, "forms", None).unwrap();
    assert_eq!(store.observe(forms), Err(Error::InvalidRevision));
    assert_eq!(store.get(id), Some(&eight));
    assert_eq!(store.voice(id), Err(Error::Suspended));
    assert!(store.pending(id).is_empty());
    let both = eight
        .advance_sections(8, &["birthday", "forms"], None)
        .unwrap();
    assert_eq!(store.observe(both.clone()).unwrap().len(), 2);
    assert_eq!(store.voice(id), Ok(&both));
}

#[test]
fn a_saved_global_only_suspension_still_requires_its_original_revision() {
    let mut store = Store::default();
    let seven = initial();
    let id = seven.guild_id;
    store.observe(seven.clone()).unwrap();
    let mut saved = serde_json::to_value(store).unwrap();
    saved["suspended"][id.get().to_string()] = json!(9);
    let mut restored: Store = serde_json::from_value(saved).unwrap();
    let eight = seven.advance(7, "birthday", None).unwrap();
    assert!(restored.observe(eight.clone()).unwrap().is_empty());
    assert_eq!(restored.voice(id), Err(Error::Suspended));
    let nine = eight.advance(8, "forms", None).unwrap();
    assert_eq!(restored.observe(nine.clone()).unwrap().len(), 2);
    assert_eq!(restored.voice(id), Ok(&nine));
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

#[test]
fn legacy_change_list_is_a_baseline_and_cannot_stamp_tts_retroactively() {
    let mut store = Store::default();
    let id = initial().guild_id;
    let legacy = json!({
        "guild_id": id, "dashboard_revision": 7, "tts_enabled": true,
        "dashboard_changed_sections": ["tts"]
    });
    assert!(store.observe_records(id, [legacy]).unwrap().is_empty());
    assert_eq!(store.voice(id).unwrap().tts_revision(), 0);
    let mut next = json!({
        "guild_id": id, "dashboard_revision": 8, "tts_enabled": true,
        "dashboard_changed_sections": ["birthday"]
    });
    assert_eq!(
        store.observe_records(id, [next.clone()]),
        Err(Error::InvalidRevision)
    );
    next["dashboard_section_revisions"] = json!({"birthday": 8, "tts": 7});
    assert_eq!(
        store.observe_records(id, [next.clone()]),
        Err(Error::InvalidRevision)
    );
    assert_eq!(store.voice(id), Err(Error::Suspended));
    next["dashboard_section_revisions"] = json!({"birthday": 8});
    let keys = store.observe_records(id, [next]).unwrap();
    assert_eq!((keys.len(), keys[0].section.as_str()), (1, "birthday"));
    assert_eq!(store.voice(id).unwrap().tts_revision(), 0);
}

#[test]
fn explicit_tts_revision_zero_preserves_a_legacy_disabled_preference() {
    let id = initial().guild_id;
    let doc = GuildDocument::from_records([
        json!({"guild_id": id, "tts_enabled": false}),
        json!({"guild_id": id, "type": "guild", "dashboard_revision": 8,
            "dashboard_changed_sections": ["birthday"],
            "dashboard_section_revisions": {"birthday": 8, "tts": 0}}),
    ])
    .unwrap();
    assert!(!doc.tts_enabled);
    assert_eq!(doc.tts_revision(), 0);
    assert_eq!(
        doc.advance(8, "tts", Some(false))
            .unwrap()
            .tts_last_disabled_revision,
        0
    );
}

#[test]
fn suspended_reads_only_allow_retrieving_an_existing_effect() {
    let mut store = Store::default();
    let seven = initial();
    let id = seven.guild_id;
    store.observe(seven.clone()).unwrap();
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let cut = store.observe(eight.clone()).unwrap().remove(0);
    store.apply(&cut, |_| 2).unwrap();
    let nine = eight.advance(8, "birthday", None).unwrap();
    let calendar = store.observe(nine.clone()).unwrap().remove(0);
    let ten = nine.advance(9, "tts", Some(true)).unwrap();
    let mut broken = serde_json::to_value(&ten).unwrap();
    broken["tts_last_disabled_revision"] = json!(null);
    assert!(store.observe_records(id, [broken]).is_err());
    assert_eq!(store.apply(&cut, |_| panic!("corte repetido")), Ok(2));
    store.confirm(&cut).unwrap();
    assert_eq!(
        store.apply(&calendar, |_| panic!("efeito desatualizado")),
        Err(Error::Suspended)
    );
    store.observe(ten).unwrap();
    assert_eq!(
        store.apply(&calendar, |doc| {
            assert_eq!(doc.dashboard_revision, 10);
            1
        }),
        Ok(1)
    );
}

#[test]
fn two_typed_fragments_cannot_pass_as_one_complete_document() {
    let mut store = Store::default();
    let seven = initial();
    let id = seven.guild_id;
    store.observe(seven.clone()).unwrap();
    let one = json!({"guild_id": id, "type": "guild", "dashboard_revision": 8,
        "dashboard_changed_sections": ["general", "birthday"]});
    let two = json!({"guild_id": id, "type": "guild",
        "dashboard_section_revisions": {"general": 8, "birthday": 8}});
    assert_eq!(
        store.observe_records(id, [one, two]),
        Err(Error::InvalidDocument)
    );
    assert_eq!(store.get(id), Some(&seven));
    assert_eq!(store.voice(id), Err(Error::Suspended));
}
