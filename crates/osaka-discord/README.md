# Despacho simulado · 03A

Na raiz do workspace, execute `cargo test --locked -p osaka-discord`. O adaptador da [#31](https://github.com/KyverKyvernitis/tts-bot/issues/31) recebe eventos sintéticos. O receptor atual continua responsável pelo Gateway, pela resolução de membros e mídia e pelas permissões efetivas.

`Dispatcher::dispatch` confere a identidade e o prazo de cada evento e devolve um destino ou uma recusa. Uma instância cobre um ensaio. A chave de entrega inclui bot, servidor e ID de mensagem ou interação. Repetir o evento com outro conteúdo gera conflito. Um pedido de aprovação já decidido não pode ser decidido de novo por outra interação.

| Entrada autorizada | Destino |
| --- | --- |
| `ping` ou `help` | Resposta efêmera por comando de barra ou pública pelo prefixo do servidor |
| Botão antigo de busca da ajuda | Índice da ajuda, após validar cartão e proprietário |
| `_p` isolado ou em resposta sem mídia | Painel do próprio usuário |
| `_p` em resposta a áudio ou vídeo elegível | Intenção de tocar o anexo |
| `_p busca` | Intenção de busca, mesmo quando a mensagem também é uma resposta |
| `_p membro` com alvo inequívoco e permissão de expulsar membros | Painel do alvo, condicionado à permissão do painel |

O exemplo usa o prefixo padrão. O painel segue o prefixo local. A busca aceita o atalho global `_p`. O listener de música e o painel legado podem reconhecer o mesmo argumento. A prioridade do painel para um membro resolvido é uma decisão proposta para comparação. Uma recusa do painel, mídia ambígua ou mídia inacessível encerra o evento.

Somente `Destination::Voice` leva uma intenção ao executor da [#33](https://github.com/KyverKyvernitis/tts-bot/issues/33). Na abertura do Buckshot, uma chamada existente precisa estar livre no mesmo canal. O executor informa a geração e o estado do giro e revalida posse, conexão, anfitrião e rodada antes do efeito. A leitura do primeiro pacote libera a recarga na mesma conexão. Falha anterior permite o giro em uma nova abertura. Um evento recusado não fica na fila para tocar quando a chamada desocupar.

Nada é publicado no Discord. Os resultados dependem das evidências simuladas e a deduplicação dura somente durante o ensaio.
