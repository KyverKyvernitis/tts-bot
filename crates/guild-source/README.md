# Leitura de configurações do laboratório

O pacote lê `lab.settings` na porta do MongoDB descartável de
[mongoLab](../../dashboard/backend/tests/integration/mongoLab.ts).
`MongoSource::loopback` aceita uma porta TCP positiva e conecta diretamente a
`127.0.0.1`. A base e a coleção são fixas. O leitor não recebe URI, credenciais,
caminho de dados ou endereço de produção. Só o painel publica configurações.

## Entregar um lote ao bot

Na raiz do repositório, com Rust e Cargo disponíveis, compile os dois executáveis.
Os exemplos abaixo usam o diretório de saída padrão de Cargo.

```sh
cargo build --locked -p guild-source -p bot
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
  não confirma um estado suspenso. Não existe operação de reconfirmação em JSON.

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

## Cruzar com a coordenação

Em um diretório descartável, extraia a árvore central e sobreponha somente
este pacote e o lock da entrega. O arquivo `lab/central.rs` usa métodos de
`bot` introduzidos após a base de 04A. Copie-o somente nesse ensaio.

```sh
# Na raiz, com ambos os commits disponíveis e o SHA de 04A em U1.
LAB="$(mktemp -d)"
git archive 40abc5c0bf29759a185f4482d8add61bdd2d6017 | tar -x -C "$LAB"
git archive "$U1" Cargo.lock crates/guild-source | tar -x -C "$LAB"
cd "$LAB"
cp crates/guild-source/lab/central.rs crates/guild-source/examples/central.rs
export CARGO_TARGET_DIR="$LAB/target"
```

Repita os comandos de teste e compilação no diretório descartável e acrescente
`--central` depois de `"$BIN/debug"` ou `"$BIN/release"` nas chamadas de Node.
A prova chama `Replay::refresh_from` e `Replay::reconfirm_from` com a consulta
dentro da função. A preparação de B sobrevive à contradição, mas o primeiro
quadro só começa uma vez, após reconfirmação da fonte íntegra.

Para reverter o ensaio, encerre o processo local e descarte a cópia.
A frente não instala serviços nem migra dados. Na branch de integração,
o delta reversível abrange somente `crates/guild-source` e as dependências
correspondentes em `Cargo.lock`.
