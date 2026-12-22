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
