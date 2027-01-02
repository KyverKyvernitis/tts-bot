# Gateway do laboratório híbrido

O executável `hybrid-gateway` usa o transporte simulado de [gateway.rs](src/gateway.rs),
um cliente local de MongoDB e uma sessão [BotSession](src/session.rs) por guilda.
Os clones de `MongoSource` compartilham o cliente do driver. O bot de teste tem ID
`10`. O programa não faz login nem publica comandos. O auxiliar só inicia
quando selecionado explicitamente pelo modo supervisionado. Para ensaios que
atravessam reinícios, veja [recibos persistentes](RECEIPTS.md).

## Reproduzir

Na raiz do repositório, use a versão Rust de `rust-toolchain.toml`, Node 24 e
um `mongod` local. O ensaio usa o backend do painel com dados descartáveis.
Para a comparação do ping, use um interpretador Python com discord.py 2.7.1.
A medição de CPU e memória lê `/proc` no Linux. Use diretórios de compilação
distintos ao comparar dois checkouts.

```sh
set -e
export OSAKA_TEST_MONGOD=/caminho/absoluto/mongod
export CARGO_TARGET_DIR="$(mktemp -d)"
cargo fmt --check -p guild-source -p osaka-discord
cargo clippy --locked -p guild-source -p osaka-discord --all-targets -- -D warnings
(cd dashboard/backend && npm ci --no-audit --no-fund)
python3 -B -m unittest discover -s tests -p test_ping_command.py
for perfil in debug release; do
  opt=""
  if [ "$perfil" = release ]; then opt=--release; fi
  cargo build --locked $opt -p guild-source -p bot --bins --examples
  cargo test --locked $opt -p guild-source -p osaka-discord -p bot --no-fail-fast
  BIN="$CARGO_TARGET_DIR/$perfil"
  python3 -B crates/osaka-discord/tests/aliases.py "$BIN/bot"
  python3 -B crates/bot/tests/ping/differential.py "$BIN/bot" --matrix
  (
    cd dashboard/backend
    export OSAKA_TEST_BOT="$BIN/bot" OSAKA_TEST_GUILD_SOURCE="$BIN/guild-source"
    node --import tsx ../../crates/guild-source/lab/hybrid.mjs "$BIN"
    node --import tsx ../../crates/guild-source/lab/persistent.mjs "$BIN"
    node --import tsx --test --test-concurrency=1 tests/integration/dashboard-bot-*.test.ts
  )
done
```

[hybrid.mjs](lab/hybrid.mjs) prepara `lab.settings` em standalone e réplica
de um membro e executa [hybrid.ndjson](lab/hybrid.ndjson) por etapas. Cada
linha é uma instrução do controlador local. Com o servidor descartável ativo,
prefixo `_` e guilda `1` da prova, também é possível enviar o roteiro direto.

```sh
"$BIN/hybrid-gateway" --port "$PORT" --scripted < crates/guild-source/lab/hybrid.ndjson
```

O evento `100` passa por `Replay` e gera o ping completo de mensagem.
O clique `101` emite um pedido de confirmação para o cartão `50`.
O slash `102` continua enquanto a resposta de `101` está pendente. As ações
`send` e `edit`, ou `defer` e `edit_original`, são etapas de uma única resposta
simulada. O ACK do ping é instantâneo no simulador e os indicadores do painel
são sintéticos. As latências medidas pelo controlador usam tempo real.

## Contrato com a coordenação e o adaptador

- Chame `Gateway::feed` e `Gateway::tick` no laço de recepção com o mesmo
  relógio monotônico. Use um transporte de saída não bloqueante. A sessão
  aceita apenas um identificador fictício `lab-…`. Em `RECONNECT`, preserve
  o roteador e os recibos. Em invalidação sem retomada, invoque
  `Hybrid::invalidate_access` antes de aceitar contexto novo.
- O provedor autenticado chama `Hybrid::cache` com o membro, canal, servidor,
  validade, guardas e cartão vigente. No roteiro, só a instrução `cache`
  representa esse provedor. Nunca passe a entrada bruta do Discord como
  instrução do controlador. Os eventos são exclusivamente o conteúdo de
  `frame`. O núcleo ignora alegações de privilégio no evento e no texto.
- Passe o despacho e o prazo absoluto para `Hybrid::submit`. A entrada
  do laboratório limita `ttl_ms` a 3.000 ms e inclui o tempo na fila.
  `--scripted` usa um relógio de teste que só avança com `advance_ms`.
  Sem essa opção vale o tempo de `Instant`. Verifique `Hybrid::poll`
  regularmente. Recusas são diagnósticos e nunca autorizam captura de fala.
- Se a saída contiver `request`, serialize somente esse objeto em uma linha
  UTF-8 com LF para o adaptador da #59. Guarde o ID esperado na tarefa local.
  Na volta, entregue a linha a `Hybrid::finish_feedback` com esse ID separado.
  No controlador, envie `reply_for` e `line` com o LF escapado. Só a primeira
  resposta válida e no prazo pode gerar ação. Uma resposta inválida também
  encerra a chamada. `resolve_confirmation` exige autorização atual e vínculo
  exato com o protocolo. As recusas `denied` e `unavailable` também são privadas.
  Nada nesta etapa resolve ou apaga o tópico.
