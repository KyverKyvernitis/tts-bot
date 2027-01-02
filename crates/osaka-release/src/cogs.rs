//! Troca local de pacotes previamente preparados e confiáveis.
//! O diretório privado pertence ao supervisor. Não recebe upload nem executa Git.
mod bundle;
use bundle::{valid_name, Bundle};
pub use bundle::{Impact, ENTRY};
use serde::{Deserialize, Serialize};
use std::fs::{self, File};
use std::io::Write;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

type Check<T> = Result<T, &'static str>;

#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Version {
    pub name: String,
    digest: String,
}

#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    Apply { release: String },
    Rollback {},
    Redo {},
}

#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub operation_id: String,
    pub expected_generation: u64,
    pub change: Action,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Receipt {
    request: Request,
    impact: Impact,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct State {
    generation: u64,
    current: Version,
    previous: Option<Version>,
    redo: Option<Version>,
    last: Option<Receipt>,
    // Tentativas que já iniciaram a substituição na geração atual.
    #[serde(default)]
    rejected: Vec<Request>,
}

pub struct Store {
    root: PathBuf,
    lock_dir: File,
    state: State,
}

pub struct Plan {
    next: State,
    from: Version,
    pub impact: Impact,
}

impl Plan {
    pub fn target(&self) -> &Version {
        &self.next.current
    }
}

impl Store {
    pub fn open(root: &Path, initial: &str) -> Check<Self> {
        let root = root.canonicalize().map_err(|_| "invalid_root")?;
        let dir = File::open(&root).map_err(|_| "invalid_root")?;
        if dir.metadata().map_err(|_| "invalid_root")?.mode() & 0o077 != 0 {
            return Err("private_root_required");
        }
        // O bloqueio do diretório é liberado pelo sistema até em caso de queda.
        dir.try_lock().map_err(|_| "already_running")?;
        let status = root.join("state.json");
        let state: State = match fs::symlink_metadata(&status) {
            Ok(md) if md.is_file() && md.len() <= 256 * 1024 => {
                serde_json::from_slice(&fs::read(status).map_err(|_| "state_unreadable")?)
                    .map_err(|_| "state_corrupt")?
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => State {
                generation: 0,
                current: Bundle::read(&root, initial)?.version,
                previous: None,
                redo: None,
                last: None,
                rejected: Vec::new(),
            },
            _ => return Err("state_corrupt"),
        };
        let store = Self {
            root,
            lock_dir: dir,
            state,
        };
        store.verified_path(store.current())?;
        if !store.root.join("state.json").exists() {
            store.save(&store.state)?;
        }
        Ok(store)
    }

    fn save(&self, state: &State) -> Check<bool> {
        let tmp = self.root.join("state.new");
        match fs::remove_file(&tmp) {
            Ok(()) => (),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
            Err(_) => return Err("state_write"),
        }
        let data = serde_json::to_vec(state).map_err(|_| "state_write")?;
        if data.len() > 256 * 1024 {
            return Err("state_limit");
        }
        let mut file = File::options()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)
            .map_err(|_| "state_write")?;
        file.write_all(&data)
            .and_then(|_| file.sync_all())
            .map_err(|_| "state_write")?;
        fs::rename(tmp, self.root.join("state.json")).map_err(|_| "state_write")?;
        // Depois da troca atômica o novo estado é visível. Nunca declarar falha
        // anterior à troca só porque a sincronização do diretório falhou.
        Ok(self.lock_dir.sync_all().is_ok())
    }

    pub fn current(&self) -> &Version {
        &self.state.current
    }
    pub fn generation(&self) -> u64 {
        self.state.generation
    }

    pub fn verified_path(&self, version: &Version) -> Check<PathBuf> {
        self.verified_release(version).map(|(path, _)| path)
    }

    /// O caminho e a rota opcional vêm da mesma versão conferida.
    pub fn verified_release(&self, version: &Version) -> Check<(PathBuf, bool)> {
        let bundle = Bundle::read(&self.root, &version.name)?;
        if bundle.version != *version {
            return Err("package_changed");
        }
        Ok((
            self.root.join("releases").join(&version.name),
            bundle.has_help(),
        ))
    }

    pub fn replay(&self, request: &Request) -> Check<Option<&Impact>> {
        if !valid_name(&request.operation_id) {
            return Err("invalid_operation");
        }
        if let Some(last) = &self.state.last {
            if request.operation_id == last.request.operation_id {
                if *request != last.request {
                    return Err("operation_conflict");
                }
                return Ok(Some(&last.impact));
            }
        }
        if let Some(failed) = self
            .state
            .rejected
            .iter()
            .find(|r| r.operation_id == request.operation_id)
        {
            return Err(if failed == request {
                "already_failed"
            } else {
                "operation_conflict"
            });
        }
        if request.expected_generation != self.generation() {
            return Err("stale_generation");
        }
        Ok(None)
    }

    pub fn prepare(&self, request: Request) -> Check<Plan> {
        if self.replay(&request)?.is_some() {
            return Err("already_done");
        }
        let active = Bundle::read(&self.root, &self.current().name)?;
        if active.version != *self.current() {
            return Err("package_changed");
        }
        let mut next = self.state.clone();
        let target = match &request.change {
            Action::Apply { release } => {
                next.previous = Some(active.version.clone());
                next.redo = None;
                Bundle::read(&self.root, release)?
            }
            Action::Rollback {} => {
                let prev = next.previous.take().ok_or("no_previous")?;
                next.redo = Some(active.version.clone());
                let b = Bundle::read(&self.root, &prev.name)?;
                if b.version != prev {
                    return Err("package_changed");
                }
                b
            }
            Action::Redo {} => {
                let redo = next.redo.take().ok_or("no_redo")?;
                next.previous = Some(active.version.clone());
                let b = Bundle::read(&self.root, &redo.name)?;
                if b.version != redo {
                    return Err("package_changed");
                }
                b
            }
        };
        let impact = active.diff(&target)?;
        next.generation = next.generation.checked_add(1).ok_or("generation_limit")?;
        next.current = target.version;
        next.rejected.clear();
        next.last = Some(Receipt {
            request,
            impact: impact.clone(),
        });
        Ok(Plan {
            next,
            from: active.version,
            impact,
        })
    }

    /// Uma repetição da mesma tentativa não derruba novamente o auxiliar recuperado.
    pub fn reject(&mut self, request: Request) -> Check<bool> {
        if self.replay(&request)?.is_some() {
            return Err("already_done");
        }
        if self.state.rejected.len() >= 128 {
            self.state.rejected.remove(0);
        }
        self.state.rejected.push(request);
        self.save(&self.state)
    }

    // O chamador só promove uma versão após o teste de prontidão do auxiliar.
    pub fn commit(&mut self, plan: Plan) -> Check<bool> {
        if &plan.from != self.current()
            || self.generation().checked_add(1) != Some(plan.next.generation)
        {
            return Err("stale_generation");
        }
        if let Some(receipt) = &plan.next.last {
            self.replay(&receipt.request)?;
        }
        self.verified_path(plan.target())?;
        let durable = self.save(&plan.next)?;
        self.state = plan.next;
        Ok(durable)
    }
}
