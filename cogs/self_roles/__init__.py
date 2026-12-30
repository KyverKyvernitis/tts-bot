"""Mensagens de cargos que os próprios membros podem escolher."""


async def setup(bot):
    from .cog import SelfRoles

    await bot.add_cog(SelfRoles(bot))
