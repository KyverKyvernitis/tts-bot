# Consumidor de voz por servidor · 03A

`VoiceConsumer` coordena o [Store](../osaka-store/README.md) e uma `GuildQueue` por servidor com trabalho em andamento. A biblioteca roda em memória. Os testes usam registros sintéticos, sem Discord, banco, síntese ou reprodução.

```sh
cargo test --offline --locked -p osaka-voice
cargo test --offline --locked --release -p osaka-voice
```

## Ordem da operação

1. Crie o consumidor com a capacidade da fila do chamador. Entregue os registros brutos de um único servidor a `observe_records`. A primeira imagem válida estabelece a referência. As observações seguintes podem produzir chaves de várias seções. A biblioteca aplica automaticamente apenas o efeito de TTS.
2. Para reler prefixo, canal ou sessão, passe a busca da fonte a `read_bot_records` ou, se ela já retorna um documento tipado, a `read_bot`. O consumidor inicia a consulta no Store antes de chamar a função. Entregue a resposta opaca a `finish_bot_read` uma vez. Uma nova consulta, uma observação do painel ou um reinício pode ter invalidado a resposta.
3. Em `Conflict`, descarte a resposta. Uma consulta superada e uma revisão mais nova podem devolver o mesmo erro. Consulte o painel novamente e entregue seus registros atuais a `observe_records`. A releitura do bot nunca confirma a voz. Uma resposta de escrita perdida pede nova leitura da fonte.
4. Em suspensão, a fila conserva a reserva e as pendências. Uma imagem parcial sem conflito pode ser reparada pela observação comum. Para resolver um conflito, passe a `reconfirm_voice` uma função que busque a imagem atual e íntegra. O consumidor volta a observar a fila mesmo se a confirmação não gerar chaves.
5. Use `admit`, `reserve` e `prepared`. Chame `try_start` no primeiro quadro consumido, sob a mesma ordem exclusiva das observações. A admissão e a partida consultam `Store::voice` novamente. Use `finish` para a fala iniciada e `abort` para uma reserva que falhou antes de iniciar. A reserva mantém a identidade da fila de origem mesmo se outra fila usar o mesmo token.

[Prova de ponta a ponta](tests/critical_path.rs) · [Releituras e registros incompletos](tests/bot_reads.rs) · [Respostas invertidas, reinício e liberação](tests/order.rs).

## Entrega, reinício e memória

- Confira as chaves TTS de `store().pending(id)` mesmo quando a observação não devolver chaves novas. Para cada uma, `deliver(&key)` recupera a contagem original de descartes via `Store::try_apply`. No recebimento, registre o resultado e chame `confirm(&key)`. Uma repetição consulta o recibo. As demais seções ficam no Store para seus consumidores.
- Para uma imagem gerada pelo próprio Store, serialize `store()` e restaure com `VoiceConsumer::from_store`. Se outra versão regravou a cópia, use antes `Store::from_rewritten_snapshot` e reconfirme cada servidor. A fila, as reservas e as consultas em trânsito são voláteis. Os recibos e as suspensões permanecem na imagem do Store.
- `release_idle` libera a fila se ela estiver vazia, sem fala atual, reserva, suspensão ou recibo de TTS aguardando confirmação. Guarde os tokens descartados antes de confirmar. O Store conserva a contagem para reentregas. O histórico de recibos cresce com as revisões, mesmo sem filas ativas.

## Limites

O chamador responde pela procedência e atualidade da fonte. Prefira registros brutos para preservar indícios de revisão e corte em uma imagem malformada. Se uma conversão externa retornar apenas erro de documento, revisão ou ID inválido, o consumidor exigirá confirmação direta. Uma falha de transporte sem dados não informa uma nova revisão.

O modelo é síncrono e tem um único dono. A confirmação do primeiro quadro, o efeito e seu recibo são decisões em memória. Persistência entre processos, recuperação de uma interrupção entre o efeito e a gravação e consumo por um executor de áudio real exigem integração própria.

## Controle da fala na sessão híbrida · #57 × #58

O [adaptador](control/mod.rs) é um módulo Rust para o ponto de composição que conhece
`osaka_voice`, `osaka_music` e `serde_json`. Importe-o por caminho como em
[paired.rs](tests/control/paired.rs). A biblioteca de voz expõe diretamente as
[consultas e provas da sessão](src/session/control.rs). A composição separada
evita uma dependência circular e preserva o lock do workspace.

1. No núcleo, crie um `VoiceControl::new(scope, origin)` por bot e guilda em uma origem nova.
   Use `intent(&playback, &command, now_ms, &mut transport)`. O token da reserva
   acompanha o comando no registro local. O campo `token` da resposta geral pertence
   à música. Partes sucessivas do mesmo pedido têm comandos e reservas diferentes.
