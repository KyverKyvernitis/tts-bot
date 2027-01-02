//! #56. Arquivos reais em diretórios descartáveis, sem tráfego de rede.
use bot::receipts::{Reject, Window, CAPACITY, RETENTION_MS};
use guild_source::journal::{Journal, Record, State::*};
use std::{
    fs,
    io::ErrorKind,
    path::PathBuf,
    sync::atomic::{AtomicUsize, Ordering},
    time::Duration,
};

struct Lab(PathBuf);

impl Lab {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let serial = NEXT.fetch_add(1, Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!("guild-wal-{}-{serial}", std::process::id()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    fn open(&self) -> (Journal, Vec<Record>) {
        Journal::open(&self.0).unwrap()
    }
}

impl Drop for Lab {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn pending(event: u64, at_ms: u64) -> Record {
    Record {
        event,
        signature: !event,
        at_ms,
        state: Pending,
    }
}

fn done(event: u64, at_ms: u64) -> Record {
    Record {
        state: Done,
        ..pending(event, at_ms)
    }
}

fn append(journal: &Journal, records: &[Record]) {
    let replies: Vec<_> = records
        .iter()
        .map(|r| journal.try_append(*r).unwrap())
        .collect();
    for reply in replies {
        reply.recv_timeout(Duration::from_secs(5)).unwrap().unwrap();
    }
}

#[test]
fn uncertain_is_finalized_once_and_expiry_does_not_raise_the_floor_prematurely() {
    let lab = Lab::new();
    let (journal, empty) = lab.open();
    assert!(empty.is_empty());
    let uncertain = Record {
        state: Uncertain,
        ..pending(5, 12)
    };
    // O receptor de 5 desaparece. A falta de Done impede uma nova execução.
    drop(journal.try_append(pending(5, 9)).unwrap());
    append(
        &journal,
        &[pending(10, 10), pending(100, 10), done(100, 11)],
    );
    drop(journal.try_append(done(10, 12)).unwrap());
    drop(journal);
    // Simule interrupção antes de uma troca atômica.
    fs::write(lab.0.join("receipts.next"), b"copia incompleta").unwrap();
    let (journal, records) = lab.open();
    assert_eq!(journal.latest_ms(), 12);
    assert_eq!(records, [done(100, 11), uncertain, done(10, 12)]);
    let at = 11 + RETENTION_MS;
    append(&journal, &[pending(101, at), done(101, at)]);
    journal.close().unwrap();

    let (journal, records) = lab.open();
    assert_eq!((journal.floor(), journal.latest_ms()), (0, at));
    // O 100 expirou antes dos IDs menores. Ainda ocupa memória, mas não
    // pode ser admitido novamente nem tornar um ID tardio inédito inválido.
    assert_eq!(
        records,
        [done(100, 11), uncertain, done(10, 12), done(101, at)]
    );
    let window = Window::restore(
        journal.floor(),
        records.iter().map(|r| (r.event, r, Some(r.at_ms))),
    )
    .unwrap();
    assert_eq!(window.check(100, at), Err(Reject::Stale));
    assert_eq!(window.check(5, at), Err(Reject::Retained));
    assert_eq!(window.check(50, at), Ok(()));
    append(&journal, &[pending(50, at + 1), done(50, at + 1)]);
    journal.close().unwrap();
    let (journal, records) = lab.open();
    assert_eq!(journal.floor(), 5);
    assert_eq!(
        records,
        [done(100, 11), done(10, 12), done(101, at), done(50, at + 1)]
    );
}

#[test]
fn compacted_window_keeps_pending_below_the_floor_and_completion_order() {
    let lab = Lab::new();
    let (journal, _) = lab.open();
    let end = CAPACITY as u64 + 500;
    append(&journal, &[pending(1, 1)]);
    let mut batch = Vec::new();
    for id in 2..=end {
        batch.extend([pending(id, id), done(id, id)]);
        if batch.len() == 64 {
            append(&journal, &batch);
            batch.clear();
        }
    }
    append(&journal, &batch);
    journal.close().unwrap();
    let path = lab.0.join("receipts.wal");
    // Verifique a compactação em execução antes de nova abertura.
    assert!(fs::metadata(&path).unwrap().len() < (2 * end - 1) * 32);
    let (journal, records) = lab.open();
    assert_eq!(
        (journal.floor(), journal.latest_ms(), records.len()),
        (501, end, CAPACITY)
    );
    let mut expected: Vec<_> = (502..end).map(|id| done(id, id)).collect();
    expected.push(Record {
        state: Uncertain,
        ..pending(1, end)
    });
    expected.push(done(end, end));
    assert_eq!(records, expected);
}

#[test]
fn no_reinitialization_after_corruption_or_loss_of_one_file() {
    let lab = Lab::new();
    let (journal, _) = lab.open();
    assert_eq!(
        Journal::open(&lab.0).err().unwrap().kind(),
        ErrorKind::WouldBlock
    );
    append(&journal, &[pending(u64::MAX, 10), done(u64::MAX, 11)]);
    journal.close().unwrap();
    let path = lab.0.join("receipts.wal");
    let original = fs::read(&path).unwrap();
    // Inclui cabeçalho, corpo, rodapé e a remoção de um registro inteiro.
    for offset in 0..original.len() {
        let mut changed = original.clone();
        changed[offset] ^= 1;
        for broken in [&original[..offset], &changed] {
            fs::write(&path, broken).unwrap();
            assert!(Journal::open(&lab.0).is_err(), "offset {offset}");
            assert_eq!(fs::read(&path).unwrap(), broken);
        }
    }
    fs::remove_file(&path).unwrap();
    assert!(Journal::open(&lab.0).is_err());
    fs::write(&path, &original).unwrap();
    fs::remove_file(lab.0.join("receipts.lock")).unwrap();
    assert!(Journal::open(&lab.0).is_err());
}

#[test]
fn an_impossible_transition_never_acknowledges_a_result() {
    for bad in [
        pending(17, 10),
        done(17, 9),
        done(18, 10),
        Record {
            signature: 1,
            ..done(17, 11)
        },
    ] {
        let lab = Lab::new();
        let (journal, _) = lab.open();
        append(&journal, &[pending(17, 10)]);
        let reply = journal.try_append(bad).unwrap();
        assert!(reply.recv_timeout(Duration::from_secs(5)).unwrap().is_err());
        assert!(journal.close().is_err());
        let (_, records) = lab.open();
        assert_eq!(
            records,
            [Record {
                state: Uncertain,
                ..pending(17, 10)
            }]
        );
    }
}
