use super::*;

const HOST: &str = include_str!("../fixtures/meminfo.txt");

fn options(args: &[&str]) -> Option<Options> {
    let args: Vec<_> = args.iter().copied().map(OsString::from).collect();
    parse(&args)
}

#[test]
fn uses_available_not_free_and_preserves_manual_counts() {
    let args = ["--guilds", "100", "--active-voice", "0", "--meminfo", "fake"];
    let (data, valid) = sample(&options(&args).unwrap(), |path| {
        assert_eq!(path, Path::new("fake"));
        Ok(HOST.to_owned())
    });
    assert!(valid);
    assert_eq!(data["guilds"], 100);
    assert_eq!(data["active_voice"], 0);
    assert_eq!(data["host"]["mem_total_bytes"], 1_073_741_824);
    assert_eq!(data["host"]["mem_available_bytes"], 268_435_456);
    assert_eq!(data["host"]["swap_used_bytes"], 134_217_728);
    assert!(data["cgroup_v2"].is_null());
    assert_eq!(data["warnings"], json!([]));
}

#[test]
fn no_swap_is_valid_and_absent_counts_are_not_zero() {
    let text = "MemTotal: 1 kB\nMemAvailable: 0 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB";
    let (data, valid) = sample(&Options::default(), |_| Ok(text.into()));
    assert!(valid);
    assert!(data["guilds"].is_null());
    assert!(data["active_voice"].is_null());
    assert_eq!(data["host"]["swap_used_bytes"], 0);
}

#[test]
fn missing_available_duplicate_unit_and_overflow_are_reported() {
    let text = "MemTotal: 4 kB\nMemTotal: 4 kB\nMemFree: 3 kB\n\
                SwapTotal: 1 MB\nSwapFree: 18446744073709551615 kB";
    let (data, valid) = sample(&Options::default(), |_| Ok(text.into()));
    assert!(!valid);
    assert!(data["host"]["mem_available_bytes"].is_null());
    assert!(data["host"]["swap_used_bytes"].is_null());
    assert_eq!(
        data["warnings"],
        json!([
            "MemTotal.duplicate",
            "MemAvailable.missing",
            "SwapTotal.invalid_unit",
            "SwapFree.overflow"
        ])
    );
}

#[test]
fn impossible_totals_are_not_clamped_or_subtracted() {
    let text = "MemTotal: 1 kB\nMemAvailable: 3 kB\nSwapTotal: 0 kB\nSwapFree: 1 kB";
    let (data, valid) = sample(&Options::default(), |_| Ok(text.into()));
    assert!(!valid);
    assert!(data["host"]["mem_available_bytes"].is_null());
    assert!(data["host"]["swap_free_bytes"].is_null());
    assert!(data["host"]["swap_used_bytes"].is_null());
}

#[test]
fn cgroup_is_separate_in_bytes_and_events_are_counts() {
    let opt = options(&["--meminfo", "fake", "--cgroup", "demo"]).unwrap();
    let (data, valid) = sample(&opt, |path| {
        let text = match path.to_str().unwrap() {
            "fake" => HOST,
            "demo/memory.current" => "52428800\n",
            "demo/memory.peak" => "104857600",
            "demo/memory.max" => "max\n",
            "demo/memory.swap.current" => "8192",
            "demo/memory.swap.max" => "16384",
            "demo/memory.events" => "low 0\nhigh 2\nmax 3\noom 1\noom_kill 1\nextra 7\n",
            _ => panic!("leitura inesperada"),
        };
        Ok(text.into())
    });
    assert!(valid);
    assert_eq!(data["warnings"], json!([]));
    assert_eq!(data["host"]["mem_available_bytes"], 268_435_456);
    let group = &data["cgroup_v2"];
    assert_eq!(group["memory.current"], 52_428_800);
    assert_eq!(group["memory.max"], "max");
    assert_eq!(group["memory.swap.max"], 16_384);
    assert_eq!(group["memory.events"]["high"], 2);
    assert_eq!(group["memory.events"]["oom_kill"], 1);
    assert!(group["memory.events"].get("extra").is_none());
}

#[test]
fn optional_cgroup_fields_warn_without_rejecting_current() {
    let opt = options(&["--meminfo", "private", "--cgroup", "secret"]).unwrap();
    let (data, valid) = sample(&opt, |path| match path.to_str().unwrap() {
        "private" => Ok(HOST.into()),
        "secret/memory.current" => Ok("0".into()),
        "secret/memory.peak" => Ok("bad-input".into()),
        _ => Err("missing"),
    });
    assert!(valid);
    assert!(data["cgroup_v2"]["memory.peak"].is_null());
    assert!(data["cgroup_v2"]["memory.max"].is_null());
    assert!(data["cgroup_v2"]["memory.events"].is_null());
    assert_eq!(data["warnings"][0], "memory.peak.invalid");
    for sensitive in ["private", "secret", "bad-input"] {
        assert!(!data.to_string().contains(sensitive));
    }
}

#[test]
fn unreadable_meminfo_and_invalid_current_are_incomplete() {
    let (data, valid) = sample(&Options::default(), |_| Err("denied"));
    assert!(!valid);
    assert!(data["host"].is_null());
    assert_eq!(data["warnings"], json!(["meminfo.denied"]));
    let opt = options(&["--meminfo", "fake", "--cgroup", "demo"]).unwrap();
    let (data, valid) = sample(&opt, |path| {
        let value = if path == Path::new("fake") { HOST } else { "max" };
        Ok(value.into())
    });
    assert!(!valid);
    assert!(data["cgroup_v2"]["memory.current"].is_null());
}

#[test]
fn rejects_invalid_or_repeated_arguments() {
    assert!(options(&["--guilds", "100", "--guilds", "101"]).is_none());
    assert!(options(&["--active-voice", "-1"]).is_none());
    assert!(options(&["--guilds", "2", "--active-voice", "3"]).is_none());
    assert!(options(&["--active-voice", "3"]).is_some());
    assert!(options(&["--guilds", "18446744073709551616"]).is_none());
    assert!(options(&["--cgroup", ""]).is_none());
    assert!(options(&["--meminfo"]).is_none());
    assert!(options(&["--unknown", "1"]).is_none());
}
