import asyncio
import logging
import math
import random
import time
from dataclasses import dataclass, field

import discord
from pymongo.errors import ConnectionFailure, DuplicateKeyError

from utility.help_activity import remember_help_category
from ..constants import BUCKSHOT_GOLDEN_CHANCE, BUCKSHOT_STAKE
from ..services.buckshot_wallet import apply_step, awards, buckshot_group_bonus, paid_entries, split_entry


log = logging.getLogger(__name__)
LOBBY_SECONDS = 30
BUTTON_FRAME_SECONDS = 0.7
SHOT_ANIMATION_SECONDS = 2.0
SHOT_AUDIO_START_TIMEOUT = 0.08
VOICE_MOVE_TIMEOUT = 3.0
VOICE_OBSERVATION_SECONDS = VOICE_MOVE_TIMEOUT + 2.0
SHOT_COLOR = discord.Color(0xED4245)
RESULT_COLOR = discord.Color(0x992D22)
NO_MENTIONS = discord.AllowedMentions.none()
RED_REVOLVER = "<:armavermelha:1578513777492492308>"
SPINNING_REVOLVER = "<a:r_gun01:1484661880323838002>"
GOLD_UZI = "<a:uzi:1487936659692458054>"
GOLD_GUN = "<:gold:1487936417790431433>"


def _buckshot_card(body, color):
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(discord.ui.TextDisplay(body), accent_color=color))
    return view


def _prize_range(values, emoji):
    low, high = min(values), max(values)
    if high == 0:
        return ""
    first_amount = f"+{low}" if low else "0"
    amount = first_amount if low == high else f"{first_amount} a +{high}"
    return f"**{amount}** {emoji}"


def _elapsed_ms(start: float | None, end: float) -> str:
    return "-" if start is None else f"{(end - start) * 1000:.1f}"


@dataclass(frozen=True)
class _VoiceMove:
    round_id: int
    channel_id: int
    requested_at: float
    impact_at: float | None
    expires: asyncio.TimerHandle


@dataclass
class _Round:
    guild_id: int
    round_id: int
    owner_id: int
    channel_id: int
    channel: object = None
    message: object = None
    panel_id: int = 0
    golden: bool = False
    forced: bool = False
    phase: str = "opening"
    closes_at: float = 0.0
    button_closes_at: float = 0.0
    button_dots: int = 0
    players: set = field(default_factory=set)
    interactions: dict = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    edit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    view: object = None
    timer: asyncio.Task | None = None
    finish: asyncio.Task | None = None
    opening: asyncio.Task | None = None
    lobby_sound: asyncio.Task | None = None
    recovered: bool = False

    @property
    def stake(self):
        return 30 if self.golden else BUCKSHOT_STAKE

    @property
    def changefate_token(self):
        return f"buckshot:{self.guild_id}:{self.round_id}"

    @property
    def identity(self):
        return {"_id": self.guild_id, "round_id": self.round_id}

    @property
    def title(self):
        return "Buckshot dourado" if self.golden else "Buckshot"

    @property
    def lobby_color(self):
        return discord.Color.gold() if self.golden else None

    @property
    def icon(self):
        return GOLD_UZI if self.golden else RED_REVOLVER

    @property
    def shot_icon(self):
        return GOLD_UZI if self.golden else SPINNING_REVOLVER


