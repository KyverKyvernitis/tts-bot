# Leitura de configurações do laboratório

O pacote lê `lab.settings` na porta do MongoDB descartável de
[mongoLab](../../dashboard/backend/tests/integration/mongoLab.ts).
`MongoSource::loopback` aceita uma porta TCP positiva e conecta diretamente a
`127.0.0.1`. A base e a coleção são fixas. O leitor não recebe URI, credenciais,
caminho de dados ou endereço de produção. Só o painel publica configurações.

O [ensaio do Gateway híbrido](HYBRID.md) acrescenta o cache de permissões,
a fila por guilda, o ping e o clique de feedback.

## Consultar dentro do processo Rust

Na raiz, compile os binários. Para o exemplo, use a porta da instância
descartável de `mongoLab` e o ID de uma guilda já preparada no ensaio.
Cada linha de entrada solicita uma decisão e gera uma linha de resposta.

```sh
cargo build --locked -p guild-source -p bot --bins
target/debug/bot-mongo --port "$PORT" <<'NDJSON'
{"op":"observe","guild_id":"9007199254740993"}
{"op":"refresh","guild_id":"9007199254740993"}
{"op":"reconfirm","guild_id":"9007199254740993"}
{"op":"status","guild_id":"9007199254740993"}
NDJSON
```

`bot-mongo` conserva um cliente e uma instância de `Replay` até o fim da
entrada. Comece com `observe`. As três operações de leitura só aceitam
`op` e `guild_id`. Uma leitura admitida faz um único `find`. O bot pode
recusar `refresh` antes da busca quando falta uma observação inicial.
`status`, os comandos e os eventos de voz usam o estado da mesma sessão,
sem buscar um novo lote. Consulte `ok` e o estado também nas recusas.
Uma entrada malformada, uma chave repetida no objeto principal ou o envio
de `records` encerra a sessão com erro.

A entrada aceita até 256 KiB por linha e 16 MiB por sessão, incluindo
as quebras de linha. Uma thread recebe as linhas em uma fila de quatro
posições. O consumidor executa o driver síncrono fora do laço assíncrono
e responde em ordem. O primeiro quadro não ultrapassa uma consulta
pendente. Uma busca lenta também atrasa as linhas seguintes de outras
guildas. Este executável serve ao laboratório local.

## Comparar com o caminho anterior

O leitor avulso e o replay continuam disponíveis separadamente.

```sh
target/debug/guild-source --port "$PORT" observe "$GUILD_ID"
target/debug/guild-source --port "$PORT" refresh "$GUILD_ID"
```

No ensaio do painel use `new URL(lab.options.mongoUri).port` como `PORT` e
o ID decimal como `GUILD_ID`. Verifique o código de saída do leitor. Encaminhe
cada linha original de stdout, com a quebra de linha, ao **mesmo processo**
`target/debug/bot --replay` durante o histórico. Confira cada resposta, inclusive
`ok=false`. Em erro de conexão ou de conversão BSON, o leitor termina com erro
sem emitir uma imagem parcial. Interrompa o ensaio se faltar uma linha. O
limite por evento é de 256 KiB, e o bot aceita 16 MiB por reprodução.

O filtro usa o `guild_id` como BSON Long positivo, `user_id` nulo ou ausente
e `type` igual a `guild`, vazio, nulo ou ausente. O leitor remove somente
`_id` na projeção. A ausência de uma marca de TTS é diferente de zero.
IDs longos como os da guilda e do canal seguem em strings decimais. O UUID
da sessão mantém o tipo recebido e uma revisão inteira continua numérica.
Repassar o JSON original evita arredondamento ou alteração de tipo em
intermediários JavaScript.

## Leitura nativa

- `observe` entrega todos os registros selecionados ao `VoiceConsumer`.
  O Store decide a precedência entre o documento tipado e o legado. Uma
  linha malformada pode coexistir com um indício de desligamento no lote.
- `refresh` pede o marcador de leitura antes de consultar o banco e consome
  a resposta em `finish_bot_read`. Serve para campos do bot na mesma revisão,
  inclusive após perder a resposta de uma escrita de prefixo ou de sessão.
- `reconfirm` exige uma nova consulta integral. O consumidor só pode retomar
  a fala se o Store aceitar a imagem para a guilda pedida. Se a montagem da
  imagem falhar, o lote original volta ao observador. Falha de transporte
  não confirma um estado suspenso. Em `bot-mongo` o pedido aciona a fonte
  dentro do processo. O protocolo de `bot --replay` continua sem essa operação.

