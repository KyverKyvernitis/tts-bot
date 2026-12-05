"""Shared rendering, animation and accounting-order helpers for Roleta."""

import asyncio
import logging
import time

import discord

from config import OFF_COLOR
from ..constants import CHIPS_INITIAL


class GincanaRoletaMixin:
        def _make_game_layout_view(
            self,
            title: str,
            *,
            details: list[str] | tuple[str, ...] = (),
            board: str | None = None,
            summary: str | None = None,
            footer_text: str | None = None,
            color: discord.Color | None = None,
        ) -> discord.ui.LayoutView:
            children: list[discord.ui.Item] = [discord.ui.TextDisplay(f"# {title}")]
            clean_summary = str(summary or "").strip()
            if clean_summary:
                children.extend([discord.ui.Separator(), discord.ui.TextDisplay(clean_summary)])
            clean_details = [str(line).strip() for line in details if str(line).strip()]
            if clean_details:
                children.extend([discord.ui.Separator(), discord.ui.TextDisplay("\n".join(clean_details))])
            if board:
                children.extend([discord.ui.Separator(), discord.ui.TextDisplay(str(board))])
            clean_footer = str(footer_text or "").strip()
            if clean_footer:
                children.extend([discord.ui.Separator(), discord.ui.TextDisplay(f"-# {clean_footer}")])
            view = discord.ui.LayoutView(timeout=None)
            view.add_item(discord.ui.Container(*children, accent_color=color or discord.Color.blurple()))
            return view

        def _make_game_notice_view(self, title: str, description: str, *, ok: bool = True) -> discord.ui.LayoutView:
            return self._make_game_layout_view(
                title,
                summary=str(description or "").strip() or "Nada mudou",
                color=discord.Color.green() if ok else discord.Color(OFF_COLOR),
            )

        def _entry_paid_amount(self, entry_spend: dict | None, fallback: int) -> int:
            if isinstance(entry_spend, dict):
                try:
                    return max(0, int(entry_spend.get("chips", 0) or 0) + int(entry_spend.get("bonus", 0) or 0))
                except Exception:
                    return max(0, int(fallback))
            return max(0, int(fallback))

        def _format_game_entry_value(self, paid_entry: int) -> str:
            if int(paid_entry) <= 0:
                return "**Jogada grátis**"
            return self._chip_text(int(paid_entry), kind="loss")

        def _format_game_result_value(self, result_delta: int) -> str:
            result = int(result_delta)
            if result > 0:
                return f"**+{result} {self._CHIP_GAIN_EMOJI}**"
            if result < 0:
                return f"**{result} {self._CHIP_LOSS_EMOJI}**"
            return f"**0 {self._CHIP_EMOJI}**"

        def _format_game_bonus_result_value(self, result_delta: int) -> str:
            result = int(result_delta)
            sign = "+" if result > 0 else ""
            return f"**{sign}{result} {self._CHIP_BONUS_EMOJI}**"

        def _format_game_result_breakdown(self, normal_delta: int, bonus_delta: int) -> str:
            normal = int(normal_delta)
            bonus = int(bonus_delta)
            parts: list[str] = []
            if normal != 0 or bonus == 0:
                parts.append(self._format_game_result_value(normal))
            if bonus != 0:
                parts.append(self._format_game_bonus_result_value(bonus))
            return " • ".join(parts)

        def _game_result_amounts(self, paid_entry, net_result, balance):
            return [f"**Entrada:** {self._format_game_entry_value(paid_entry)}",
                    f"**Resultado:** {net_result}",
                    f"**Saldo final:** {balance}"]

        def _current_game_chip_balances(self, guild_id: int, user_id: int) -> tuple[int, int]:
            normal = int(self.db.get_user_chips(guild_id, user_id, default=CHIPS_INITIAL) or 0)
            bonus = int(self._get_user_bonus_chips(guild_id, user_id) or 0)
            return normal, bonus

        def _format_roleta_reset_time(self, remaining_seconds: float) -> str:
            try:
                total_minutes = max(1, int((float(remaining_seconds) + 59) // 60))
            except Exception:
                total_minutes = 1
            hours, minutes = divmod(total_minutes, 60)
            if hours > 0:
                return f"{hours}h {minutes}min"
            return f"{minutes}min"

        def _ensure_game_animation_runtime(self):
            if not hasattr(self, "_game_animation_states"):
                self._game_animation_states: dict[int, dict[str, object]] = {}
            if not hasattr(self, "_game_message_edit_locks"):
                self._game_message_edit_locks: dict[int, asyncio.Lock] = {}
            if not hasattr(self, "_game_user_state_locks"):
                self._game_user_state_locks: dict[tuple[int, int], asyncio.Lock] = {}
            if not hasattr(self, "_game_result_delivery_locks"):
                self._game_result_delivery_locks: dict[int, asyncio.Lock] = {}
            if not hasattr(self, "_game_round_order_states"):
                self._game_round_order_states: dict[tuple[int, int], dict[str, object]] = {}
            if not hasattr(self, "_last_game_loss_titles"):
                self._last_game_loss_titles: dict[str, str] = {}


        def _game_user_state_lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
            self._ensure_game_animation_runtime()
            key = (int(guild_id), int(user_id))
            lock = self._game_user_state_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._game_user_state_locks[key] = lock
            return lock

        def _game_result_delivery_lock(self, guild_id: int) -> asyncio.Lock:
            self._ensure_game_animation_runtime()
            guild_key = int(guild_id)
            lock = self._game_result_delivery_locks.get(guild_key)
            if lock is None:
                lock = asyncio.Lock()
                self._game_result_delivery_locks[guild_key] = lock
            return lock

        def _game_round_order_state(self, guild_id: int, user_id: int) -> dict[str, object]:
            self._ensure_game_animation_runtime()
            key = (int(guild_id), int(user_id))
            state = self._game_round_order_states.get(key)
            if state is None:
                state = {
                    "condition": asyncio.Condition(),
                    "delivery_condition": asyncio.Condition(),
                    "issued": 0,
                    "next_commit": 1,
                    "next_delivery": 1,
                    "completed": set(),
                    "delivered": set(),
                    # Entradas já debitadas de rodadas futuras. Elas continuam no
                    # saldo real para permitir spam, mas precisam ser somadas de
                    # volta ao montar o card de uma rodada anterior.
                    "reservations": {},
                }
                self._game_round_order_states[key] = state
            return state

        def _issue_game_round_sequence(
            self,
            guild_id: int,
            user_id: int,
            *,
            entry_spend: dict | None = None,
        ) -> int:
            state = self._game_round_order_state(guild_id, user_id)
            sequence = int(state.get("issued", 0) or 0) + 1
            state["issued"] = sequence
            raw_spend = entry_spend or {}
            reservations: dict[int, dict[str, int]] = state["reservations"]
            reservations[sequence] = {
                "chips": max(0, int(raw_spend.get("chips", 0) or 0)),
                "bonus": max(0, int(raw_spend.get("bonus", 0) or 0)),
            }
            return sequence

        def _game_round_display_balances(
            self,
            guild_id: int,
            user_id: int,
            sequence: int | None,
            *,
            current_normal: int | None = None,
            current_bonus: int | None = None,
        ) -> tuple[int, int]:
            if current_normal is None or current_bonus is None:
                current_normal, current_bonus = self._current_game_chip_balances(guild_id, user_id)
            normal = int(current_normal)
            bonus = int(current_bonus)
            if sequence is None:
                return normal, bonus

            # O saldo físico já contém os débitos das rodadas que foram
            # reservadas depois desta. Para o card representar a linha do tempo
            # da rodada atual, desfazemos apenas esses débitos futuros na
            # apresentação. Payouts continuam sendo commitados em ordem, então
            # nunca há prêmio futuro para compensar aqui.
            state = self._game_round_order_state(guild_id, user_id)
            reservations: dict[int, dict[str, int]] = state.get("reservations", {})
            for reserved_sequence, spend in reservations.items():
                if int(reserved_sequence) <= int(sequence):
                    continue
                normal += max(0, int(spend.get("chips", 0) or 0))
                bonus += max(0, int(spend.get("bonus", 0) or 0))
            return normal, bonus

        def _format_game_balance_values(self, normal: int, bonus: int) -> str:
            normal_value = int(normal)
            bonus_value = max(0, int(bonus))
            if normal_value < 0:
                text = f"**{normal_value}** {self._CHIP_LOSS_EMOJI}"
            else:
                text = f"**{normal_value}** {self._CHIP_EMOJI}"
            if bonus_value > 0:
                text += f" • **{bonus_value}** {self._CHIP_BONUS_EMOJI}"
            return text

        async def _wait_for_game_round_commit_turn(self, guild_id: int, user_id: int, sequence: int):
            state = self._game_round_order_state(guild_id, user_id)
            condition: asyncio.Condition = state["condition"]
            async with condition:
                await condition.wait_for(lambda: int(state.get("next_commit", 1) or 1) >= int(sequence))

        async def _complete_game_round_sequence(self, guild_id: int, user_id: int, sequence: int | None):
            if sequence is None:
                return
            state = self._game_round_order_state(guild_id, user_id)
            condition: asyncio.Condition = state["condition"]
            async with condition:
                completed: set[int] = state["completed"]
                reservations: dict[int, dict[str, int]] = state["reservations"]
                completed_sequence = int(sequence)
                next_commit = int(state.get("next_commit", 1) or 1)

                # A rotina pode ser chamada no caminho normal e novamente pelo
                # finally de recuperação. Chamadas repetidas de uma sequência já
                # avançada precisam ser no-op para não acumular IDs na memória.
                if completed_sequence < next_commit:
                    return

                completed.add(completed_sequence)
                while next_commit in completed:
                    completed.remove(next_commit)
                    reservations.pop(next_commit, None)
                    next_commit += 1
                state["next_commit"] = next_commit
                condition.notify_all()

        async def _wait_for_game_round_delivery_turn(self, guild_id: int, user_id: int, sequence: int):
            state = self._game_round_order_state(guild_id, user_id)
            condition: asyncio.Condition = state["delivery_condition"]
            async with condition:
                await condition.wait_for(lambda: int(state.get("next_delivery", 1) or 1) >= int(sequence))

        async def _complete_game_round_delivery_sequence(self, guild_id: int, user_id: int, sequence: int | None):
            if sequence is None:
                return
            state = self._game_round_order_state(guild_id, user_id)
            condition: asyncio.Condition = state["delivery_condition"]
            async with condition:
                delivered: set[int] = state["delivered"]
                completed_sequence = int(sequence)
                next_delivery = int(state.get("next_delivery", 1) or 1)
                if completed_sequence < next_delivery:
                    return
                delivered.add(completed_sequence)
                while next_delivery in delivered:
                    delivered.remove(next_delivery)
                    next_delivery += 1
                state["next_delivery"] = next_delivery
                condition.notify_all()

        def _game_animation_state(self, guild_id: int) -> dict[str, object]:
            self._ensure_game_animation_runtime()
            guild_key = int(guild_id)
            state = self._game_animation_states.get(guild_key)
            if state is None:
                state = {"lock": asyncio.Lock(), "active": None}
                self._game_animation_states[guild_key] = state
            return state

        def _next_game_animation_session_id(self, *, guild_id: int, kind: str, owner_id: int) -> str:
            return f"{kind}:{guild_id}:{owner_id}:{time.monotonic_ns()}"

        async def _activate_game_animation_session(
            self,
            guild_id: int,
            session_id: str,
            *,
            kind: str,
            owner_id: int,
        ) -> asyncio.Event:
            state = self._game_animation_state(guild_id)
            lock: asyncio.Lock = state["lock"]
            async with lock:
                previous = state.get("active")
                if isinstance(previous, dict) and previous.get("session_id") != session_id:
                    previous_skip = previous.get("skip_event")
                    if isinstance(previous_skip, asyncio.Event):
                        previous_skip.set()
                skip_event = asyncio.Event()
                state["active"] = {
                    "session_id": str(session_id),
                    "kind": str(kind),
                    "owner_id": int(owner_id),
                    "skip_event": skip_event,
                    "created_at": time.monotonic(),
                }
                return skip_event

        async def _release_game_animation_session(self, guild_id: int, session_id: str):
            guild_key = int(guild_id)
            state = self._game_animation_states.get(guild_key)
            if state is None:
                return
            lock: asyncio.Lock = state["lock"]
            async with lock:
                active = state.get("active")
                if isinstance(active, dict) and active.get("session_id") == session_id:
                    state["active"] = None
            if state.get("active") is None:
                self._game_animation_states.pop(guild_key, None)

        async def _wait_game_animation_delay(self, cancel_event: asyncio.Event | None, delay: float) -> bool:
            seconds = max(0.0, float(delay or 0.0))
            if cancel_event is None:
                if seconds > 0:
                    await asyncio.sleep(seconds)
                return True
            if cancel_event.is_set():
                return False
            if seconds <= 0:
                return not cancel_event.is_set()
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
                return False
            except asyncio.TimeoutError:
                return not cancel_event.is_set()

        def _is_edit_rate_limited(self, exc: Exception) -> bool:
            if getattr(exc, "status", None) == 429:
                return True
            if getattr(exc, "retry_after", None) is not None:
                return True
            return "rate limit" in str(exc).casefold()

        def _is_permanent_game_message_error(self, exc: Exception) -> bool:
            if isinstance(exc, (discord.Forbidden, discord.NotFound)):
                return True
            try:
                status = int(getattr(exc, "status", 0) or 0)
            except Exception:
                status = 0
            return 400 <= status < 500 and status != 429

        def _game_message_edit_lock(self, message: discord.Message) -> asyncio.Lock:
            self._ensure_game_animation_runtime()
            message_id = int(getattr(message, "id", 0) or id(message))
            lock = self._game_message_edit_locks.get(message_id)
            if lock is None:
                lock = asyncio.Lock()
                self._game_message_edit_locks[message_id] = lock
            return lock

        def _drop_game_message_edit_lock(self, message: discord.Message | None):
            if message is None:
                return
            self._ensure_game_animation_runtime()
            message_id = int(getattr(message, "id", 0) or id(message))
            self._game_message_edit_locks.pop(message_id, None)

        async def _edit_game_message(
            self,
            message: discord.Message,
            *,
            view: discord.ui.LayoutView,
            final: bool = False,
            cancel_event: asyncio.Event | None = None,
        ) -> bool:
            if final:
                cancel_event = None
            attempts = 10 if final else 4
            delay = 0.75 if final else 0.30
            lock = self._game_message_edit_lock(message)
            async with lock:
                for attempt in range(attempts):
                    if not final and cancel_event is not None and cancel_event.is_set():
                        return False
                    try:
                        await message.edit(view=view)
                        return True
                    except Exception as exc:
                        if self._is_permanent_game_message_error(exc):
                            return False
                        if attempt >= attempts - 1:
                            break
                        if self._is_edit_rate_limited(exc):
                            retry_after = getattr(exc, "retry_after", None)
                            try:
                                sleep_for = float(retry_after) if retry_after is not None else delay
                            except Exception:
                                sleep_for = delay
                            if not await self._wait_game_animation_delay(cancel_event, max(0.35, min(sleep_for, 5.0))):
                                return False
                            delay = min(delay * 1.6, 5.0)
                            continue
                        if not await self._wait_game_animation_delay(cancel_event, max(0.20, min(delay, 2.0))):
                            return False
                        delay = min(delay * 1.5, 2.5)
            return False

        async def _send_game_message(
            self,
            channel: discord.abc.Messageable,
            *,
            view: discord.ui.LayoutView,
            final: bool = False,
            cancel_event: asyncio.Event | None = None,
        ) -> discord.Message | None:
            if final:
                cancel_event = None
            attempts = 10 if final else 4
            delay = 0.75 if final else 0.30
            for attempt in range(attempts):
                if not final and cancel_event is not None and cancel_event.is_set():
                    return None
                try:
                    return await channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())
                except Exception as exc:
                    if self._is_permanent_game_message_error(exc):
                        return None
                    if attempt >= attempts - 1:
                        break
                    if self._is_edit_rate_limited(exc):
                        retry_after = getattr(exc, "retry_after", None)
                        try:
                            sleep_for = float(retry_after) if retry_after is not None else delay
                        except Exception:
                            sleep_for = delay
                        if not await self._wait_game_animation_delay(cancel_event, max(0.35, min(sleep_for, 5.0))):
                            return None
                        delay = min(delay * 1.6, 5.0)
                        continue
                    if not await self._wait_game_animation_delay(cancel_event, max(0.20, min(delay, 2.0))):
                        return None
                    delay = min(delay * 1.5, 2.5)
            return None

        async def _delete_game_message(self, message: discord.Message | None):
            if message is None:
                return
            try:
                await message.delete()
            except Exception:
                pass
            finally:
                self._drop_game_message_edit_lock(message)

        def _is_own_game_message(self, message: discord.Message | None) -> bool:
            if message is None:
                return False
            bot_user = getattr(getattr(self, "bot", None), "user", None)
            bot_user_id = getattr(bot_user, "id", None)
            return bot_user_id is not None and getattr(getattr(message, "author", None), "id", None) == bot_user_id

        async def _render_or_replace_game_message(
            self,
            source_message: discord.Message,
            target_message: discord.Message | None,
            *,
            view: discord.ui.LayoutView,
            final: bool = False,
            cancel_event: asyncio.Event | None = None,
        ) -> discord.Message | None:
            if target_message is not None and self._is_own_game_message(target_message):
                if await self._edit_game_message(target_message, view=view, final=final, cancel_event=cancel_event):
                    return target_message
                if not final and cancel_event is not None and cancel_event.is_set():
                    return target_message

            channel = getattr(target_message, "channel", None) or getattr(source_message, "channel", None)
            if channel is None:
                return None
            replacement = await self._send_game_message(channel, view=view, final=final, cancel_event=cancel_event)
            if replacement is None:
                return None
            if target_message is not None and target_message is not replacement:
                if self._is_own_game_message(target_message):
                    await self._delete_game_message(target_message)
                else:
                    self._drop_game_message_edit_lock(target_message)
            return replacement

        async def _deliver_game_result(
            self,
            source_message: discord.Message,
            target_message: discord.Message | None,
            *,
            view: discord.ui.LayoutView,
            guild_id: int,
            achievement_user_id: int | None = None,
            achievement_keys: list[str] | tuple[str, ...] | None = None,
        ) -> discord.Message | None:
            delivery_lock = self._game_result_delivery_lock(guild_id)
            async with delivery_lock:
                target = target_message or source_message
                if target is None:
                    return None
                delivered = await self._render_or_replace_game_message(source_message, target, view=view, final=True)
                if delivered is None:
                    self._drop_game_message_edit_lock(target)
                    logging.getLogger("gincana.roleta").warning(
                        "não foi possível entregar o resultado do jogo | guild=%s channel=%s message=%s",
                        getattr(getattr(source_message, "guild", None), "id", None),
                        getattr(getattr(source_message, "channel", None), "id", None),
                        getattr(target, "id", None),
                    )
                    delivered = target
                else:
                    self._drop_game_message_edit_lock(delivered)

                if achievement_keys and achievement_user_id is not None:
                    await self._send_achievement_notices(
                        source_message.channel,
                        int(guild_id),
                        int(achievement_user_id),
                        achievement_keys,
                    )
                return delivered

        async def _confirm_game_negative_from_message(
            self,
            message: discord.Message,
            guild_id: int,
            user_id: int,
            amount: int,
            *,
            title: str,
        ) -> bool:
            order_state = self._game_round_order_state(guild_id, user_id)
            wait_until = int(order_state.get("issued", 0) or 0) + 1

            async def _wait_prior_results():
                await self._wait_for_game_round_delivery_turn(guild_id, user_id, wait_until)

            return await self._confirm_negative_from_message(
                message,
                guild_id,
                user_id,
                amount,
                title=title,
                before_show=_wait_prior_results,
            )
