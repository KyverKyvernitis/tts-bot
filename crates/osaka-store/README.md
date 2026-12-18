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

O exemplo executa as escritas em ordem de `(at_ms, seq)`, confronta cada leitura com a revisão correspondente e imprime uma linha JSON por caso. `section_effects` conta chamadas ao consumidor simulado. A fila e o primeiro quadro ficam com as frentes 03B e 03C.

| Caso | Estado entregue à fila em 9 | Recibos por seção |
| --- | --- | --- |
| `skip-8` | TTS ligado, último desligamento em 8 | TTS em 9 |
| `birthday-after-cut` | TTS desligado, último desligamento em 8 | TTS em 8 e aniversário em 9, inclusive após perder a confirmação de TTS |

## Como usar a leitura

1. `GuildDocument::from_records` recebe os documentos de um servidor. As chaves de `type=guild` prevalecem sobre as legadas antes de aplicar os padrões. O ID mantém a representação de entrada. `to_bson_long` verifica se o inteiro cabe em 64 bits com sinal. O ensaio não conecta ao MongoDB.
2. `advance` projeta uma escrita de seção já autorizada. O chamador fornece a revisão esperada. Em conflito, deve reler. Apenas a transição de ligado para desligado move a marca.
3. `Store::observe` recebe a imagem confirmada. A primeira leitura estabelece a referência. Revisões ausentes valem zero. Uma revisão posterior precisa trazer a marca da seção correspondente. Uma leitura incompleta pode ser corrigida sem perder a notificação.
4. A fila recebe `guild_id`, `tts_enabled`, `dashboard_revision` e `tts_last_disabled_revision` do mesmo documento. Para o despacho, `bot_prefix()` fornece o prefixo efetivo. A última lista de seções alteradas sozinha pode ocultar um desligamento entre consultas.
5. Consulte `pending` após restaurar a imagem. `try_apply` guarda a contagem, inclusive zero. Em caso de falha antes do efeito, a entrega segue pendente. Repita a mesma chave até `confirm`. Uma chave superada ainda sem aplicação deixa de ser válida. Uma chave aplicada conserva o resultado anterior.

O ensaio serializa uma imagem confiável do próprio `Store`. Os recibos duram pelo tempo do ensaio. Uma falha entre um efeito externo e a gravação do resultado ainda depende de um consumidor idempotente e de persistência verificada. Remover o comparador dispensa migração de estado.
