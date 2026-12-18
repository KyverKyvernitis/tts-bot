# Despacho simulado · 03A

Na raiz do workspace, execute `cargo test --locked -p osaka-discord`. O adaptador da [#31](https://github.com/KyverKyvernitis/tts-bot/issues/31) recebe eventos sintéticos. O receptor atual continua responsável pelo Gateway, pela consulta de membros e mídia e pelas permissões efetivas.

`Dispatcher::dispatch` confere bot, servidor, canal, ator e ID do evento contra a autorização e verifica o prazo. Uma instância cobre um ensaio. Após conferir a identidade, registra a entrega por bot, servidor e ID de mensagem ou interação. Repetir o evento com conteúdo diferente gera conflito. Uma recusa também encerra o evento, inclusive se as permissões mudarem depois. Interações distintas não podem decidir o mesmo pedido de aprovação duas vezes.

## Roteamento de comandos

| Entrada | Resultado |
| --- | --- |
| `ping` ou `help` | Resposta efêmera por comando de barra ou pública pelo prefixo do servidor |
| Botão antigo de busca da ajuda | Índice da ajuda após validar cartão e proprietário |
| `_p` isolado ou em resposta sem mídia elegível, inclusive só imagem | Painel do próprio usuário se permitido |
| `_p` em resposta a áudio ou vídeo | Só o anexo da mensagem respondida no mesmo canal. Múltiplas mídias ou referência inacessível produzem erros distintos |
| `_p busca` ou link | Só música, com permissão e canal de voz. O argumento tem prioridade sobre o anexo |
| `_p <@80>`, `_p <@!80>`, `_p 80` ou nome exato de um só membro | Só o painel do membro identificado, com permissão do painel e de expulsar membros |
| ID ou menção sem prova válida, consulta divergente ou servidor incorreto | `InvalidTarget`. Uma edição sem os direitos necessários devolve `Denied` |
| Dois membros com o mesmo nome exato | `AmbiguousTarget`. Pedir menção ou ID |

O painel segue o prefixo local. A busca aceita o atalho global `_p`. Trocar o prefixo local não transforma uma menção em busca. O [reteste de Órion](https://github.com/KyverKyvernitis/tts-bot/pull/35#issuecomment-7844983440) encontrou dois destinos no legado. A regra de comparação escolhe um destino ou uma recusa.

`Evidence::Members` traz a guild, o argumento original e os candidatos da consulta. O produtor deve incluir todos os homônimos e nomes atuais. O comparador verifica o ID escrito ou compara o nome inteiro em minúsculas e conta IDs distintos. Apelidos do mesmo ID não geram ambiguidade. Uma parte do nome ou texto livre sem evidência de membro pode seguir para busca. Uma recusa de edição encerra o despacho.

## Abertura do Buckshot

Somente `Destination::Voice` encaminha uma intenção ao executor da [#33](https://github.com/KyverKyvernitis/tts-bot/issues/33). `VoiceIntent::Buckshot` identifica a abertura pelo ID do evento e carrega o ID da tentativa. A mesma entrega não gera outro giro ou recarga, mesmo com outro ID de tentativa.

O comparador mantém um recibo do último giro por bot e servidor. Para uma chamada local livre no canal do anfitrião, `observe_spin` exige coincidência de bot, servidor, canal de voz, geração da conexão, abertura e tentativa. Só o primeiro resultado conclusivo vale.

- Enquanto o giro estiver pendente ou incerto, uma nova abertura nessa conexão fica sem som.
- `FailedBeforePacket` permite um novo giro em outra abertura. `FirstPacketRead` permite recarga em outra abertura da mesma conexão. A leitura local não confirma que alguém ouviu o pacote.
- Uma reconexão exige geração maior, inclusive no mesmo canal. Recibos antigos e repetidos não alteram o estado. Sem conexão, `SpinIfDisconnected` deixa a decisão de conectar com o fluxo atual.

A autorização, os registros e as observações são simulados em memória. O executor deve revalidar o anfitrião, a rodada e a posse imediatamente antes do efeito. O ensaio não abre conexão, não enfileira som e não publica nada no Discord. O [reteste de voz da #39](https://github.com/KyverKyvernitis/tts-bot/pull/39#issuecomment-7845022521) precisa conferir os mesmos identificadores no executor.
