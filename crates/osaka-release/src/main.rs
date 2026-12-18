//! Conferência offline de pacotes locais do TTS e de uma instalação inativa.
#![forbid(unsafe_code)]

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{self, Read};
use std::path::{Component, Path};
use std::process::ExitCode;

const SCHEMA: &str = "tts-native-artifact-v1";
const USAGE: &str =
    "osaka-release ALVO ATUAL SHA_ATUAL ANTERIOR SHA_ANTERIOR [COPIA_DA_INSTALACAO]";
const MAX_JSON: u64 = 256 * 1024;
const MAX_FILE: u64 = 128 * 1024 * 1024;
type Check<T> = Result<T, &'static str>;

// Chaves em ordem ASCII para reproduzir a identidade do instalador Python.
// Os campos do manifesto local aceitam somente valores ASCII restritos.
#[derive(Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Manifest {
    artifacts: Vec<Artifact>,
    schema: String,
    target: String,
    version: String,
}

#[derive(Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Artifact {
    bytes: u64,
    file: String,
    name: String,
    sha256: String,
}

#[derive(Deserialize)]
struct Status {
    ok: bool,
    schema: String,
    release: String,
    target: String,
    version: String,
    restart_required: bool,
}

fn directory(path: &Path) -> Check<()> {
    if path.as_os_str().is_empty() {
        return Err("invalid_directory");
    }
    let mut prefix = std::path::PathBuf::new();
    for part in path.components() {
        if part == Component::ParentDir {
            return Err("invalid_directory");
        }
        prefix.push(part);
        if !fs::symlink_metadata(&prefix).is_ok_and(|m| m.is_dir()) {
            return Err("invalid_directory");
        }
    }
    Ok(())
}

fn regular(path: &Path, max: u64) -> Check<File> {
    let meta = fs::symlink_metadata(path).map_err(|_| "missing_file")?;
    if !meta.is_file() || meta.len() > max {
        return Err("invalid_file");
    }
    File::open(path).map_err(|_| "unreadable_file")
}

fn read_json(path: &Path) -> Check<Vec<u8>> {
    let mut data = Vec::new();
    regular(path, MAX_JSON)?
        .take(MAX_JSON + 1)
        .read_to_end(&mut data)
        .map_err(|_| "json_read_failed")?;
    if data.len() as u64 > MAX_JSON {
        return Err("json_too_large");
    }
    Ok(data)
}