2. No worker, aplique os registros do painel à mesma `VoiceSession` que admite,
   prepara e consome a fala. Passe a `Worker::prepare` o par devolvido por
   `authorization(&voice, &playback, &command)`. Ele contém o carimbo da admissão
   original e a imagem atual. Aplique `snapshot(&voice)` em `Worker::observe_queue`
   após mudanças. O primeiro quadro só parte dentro de `VoiceSession::consume`.
   Enquanto A toca, B pode ter um leitor preparado. Somente após o término de A e
   nova validação da reserva cabe a intenção de B. Desligar o painel descarta B e
   preserva A. O fim natural mantém a reserva válida para o próximo consumo.
3. Para limpar, o núcleo envia `cancel(&playback, id, deadline_ms, now_ms, transport)`.
   No worker, associe o pedido ao comando original e aplique `accept_cancel` antes
   de `Worker::acknowledge_cancel`. O corte também descarta a próxima reserva.
   Mesmo se a fila foi limpa sem alvo antes do primeiro quadro, só encaminhe
   `Worker::confirm_cancel` após `prove_cancel` comprovar o terminal do leitor.
4. Troque o enlace conservando o cliente e o executor. Uma repetição idêntica da
   intenção ou do corte consulta o registro local. Para obter evidência nova use
   `query(&playback, id, deadline_ms, now_ms, transport)` com o relógio do cenário.
   O prazo da consulta é independente do prazo da fala. Só um recibo terminal
   correlacionado libera outra fala ou a troca de origem. `state` lê evidência
   guardada, inclusive de uma geração anterior.

[Pipe](control/pipe.rs) aceita um leitor com buffer e um escritor. Um pedido por
vez, até 65.536 bytes de JSON mais LF em cada direção. O LF fica fora do hash.
A leitura PCM e o mixer ficam no worker. O supervisor é responsável pelo prazo
da E/S bloqueante e pelo fechamento do enlace com erro. Não execute E/S de
controle na rotina de renderização.

**Limites do laboratório.** O histórico de mutações cresce com o ensaio e vive
em memória. Se o núcleo perder o histórico, impeça a reutilização da origem e dos
IDs. A consulta identifica o comando por IDs e não carrega o texto anterior.
Uma negativa de conflito perdida nesse cenário pode deixar um recibo antigo
indistinguível. Para retomar, recupere o registro original ou resolva a sessão
anterior e estabeleça uma geração nova. Uma desconexão, um prazo vencido ou
o desaparecimento do processo não comprovam término.

### Reprodução local

Da raiz do workspace com Rust, FFmpeg e dependências em cache, execute em
uma cópia descartável. O script usa Cargo com `--offline --locked` e compila
o teste conjunto com `rustc`. O segundo argumento opcional filtra por
`wire::`, `session::` ou `disconnect::`.

```sh
sh crates/osaka-voice/tests/control.sh debug
sh crates/osaka-voice/tests/control.sh release
```

O [filho de teste](tests/control/peer.rs) usa `Worker::serve` com relógio
determinístico e sem áudio. Compara os cinco [pedidos](tests/control/fixtures/requests.jsonl)
e [respostas](tests/control/fixtures/replies.jsonl) integrais. Os testes de
[sessão](tests/control/session.rs) e [desconexão](tests/control/disconnect.rs)
usam o leitor FFmpeg local, PCM sintético e o mixer da #58 no mesmo processo.
O processo persistente da #58 e a integração central de Atlas têm validação própria.

### Cruzamento com o processo persistente da #58

Em uma cópia descartável contendo também `crates/osaka-music/` de
[`dd6f96e0`](https://github.com/KyverKyvernitis/tts-bot/commit/dd6f96e0a68dd292b42ead7edb411045e8a61644),
execute os comandos abaixo. Também é possível passar o caminho de um binário
já compilado em `MIXER_WORKER` ao segundo comando de cada perfil.

```sh
for profile in debug release
do
  sh crates/osaka-music/lab/worker.sh "$profile" build
  sh crates/osaka-voice/tests/control.sh "$profile" process
done
```

Esse modo inicia o filho com `--manual`, usa diretórios temporários exclusivos
e confere os arquivos de captura depois da saída do processo. Os cinco pedidos
com início em 80 ms reproduzem literalmente as três primeiras respostas.
O worker já confirmou o corte antes da primeira amostra na consulta de 60 ms.
O par de referência posterga a prova até 80 ms. O ensaio confere a diferença e
os demais campos, inclusive o hash.

Nos quatro traços com música, o cliente perde uma resposta após o efeito e
recupera o resultado por consulta. A captura contém 1.800 quadros por traço.
O processo atual admite uma parte sintética. A recusa `unsupported_source`
ocorre antes da admissão. A resposta `uncertain` da geração seguinte mantém
o pedido bloqueado. A prova de múltiplas partes usa a sessão e o mixer no
laboratório pareado da #57.
