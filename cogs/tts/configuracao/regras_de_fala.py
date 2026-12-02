from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)


def alvo_ignorado_tts(guild_defaults, member, *channels) -> bool:
    ignored = guild_defaults.get("ignored_tts_target_ids", ())
    if not ignored:
        return False
    if getattr(member, "id", None) in ignored or any(role.id in ignored for role in getattr(member, "roles", ()) or ()):
        return True
    for channel in channels:
        parent = getattr(channel, "parent", None)
        if any(target_id in ignored for target_id in (
            getattr(channel, "id", None),
            getattr(channel, "category_id", None),
            getattr(channel, "parent_id", None) or getattr(parent, "id", None),
            getattr(parent, "category_id", None),
        )):
            return True
    return False


async def aplicar_comando_regra_tts(cog, message, command) -> None:
    guild = message.guild
    if guild is None:
        return

    async def responder(texto: str, *, ok: bool = False) -> None:
        await message.channel.send(embed=cog._make_embed("Texto pra fala", texto, ok=ok))

    if not getattr(getattr(message.author, "guild_permissions", None), "manage_guild", False):
        await responder("Você precisa da permissão **Gerenciar Servidor** para usar esse comando.")
        return

    argument = command.argument.casefold()
    if command.kind == "ttsvoicerequired":
        if argument not in {"true", "false"}:
            await responder(f"Use `{command.alias} true` ou `{command.alias} false`.")
            return
    else:
        match = re.fullmatch(r"([0-9]{1,20})|<(?:@(?:&|!)?|#)([0-9]{1,20})>", argument)
        target_id = int(match[1] or match[2]) if match else 0
        if not 0 < target_id < 2**64:
            await responder(f"Use `{command.alias} <menção ou ID>` para um cargo, usuário, categoria ou canal.")
            return

    db = cog._get_db()
    if db is None:
        await responder("As configurações do servidor estão indisponíveis agora.")
        return
    try:
        if command.kind == "ttsvoicerequired":
            required = argument == "true"
            await db.set_tts_voice_required(guild.id, required)
            resposta = (
                "Agora é preciso estar em uma call para usar o TTS."
                if required else "O TTS pode ser usado de fora da call em que o bot já está."
            )
        else:
            enabled = await db.toggle_tts_ignored_target(guild.id, target_id)
            resposta = (
                f"Alvo `{target_id}` adicionado à lista de bloqueio do TTS."
                if enabled else f"Alvo `{target_id}` removido da lista de bloqueio do TTS."
            )
    except Exception:
        logger.exception("Falha ao salvar regra de TTS | guild=%s comando=%s", guild.id, command.kind)
        await responder("Não consegui salvar essa configuração agora.")
        return
    await responder(resposta, ok=True)