fn hash(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn verify_file(dir: &Path, item: &Artifact, machine: u16) -> Check<()> {
    let mut file = regular(&dir.join(&item.name), item.bytes)?;
    let mut header = [0u8; 64];
    file.read_exact(&mut header).map_err(|_| "short_header")?;
    if &header[..6] != b"\x7fELF\x02\x01"
        || !matches!(u16::from_le_bytes([header[16], header[17]]), 2 | 3)
        || u16::from_le_bytes([header[18], header[19]]) != machine
    {
        return Err("wrong_elf");
    }
    let mut digest = Sha256::new();
    digest.update(header);
    let mut remaining = item.bytes - 64;
    let mut buffer = [0u8; 65536];
    while remaining > 0 {
        let size = remaining.min(buffer.len() as u64) as usize;
        file.read_exact(&mut buffer[..size])
            .map_err(|_| "short_file")?;
        digest.update(&buffer[..size]);
        remaining -= size as u64;
    }
    if file.read(&mut buffer[..1]).map_err(|_| "read_failed")? != 0 {
        return Err("long_file");
    }
    if format!("{:x}", digest.finalize()) != item.sha256 {
        return Err("artifact_hash");
    }
    Ok(())
}

impl Manifest {
    fn identity(&self) -> Check<String> {
        let canonical = serde_json::to_vec(self).map_err(|_| "manifest_encoding")?;
        Ok(hash(&canonical))
    }

    fn payload(&self) -> BTreeMap<&str, &str> {
        self.artifacts
            .iter()
            .map(|a| (a.name.as_str(), a.sha256.as_str()))
            .collect()
    }

    fn verify(&self, dir: &Path, target: &str) -> Check<()> {
        let machine = match target {
            "x86_64-unknown-linux-gnu" => 62,
            "aarch64-unknown-linux-gnu" | "aarch64-linux-android" => 183,
            _ => return Err("unsupported_target"),
        };
        if self.schema != SCHEMA || self.target != target {
            return Err("schema_or_target");
        }
        if self.version.len() > 64
            || !self
                .version
                .as_bytes()
                .first()
                .is_some_and(u8::is_ascii_alphanumeric)
            || !self
                .version
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._+-".contains(&b))
        {
            return Err("invalid_version");
        }
        // Dois executáveis de até 128 MiB limitam o total a 256 MiB por pacote.
        if !(1..=2).contains(&self.artifacts.len()) {
            return Err("artifact_count");
        }
        let names = self.payload();
        if names.len() != self.artifacts.len() || !names.contains_key("tts-worker") {
            return Err("invalid_worker_set");
        }
        for item in &self.artifacts {
            let helper = item.name == "tts-worldline-native" && target.ends_with("-linux-gnu");
            if (item.name != "tts-worker" && !helper)
                || item.file != item.name
                || !(64..=MAX_FILE).contains(&item.bytes)
                || item.sha256.len() != 64
            {
                return Err("invalid_artifact");
            }
            verify_file(dir, item, machine)?;
        }
        Ok(())
    }
}

fn package(dir: &Path, pin: &str, target: &str) -> Check<Manifest> {
    directory(dir)?;
    let bytes = read_json(&dir.join("manifest.json"))?;
    if !hash(&bytes).eq_ignore_ascii_case(pin) {
        return Err("manifest_hash");
    }
    let manifest: Manifest = serde_json::from_slice(&bytes).map_err(|_| "invalid_manifest")?;
    manifest.verify(dir, target)?;
    Ok(manifest)
}

fn inspect(root: &Path, current: &Manifest, previous: &Manifest) -> Check<bool> {
    directory(root)?;
    match fs::symlink_metadata(root.join("transaction.json")) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => (),
        _ => return Err("journal_unresolved"),
    }
    for (link, expected) in [("current", current), ("previous", previous)] {
        // Nunca abrir o destino recebido do link. Reconstruir com o hash confiável.
        let relative = format!("releases/{}", expected.identity()?);
        let actual = fs::read_link(root.join(link)).map_err(|_| "missing_pointer")?;
        if actual.as_os_str() != std::ffi::OsStr::new(&relative) {
            return Err("wrong_pointer");
        }
        let dir = root.join(relative);
        directory(&dir)?;
        let bytes = read_json(&dir.join("manifest.json"))?;
        let local: Manifest = serde_json::from_slice(&bytes).map_err(|_| "invalid_installed")?;
        if &local != expected {
            return Err("installed_manifest_mismatch");
        }
        expected.verify(&dir, &expected.target)?;
    }
    let bytes = read_json(&root.join("status.json"))?;
    let status: Status = serde_json::from_slice(&bytes).map_err(|_| "invalid_status")?;
    if !status.ok
        || status.schema != SCHEMA
        || status.release != current.identity()?
        || status.version != current.version
        || status.target != current.target
    {
        return Err("status_mismatch");
    }
    Ok(status.restart_required)
}

fn audit(args: &[String]) -> Check<Value> {
    let target = &args[0];
    let current = package(Path::new(&args[1]), &args[2], target)?;
    let previous = package(Path::new(&args[3]), &args[4], target)?;
    let (a, b) = (current.payload(), previous.payload());
    if a.keys().ne(b.keys()) {
        return Err("different_roles");
    }
    if a == b {
        return Err("identical_payload");
    }
    let restart = args
        .get(5)
        .map(|root| inspect(Path::new(root), &current, &previous))
        .transpose()?;
    Ok(json!({
        "schema": "osaka-release-check-v1",
        "target": target,
        "current": { "version": current.version, "release": current.identity()? },
        "previous": { "version": previous.version, "release": previous.identity()? },
        "files_verified": true,
        "snapshot_verified": restart.is_some(),
        "restart_required": restart,
        "running_process_verified": false
    }))
}

fn main() -> ExitCode {
    let args: Result<Vec<_>, _> = std::env::args_os()
        .skip(1)
        .map(|arg| arg.into_string())
        .collect();
    let Ok(args) = args else {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    };
    if args.len() == 1 && (args[0] == "--help" || args[0] == "-h") {
        println!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    if !(5..=6).contains(&args.len()) {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    }
    match audit(&args) {
        Ok(report) => {
            println!("{report}");
            ExitCode::SUCCESS
        }
        Err(reason) => {
            eprintln!("{}", json!({"error": reason}));
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests;