- O roteiro de integração injeta respostas do auxiliar, inclusive ID e
  protocolo incorretos nos testes Rust. O socket, o processo Python e a
  supervisão pertencem às outras frentes.

## Estado e limites

O prefixo vem do Store. A primeira leitura observa o painel e valida os
campos do bot com `refresh`. Em situação estável há um `find` por pedido
admitido. Diante de nova revisão, observar e reler evita despachar com o
prefixo antigo. Falha de consulta não libera o comando. A instrução de
controle `{"reconfirm":"1"}` solicita uma leitura nova na mesma fila.
Não há substituição da configuração por dados fornecidos no evento.

O processo usa quatro trabalhadores com até 64 tarefas e 256 sessões.
Uma consulta lenta só ocupa um trabalhador. Se todos estiverem ocupados,
o avanço depende da conclusão das consultas. Há até 64 resultados de
comandos pendentes, 16 pedidos de feedback e oito reconfirmações no
controlador. A entrada tem 32 posições e a saída tem 128. Cada linha de
entrada e cada resposta do auxiliar têm limite de 64 KiB incluindo LF.
O consumidor deve drenar stdout. Saturar a saída encerra o ensaio.

Há até 1.024 contextos e 4.096 recibos de evento. No modo finito
(padrão, sem `--receipts`), IDs não são expulsos
para abrir espaço a novas ações. Ao atingir o limite, encerre o roteiro
e inicie outra sessão de laboratório. A proteção contra duplicatas cobre
a retomada no mesmo processo. O modo finito não grava recibos em disco.
A prova não cobre eleição entre máquinas, Discord real, operação contínua,
carga da VPS nem captura ou reprodução de áudio.

O teste de rajada aquece quatro guildas e mede seis grupos de 40 pings.
Os percentis vão do envio pelo controlador até a leitura da resposta. O
profiler confere as operações em `lab.settings`. O tempo de CPU é a diferença
de ticks de usuário e sistema dividida por `getconf CLK_TCK`. RSS cobre só
o receptor, antes e depois da carga.

Para reverter, encerre o ensaio e descarte a cópia de laboratório. O
[leitor anterior](README.md) e `bot --replay` continuam disponíveis. Não
há migração de dados nem mudança de dependências no lock.

## Cruzar com a cog original da #59

A branch isolada não inclui `bot::legacy`. A prova conjunta instala
[paired.rs](lab/paired.rs) como exemplo **apenas em uma cópia temporária**
com o adaptador de `6e279533`. Use um Python 3.12 em ambiente virtual com
`discord.py==2.7.1` e `pymongo` disponíveis em modo isolado. O diretório
temporário do socket deve ser privado e a máquina deve permitir AF_UNIX.

Na raiz da branch da #56, depois de definir `OSAKA_TEST_MONGOD` como acima,
use o roteiro a seguir. A forma `--fixtures` mede a compatibilidade lógica
sem o socket. Remova essa opção para testar o transporte Unix.

```sh
set -e
U4=6e279533b587aebf5c117f0a7c64367a1ddc9fef
git fetch --no-tags origin "$U4"
PAR="$(mktemp -d)"
git archive HEAD | tar -x -C "$PAR"
git archive "$U4" crates/bot/src/lib.rs crates/bot/src/legacy \
  crates/bot/tests/legacy_gateway.ndjson hybrid/python | tar -x -C "$PAR"
(
  cd "$PAR"
  export CARGO_TARGET_DIR="$PAR/target"
  export OSAKA_TEST_PYTHON="$(command -v python3)"
  cp crates/guild-source/lab/paired.rs crates/guild-source/examples/gateway_pair.rs
  (cd dashboard/backend && npm ci --no-audit --no-fund)
  for perfil in debug release; do
    opt=""
    if [ "$perfil" = release ]; then opt=--release; fi
    cargo build --locked $opt -p guild-source --example gateway_pair
    (cd dashboard/backend && node --import tsx ../../crates/guild-source/lab/paired.mjs \
      "$CARGO_TARGET_DIR/$perfil" --fixtures)
  done
)
```

Ambos os modos passam por `Gateway`, `Hybrid`, MongoDB, validação com
`FeedbackRequest::parse` e conferência final da ação no núcleo. Exercitam os
oito pedidos do User 4, incluindo o protocolo literal `FDB-000045` e o fórum
de outra guilda. Cada reentrega é recusada. O primeiro slash passa antes
de o núcleo retirar a resposta do primeiro clique.

- Com `--fixtures`, [paired.py](lab/paired.py) entrega os bytes de cada
  pedido a um `asyncio.StreamReader` em memória e chama `Server.receive`
  de `hybrid/python/feedback.py`. A cog original restaura suas views
  e usa documentos locais do ensaio. A sonda não mede o socket nem a
  fila de `LegacyBridge`.
- Sem a opção, [paired.mjs](lab/paired.mjs) inicia o auxiliar original em
  diretório privado. Uma única `LegacyBridge` recebe `submit` e o consumidor
  dedicado aguarda `Pending::wait`. A bancada confere o PID e a contagem
  do auxiliar. Se AF_UNIX estiver indisponível, essa prova falha explicitamente.

A cópia em `$PAR` pode ser descartada ao final. Nenhum desses passos requer
mudar a branch do User 4 ou a entrada principal do bot.
