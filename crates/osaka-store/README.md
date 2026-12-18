# Dados por servidor · 03A

Comparador em memória da [#31](https://github.com/KyverKyvernitis/tts-bot/issues/31), seguindo o [contrato v1](https://github.com/KyverKyvernitis/tts-bot/issues/26#issuecomment-7817078401). Na raiz do workspace, os testes usam apenas documentos sintéticos.

```sh
cargo test --locked -p osaka-store
```

Para comparar com as entradas comuns, tenha o commit da coordenação disponível localmente. O exemplo lê o JSON pela entrada padrão. Nenhum checkout da outra frente é necessário.

```sh
git show 33ddc227c4e9f2f616f08a3ac047bc65d1c23569:tests/fixtures/rust-migration/v1/voice.json |
  cargo run --locked -q -p osaka-store --example compare_voice
```

O exemplo executa as escritas em ordem de `(at_ms, seq)`, entrega ao cache os campos do evento de leitura e imprime uma linha JSON por caso. A projeção das escritas é só a referência da comparação. Omitir a marca no evento de revisão 9 faz o ensaio falhar. `section_effects` conta chamadas ao consumidor simulado. A fila e o primeiro quadro ficam com as frentes 03B e 03C.

| Caso | Estado entregue à fila em 9 | Recibos por seção |
| --- | --- | --- |
| `skip-8` | TTS ligado, último desligamento em 8 | TTS em 9 |
| `birthday-after-cut` | TTS desligado, último desligamento em 8 | TTS em 8 e aniversário em 9, inclusive após perder a confirmação de TTS |

## Gravação em memória

`DashboardDocuments::apply_batch` recebe um lote de campos já validados pelo painel. O chamador verifica a permissão vigente de gerenciar o servidor no momento da aplicação. Permissão para expulsar membros, por si só, não autoriza esse lote. Em conflito, releia os dois documentos e confirme a autorização novamente.

O fuso muda `guild.timezone` e exige atualização do calendário. Só a alteração de `birthday.announce_hour` também prepara o segundo documento, `birthday_config`. As três seções recebem uma única revisão. Se a segunda etapa falhar, os dois documentos mantêm os valores iniciais. Uma nova escrita de `false` quando o TTS já estava desligado preserva a marca anterior.

## Leitura e sincronização com a fila

1. Use `Store::observe_records` para entregar os registros brutos de um servidor. Isso permite bloquear a voz inclusive quando a conversão falha. O valor tipado prevalece sobre a preferência legada. Um campo legado pode preencher uma preferência sem revisão própria. Uma alteração versionada de TTS precisa trazer o estado e a marca juntos.
2. A primeira leitura estabelece a referência sem efeitos retroativos. Legado sem carimbo de TTS começa em zero. Cada seção anunciada numa atualização precisa ter a revisão global correspondente. Uma marca omitida ao avançar TTS não equivale a zero explícito.
3. Em erro, `Store::get` ainda mostra a última imagem válida para diagnóstico. `Store::voice` devolve `Error::Suspended` até a chegada de uma imagem coerente na revisão recusada ou superior. A suspensão sobrevive à restauração do ensaio. Uma resposta atrasada não libera a promoção.
4. Na admissão e imediatamente antes do primeiro quadro, consulte `voice(guild_id)` na mesma ordem das escritas. Se a consulta falhar, suspenda a operação. Ao obter o documento, use todos os campos da mesma leitura na [fila da #36](https://github.com/KyverKyvernitis/tts-bot/pull/36).

| Campo da fila | Origem em `GuildDocument` |
| --- | --- |
| `revision` | `dashboard_revision` |
| `tts_revision` | `tts_revision()`, inclusive zero se apenas aniversário mudou |
| `enabled` | `tts_enabled` |
| `last_disabled` | `tts_last_disabled_revision` |

Na entrega de TTS, devolva ao `try_apply` o tamanho de `discarded` do recibo da fila. Sem fila, o resultado pode ser zero. Uma falha anterior ao efeito mantém a chave pendente. Após perder a confirmação, consulte `pending` e repita a mesma chave para recuperar a contagem antes de `confirm`. Efeitos já aplicados conservam o resultado. Uma entrega superada ainda sem efeito perde a validade.

O ensaio serializa uma imagem confiável do próprio `Store`. A autorização vem do chamador e a atomicidade vale para os dados em memória. Persistência, recuperação de quedas entre efeito e recibo e ordenação entre processos ainda dependem de validação conjunta. O comparador não abre conexões, não grava em MongoDB e pode ser removido sem migrar dados.
