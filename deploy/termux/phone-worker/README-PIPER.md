# Piper no Termux

O worker usa a voz feminina Dii Medium, do OpenVoiceOS. O modelo e a configuração ficam em `~/piper-termux-teste/voices/pt_BR-dii-medium.onnx` e `pt_BR-dii-medium.onnx.json`. Preferências antigas de Miro ou Faber passam a usar a Dii com o tom e a velocidade que já estavam salvos.

A manutenção após o início do worker remove os arquivos `pt_BR-miro-high.onnx` e `pt_BR-miro-high.onnx.json`. No perfil turbo, a instalação automática verifica a Dii e baixa os arquivos que faltarem quando `PHONE_WORKER_PIPER_MODEL_AUTO_DOWNLOAD` e a instalação de dependências estiverem habilitadas.

Com `PHONE_WORKER_PIPER_RESIDENT_ENABLED=true`, o worker carrega uma cópia da Dii e a reutiliza entre falas. Ele envia as primeiras amostras enquanto converte o restante. Falas com ajustes de tom ou velocidade passam pelo FFmpeg em fluxo. O modo CLI continua disponível para recuperação.

A voz Dii Medium usa a licença CC BY-NC-ND 4.0. [Modelo OpenVoiceOS](https://huggingface.co/OpenVoiceOS/pipertts_pt-BR_dii)
