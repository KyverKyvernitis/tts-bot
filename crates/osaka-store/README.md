# Dados por servidor · 03A

Comparador em memória da [#31](https://github.com/KyverKyvernitis/tts-bot/issues/31), seguindo o [contrato v1](https://github.com/KyverKyvernitis/tts-bot/issues/26#issuecomment-7817078401). Na raiz do workspace, os testes usam apenas documentos sintéticos.

```sh
cargo test --locked --offline -p osaka-store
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
3. Quando uma leitura incompleta suspende a voz, `Store::get` mostra a última imagem válida para diagnóstico. `Store::voice` devolve `Error::Suspended` até uma mesma leitura satisfazer a revisão global e os requisitos de cada seção. Falhas e respostas atrasadas podem trazer novos indícios sem criar recibos ou alterar o cache.
4. Na admissão e imediatamente antes do primeiro quadro, consulte `voice(guild_id)` na mesma ordem das escritas. Em caso de suspensão, bloqueie a operação e invalide a [fila da #36](https://github.com/KyverKyvernitis/tts-bot/pull/36) com a revisão observada do servidor. Ao retomar, entregue todos os campos da mesma leitura.

| Campo da fila | Origem em `GuildDocument` |
| --- | --- |
| `revision` | `dashboard_revision` |
| `tts_revision` | `tts_revision()`, inclusive zero se apenas aniversário mudou |
| `enabled` | `tts_enabled` |
| `last_disabled` | `tts_last_disabled_revision` |

### Retomada após leitura incompleta

Uma primeira leitura histórica com carimbo de TTS positivo, sem anúncio de mudança de TTS e sem a marca de desligamento, pode fornecer preferências por `get`. Enquanto a marca faltar, `voice` e a aplicação de efeitos pendentes retornam `Error::Suspended`, inclusive após restaurar o Store. O legado sem carimbo positivo mantém o comportamento anterior.

Na mesma revisão, `observe`, `observe_records` ou `reconfirm_voice` podem completar **somente** a marca desconhecida com zero explícito ou um corte histórico compatível. Os demais campos precisam coincidir. A marca persiste sem novo recibo ou repetição de efeitos. Consulte `voice` mesmo se a observação devolver uma lista vazia.

Se um registro da guilda indicar um possível desligamento com revisão global ilegível, o Store exige `reconfirm_voice` com uma imagem atual da fonte. O indício não avança a revisão nem fixa um corte. Repetir o cache, completar apenas a marca antiga ou atualizar a sessão pelo bot não resolve essa dúvida. O pedido de confirmação sobrevive ao reinício.

Por servidor, o `Store` guarda a maior revisão global observada e a maior revisão exigida de cada seção pendente. A lista de mudanças exige o carimbo da revisão anunciada, inclusive quando ele falta no mapa. Um carimbo intermediário válido também conta. Perfis e registros de outro servidor não elevam esses limites. Uma imagem salva no formato anterior conserva somente o limite global que ela registrou.

| Partindo da 7 com TTS ligado | Leitura que mantém a suspensão | Correção aceita |
| --- | --- | --- |
| A 9 traz TTS 9 sem a marca de corte | A 10 traz aniversário 10, TTS 7 e corte zero | A própria 10 com aniversário 10, TTS 9 e a marca explícita |
| A 8 anuncia geral e aniversário, mas só carimba geral | A 9 traz TTS 9 e geral 8 | A própria 9 com aniversário 8 também |
| A 8 parcial informa TTS 8 desligado e corte 8 | A 9 traz todas as seções, TTS ligado e corte zero | A própria 9 com corte 8 |
| Na 8, o registro anuncia TTS, informa desligado e traz corte 8, mas o mapa ou o carimbo é inválido | A 10 traz aniversário 10, TTS 9 ligado e corte zero | A própria 10 com corte 8 |
| A 10 parcial traz TTS 9 desligado e corte 9, mas falta o carimbo de geral | A 10 continua sem geral | A primeira 10 completa com corte 8 entrega TTS 9, geral 10 e aniversário 10 |

Com carimbo TTS válido, uma marca de corte plausível exige confirmação mesmo quando falta o valor de `tts_enabled`. Se o carimbo faltar, estiver atrasado, ilegível ou no futuro, o anúncio de TTS, o valor `false` e a marca igual à revisão global precisam vir do mesmo registro para sustentar o corte naquela revisão. O carimbo inválido por si só não eleva o limite. Um salto global também não indica desligamento. A imagem parcial não produz recibos nem descartes.

Os cortes pendentes são avaliados por revisão, incluindo a marca da imagem válida em análise. Dois desligamentos exigem uma revisão intermediária para religar. Assim, entre as marcas pendentes 8 e 9 prevalece a 8, em qualquer ordem. Uma 10 pode representar novo corte. A imagem recebida precisa cobrir todas as seções exigidas e não pode rebaixar o estado já confirmado.

Na entrega de TTS, devolva ao `try_apply` o tamanho de `discarded` do recibo da fila. Sem fila, o resultado pode ser zero. Uma falha anterior ao efeito mantém a chave pendente. Após perder a confirmação, consulte `pending` e repita a mesma chave para recuperar a contagem antes de `confirm`. Efeitos já aplicados conservam o resultado. Uma entrega superada ainda sem efeito perde a validade.

### Conflito de voz na mesma revisão

Se uma imagem completa já aceita traz o valor, o carimbo de TTS e a marca de corte, uma contradição explícita desses dados na mesma revisão global suspende a voz até nova confirmação da fonte. Isso vale para `observe` e `observe_records`, inclusive se outro campo impedir a conversão do documento. O bloqueio sobrevive à serialização, a reinícios e a repetições do cache. Os recibos pendentes não executam efeitos durante a suspensão.

O Store compara o booleano explícito, a marca entre zero e a revisão global e o carimbo positivo de TTS até essa revisão. Com registros brutos, só contam os dados da origem que fornece a revisão. Um campo ausente ou ilegível, uma preferência sem revisão própria ou uma alteração isolada de prefixo, canal ou sessão não bastam para exigir essa confirmação.

Para lotes, use `observe_records` diretamente. Mesclar os documentos antes de chamar `observe` pode fazer uma preferência herdada parecer explícita e exigir uma consulta adicional à fonte.

Obtenha uma imagem atual e íntegra do servidor e chame `reconfirm_voice`. Se já chegou uma parcial 13, uma 12 coerente ainda é insuficiente. Sem conflito, a correção completa de uma leitura parcial continua pelo caminho comum. Consulte `voice` mesmo quando a observação não devolver recibos novos.

Uma atualização de outra seção precisa conservar a marca explícita do TTS versionado, inclusive quando vale zero. Se faltar a marca na 13 de aniversário, o Store preserva a 12 e aguarda a 13 completa. Depois de aceitar a 13, o TTS 12 continua vigente. Uma 12 atrasada com esse carimbo explícito e estado oposto ou corte posterior válido exige confirmação da fonte. Um carimbo já superado ou um corte anterior não substitui o estado aceito. O [consumidor de voz](../osaka-voice/README.md) invalida a fila na revisão vigente até a reconciliação.

### Reversão do comparador

Preserve o arquivo original do `Store` e entregue à versão antiga apenas uma cópia isolada. Ao retornar, restaure o original por desserialização normal. O leitor antigo pode perder `other_cuts` ao regravar a cópia. Se também processar eventos, pode eliminar a suspensão inteira. O JSON resultante pode ser idêntico a um estado antigo legítimo.

Se só restar a cópia regravada ou processada, siga estes passos.

1. Abra a cópia com `Store::from_rewritten_snapshot`. Todos os servidores restaurados aguardam confirmação individual, mesmo sem marcas. A suspensão sobrevive ao reinício. `get` serve para inspeção. Repetir o cache por `observe` ou `observe_records` não libera a voz.
2. Consulte a fonte atual do servidor e chame `reconfirm_voice(guild_id, document)` com o estado de TTS, seu carimbo e a marca de corte explícitos. A origem e a atualidade da consulta são responsabilidade do chamador. O método não distingue uma cópia idêntica passada como se viesse da fonte.
3. Respeite a revisão da cópia e os limites da suspensão, inclusive os indícios de leituras incompletas. Na mesma revisão, o documento inteiro precisa coincidir. Monte o `GuildDocument` de forma consistente, inclusive quanto a `type` e à ordem das seções. Se a fonte estiver indisponível ou houver divergência, mantenha a fila bloqueada até obter uma leitura coerente. Preserve o histórico e os recibos.
4. Após o sucesso, entregue os recibos de `pending`, inclusive quando a confirmação não criar chaves novas. Consulte `voice` antes da admissão e do primeiro quadro. Confirmar um servidor não libera os demais.

### Limites de memória

O reparo remove as marcas da suspensão resolvida. Recibos aplicados e confirmados conservam o resultado para reentrega. Uma marca antiga recebida tarde pode mudar o corte exigido. Remover marcas ou recibos por idade ou quantidade pode perder essa evidência ou duplicar um efeito.

Para uma integração na VPS de 1 GB, limite a concorrência pelos bytes em uso e processe um conjunto pequeno de servidores por vez. Planeje armazenamento durável por servidor e chave antes de retirar dados da memória. O comparador atual materializa a imagem e a lista de pendências inteiras. A paginação e a persistência ficam para a integração. Se faltar memória para uma reconciliação completa, adie a recuperação mantendo a voz suspensa.

O ensaio serializa uma imagem confiável do próprio `Store`. A autorização vem do chamador e a atomicidade vale para os dados em memória. Persistência, recuperação de quedas entre efeito e recibo e ordenação entre processos ainda dependem de validação conjunta. O comparador não abre conexões, não grava em MongoDB e pode ser removido sem migrar dados.