class _Lobby(discord.ui.LayoutView):
    def __init__(self, cog, game):
        super().__init__(timeout=None)
        self.game = game
        self.cog = cog
        self.join = discord.ui.Button(
            label="Entrar", style=discord.ButtonStyle.success, custom_id=f"buckshot:{game.round_id}:join",
            emoji=discord.PartialEmoji.from_str(GOLD_GUN if game.golden else cog._CHIP_EMOJI),
        )
        self.start = discord.ui.Button(
            label="Atirar", style=discord.ButtonStyle.secondary, custom_id=f"buckshot:{game.round_id}:start",
            emoji=discord.PartialEmoji.from_str(cog._EFFECT_EMOJI if game.golden else RED_REVOLVER),
        )
        self.join.callback = self.join_round
        self.start.callback = self.start_round
        self.render()

    def render(self):
        game = self.game
        self.clear_items()
        count = len(game.players)
        self.start.disabled = count < 2 or game.phase != "open"
        self.start.label = f"Escolhendo alvo{'.' * game.button_dots}" if game.button_dots else "Atirar"
        self.start.style = discord.ButtonStyle.danger if game.button_dots else discord.ButtonStyle.secondary
        people = " · ".join(f"<@{uid}>" for uid in sorted(game.players)[:16])
        if count > 16:
            people += f" e mais {count - 16}"
        clock = "Mín. 2 · Fecha" if count < 2 else "Disparo"
        lines = [
            f"## {game.icon} {game.title}",
            f"**Entrada** {self.cog._chip_amount(game.stake)} · **Pote** {self.cog._chip_amount(count * game.stake)}",
        ]
        group_bonus = 0 if game.golden else buckshot_group_bonus(count)
        if group_bonus:
            lines.append(f"**Bônus do grupo** +{group_bonus} {self.cog._CHIP_BONUS_EMOJI}")
        lines.extend([
            f"**Na rodada ({count})** {people}",
            f"-# {clock} <t:{math.ceil(game.closes_at)}:R>",
        ])
        self.add_item(discord.ui.Container(discord.ui.TextDisplay("\n".join(lines)),
                                           discord.ui.ActionRow(self.join, self.start), accent_color=game.lobby_color))

    async def publish(self, send):
        try:
            return await send(view=self, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException as error:
            invalid_emoji = error.code == 10014 or (
                error.status == 400 and error.code == 50035 and "emoji" in error.text.casefold()
            )
            if not invalid_emoji or not (self.join.emoji.id or self.start.emoji.id):
                raise
            self.join.emoji = "🎟️"
            self.start.emoji = "🌠" if self.game.golden else "💥"
            return await send(view=self, allowed_mentions=NO_MENTIONS)

    async def join_round(self, interaction):
        await self.cog._buckshot_click(interaction, self.game, start=False)

    async def start_round(self, interaction):
        await self.cog._buckshot_click(interaction, self.game, start=True)


class GincanaBuckshotMixin:
    def _admitting(self, game):
        if self._buckshot_sessions.get(game.guild_id) is not game:
            return False
        if game.phase == "arming":
            return time.monotonic() < game.button_closes_at
        return game.phase == "open" and time.time() < game.closes_at

    def _forget_buckshot(self, game):
        if self._buckshot_sessions.get(game.guild_id) is game:
            self._buckshot_sessions.pop(game.guild_id)
            self._release_changefate_golden_reservation(game.guild_id, game.owner_id, game.changefate_token)
        if game.view:
            game.view.stop()

    async def _entry(self, game, uid):
        async def charge(wallet):
            spend = {}
            paid, _, note = await wallet._try_consume_chips(
                game.guild_id, uid, game.stake, reason="Entrada no buckshot", spend_receipt=spend)
            return {"paid": paid, "note": note or "", "spend": spend}
        try:
            return await apply_step(self, game, uid, "entry", charge)
        except (ConnectionFailure, OSError, asyncio.TimeoutError):
            # The database may have accepted the debit before the connection dropped.
            return await apply_step(self, game, uid, "entry", charge)

    async def _handle_buckshot_trigger(self, message):
        guild = message.guild
        if guild is None or not self._matches_exact_trigger(message.content or "", "buckshot"):
            return False
        remember_help_category(self.bot, message, "games")
        if not self.db.gincana_enabled(guild.id) or (self._gincana_only_kick_members(guild.id)
                                                    and not self._is_staff_member(message.author)):
            return True
        active = self._buckshot_sessions.get(guild.id)
        if active:
            text = "Já tem um Buckshot aberto."
            if active.panel_id and active.channel_id == message.channel.id and self._admitting(active):
                text += f" [Entrar na rodada](https://discord.com/channels/{guild.id}/{active.channel_id}/{active.panel_id})"
            await message.channel.send(text, allowed_mentions=NO_MENTIONS)
            return True
        remaining = self._buckshot_last_used.get(guild.id, 0) + 6 - time.time()
        if remaining > 0:
            await message.channel.send(f"Outro Buckshot em **{math.ceil(remaining)} s**.")
            return True
        game = _Round(guild.id, message.id, message.author.id, message.channel.id, channel=message.channel)
        self._buckshot_sessions[guild.id] = game
        game.opening = asyncio.current_task()
        collection = self.db.buckshot_rounds
        journal_attempted = False
        try:
            existing = await collection.find_one({"_id": guild.id})
            if existing:
                self._forget_buckshot(game)
                self._restore_round(existing)
                await message.channel.send("Fechando a rodada anterior…")
                return True
            if await self.db.coll.find_one({"type": "user", "guild_id": guild.id, "user_id": game.owner_id,
                                            "buckshot_receipt.round_id": game.round_id,
                                            "buckshot_receipt.settled": {"$exists": True}}, {"_id": 1}):
                return True
            game.forced = await self._reserve_changefate_golden(guild.id, game.owner_id, game.changefate_token)
            game.golden = game.forced or random.random() < self._special_variant_chance_for_user(
                guild.id, game.owner_id, BUCKSHOT_GOLDEN_CHANCE,
            )
            if self._needs_negative_confirmation(guild.id, game.owner_id, game.stake):
                if not await self._confirm_negative_from_message(message, guild.id, game.owner_id, game.stake):
                    return True
            journal_attempted = True
            await collection.insert_one({**game.identity, "owner_id": game.owner_id, "channel_id": game.channel_id,
                                         "golden": game.golden, "forced": game.forced, "phase": "open",
                                         "group_bonus": True})
            entry = await self._entry(game, game.owner_id)
            if not entry["paid"]:
                await collection.delete_one(game.identity)
                journal_attempted = False
                await message.channel.send(entry["note"] or f"{self._CHIP_LOSS_EMOJI} Faltam fichas.")
                return True
            game.players.add(game.owner_id)
            game.closes_at = time.time() + LOBBY_SECONDS
            game.phase = "open"
            game.view = _Lobby(self, game)
            async with game.lock:
                game.message = await game.view.publish(message.channel.send)
                game.panel_id = game.message.id
                delivered_deadline = time.time() + LOBBY_SECONDS
                update_clock = delivered_deadline - game.closes_at >= 1
                game.closes_at = delivered_deadline
                await collection.update_one(game.identity, {"$set": {"panel_id": game.panel_id}})
                self._arm_buckshot_timer(game)
            if getattr(getattr(message.author, "voice", None), "channel", None) is not None:
                game.lobby_sound = asyncio.create_task(self._play_buckshot_lobby_sfx(game, guild, message.author))
            if update_clock:
                await self._refresh_buckshot_panel(game)
            await self._react_with_emoji(message, game.shot_icon, keep=True)
        except DuplicateKeyError:
            self._begin_buckshot_finish(game, "opening")
            log.warning("Buckshot %s: conflito ao abrir a rodada", game.round_id, exc_info=True)
        except Exception:
            log.exception("Buckshot %s: falha durante a abertura", game.round_id)
            if journal_attempted:
                self._begin_buckshot_finish(game, "opening")
            else:
                await message.channel.send("O Buckshot não abriu. Tenta de novo.")
        finally:
            game.opening = None
            if not game.timer and not game.finish:
                self._forget_buckshot(game)
        return True

    def _arm_buckshot_timer(self, game):
        if game.timer and not game.timer.done():
            game.timer.cancel()
        async def wait():
            await asyncio.sleep(max(0.0, game.closes_at - time.time()))
            self._begin_buckshot_finish(game, "deadline")
        game.timer = asyncio.create_task(wait())

    def _buckshot_shot_error(self, game, member):
        if not self._admitting(game):
            return "As inscrições fecharam."
        if member.bot:
            return "Bots ficam de fora."
        if game.phase == "arming":
            return "O disparo já começou."
        if member.id != game.owner_id and not self._is_staff_member(member):
            return "Só quem abriu ou a staff pode atirar."
        if len(game.players) < 2:
            return "Precisa de 2 jogadores."
        return None

    async def _shoot_buckshot(self, message):
        guild = message.guild
        if guild is None:
            return
        game = self._buckshot_sessions.get(guild.id)
        if game is None or game.phase != "open" or game.channel_id != message.channel.id:
            return
        if not self.db.gincana_enabled(guild.id) or not self._gincana_channel_matches(guild, message.channel):
            return
        async with game.lock:
            if game.message is None or self._buckshot_shot_error(game, message.author) is not None:
                return
            self._begin_buckshot_finish(game, "manual", fired_by=message.author.id, direct=True)
        remember_help_category(self.bot, message, "games")

    async def _buckshot_click(self, interaction, game, *, start):
        try:
            await interaction.response.defer(ephemeral=True, thinking=not start)
        except discord.HTTPException:
            return
        refresh = False
        try:
            uid = interaction.user.id
            if getattr(interaction.guild, "id", None) != game.guild_id:
                reply = "As inscrições fecharam."
            elif start:
                async with game.lock:
                    reply = self._buckshot_shot_error(game, interaction.user)
                    if reply is None:
                        self._start_buckshot_button(game, uid)
                        return
            elif not self._admitting(game):
                reply = "As inscrições fecharam."
            elif interaction.user.bot:
                reply = "Bots ficam de fora."
            else:
                already_joined = uid in game.players
                reply = await self._join_buckshot(interaction, game)
                refresh = not already_joined and uid in game.players
        except Exception:
            log.exception("Buckshot %s: falha ao processar o botão", game.round_id)
            reply = "Não deu pra confirmar. Tenta de novo."
        try:
            await interaction.followup.send(reply, ephemeral=True, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            pass
        if refresh:
            if game.phase == "arming":
                try:
                    await asyncio.wait_for(
                        self._refresh_buckshot_panel(game),
                        max(0.0, game.button_closes_at - time.monotonic()),
                    )
                except asyncio.TimeoutError:
                    pass
            else:
                await self._refresh_buckshot_panel(game)

    async def _refresh_buckshot_panel(self, game):
        async with game.edit_lock:
            if self._admitting(game) and game.message:
                game.view.render()
                try:
                    await game.view.publish(game.message.edit)
                except discord.HTTPException:
                    pass

    async def _join_buckshot(self, interaction, game):
        uid = interaction.user.id
        if uid in game.players:
            return "Você já entrou."
        if self._needs_negative_confirmation(game.guild_id, uid, game.stake):
            if not await self._confirm_negative_ephemeral(interaction, game.guild_id, uid, game.stake):
                return "Entrada cancelada."
        async with game.lock:
            if not self._admitting(game):
                return "As inscrições fecharam. Sem cobrança."
            if uid in game.players:
                return "Você já entrou."
            entry = await self._entry(game, uid)
            if not entry["paid"]:
                return entry["note"] or f"{self._CHIP_LOSS_EMOJI} Faltam fichas."
            game.players.add(uid)
            game.interactions[uid] = interaction
            spend = entry["spend"]
            parts = []
            temporary = spend["temporary_bonus"]
            if spend["chips"]:
                parts.append(f"**−{spend['chips']}** {self._CHIP_LOSS_EMOJI}")
            if spend["bonus"] > temporary:
                parts.append(f"**−{spend['bonus'] - temporary}** {self._CHIP_BONUS_EMOJI}")
            if temporary:
                parts.append(f"**−{temporary}** {self._CHIP_BONUS_EMOJI} temp.")
            return "Você entrou! " + " · ".join(parts)

    def _start_buckshot_button(self, game, uid):
        game.phase = "arming"
        game.button_closes_at = time.monotonic() + 3 * BUTTON_FRAME_SECONDS
        if game.timer:
            game.timer.cancel()
        game.timer = asyncio.create_task(self._animate_buckshot_button(game, uid))

    async def _animate_buckshot_button(self, game, uid):
        try:
            # Save who fired before showing the button. A restart can finish this
            # round using the paid entries even if the draw hasn't been made yet.
            await self.db.buckshot_rounds.update_one(
                {**game.identity, "phase": "open"}, {"$set": {"phase": "arming", "fired_by": uid}}
            )
        except Exception:
            log.warning("Buckshot %s: falha ao registrar disparo", game.round_id, exc_info=True)
        try:
            game.button_closes_at = time.monotonic() + 3 * BUTTON_FRAME_SECONDS
            for dots in (1, 2, 3):
                game.button_dots = dots
                frame_end = game.button_closes_at - (3 - dots) * BUTTON_FRAME_SECONDS
                remaining = frame_end - time.monotonic()
                if remaining > 0:
                    try:
                        await asyncio.wait_for(self._refresh_buckshot_panel(game), remaining)
                    except Exception:
                        log.debug("Buckshot %s: quadro do botão indisponível", game.round_id, exc_info=True)
                    await asyncio.sleep(max(0.0, frame_end - time.monotonic()))
        finally:
            if game.phase == "arming":
                self._begin_buckshot_finish(game, "manual", fired_by=uid)

    def _begin_buckshot_finish(self, game, reason, *, fired_by=None, direct=False):
        if self._buckshot_sessions.get(game.guild_id) is not game or game.finish:
            return
        if reason == "deadline" and game.phase == "arming":
            return
        game.phase = "closing"
        # Late clicks can still get a private reply until Discord replaces the controls.
        if game.timer and game.timer is not asyncio.current_task():
            game.timer.cancel()
        if game.lobby_sound and not game.lobby_sound.done():
            game.lobby_sound.cancel()
        game.finish = asyncio.create_task(self._finish_buckshot(game, reason, fired_by=fired_by, direct=direct))

    async def _finish_buckshot(self, game, reason, *, fired_by=None, direct=False):
        delay = 2
        animation = voice = shot_frame = None
        try:
            while self._buckshot_sessions.get(game.guild_id) is game:
                try:
                    async with game.lock:
                        doc = await self.db.buckshot_rounds.find_one(game.identity)
                        if doc is None:
                            self._forget_buckshot(game)
                            if reason == "opening" and game.channel:
                                await game.channel.send("O Buckshot não abriu. Tenta de novo.")
                            return
                        phase = doc["phase"]
                        if phase in {"open", "arming"}:
                            eligible = sorted(await paid_entries(self.db, game))
                            if len(eligible) < 2 or (phase == "open" and reason not in {"deadline", "manual"}):
                                outcome = {"phase": "refund", "reason": reason}
                            else:
                                outcome = {"phase": "draw", "eliminated": random.choice(eligible), "common_pot": True}
                                shooter = doc.get("fired_by") or fired_by
                                if shooter is not None:
                                    outcome["fired_by"] = shooter
                            await self.db.buckshot_rounds.update_one(
                                {**game.identity, "phase": phase}, {"$set": outcome}
                            )
                            doc = await self.db.buckshot_rounds.find_one(game.identity)

                        cancelled = doc["phase"] == "refund"
                        trigger_user = doc.get("fired_by")
                        if trigger_user and not cancelled and not game.recovered and animation is None:
                            shot_frame = asyncio.Event()
                            animation = asyncio.create_task(
                                self._animate_buckshot_shot(game, trigger_user, shot_frame, direct=direct)
                            )

                        if not cancelled and not game.recovered and not doc.get("voice_checked") and voice is None:
                            voice = asyncio.create_task(self._apply_buckshot_voice_effect(game, doc["eliminated"], shot_frame))
                        report, unlocked, notices = await self._settle_buckshot(game, doc)
                        if animation is not None:
                            await animation
                        left_call = bool(doc.get("voice_done"))
                        if voice is not None and voice.done():
                            left_call = await voice or left_call
                        if left_call:
                            report[1] += " · saiu da call"

                        host_notes = notices.get(game.owner_id, [])
                        report.extend(self._identify_public_race_notice(game.owner_id, n) for n in host_notes)
                        color = game.lobby_color if cancelled else RESULT_COLOR
                        if await self._publish_buckshot(game, report, color):
                            notices.pop(game.owner_id, None)
                        self._buckshot_last_used[game.guild_id] = time.time()
                        # Let the bounded voice action finish without delaying the result card.
                        if voice is not None:
                            await voice
                        await self.db.buckshot_rounds.delete_one(game.identity)
                        self._forget_buckshot(game)
                    if not game.recovered:
                        await self._send_buckshot_notices(game, unlocked, notices)
                    return
                except Exception:
                    log.exception("Buckshot %s: erro ao fechar, nova tentativa em %s s", game.round_id, delay)
                    await asyncio.sleep(delay)
                    delay = min(60, delay * 2)
        finally:
            pending = [task for task in (animation, voice) if task is not None and not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _settle_buckshot(self, game, doc):
        gid = game.guild_id
        entries = await paid_entries(self.db, game)
        cancelled = doc["phase"] == "refund"
        golden = bool(doc["golden"])
        if not cancelled and doc["forced"]:
            async def claim(wallet):
                # A saved draw can be resumed after the process lost its in-memory reservation.
                if game.recovered:
                    wallet._changefate_golden_reservations.setdefault((gid, game.owner_id), game.changefate_token)
                return await wallet._consume_changefate_golden(gid, game.owner_id, reservation_token=game.changefate_token)
            golden = await apply_step(self, game, game.owner_id, "fate", claim)
        reduced = not cancelled and doc["golden"] and not golden
        costs = {uid: split_entry(spend, 30 - BUCKSHOT_STAKE if reduced else 0) for uid, spend in entries.items()}
        eliminated = doc.get("eliminated")
        # Rodadas já registradas podem ter pagamentos calculados pela regra anterior.
        prizes = {} if cancelled else awards(
            {uid: pair[0] for uid, pair in costs.items()}, eliminated, golden,
            common_pot=bool(doc.get("common_pot")),
            group_bonus=bool(doc.get("group_bonus")),
        )
        unlocked = []
        notices = {}
        refunds = []
        for uid, (spent, difference) in costs.items():
            async def settle(wallet):
                if cancelled:
                    refunded = await wallet._refund_entry_spend(gid, uid, spent, reason="Devolução do buckshot")
                    return {"refunded": refunded}
                refunded = 0
                if reduced:
                    refunded = await wallet._refund_entry_spend(gid, uid, difference, reason="Ajuste do Buckshot dourado")
                prize = prizes.get(uid)
                won = prize is not None
                normal = spent["chips"] + prize.pot_chips if won else 0
                bonus = spent["bonus"] + prize.pot_bonus + prize.round_bonus if won else 0
                if normal:
                    await wallet._change_user_chips(gid, uid, normal, reason="Vitória no buckshot")
                if bonus:
                    await wallet._change_user_bonus_chips(gid, uid, bonus, reason="Vitória no buckshot")
                stat = "survivals" if won else "eliminations"
                await wallet.db.add_user_game_stat(gid, uid, "buckshot_" + stat, 1)
                if golden:
                    await wallet.db.add_user_game_stat(gid, uid, "buckshot_golden_games", 1)
                    await wallet.db.add_user_game_stat(gid, uid, "buckshot_golden_" + stat, 1)
                await wallet._record_game_played(gid, uid, weekly_points=8 if won else 3)
                notes = []
                if won:
                    await wallet._grant_weekly_points(gid, uid, max(3, (normal + bonus) // 3))
                else:
                    refund, mode = await wallet._maybe_apply_coringa_loss_refund(gid, uid, spent["bonus"] + spent["chips"])
                    if refund:
                        detail = (wallet._skill_chip_value(refund, kind="bonus", movement="gain") if mode == "joker"
                                  else f"recuperou {wallet._chip_text(refund, kind='gain')} da entrada")
                        notes.append(wallet._race_effect_message(gid, uid, "joker" if mode == "joker" else "as", detail))
                notes.extend(await wallet._apply_new_race_result(gid, uid, won=won, entry_spend=spent,
                                                                   payout=normal + bonus, valid=True))
                return {"first": await wallet._unlock_achievement(gid, uid, "first_game"),
                        "notes": notes, "refunded": refunded}
            result = await apply_step(self, game, uid, "settled", settle)
            if cancelled or reduced:
                expected = spent if cancelled else difference
                amount = expected["chips"] + expected["bonus"]
                refunds.append((result.get("refunded", amount), amount))
            if result.get("first"):
                unlocked.append(uid)
            if result.get("notes"):
                notices[uid] = result["notes"]
        expired_bonus = any(actual < amount for actual, amount in refunds)
        if cancelled:
            reason = {"deadline": "Faltou gente.", "opening": "O painel não abriu.", "restart": "O bot reiniciou."}
            report = [f"{game.icon} {game.title} cancelado", reason.get(doc.get("reason"), "Rodada interrompida.")]
            if any(actual > 0 for actual, _ in refunds):
                refund_text = "Fichas devolvidas." if expired_bonus else "Entrada devolvida."
                report.append(f"{self._CHIP_GAIN_EMOJI} {refund_text}")
        else:
            game.golden = bool(golden)
            pot = " e ".join(filter(None, (
                _prize_range([prize.pot_chips for prize in prizes.values()], self._CHIP_GAIN_EMOJI),
                _prize_range([prize.pot_bonus for prize in prizes.values()], self._CHIP_BONUS_EMOJI),
            )))
            bonus = _prize_range([prize.round_bonus for prize in prizes.values()], self._CHIP_BONUS_EMOJI)
            payout = " · ".join(filter(None, (
                f"{pot} do pote" if pot else "",
                f"{bonus} de bônus" if bonus else "",
            )))
            report = [
                f"{game.shot_icon} {game.title}",
                f"**Eliminado** <@{eliminated}>",
            ]
            if payout:
                report.append(f"**Por sobrevivente** {payout}")
            report.append("-# Entrada de volta.")
            if reduced:
                adjustment = f"-# Dourado encerrou · Entrada {self._chip_amount(game.stake)}"
                if not expired_bonus:
                    adjustment += f" · {self._chip_amount(30 - game.stake)} de volta"
                report.append(adjustment)
        if expired_bonus:
            report.append(f"-# {self._CHIP_BONUS_EMOJI} Bônus temporário expirou.")
        return report, unlocked, notices

    async def _animate_buckshot_shot(self, game, uid, shot_frame, *, direct=False):
        loop = asyncio.get_running_loop()
        title = f"## {game.title}\n"
        shot = _buckshot_card(f"{title}💥{RED_REVOLVER} <@{uid}> disparou!", SHOT_COLOR)
        frame_seconds = SHOT_ANIMATION_SECONDS / 2
        try:
            async with game.edit_lock:
                if game.message is None:
                    return
                ends_at = None
                edit_timeout = 1.0
                if not direct:
                    ready = _buckshot_card(f"{title}{game.shot_icon} <@{uid}> está com a mão no gatilho...", SHOT_COLOR)
                    await asyncio.wait_for(game.message.edit(view=ready, allowed_mentions=NO_MENTIONS), 1.0)
                    ends_at = loop.time() + SHOT_ANIMATION_SECONDS
                    await asyncio.sleep(frame_seconds)
                    edit_timeout = max(0.0, ends_at - loop.time())
                try:
                    await asyncio.wait_for(
                        game.message.edit(view=shot, allowed_mentions=NO_MENTIONS), edit_timeout,
                    )
                except Exception:
                    log.debug("Buckshot %s: card do disparo indisponível", game.round_id, exc_info=True)
                shot_frame.set()
                visible_for = frame_seconds if ends_at is None else max(0.0, ends_at - loop.time())
                await asyncio.sleep(visible_for)
        except Exception:
            log.debug("Buckshot %s: animação indisponível", game.round_id, exc_info=True)
        finally:
            shot_frame.set()

    async def _apply_buckshot_voice_effect(self, game, uid, shot_frame):
        moved = False
        try:
            await self.db.buckshot_rounds.update_one(game.identity, {"$set": {"voice_checked": True}})
            moved = await self._buckshot_voice(game, uid, shot_frame)
            if moved:
                await self.db.buckshot_rounds.update_one(game.identity, {"$set": {"voice_done": True}})
        except Exception:
            log.debug("Buckshot %s: efeito de voz indisponível", game.round_id, exc_info=True)
        return moved

    def _record_buckshot_voice_exit(self, member, before, after):
        if before.channel is None or after.channel is not None:
            return
        key = (member.guild.id, member.id)
        request = self._buckshot_voice_requests.get(key)
        if request is None or before.channel.id != request.channel_id:
            return
        self._buckshot_voice_requests.pop(key)
        request.expires.cancel()
        now = time.monotonic()
        log.info(
            "Buckshot voz rodada=%s evento=saida pedido_ate_saida_ms=%s quadro_ate_saida_ms=%s",
            request.round_id, _elapsed_ms(request.requested_at, now), _elapsed_ms(request.impact_at, now),
        )

    async def _buckshot_voice(self, game, uid, shot_frame=None):
        guild = self.bot.get_guild(game.guild_id)
        if guild is None:
            return False
        try:
            member = guild.get_member(uid) or await asyncio.wait_for(guild.fetch_member(uid), 2.0)
            if shot_frame is not None:
                await shot_frame.wait()
            channel = getattr(getattr(member, "voice", None), "channel", None)
            if not channel:
                return False
            sound = impact_at = None
            try:
                sound = self._play_buckshot_sfx(guild, channel)
                if sound is not None:
                    try:
                        impact_at = await asyncio.wait_for(sound.impact_at, SHOT_AUDIO_START_TIMEOUT)
                    finally:
                        voice = guild.voice_client
                        if getattr(voice, "source", None) is sound and (
                            impact_at is None or not voice.is_connected() or voice.channel != channel
                        ):
                            voice.stop()
                            impact_at = None
            except asyncio.TimeoutError:
                log.debug("Buckshot %s: quadro do disparo atrasou", game.round_id)
            except Exception:
                log.debug("Buckshot %s: som indisponível", game.round_id, exc_info=True)
            if getattr(getattr(member, "voice", None), "channel", None) != channel:
                return False

            key = (guild.id, uid)
            previous = self._buckshot_voice_requests.get(key)
            if previous is not None:
                previous.expires.cancel()
            now = time.monotonic()
            expires = asyncio.get_running_loop().call_later(
                VOICE_OBSERVATION_SECONDS, self._buckshot_voice_requests.pop, key, None,
            )
            self._buckshot_voice_requests[key] = _VoiceMove(game.round_id, channel.id, now, impact_at, expires)
            moved = False
            try:
                await asyncio.wait_for(member.move_to(None, reason="Buckshot"), VOICE_MOVE_TIMEOUT)
                moved = True
            finally:
                log.info(
                    "Buckshot voz rodada=%s evento=api som=%s play_ate_quadro_ms=%s "
                    "quadro_ate_pedido_ms=%s pedido_ate_resposta_ms=%s sucesso=%s",
                    game.round_id, sound.name if sound is not None else "-",
                    _elapsed_ms(sound.play_at, impact_at) if impact_at is not None else "-",
                    _elapsed_ms(impact_at, now), _elapsed_ms(now, time.monotonic()), moved,
                )
            return moved
        except Exception:
            return False

    async def _publish_buckshot(self, game, report, color):
        try:
            channel = game.channel or self.bot.get_channel(game.channel_id) or await self.bot.fetch_channel(game.channel_id)
            if getattr(getattr(channel, "guild", None), "id", game.guild_id) != game.guild_id:
                return False
            game.channel = channel
            body = "\n".join([f"## {report[0]}", *report[1:]])
            view = _buckshot_card(body, color)
            async with game.edit_lock:
                message = game.message or (channel.get_partial_message(game.panel_id) if game.panel_id else None)
                if message:
                    try:
                        await message.edit(view=view, allowed_mentions=NO_MENTIONS)
                        return True
                    except discord.HTTPException:
                        pass
                try:
                    game.message = await channel.send(view=view, allowed_mentions=NO_MENTIONS, nonce=game.round_id)
                except discord.HTTPException as exc:
                    if exc.status != 400:
                        raise
                    game.message = await channel.send("\n".join(report)[:2000], allowed_mentions=NO_MENTIONS, nonce=game.round_id)
                game.panel_id = game.message.id
                await self.db.buckshot_rounds.update_one(game.identity, {"$set": {"panel_id": game.panel_id}})
                return True
        except discord.HTTPException as exc:
            if not 400 <= exc.status < 500 or exc.status == 429:
                raise
            log.warning("Buckshot %s: Discord recusou o resultado (HTTP %s)", game.round_id, exc.status)
            return False

    async def _send_buckshot_notices(self, game, unlocked, notices):
        try:
            for uid, notes in notices.items():
                await self._deliver_or_queue_private_race_notices(game.interactions.get(uid), game.guild_id, uid, notes)
            await self._send_first_game_notices(game.channel, game.guild_id, unlocked)
        except Exception:
            log.exception("Buckshot %s: aviso pós-rodada indisponível", game.round_id)

    def _restore_round(self, doc):
        gid = doc["_id"]
        if gid in self._buckshot_sessions:
            return
        game = _Round(gid, doc["round_id"], doc["owner_id"], doc["channel_id"],
                      panel_id=doc.get("panel_id", 0), golden=doc["golden"], forced=doc["forced"], recovered=True)
        self._buckshot_sessions[gid] = game
        self._begin_buckshot_finish(game, "restart")

    async def _recover_buckshot_rounds(self):
        delay = 2
        while True:
            try:
                async for doc in self.db.buckshot_rounds.find({}):
                    self._restore_round(doc)
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Buckshot: falha ao recuperar rodadas")
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    def _start_buckshot_recovery(self):
        if self._buckshot_recovery_task is None or self._buckshot_recovery_task.done():
            self._buckshot_recovery_task = asyncio.create_task(self._recover_buckshot_rounds())

    async def _close_buckshot_tasks(self):
        current = asyncio.current_task()
        games = list(self._buckshot_sessions.values())
        tasks = [self._buckshot_recovery_task]
        for game in games:
            game.phase = "closed"
            self._forget_buckshot(game)
            tasks.extend((game.opening, game.timer, game.finish, game.lobby_sound))
        pending = [t for t in tasks if t and t is not current and not t.done()]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for guild_id in list(self._buckshot_lobby_voice):
            self._clear_buckshot_lobby_voice(guild_id)
        for request in self._buckshot_voice_requests.values():
            request.expires.cancel()
        self._buckshot_voice_requests.clear()
        for game in games:
            async with game.lock:
                pass
