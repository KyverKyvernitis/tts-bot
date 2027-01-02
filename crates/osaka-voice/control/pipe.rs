//! Um pedido em voo por enlace. O supervisor controla a duração das operações
//! de E/S e fecha o pipe se o processo não responder. Nunca esperar no mixer.
use osaka_music::worker::control::{Error, Transport, MAX_CONTROL_BYTES};
use std::io::{BufRead, Read, Write};

pub struct Pipe<R, W> {
    input: R,
    output: W,
    usable: bool,
}

impl<R: BufRead, W: Write> Pipe<R, W> {
    pub fn new(input: R, output: W) -> Self {
        Self {
            input,
            output,
            usable: true,
        }
    }

    pub fn into_inner(self) -> (R, W) {
        (self.input, self.output)
    }
}

impl<R: BufRead, W: Write> Transport for Pipe<R, W> {
    fn exchange(&mut self, request: &[u8]) -> Result<Vec<u8>, Error> {
        if !self.usable {
            return Err(Error::Offline);
        }
        if request.len() > MAX_CONTROL_BYTES {
            return Err(Error::TooLarge);
        }
        if request.is_empty() || request.contains(&b'\n') {
            return Err(Error::Invalid);
        }
        // Uma escrita parcial pode ter chegado ao worker. Após erro ou
        // enquadramento perdido, descartar o enlace antes de consultar.
        self.usable = false;
        self.output
            .write_all(request)
            .and_then(|_| self.output.write_all(b"\n"))
            .and_then(|_| self.output.flush())
            .map_err(|_| Error::LostReply)?;

        let mut line = Vec::new();
        self.input
            .by_ref()
            .take(MAX_CONTROL_BYTES as u64 + 1)
            .read_until(b'\n', &mut line)
            .map_err(|_| Error::LostReply)?;
        if !line.ends_with(b"\n") {
            return Err(if line.len() > MAX_CONTROL_BYTES {
                Error::TooLarge
            } else {
                Error::LostReply
            });
        }
        line.pop();
        if line.is_empty() {
            return Err(Error::Invalid);
        }
        self.usable = true;
        Ok(line)
    }
}
