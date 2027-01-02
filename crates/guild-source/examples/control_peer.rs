//! Par de teste local para o cliente do Gateway. Exercita o contrato
//! de controle sem relógio de mídia e sem dispositivo de áudio.
use osaka_music::{
    admission::QueueState,
    worker::control::{serve, Operation},
};
use osaka_music::{
    mixer::Mixer,
    protocol::{Origin, Scope},
    worker::control::MAX_CONTROL_BYTES,
    worker::Worker,
};
use std::io::{self, BufRead, Read, Write};

fn main() -> io::Result<()> {
    let mut worker = Worker::open(
        Scope {
            bot_id: 41,
            guild_id: 42,
        },
        Origin {
            worker_id: "w1".into(),
            generation: 7,
        },
        Mixer::new(1.0, 1.0),
        4,
    )
    .unwrap();
    let mode = std::env::args().nth(1);
    let mut input = io::stdin().lock();
    let mut out = io::stdout().lock();
    let mut cut = None;
    loop {
        let mut buf = Vec::new();
        if (&mut input)
            .take((MAX_CONTROL_BYTES + 1) as u64)
            .read_until(b'\n', &mut buf)?
            == 0
        {
            return Ok(());
        }
        if buf.pop() != Some(b'\n') {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let now = serde_json::from_slice::<serde_json::Value>(&buf)?["sent_ms"]
            .as_u64()
            .unwrap();
        let reply = serve(&buf, now, |request| {
            let result = worker.dispatch(request.clone(), now);
            // Barreiras explícitas do roteiro das issues 57 e 58. Não há
            // thread de áudio neste processo, logo nenhum quadro pode sair.
            match request.action {
                Operation::Tts(c) if result["fresh"] == true => {
                    let on = QueueState {
                        revision: 7,
                        ..Default::default()
                    };
                    worker
                        .prepare(&c, on.admission(Some(2)), on, "test", now)
                        .unwrap();
                }
                Operation::Cancel(c) if result["fresh"] == true => {
                    worker.acknowledge_cancel(&c).unwrap();
                    cut = Some(c);
                }
                Operation::Query(_) => {
                    if let Some(c) = cut.take() {
                        worker.confirm_cancel(&c).unwrap();
                    }
                }
                _ => (),
            }
            result
        })
        .unwrap();
        match mode.as_deref() {
            Some("drop") => return Ok(()),
            Some("hang") => std::thread::sleep(std::time::Duration::from_secs(12)),
            Some("large") => out.write_all(&vec![b' '; MAX_CONTROL_BYTES + 1])?,
            Some("duplicate") => out.write_all(b"{\"ok\":true,\"ok\":false}\n")?,
            Some("wrong") => {
                let mut row: serde_json::Value = serde_json::from_slice(&reply)?;
                row["generation"] = serde_json::json!(8);
                serde_json::to_writer(&mut out, &row)?;
                writeln!(out)?;
                out.flush()?;
                continue;
            }
            _ => (),
        }
        out.write_all(&reply)?;
        writeln!(out)?;
        out.flush()?;
    }
}