Uma implementação de `Source` precisa garantir a procedência dos dados. O Store
não detecta uma cópia de cache apresentada como leitura nova. `MongoSource`
não mantém cache, lê com maioria e descarta a resposta se o cursor falhar.
A prova de replica set usa um membro local. Não cobre eleição entre máquinas.

## Reproduzir

A partir da raiz, com Node 24, um executável local de `mongod` e o lock do
backend, use os comandos abaixo. A variável `OSAKA_TEST_MONGOD` é opcional
se `mongod` já estiver no PATH. O script falha se não puder executar os binários.

```sh
cargo fmt --check -p guild-source
cargo clippy --locked -p guild-source --all-targets -- -D warnings
cargo test --locked -p guild-source -p bot
cargo test --locked --release -p guild-source -p bot
cargo build --locked -p guild-source -p bot --bins --examples
cargo build --locked --release -p guild-source -p bot --bins --examples

export OSAKA_TEST_MONGOD=/caminho/absoluto/mongod
BIN="$(cd "${CARGO_TARGET_DIR:-target}" && pwd)"
cd dashboard/backend
npm ci --no-audit --no-fund
node --import tsx ../../crates/guild-source/lab/mongo.mjs "$BIN/debug"
node --import tsx ../../crates/guild-source/lab/mongo.mjs "$BIN/release"
```

O laboratório cria e remove uma instância standalone e um replica set.
A preparação usa dados sintéticos e simula a troca de sessão pelo bot.
As mudanças de TTS e aniversário passam pelo serviço real do painel.
O teste compara os documentos antes e depois das leituras, reinicia o
banco e comprova a falha do leitor após o encerramento.

Cada topologia testa 7 → 8 → 9 e 7 → 9. A continua tocando, B e C são
descartadas uma vez. A nova entrega do recibo devolve 2 e preserva D.
A edição de aniversário exige transação. Em standalone, a recusa preserva
a revisão 9. No replica set, o painel chega à 10 com TTS na 9 e corte na 8.

## Testar a integração do lote 04

O Cargo já compila `lab/central.rs` como exemplo `central` na árvore conjunta.
Para conferir também a voz e o cancelamento no mesmo processo do bot, use o
diretório `dashboard/backend` e as variáveis da etapa anterior. O ensaio
persistente mede a memória no Linux com `/proc`. Confira se não houve
testes ignorados.

```sh
(
  set -e
  for perfil in debug release; do
    export OSAKA_TEST_BOT="$BIN/$perfil/bot"
    export OSAKA_TEST_GUILD_SOURCE="$BIN/$perfil/guild-source"
    node --import tsx ../../crates/guild-source/lab/mongo.mjs "$BIN/$perfil" --central
    node --import tsx --test --test-concurrency=1 tests/integration/dashboard-bot-*.test.ts
    node --import tsx ../../crates/guild-source/lab/persistent.mjs "$BIN/$perfil"
  done
)
```

O exemplo central chama `Replay::refresh_from` e `Replay::reconfirm_from` com a consulta
dentro da função. A preparação de B sobrevive à contradição, mas o primeiro
quadro só começa uma vez, após reconfirmação da fonte íntegra.

Em cada topologia, `persistent.mjs` compara 58 respostas do painel e de
`_clear` nas duas ordens de chegada do corte. Depois mede a mesma sessão
e o leitor avulso ligado a outro replay. Após seis leituras de aquecimento
por caminho, o teste compara 40 respostas alternando `observe` e `refresh`.
A mediana e o p95 medem o tempo entre enviar o pedido e receber a resposta,
incluindo a abertura de cada leitor avulso. A janela do profiler de
`lab.settings` exige apenas `find`. São 40 no caminho anterior e 41 no
novo, que também executa um `reconfirm` e um `status` fora da cronometragem.
`connections.totalCreated` inclui as conexões de monitoramento do servidor.
`VmRSS` mede o processo nativo antes e depois dessa janela.

Outra sessão usa duas guildas com IDs vizinhos acima de 2⁵³. O teste
interrompe e reinicia somente o banco temporário, verifica a reserva no
mesmo PID do bot e confere os documentos entre as intervenções do cenário.
Também cobre a troca de prefixo, a repetição de mensagens e o desligamento
do TTS pelo painel antes do primeiro quadro.

Para reverter o ensaio, encerre o processo local e descarte a cópia ou
volte a usar o leitor avulso com `bot --replay`.
A frente não instala serviços nem migra dados. Na branch de integração,
o delta reversível abrange somente `crates/guild-source` e as dependências
correspondentes em `Cargo.lock`.
