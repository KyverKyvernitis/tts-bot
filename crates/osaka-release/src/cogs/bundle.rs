//! Inventário de uma versão preparada fora do processo. Não segue links.
use super::{Check, Version};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

const MAX_FILES: usize = 4096;
const MAX_BYTES: u64 = 64 * 1024 * 1024;
pub const ENTRY: &str = "hybrid/python/feedback.py";
const MANIFEST: &str = "modules.json";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Manifest {
    // Módulos habilitados para o auxiliar e suas dependências diretas.
    modules: BTreeMap<String, BTreeSet<String>>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct Impact {
    pub changed: BTreeSet<String>,
    pub affected: BTreeSet<String>,
}

pub struct Bundle {
    pub version: Version,
    files: BTreeMap<String, [u8; 32]>,
    manifest: Manifest,
}

fn walk(
    root: &Path,
    name: &str,
    files: &mut BTreeMap<String, [u8; 32]>,
    left: &mut u64,
    entries: &mut usize,
) -> Check<()> {
    if name.matches('/').count() > 16 {
        return Err("package_limit");
    }
    for item in fs::read_dir(root.join(name)).map_err(|_| "unreadable_package")? {
        *entries = entries.checked_sub(1).ok_or("package_limit")?;
        let item = item.map_err(|_| "unreadable_package")?;
        let base = item.file_name().into_string().map_err(|_| "invalid_path")?;
        if base.starts_with('.')
            || base == "__pycache__"
            || base.contains('\\')
            || base.chars().any(char::is_control)
        {
            return Err("invalid_path");
        }
        let key = if name.is_empty() {
            base
        } else {
            format!("{name}/{base}")
        };
        let kind = item.file_type().map_err(|_| "invalid_path")?;
        if kind.is_dir() {
            walk(root, &key, files, left, entries)?;
        } else if kind.is_file() {
            use std::io::Read;
            let mut file = fs::File::open(item.path())
                .map_err(|_| "unreadable_package")?
                .take(*left + 1);
            let mut hash = Sha256::new();
            let len = std::io::copy(&mut file, &mut hash).map_err(|_| "unreadable_package")?;
            *left = left.checked_sub(len).ok_or("package_limit")?;
            files.insert(key, hash.finalize().into());
        } else {
            return Err("invalid_path");
        }
    }
    Ok(())
}

pub fn valid_name(name: &str) -> bool {
    (1..=64).contains(&name.len())
        && name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'_' || c == b'-')
}

impl Bundle {
    pub fn has_help(&self) -> bool {
        self.manifest.modules.contains_key("utility")
    }

    pub fn read(root: &Path, name: &str) -> Check<Self> {
        if !valid_name(name) {
            return Err("invalid_release");
        }
        let dir = root.join("releases").join(name);
        if dir.canonicalize().ok().as_ref() != Some(&dir) {
            return Err("invalid_path");
        }
        let mut files = BTreeMap::new();
        let mut left = MAX_BYTES;
        let mut entries = MAX_FILES;
        walk(&dir, "", &mut files, &mut left, &mut entries)?;
        if !files.contains_key(ENTRY) || !files.contains_key(MANIFEST) {
            return Err("incomplete_package");
        }
        let manifest_file = dir.join(MANIFEST);
        if manifest_file
            .metadata()
            .map_err(|_| "invalid_manifest")?
            .len()
            > 65536
        {
            return Err("invalid_manifest");
        }
        let manifest: Manifest =
            serde_json::from_slice(&fs::read(manifest_file).map_err(|_| "invalid_manifest")?)
                .map_err(|_| "invalid_manifest")?;
        for (module, deps) in &manifest.modules {
            if !valid_name(module)
                || !deps.iter().all(|dep| manifest.modules.contains_key(dep))
                || !(files.contains_key(&format!("cogs/{module}/__init__.py"))
                    || files.contains_key(&format!("cogs/{module}.py")))
            {
                return Err("invalid_manifest");
            }
        }
        let mut hash = Sha256::new();
        for (path, digest) in &files {
            hash.update(path.as_bytes());
            hash.update([0]);
            hash.update(digest);
        }
        let version = Version {
            name: name.to_owned(),
            digest: format!("{:x}", hash.finalize()),
        };
        Ok(Self {
            version,
            files,
            manifest,
        })
    }

    pub fn diff(&self, other: &Self) -> Check<Impact> {
        let mut changed = BTreeSet::new();
        for path in self.files.keys().chain(other.files.keys()) {
            if self.files.get(path) == other.files.get(path) {
                continue;
            }
            // Somente os arquivos de ajuda usados pela cog habilitada. O
            // inicializador, o manifesto e as demais utilidades ficam de fora.
            let owner = match path.as_str() {
                "utility/commands/help.py"
                | "utility/help_center.py"
                | "utility/help_activity.py"
                | "shared/help_catalog.json"
                    if self.has_help() =>
                {
                    "utility"
                }
                _ => path
                    .strip_prefix("cogs/")
                    .and_then(|x| x.strip_suffix(".py"))
                    .and_then(|x| x.split('/').next())
                    .ok_or("restart_required")?,
            };
            if !self.manifest.modules.contains_key(owner) {
                return Err("restart_required");
            }
            changed.insert(owner.to_owned());
        }
        if changed.is_empty() {
            return Err("unchanged");
        }
        let mut affected = changed.clone();
        loop {
            let before = affected.len();
            for (module, deps) in &self.manifest.modules {
                if !deps.is_disjoint(&affected) {
                    affected.insert(module.clone());
                }
            }
            if affected.len() == before {
                break;
            }
        }
        if affected.iter().any(|m| {
            matches!(
                m.as_str(),
                "__init__" | "music" | "musica" | "tts" | "dashboard_sync" | "terminal_cmd"
            )
        }) {
            return Err("restart_required");
        }
        Ok(Impact { changed, affected })
    }
}
