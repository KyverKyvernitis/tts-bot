# Como conferir as cogs do Osaka

O [inventário gerado](INVENTARIO.md) usa a [referência Python de leitura](https://github.com/KyverKyvernitis/tts-bot/tree/c8a182559f5fe5c012db4bb0536e289731ae3a21). A classificação considera a base Rust `9ad1bd7b` e a abertura de ajuda da continuação da [#59](https://github.com/KyverKyvernitis/tts-bot/issues/59). Todos os resultados são de laboratório.

## Reprodução

Na raiz do repositório, use Python 3.12 com discord.py 2.7.1, motor, Pillow, psutil, requests, edge-tts e gTTS. A sonda de troca usa Linux e psutil 6 ou posterior. O objeto Git precisa estar disponível localmente. Quem já tem o arquivo extraído da referência pode apontar `REF` para a raiz dessa cópia.

```sh
REF=$(mktemp -d)
git archive c8a182559f5fe5c012db4bb0536e289731ae3a21 -- \
  bot.py config.py db.py 'cogs/*.py' 'utility/*.py' 'osaka_cd/*.py' 'shared/*.json' |
  tar -x -C "$REF"
python3 -I -B hybrid/python/inventory/generate.py --reference "$REF" --check
OSAKA_TEST_PYTHON_REFERENCE="$REF" python3 -I -B hybrid/python/tests/test_inventory.py -v
```

Sem `--check`, o comando de geração escreve `INVENTARIO.md`. Use `--json` para obter os dados no stdout, inclusive arquivo e linha de cada callback. O aviso `[cd_catalog] catálogo inicial recusado: FileNotFoundError` vem de `cogs/tts/melodies.py` ao usar o catálogo de reserva. Os ativos musicais ficaram fora da coleta. O teste não reproduz áudio.

A descoberta por `python3 -I -B -m unittest discover -s hybrid/python/tests -p test_inventory.py` executa três verificações locais mesmo sem a variável. Nesse caso, as quatro que registram a referência são marcadas como ignoradas. Uma cópia configurada e divergente é erro.

## Como ler o resultado

1. `collect.py` copia 553 arquivos para uma pasta privada, recusa links e confere um SHA-256 do conjunto antes de importar a aplicação. Em ordem de caminho, soma ao hash o caminho relativo UTF-8, um byte zero e os 32 bytes do SHA-256 do conteúdo. A coleta limpa o ambiente e bloqueia conexões, resolução de nomes, abertura de portas e subprocessos pelos eventos de auditoria do Python. A entrada deve ser a árvore confiável indicada acima.
2. Do `bot.py` verificado, só são executadas as constantes de descoberta, a normalização de nomes e as duas funções de descoberta do `BotLocal` (linhas 173–181, 204 e 506–555). O próprio discord.py executa os `setup` em ordem num único `commands.Bot` local, registra as cogs e confirma nomes, aliases, grupos e listeners. Os pacotes `birthday` e `welcome` prevalecem sobre os arquivos homônimos vazios. `terminal_fun` é auxiliar. O pacote `tts` dá lugar a duas extensões explícitas. A regra histórica de `gincana` aponta para `games`.
3. A bancada preserva `Cog.__new__` e a injeção de comandos herdados. Suprime construtores das cogs, `cog_load`, `cog_unload`, roteador de áudio e início do coordenador de arquivo. Não chama `BotLocal.setup_hook`, login, sincronização remota nem MongoDB. O resultado confirma o registro local. O êxito do boot de produção ainda depende desses serviços, das configurações, das cargas opcionais e do tratamento de falhas em `_load_extension_safely`.
4. `surface.py` examina a árvore sintática de cada domínio, inclusive funções condicionais. Atribui `terminal_fun` a `terminal_cmd`, os comandos, status e arquivos `help_*` de `utility/` à Utility e os auxiliares TTS à `tts.cog`. Exclui testes e o runtime do telefone. As dependências listadas são os imports absolutos fora da biblioteca padrão e consultas literais a `get_cog`. Os resumos de estado vêm de leitura dos domínios. Há chamadas indiretas, importações tardias e módulos opcionais.
5. Classes de interface são indícios por nome das bases conhecidas, subclasses no mesmo arquivo e `ControlCard`. As expressões `custom_id` são as dos argumentos nomeados. Há também IDs automáticos, valores calculados, classes externas e callbacks atribuídos em execução. Agendamentos incluem `create_task`, `ensure_future`, `_schedule_tts_background`, `_supervisor.create` e ciclos `tasks.loop`. Cada linha identifica um ponto de código. O número de tarefas vivas, controles exibidos ou views restauradas depende dos dados.

## Alcance das rotas

| Estado no laboratório | Entrada e evidência | Limite |
|---|---|---|
| Rust | Mensagem de ping e `/ping` em `crates/bot/src/commands.rs` e `ping.rs`. Limpeza da fila pelo controle `clear` em `commands.rs` e `voice.rs`. | Pings com painel no replay e limpeza autorizada da fila. |
| Ponte | `help.open` usa os callbacks de `utility/commands/help.py` para mensagem e `/help` com assunto opcional. | Abre o cartão. Autocompletar, navegação, expiração e envio real continuam fora desta prova. |
| Ponte | `feedback:resolve:<protocolo>` em `cogs/feedback/views.py:36` pede confirmação privada por `feedback.resolve_prompt`. | Permanecem pendentes `/feedback`, análise, confirmação final, escrita e mensagens diretas. |
| Parcial em Rust | `crates/osaka-discord/src/lib.rs` distingue painel, alvo, pesquisa e anexo de `p`, botão antigo de busca da ajuda e decisões do chatbot. `buckshot.rs` trata a abertura de voz. | Reconhecer um destino ou autorizar uma ação não cobre os comandos, painéis nem o ciclo de vida das cogs. |
| Pendente | Demais comandos, controles e eventos do inventário. | Políticas, motores, leitura de configurações ou reprodução em Rust, isoladamente, não demonstram equivalência de uma rota Discord. |

O prefixo de `commands.Bot` aceita menção e os valores de configuração globais (`bot.py:241`). Os controles de `cogs/tts/aliases.py` são lidos pelo parser de `cogs/tts/prefix.py`. O teste usa as grafias aceitas, incluindo as omitidas na apresentação. `ping` e `help` passam por listeners da Utility. Os prefixos de fala de Piper, TTV, Edge e gTTS são configuráveis por guilda. `p` também depende de argumento e mídia respondida (`cogs/musica/modulo.py:165`, `cogs/tts/prefix.py:247`). Os encaminhamentos de antibot e TTS em `BotLocal.on_message` ficam fora da soma de listeners.

A contagem de slash separa comandos de grupos, inclusive o grupo vazio `/tts voices` e a raiz `/tts`. `/ttsendpoint` tem escopo técnico de guilda. `/toggle_menu` muda de escopo conforme `GUILD_IDS`. Permissões e sincronização podem reduzir a lista visível. Subcomandos internos de `cmd`, gatilhos de formulários, respostas de sessão, datas em threads e atalhos por mensagem direta ficam fora da contagem de comandos registrados. Jogos também reconhecem texto livre e gatilhos configuráveis em `cogs/games/handlers/message_router.py`.

## Cargos e boas-vindas

- A comparação [9ad1bd7b → c8a18255](https://github.com/KyverKyvernitis/tts-bot/compare/9ad1bd7b41b536faf60beef1df53174bdfb0c5d1..c8a182559f5fe5c012db4bb0536e289731ae3a21) traz `SelfRoles` e o comando administrativo `cargos`. `db.py:282` separa rascunhos e publicações. A carga restaura cartões por mensagem, e `on_ready` atualiza o que foi publicado. `cmd syncroles` passa pela sincronização do terminal. Considere também `shared/self_roles.json`, `shared/role_placeholders.json`, `utility/role_menu.py` e os seletores de cor e emojis da aplicação. A presença de cargos no catálogo de ajuda não habilita a edição pela ponte.
- O mesmo intervalo altera padrões e textos públicos e privados, editor, modais, seletores, variantes, prévia e envio alternativo de boas-vindas. `welcome` preserva os quatro aliases e os eventos de entrada e saída. A configuração usa `WELCOME_DOC_CONFIG` em `cogs/welcome/core/config_mixin.py:471`. Convites, regras, permissões de canal e cargos, mídia e webhooks ainda precisam de adaptação.
- O [intervalo mais curto de Atlas](https://github.com/KyverKyvernitis/tts-bot/compare/20a63bbcf38b20988061b8709e4fdb6f19374616...c8a182559f5fe5c012db4bb0536e289731ae3a21) ajusta os cargos e os seletores sobre uma referência que já continha as mudanças de boas-vindas. Para conferir localmente a diferença exata entre árvores, use `git diff --stat 9ad1bd7b c8a18255 -- cogs/welcome cogs/self_roles cogs/color_roles.py shared db.py`.

A [sonda de atualização](../../../crates/bot/tests/legacy/help_update.py) exercita o mesmo socket em quatro ativações. No supervisor da base, a prova privada de prontidão é de feedback. Um cliente Rust separado verifica a abertura da ajuda **depois da ativação**. A troca admissível altera somente `cogs/utility.py` em cópias já habilitadas. Mudar o manifesto ou `utility/commands/help.py` exige reinício nesse supervisor. A sonda não avalia o atualizador da main.
