import asyncio
from copy import deepcopy
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import discord
from pymongo.errors import DuplicateKeyError

from cogs.games import GamesCog, _RacePanelView, _RaceRerollConfirmView, _RebornConfirmView
from cogs.games.chip_profile_renderer import build_profile_badges
from cogs.games.commands.admin import _EconomyPanelView
from cogs.games.commands.chip_admin import _AdminRaceModal
from cogs.games.constants import RACE_COMMAND_NAMES
from cogs.games.games.alvo import _TargetJoinView
from cogs.games.games.corrida import _RaceLobbyView
from cogs.games.games.poker import PokerGame, PokerSelectionView
from cogs.games.games.truco import TrucoGame, TrucoChallengeView, TrucoHandView
from cogs.games.services.audio import BUCKSHOT_SHOT_VARIANTS, _BuckshotLobbySound
from cogs.games.services.buckshot_wallet import awards, paid_entries, split_entry
from db import SettingsDB


class Collection:
    """Async in-memory Mongo operations used by the round and player receipts."""
    def __init__(self):
        self.documents = []
        self.fail_after = None

    def match(self, doc, query):
        missing = object()
        for key, expected in query.items():
            value = doc
            for part in key.split("."):
                value = value.get(part, missing) if isinstance(value, dict) else missing
            if isinstance(expected, dict) and "$exists" in expected:
                if (value is not missing) != expected["$exists"]:
                    return False
            elif value != expected:
                return False
        return True

    async def find_one(self, query, projection=None):
        await asyncio.sleep(0)
        return next((deepcopy(d) for d in self.documents if self.match(d, query)), None)

    async def find(self, query, projection=None):
        for doc in list(self.documents):
            if self.match(doc, query):
                yield deepcopy(doc)

    async def insert_one(self, doc):
        await asyncio.sleep(0)
        if any(d.get("_id") == doc["_id"] for d in self.documents):
            raise DuplicateKeyError("round exists")
        self.documents.append(deepcopy(doc))

    async def update_one(self, query, update, upsert=False):
        await asyncio.sleep(0)
        doc = next((d for d in self.documents if self.match(d, query)), None)
        inserted = None
        if doc is None and upsert:
            doc = {k: v for k, v in query.items() if not isinstance(v, dict)}
            inserted = doc.setdefault("_id", len(self.documents) + 1)
            self.documents.append(doc)
        if doc is not None:
            doc.update(deepcopy(update.get("$set", {})))
            for key in update.get("$unset", {}):
                doc.pop(key, None)
            if self.fail_after and self.fail_after(doc):
                self.fail_after = None
                raise ConnectionError("write committed but acknowledgement lost")
        return SimpleNamespace(matched_count=int(doc is not None and inserted is None), upserted_id=inserted)

    async def delete_one(self, query):
        self.documents[:] = [d for d in self.documents if not self.match(d, query)]


def missing():
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Missing message")


class Channel:
    id = 10

    def __init__(self):
        self.posts = []
        self.fail_panel = False

    async def send(self, text="", **kwargs):
        if self.fail_panel and "view" in kwargs:
            self.fail_panel = False
            raise missing()
        post = SimpleNamespace(id=1000 + len(self.posts), text=text, view=kwargs.get("view"), channel=self)
        async def edit(**kwargs):
            post.view = kwargs.get("view")
            return post
        post.edit = AsyncMock(side_effect=edit)
        self.posts.append(post)
        return post

    def get_partial_message(self, mid):
        return next((p for p in self.posts if p.id == mid), SimpleNamespace(edit=AsyncMock(side_effect=missing())))


def user(uid):
    return SimpleNamespace(id=uid, display_name=f"Pessoa {uid}", mention=f"<@{uid}>", bot=False, voice=None)


class BuckshotTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = SettingsDB.__new__(SettingsDB)
        self.db.user_cache = {}
        self.db.guild_cache = {}
        self.db._resolved_tts_cache = {}
        self.db._chip_change_listeners = []
        self.db.coll, self.db.buckshot_rounds = Collection(), Collection()
        self.channel = Channel()
        self.members = {i: user(i) for i in (1, 2, 3)}
        self.guild = SimpleNamespace(id=44, get_member=self.members.get, fetch_member=AsyncMock(side_effect=missing()),
                                     voice_client=None, me=SimpleNamespace(voice=None))
        for member in self.members.values():
            member.guild = self.guild
        self.channel.guild = self.guild
        self.bot = SimpleNamespace(get_guild=lambda _: self.guild, get_channel=lambda _: self.channel, is_ready=lambda: True)
        self.cogs = []
        self.cog = self.make_cog()
        self.cog._buckshot_shot_clips = self.cog._load_buckshot_shot_clips()

    def make_cog(self):
        cog = GamesCog(self.bot, self.db)
        cog._special_variant_chance_for_user = lambda *args: 0
        self.cogs.append(cog)
        return cog

    async def asyncTearDown(self):
        for cog in self.cogs:
            await cog._close_buckshot_tasks()
            await cog._chip_rank_cache.close()

    def message(self, uid=1, mid=100):
        return SimpleNamespace(id=mid, author=self.members[uid], guild=self.guild, channel=self.channel, content="buckshot")

    def interact(self, uid):
        return SimpleNamespace(user=self.members[uid], guild=self.guild,
                               response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
                               followup=SimpleNamespace(send=AsyncMock()))

    def seed(self, uid, **fields):
        doc = {"type": "user", "guild_id": 44, "user_id": uid, **fields}
        self.db.user_cache[44, uid] = deepcopy(doc)
        self.db.coll.documents.append(deepcopy(doc))

    def lobby_voice(self, channel):
        voice = Mock(channel=channel, source=None)
        voice.is_connected.return_value = True
        voice.is_playing.return_value = False
        voice.is_paused.return_value = False
        voice.disconnect = AsyncMock()

        def play(source):
            voice.source = source

        def stop():
            voice.is_playing.return_value = False
            voice.source = None

        async def connect(guild, target, **kwargs):
            self.assertEqual(target, channel)
            guild.voice_client = voice
            guild.me.voice = SimpleNamespace(channel=target)
            return voice

        voice.play.side_effect = play
        voice.stop.side_effect = stop
        tts = SimpleNamespace(_ensure_connected=AsyncMock(side_effect=connect))
        self.bot.get_cog = Mock(return_value=tts)
        return voice, tts

    async def open(self, mid=100):
        self.assertTrue(await self.cog._handle_buckshot_trigger(self.message(mid=mid)))
        return self.cog._buckshot_sessions[44]

    async def finish(self, game, reason="deadline"):
        self.cog._begin_buckshot_finish(game, reason)
        await asyncio.wait_for(asyncio.shield(game.finish), 1)
        self.assertNotIn(44, self.cog._buckshot_sessions)

    async def test_simultaneous_open_and_stale_buttons(self):
        await asyncio.gather(*(self.cog._handle_buckshot_trigger(self.message(uid, uid + 100)) for uid in (1, 2)))
        game = self.cog._buckshot_sessions[44]
        self.assertEqual(len(await paid_entries(self.db, game)), 1)
        original = game.closes_at
        await game.view.join_round(self.interact(3))
        self.assertEqual(game.closes_at, original)
        await self.finish(game)
        again = self.interact(2)
        await game.view.join_round(again)
        self.assertIn("fecharam", again.followup.send.await_args.args[0])

    async def test_duplicate_join_cache_miss_and_deleted_panel(self):
        game = await self.open()
        first, second = self.interact(2), self.interact(2)
        await asyncio.gather(game.view.join_round(first), game.view.join_round(second))
        self.assertEqual(self.db.get_user_chips(44, 2), 75)
        self.assertEqual(len(await paid_entries(self.db, game)), 2)
        self.members.pop(2)
        game.message.edit = AsyncMock(side_effect=missing())
        with patch("cogs.games.games.buckshot.random.choice", return_value=1):
            await game.view.start_round(self.interact(1))
            await asyncio.wait_for(asyncio.shield(game.finish), 1)
        self.assertEqual(len(self.channel.posts), 2)
        self.assertEqual((self.db.get_user_chips(44, 2), self.db.get_user_bonus_chips(44, 2)), (125, 0))
        final = self.channel.posts[-1].view.to_components()[0]
        self.assertEqual(final["accent_color"], 0x992D22)
        report = final["components"][0]["content"]
        self.assertIn("<a:r_gun01:1484661880323838002> Buckshot", report)
        self.assertIn("<@1>", report)
        self.assertIn("**+25** <:emoji_64:1485043651292827788>", report)
        self.assertNotIn("de bônus", report)
        self.assertIn("Entrada de volta", report)
        self.assertNotIn("saiu da call", report)
        self.assertEqual(self.db.get_user_game_stats(44, 2)["games_played"], 1)
        for uid in (1, 2):
            profile = await self.db.coll.find_one({"type": "user", "guild_id": 44, "user_id": uid})
            self.assertIn("first_game", profile["game_achievements"]["unlocked"])

    async def test_private_ack_and_reply_precede_slow_panel_edit(self):
        game = await self.open()
        clicked = self.interact(2)
        wait, release = asyncio.Event(), asyncio.Event()
        async def slow(**kwargs):
            wait.set()
            await release.wait()
        game.message.edit = slow
        task = asyncio.create_task(game.view.join_round(clicked))
        await asyncio.wait_for(wait.wait(), 1)
        clicked.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(clicked.followup.send.await_args.args[0], "Você entrou! **−25** <:emoji_65:1485043671077228786>")
        release.set()
        await task

    async def test_negative_confirmation_does_not_block_or_charge_late_join(self):
        self.seed(3, chips=0)
        game = await self.open()
        await game.view.join_round(self.interact(2))
        waiting, release = asyncio.Event(), asyncio.Event()
        async def confirm(*args, **kwargs):
            waiting.set()
            await release.wait()
            return True
        self.cog._confirm_negative_ephemeral = confirm
        clicked = self.interact(3)
        join = asyncio.create_task(game.view.join_round(clicked))
        await asyncio.wait_for(waiting.wait(), 1)
        closes_at = game.closes_at
        with patch("cogs.games.games.buckshot.SHOT_ANIMATION_SECONDS", 0.08):
            await game.view.start_round(self.interact(1))
            self.assertEqual(game.closes_at, closes_at)
            self.assertEqual(game.phase, "closing")
            await asyncio.wait_for(asyncio.shield(game.finish), 1)
        release.set()
        await join
        self.assertEqual(self.db.get_user_chips(44, 3), 0)
        self.assertIn("Sem cobrança", clicked.followup.send.await_args.args[0])

    async def test_uncertain_legacy_settlement_resumed_after_restart_once(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        await game.view.join_round(self.interact(3))
        await self.db.buckshot_rounds.update_one(game.identity, {
            "$set": {"phase": "draw", "eliminated": 1, "common_pot": True},
            "$unset": {"group_bonus": ""},
        })
        record = await self.db.buckshot_rounds.find_one(game.identity)
        self.db.coll.fail_after = lambda d: d["user_id"] == 2 and "settled" in d["buckshot_receipt"]
        with self.assertRaises(ConnectionError):
            await self.cog._settle_buckshot(game, record)
        await self.db.set_user_tts(44, 2, speaker_name="Nina")
        await self.cog._close_buckshot_tasks()
        other = self.make_cog()
        await other.cog_load()
        await other._buckshot_recovery_task
        await asyncio.wait_for(asyncio.shield(other._buckshot_sessions[44].finish), 1)
        self.assertEqual(self.db.buckshot_rounds.documents, [])
        self.assertEqual(self.db.get_user_chips(44, 2), 113)
        self.assertEqual(self.db.get_user_chips(44, 3), 112)
        self.assertEqual(self.db.get_user_game_stats(44, 2)["buckshot_survivals"], 1)
        self.assertEqual(self.db.get_user_bonus_chips(44, 2), 13)
        self.assertEqual(self.db.get_user_bonus_chips(44, 3), 12)
        self.assertEqual(self.db.get_user_tts(44, 2)["speaker_name"], "Nina")
        self.guild.fetch_member.assert_not_awaited()

    async def test_restart_before_draw_refunds_sources_and_keeps_changefate(self):
        expiry = time.time() + 300
        self.seed(1, chips=50, bonus_chips=7, race_key="sortudo", race_skill_changefate_golden_until=expiry,
                  race_skill_coinflip_temp_bonus=11, race_skill_coinflip_temp_expires_at=expiry)
        with patch("config.GAMES_RACES_ENABLED", True):
            game = await self.open()
        self.assertEqual(game.stake, 30)
        self.assertEqual(self.db.get_user_chips(44, 1), 38)
        await self.cog._close_buckshot_tasks()
        other = self.make_cog()
        await other._recover_buckshot_rounds()
        await asyncio.wait_for(asyncio.shield(other._buckshot_sessions[44].finish), 1)
        doc = self.db._get_user_doc(44, 1)
        self.assertEqual((doc["chips"], doc["bonus_chips"], doc["race_skill_coinflip_temp_bonus"]), (50, 7, 11))
        self.assertEqual(doc["race_skill_coinflip_temp_expires_at"], expiry)
        self.assertEqual(doc["race_skill_changefate_golden_until"], expiry)
        self.assertIn("reiniciou", str(self.channel.posts[0].view.to_components()))

    @patch("config.GAMES_RACES_ENABLED", True)
    async def test_expired_changefate_charges_normal_price(self):
        self.seed(1, chips=100, race_key="sortudo", race_skill_changefate_golden_until=time.time()+200)
        game = await self.open()
        await game.view.join_round(self.interact(2))
        doc = self.db._get_user_doc(44, 1)
        doc["race_skill_changefate_golden_until"] = time.time()-1
        await self.db._save_user_doc(44, 1, doc)
        with patch("cogs.games.games.buckshot.random.choice", return_value=1):
            await self.finish(game)
        self.assertEqual(self.db.get_user_chips(44, 1), 75)
        self.assertEqual((self.db.get_user_chips(44, 2), self.db.get_user_bonus_chips(44, 2)), (125, 0))
        result = str(game.message.view.to_components())
        self.assertIn("Dourado encerrou · Entrada **25", result)
        self.assertIn("**5 <:emoji_63:1485041721573249135>** de volta", result)

    @patch("config.GAMES_RACES_ENABLED", True)
    async def test_valid_changefate_and_joker(self):
        self.seed(1, chips=100, race_key="sortudo", race_skill_changefate_golden_until=time.time()+100)
        self.seed(2, chips=100, race_key="coringa", race_skill_joker_until=time.time()+100)
        game = await self.open()
        self.assertEqual(game.view.to_components()[0]["accent_color"], discord.Color.gold().value)
        self.assertIn("<a:uzi:1487936659692458054> Buckshot dourado", str(game.view.to_components()))
        self.assertEqual(game.view.join.emoji.id, 1487936417790431433)
        self.assertEqual(game.view.start.emoji.id, 1487936913431072780)
        await game.view.join_round(self.interact(2))
        with patch("cogs.games.games.buckshot.random.choice", return_value=2):
            await self.finish(game)
        self.assertNotIn("race_skill_changefate_golden_until", self.db._get_user_doc(44, 1))
        self.assertNotIn("race_skill_joker_until", self.db._get_user_doc(44, 2))
        self.assertGreater(self.db.get_user_bonus_chips(44, 2), 0)
        self.assertEqual(self.db.get_user_bonus_chips(44, 1), 25)
        self.assertEqual(self.db.get_user_game_stats(44, 1)["buckshot_golden_survivals"], 1)
        self.assertEqual(game.message.view.to_components()[0]["accent_color"], 0x992D22)

    async def test_buckshot_and_truco_have_separate_golden_chances(self):
        del self.cog._special_variant_chance_for_user
        with patch("cogs.games.games.buckshot.random.random", return_value=0.05):
            game = await self.open()
            self.assertFalse(game.golden)
            self.assertEqual(self.cog._roll_truco_variant_for_user(44, 1), "golden")
        await self.finish(game)
        self.cog._buckshot_last_used.clear()
        with patch("cogs.games.games.buckshot.random.random", return_value=0.0499):
            self.assertTrue(await self.cog._handle_buckshot_trigger(self.message(mid=101)))
        golden = self.cog._buckshot_sessions[44]
        self.assertTrue(golden.golden)
        self.assertEqual(golden.stake, 30)
        self.assertNotIn("Bônus do grupo", str(golden.view.to_components()))

    async def test_paused_races_leave_commands_and_old_controls_inert(self):
        self.seed(1, chips=100, race_key="fenix", race_active=True)
        before = deepcopy(self.db._get_user_doc(44, 1))
        message = self.message()
        ctx = SimpleNamespace(guild=self.guild, channel=self.channel, author=self.members[1], message=message,
                              reply=AsyncMock())
        for command in GamesCog.__cog_commands__:
            if command.name in RACE_COMMAND_NAMES:
                await command.callback(self.cog, ctx)
        ctx.reply.assert_not_awaited()
        for alias in ("race", "raça", "habilidades"):
            message.content = alias
            self.assertTrue(await self.cog._handle_race_trigger(message))
        self.assertEqual(self.channel.posts, [])

        panel = _RacePanelView(self.cog, guild_id=44, user_id=1)
        reroll = _RaceRerollConfirmView(panel, confirmation_token=1, normal_balance=100)
        reborn = _RebornConfirmView(self.cog, guild_id=44, user_id=1, mode="normal_to_bonus",
                                   amount=100, command_prefix="_")
        admin = _EconomyPanelView(self.cog, guild=self.guild, opener_id=1)
        modal = _AdminRaceModal(self.cog, opener_id=1)
        for callback in (panel._toggle_race, panel._reroll, reroll._continue, reborn._continue,
                         admin._manage_race, modal.on_submit):
            interaction = self.interact(1)
            await callback(interaction)
            interaction.response.defer.assert_awaited_once()
        admin_buttons = [
            button for button in admin.walk_children()
            if isinstance(button, discord.ui.Button) and button.label == "Gerenciar habilidades"
        ]
        self.assertEqual(admin_buttons, [])
        self.assertNotIn("habilidades", str(admin.to_components()).lower())

        await self.cog._set_user_race_key(44, 1, "sortudo", reset_state=True)
        await self.cog._set_user_race_active(44, 1, False)
        self.assertFalse((await self.cog._reroll_user_race(44, 1))[0])
        self.assertFalse(self.cog._is_user_race_active(44, 1))
        self.assertEqual(self.db._get_user_doc(44, 1), before)

    async def test_chip_profile_hides_inactive_skills_and_keeps_achievement_progress(self):
        self.seed(1, chips=120, race_key="preto", race_active=True)
        member = self.members[1]
        self.assertTrue(await self.cog._unlock_achievement(44, 1, "first_game"))

        data = self.cog._build_chip_profile_data(member)
        self.assertIsNone(data.race_name)
        self.assertIn("_daily disponível", build_profile_badges(data))
        card = str(self.cog._make_chip_balance_view(member).to_components())
        self.assertNotIn("Raça", card)
        self.assertNotIn("Conquistas", card)
        self.assertIn("120", card)

        with patch("config.GAMES_RACES_ENABLED", True):
            self.assertIn("HABILIDADES · Preto", build_profile_badges(self.cog._build_chip_profile_data(member)))
            await self.cog._set_user_race_active(44, 1, False)
            self.assertIsNone(self.cog._build_chip_profile_data(member).race_name)
            self.assertNotIn("Raça", str(self.cog._make_chip_balance_view(member).to_components()))

        self.assertEqual(self.cog._get_unlocked_achievement_keys(44, 1), ["first_game"])

    async def test_paused_races_do_not_spend_or_apply_saved_effects(self):
        expiry = time.time() + 300
        self.seed(1, chips=100, bonus_chips=3, race_key="sortudo", race_active=True,
                  race_sortudo_blessing_charges=2, race_skill_changefate_golden_until=expiry,
                  race_skill_coinflip_temp_bonus=25, race_skill_coinflip_temp_expires_at=expiry)
        self.seed(2, chips=100, race_key="coringa", race_active=True, race_skill_joker_until=expiry)
        self.seed(3, chips=100, race_key="fenix", race_active=True, race_state={"fenix": {"embers": 2}})
        saved = {
            uid: {key: deepcopy(value) for key, value in self.db._get_user_doc(44, uid).items()
                  if key.startswith("race_")}
            for uid in (1, 2, 3)
        }
        game = await self.open()
        self.assertEqual(self.db.get_user_chips(44, 1), 78)
        self.assertEqual(game.stake, 25)
        for uid in (2, 3):
            await game.view.join_round(self.interact(uid))
        with patch("cogs.games.games.buckshot.random.choice", return_value=2):
            await self.finish(game)
        self.assertEqual(self.db.get_user_bonus_chips(44, 2), 0)
        self.assertEqual(self.db.get_user_bonus_chips(44, 3), 3)
        self.assertEqual((await self.cog._sync_sortudo_blessings(44, 1))["charges"], 0)

        daily = await self.cog._claim_daily_view(44, 1)
        self.assertIn("+2 giros de roleta", str(daily.to_components()))
        self.assertNotIn("Prêmio Extra", str(daily.to_components()))
        for uid, expected in saved.items():
            actual = {key: value for key, value in self.db._get_user_doc(44, uid).items() if key.startswith("race_")}
            self.assertEqual(actual, expected)

    async def test_paused_races_survive_a_chip_reset(self):
        self.seed(1, chips=150, race_key="sortudo", race_active=True, race_sortudo_blessing_charges=2,
                  race_skill_0to1_cutoff_ts=123.0)
        self.db.coll.update_many = AsyncMock()

        await self.db._cleanup_removed_game_races()
        self.db.coll.update_many.assert_not_awaited()
        await self.db.reset_guild_chip_economy(44)
        update = self.db.coll.update_many.await_args.args[1]
        for fields in update.values():
            self.assertTrue(all(not field.startswith("race_") for field in fields))
        await self.cog._force_full_reset_ficha_profile(44, 1)
        doc = self.db._get_user_doc(44, 1)
        self.assertEqual(doc["chips"], 100)
        self.assertEqual(doc["race_key"], "sortudo")
        self.assertTrue(doc["race_active"])
        self.assertEqual(doc["race_sortudo_blessing_charges"], 2)
        self.assertEqual(doc["race_skill_0to1_cutoff_ts"], 123.0)

    async def test_failed_open_does_not_lose_entry(self):
        self.channel.fail_panel = True
        game = await self.open()
        await asyncio.wait_for(asyncio.shield(game.finish), 1)
        self.assertEqual(self.db.get_user_chips(44, 1), 100)
        self.assertIsNone(game.message.view.to_components()[0]["accent_color"])
        self.assertEqual(self.db.buckshot_rounds.documents, [])
        self.assertIn("Entrada devolvida", str(self.channel.posts[-1].view.to_components()))

    async def test_prefix_and_automatic_deadline_and_replayed_message(self):
        message = self.message()
        message.content = "_buckshot"
        ctx = SimpleNamespace(message=message, guild=self.guild, channel=self.channel, author=message.author, reply=AsyncMock())
        with patch("cogs.games.games.buckshot.LOBBY_SECONDS", 0.04):
            await GamesCog.buckshot_command.callback(self.cog, ctx)
        game = self.cog._buckshot_sessions[44]
        ctx.reply.assert_not_awaited()
        await asyncio.wait_for(asyncio.shield(game.timer), 1)
        await asyncio.wait_for(asyncio.shield(game.finish), 1)
        self.assertEqual(self.db.get_user_chips(44, 1), 100)
        result = str(game.message.view.to_components())
        self.assertIn("<:armavermelha:1578513777492492308> Buckshot cancelado", result)
        self.assertIn("Faltou gente", result)
        self.assertNotIn("temporário", result)
        self.cog._buckshot_last_used.clear()
        await GamesCog.buckshot_command.callback(self.cog, ctx)
        self.assertFalse(self.cog._buckshot_sessions)

    async def test_stale_profile_and_failed_discord_ack(self):
        self.seed(1, chips=100, bonus_chips=0)
        earlier = self.db._get_user_doc(44, 1)
        game = await self.open()
        earlier["test_preference"] = 7
        await self.db._save_user_doc(44, 1, earlier)
        clicked = self.interact(3)
        clicked.response.defer.side_effect = missing()
        await game.view.join_round(clicked)
        self.assertEqual(self.db.get_user_chips(44, 1), 75)
        self.assertEqual(set(await paid_entries(self.db, game)), {1})
        self.assertEqual(self.db._get_user_doc(44, 1)["test_preference"], 7)

    async def test_sfx_does_not_interrupt_busy_voice(self):
        channel = Mock()
        vc = Mock()
        vc.is_connected.return_value = True
        vc.channel = channel
        vc.is_playing.return_value = True
        guild = SimpleNamespace(voice_client=vc)
        self.assertIsNone(self.cog._play_buckshot_sfx(guild, channel))
        vc.stop.assert_not_called()
        vc.move_to.assert_not_called()

    async def test_shot_can_play_the_original_or_any_opus_variant(self):
        channel = SimpleNamespace(id=10)
        voice, _ = self.lobby_voice(channel)
        self.guild.voice_client = voice
        clips = self.cog._buckshot_shot_clips
        self.assertIn(clips[0].name, {"buckshot-arcade.ogg", "buckshot.mp3", "buckshot-arcade.wav"})
        self.assertEqual(tuple(clip.name for clip in clips[1:]), BUCKSHOT_SHOT_VARIANTS)

        with (patch("discord.FFmpegPCMAudio") as decoder,
              patch("cogs.games.services.audio._read_opus_file") as read_file):
            for clip in clips:
                with patch("cogs.games.services.audio.choice", return_value=clip) as pick:
                    sound = self.cog._play_buckshot_sfx(self.guild, channel)
                    pick.assert_called_once_with(clips)
                self.assertIs(sound, voice.source)
                self.assertTrue(sound.is_opus())
                for packet in clip.packets[:clip.impact_packet]:
                    self.assertEqual(await asyncio.to_thread(sound.read), packet)
                    self.assertFalse(sound.impact_at.done())
                self.assertEqual(await asyncio.to_thread(sound.read), clip.packets[clip.impact_packet])
                self.assertGreaterEqual(await asyncio.wait_for(sound.impact_at, 1), sound.play_at)
        decoder.assert_not_called()
        read_file.assert_not_called()
        voice.disconnect.assert_not_awaited()

    async def test_shot_uses_only_a_ready_connection_and_keeps_it_after_playback(self):
        channel = SimpleNamespace(id=10)
        voice, _ = self.lobby_voice(channel)
        channel.connect = AsyncMock(return_value=voice)
        self.assertIsNone(self.cog._play_buckshot_sfx(self.guild, channel))
        self.guild.voice_client = voice
        voice.is_connected.return_value = False
        self.assertIsNone(self.cog._play_buckshot_sfx(self.guild, channel))
        voice.is_connected.return_value = True
        sound = self.cog._play_buckshot_sfx(self.guild, channel)
        while sound.read():
            pass
        voice.play.assert_called_once_with(sound)
        voice.disconnect.assert_not_awaited()
        channel.connect.assert_not_awaited()

    async def test_opening_spin_then_reload_for_later_hosts_in_the_same_call(self):
        channel = SimpleNamespace(id=10)
        voice, tts = self.lobby_voice(channel)
        for uid in (1, 3):
            self.members[uid].voice = SimpleNamespace(channel=channel)
        self.members[1].move_to = AsyncMock()
        self.members[3].move_to = AsyncMock()

        first = await self.open()
        await first.lobby_sound
        spin_sample = _BuckshotLobbySound(self.cog._sfx_path("buckshot-spin.ogg")).read()
        self.assertEqual(voice.source.read(), spin_sample)
        await first.view.join_round(self.interact(2))
        with patch("cogs.games.games.buckshot.random.choice", return_value=2):
            await self.finish(first)

        reload_sample = _BuckshotLobbySound(self.cog._sfx_path("buckshot-reload.ogg")).read()
        for uid, round_id in ((3, 101), (1, 102)):
            self.cog._buckshot_last_used.clear()
            self.assertTrue(await self.cog._handle_buckshot_trigger(self.message(uid, round_id)))
            game = self.cog._buckshot_sessions[44]
            await game.lobby_sound
            self.assertEqual(voice.source.read(), reload_sample)
            await self.finish(game)

        tts._ensure_connected.assert_awaited_once_with(
            self.guild, channel, only_if_disconnected=True, defer_post_connect=True,
        )
        self.assertEqual(voice.play.call_count, 3)
        voice.disconnect.assert_not_awaited()
        voice.move_to.assert_not_called()

        moved_to = SimpleNamespace(id=11)
        self.bot.user = SimpleNamespace(id=99)
        self.cog._handle_gincana_voice_state_update = AsyncMock()
        await self.cog.on_voice_state_update(
            SimpleNamespace(id=99, guild=self.guild), SimpleNamespace(channel=channel), SimpleNamespace(channel=moved_to),
        )
        self.assertFalse(self.cog._buckshot_lobby_voice)
        voice.stop.assert_called_once()

    async def test_opening_reuses_an_idle_call_for_spin_then_reload(self):
        channel = SimpleNamespace(id=10)
        self.members[1].voice = SimpleNamespace(channel=channel)
        voice, tts = self.lobby_voice(channel)
        self.guild.voice_client = voice
        self.guild.me.voice = SimpleNamespace(channel=channel)

        for mid, effect in ((100, "spin"), (101, "reload")):
            self.cog._buckshot_last_used.clear()
            game = await self.open(mid)
            await game.lobby_sound
            voice.play.assert_called_once_with(voice.source)
            expected = _BuckshotLobbySound(self.cog._sfx_path(f"buckshot-{effect}.ogg"))
            self.assertEqual(voice.source.read(), expected.read())
            voice.play.reset_mock()
            await self.finish(game)

        tts._ensure_connected.assert_not_awaited()
        voice.stop.assert_not_called()
        voice.move_to.assert_not_called()
        voice.disconnect.assert_not_awaited()

    async def test_opening_retries_spin_after_playback_failure(self):
        channel = SimpleNamespace(id=10)
        voice, tts = self.lobby_voice(channel)
        self.members[1].voice = SimpleNamespace(channel=channel)
        with patch.object(voice, "play", side_effect=discord.ClientException("áudio indisponível")) as failed:
            game = await self.open()
            await game.lobby_sound
            failed.assert_called_once()
        self.assertFalse(self.cog._buckshot_lobby_voice)
        await self.finish(game)

        # O segundo giro é interrompido antes da leitura do primeiro pacote.
        self.cog._buckshot_last_used.clear()
        game = await self.open(101)
        await game.lobby_sound
        voice.play.assert_called_once()
        voice.stop()
        await self.finish(game)

        self.cog._buckshot_last_used.clear()
        game = await self.open(102)
        await game.lobby_sound
        self.assertEqual(voice.play.call_count, 2)
        spin = _BuckshotLobbySound(self.cog._sfx_path("buckshot-spin.ogg"))
        self.assertEqual(voice.source.read(), spin.read())
        tts._ensure_connected.assert_awaited_once()

    async def test_opening_skips_other_channels_and_remote_or_stale_connections(self):
        channel = SimpleNamespace(id=10)
        other = SimpleNamespace(id=11)
        self.members[1].voice = SimpleNamespace(channel=channel)
        voice, tts = self.lobby_voice(channel)
        cases = (
            (other, other, True),
            (None, other, False),
            (None, channel, False),
            (other, channel, True),
            (channel, other, True),
            (channel, channel, False),
        )
        for mid, (local, reported, connected) in enumerate(cases, 100):
            with self.subTest(local=local, reported=reported, connected=connected):
                voice.channel = local
                voice.is_connected.return_value = connected
                self.guild.voice_client = voice if local is not None else None
                self.guild.me.voice = SimpleNamespace(channel=reported)
                self.cog._buckshot_last_used.clear()
                game = await self.open(mid)
                await game.lobby_sound
                await self.finish(game)
                voice.play.assert_not_called()
                self.assertFalse(self.cog._buckshot_lobby_voice)
        tts._ensure_connected.assert_not_awaited()
        voice.move_to.assert_not_called()
        voice.disconnect.assert_not_awaited()

    async def test_opening_preserves_busy_paused_and_music_owned_voice(self):
        channel = SimpleNamespace(id=10)
        self.members[1].voice = SimpleNamespace(channel=channel)
        voice, tts = self.lobby_voice(channel)
        self.guild.voice_client = voice
        self.guild.me.voice = SimpleNamespace(channel=channel)
        existing = voice.source = Mock()
        for mid, state in enumerate(("playing", "paused", "music", "remote"), 100):
            with self.subTest(state=state):
                voice.is_playing.return_value = state == "playing"
                voice.is_paused.return_value = state == "paused"
                self.bot.audio_router = SimpleNamespace(
                    is_music_active=Mock(return_value=state == "music"),
                    should_block_tts_local_voice=Mock(return_value=state == "remote"),
                )
                self.cog._buckshot_last_used.clear()
                game = await self.open(mid)
                await game.lobby_sound
                await self.finish(game)
                self.assertIs(voice.source, existing)
                self.assertFalse(self.cog._buckshot_lobby_voice)
        tts._ensure_connected.assert_not_awaited()
        voice.play.assert_not_called()
        voice.stop.assert_not_called()
        voice.disconnect.assert_not_awaited()

    async def test_lobby_can_close_while_voice_connection_is_pending(self):
        channel = SimpleNamespace(id=10)
        self.members[1].voice = SimpleNamespace(channel=channel)
        voice, tts = self.lobby_voice(channel)
        connecting = asyncio.Event()

        async def connect(*args, **kwargs):
            connecting.set()
            await asyncio.Future()

        tts._ensure_connected.side_effect = connect
        game = await self.open()
        await asyncio.wait_for(connecting.wait(), 1)
        self.assertEqual(game.phase, "open")
        self.assertIsNotNone(game.message)
        await self.finish(game)
        self.assertTrue(game.lobby_sound.cancelled())
        voice.play.assert_not_called()

    async def test_shot_preempts_only_the_buckshot_lobby_sound_in_its_call(self):
        channel = SimpleNamespace(id=10)
        voice, _ = self.lobby_voice(channel)
        self.guild.voice_client = voice
        voice.source = _BuckshotLobbySound(self.cog._sfx_path("buckshot-reload.ogg"))
        voice.is_playing.return_value = True
        self.assertIsNone(self.cog._play_buckshot_sfx(self.guild, SimpleNamespace(id=11)))
        voice.stop.assert_not_called()
        sound = self.cog._play_buckshot_sfx(self.guild, channel)
        self.assertIsNotNone(sound)
        voice.stop.assert_called_once()
        voice.play.assert_called_once_with(sound)
        voice.move_to.assert_not_called()
        voice.disconnect.assert_not_awaited()

    async def test_other_game_panels_and_private_turns(self):
        stake_info = {"locked_participants": {1, 2}}
        alvo = _TargetJoinView(self.cog, 44, stake_info, self.guild)
        self.assertEqual(str(alvo.to_components()).count("**Pote**"), 1)
        self.assertEqual((alvo.join_button.emoji.name, alvo.start_button.emoji.name), ("🎯", "🏁"))
        race = str(_RaceLobbyView(self.cog, 44, stake_info, self.guild).to_components())
        self.assertIn("Largar", race)
        self.assertIn("Corredores (2/6)", race)
        slots = self.cog._make_roleta2_result_view(title="Fim", title_emoji="", color_theme=None, summary="", board="Grade",
                                                   balance_text="91", success=True, premium=False, footer_text="",
                                                   normal_delta=0, bonus_delta=0, paid_entry=0)
        for word in ("Jogada grátis", "**Resultado:**", "Saldo final", "91"):
            self.assertIn(word, str(slots.to_components()))
        poker = PokerGame(44, 10, 1, 2, hands={1: [], 2: []}, phase="pre_draw_bet", turn_id=1)
        hand = self.cog._make_poker_dm_embed(self.members[2], poker, set(), False)
        self.assertIn("Vez do adversário", str(hand.to_dict()))
        poker.phase = "draw_select"
        buttons = PokerSelectionView(self.cog, poker, 1)
        self.assertEqual(buttons.confirm_button.label, "Manter a mão")
        poker.selected[1] = {0}
        buttons.refresh_buttons()
        self.assertEqual(buttons.confirm_button.label, "Trocar cartas")
        truco = TrucoGame("test", 44, 10, 1, [1,2], [(1,), (2,)], status="awaiting_raise_response",
                          pending_raise_by=1, pending_raise_to=12)
        self.assertIn("no privado", str(TrucoChallengeView(self.cog, truco).to_components()))
        self.assertIn("pediu **doze**", str(self.cog._truco_hand_lines(truco, 2)))
        truco_hand = str(TrucoHandView(self.cog, truco, 2).to_components())
        self.assertIn("'label': 'Aceitar'", truco_hand)
        self.assertIn("'label': 'Correr'", truco_hand)
        self.assertNotIn("'label': 'Pedir", truco_hand)


    async def test_return_and_round_reward_keep_types_and_remainders(self):
        spend = {"chips": 2, "bonus": 28, "temporary_bonus": 27, "_temporary_bonus_expires_at": 1000}
        used, refunded = split_entry(spend, 5)
        self.assertEqual((used["chips"], used["bonus"], used["temporary_bonus"]), (0, 25, 25))
        self.assertEqual((refunded["chips"], refunded["bonus"], refunded["temporary_bonus"]), (2, 3, 2))
        self.assertEqual(refunded["_temporary_bonus_expires_at"], 1000)
        entries = {uid: {"chips": 20, "bonus": 5} for uid in (3, 1, 5, 2, 4)}
        paid = awards(entries, 1, False)
        self.assertEqual(sorted(paid), [2, 3, 4, 5])
        self.assertEqual(sum(prize.pot_chips for prize in paid.values()), 25)
        self.assertEqual(sum(prize.pot_bonus for prize in paid.values()), 0)
        self.assertEqual([prize.round_bonus for prize in paid.values()], [5, 5, 4, 4])
        self.assertGreater(paid[2].pot_chips, paid[5].pot_chips)
        previous_draw = awards(entries, 1, False, common_pot=False, group_bonus=False)
        self.assertEqual(sum(prize.pot_bonus for prize in previous_draw.values()), 5)
        self.assertEqual(sum(prize.round_bonus for prize in previous_draw.values()), 50)
        golden_draw = awards(entries, 1, True)
        self.assertEqual(sum(prize.round_bonus for prize in golden_draw.values()), 110)

    @patch("config.GAMES_RACES_ENABLED", True)
    async def test_race_effects_correct_for_each_player(self):
        self.seed(1, chips=35, race_key="fenix")
        self.seed(2, chips=100, race_key="glitch", race_state={"glitch": {"fragments": 2}})
        with patch("cogs.games.services.base.GincanaBase._race_period_info", return_value=("day", "test-day")):
            game = await self.open()
            await game.view.join_round(self.interact(2))
            with patch("cogs.games.games.buckshot.random.choice", return_value=1):
                await self.finish(game)
        self.assertEqual(self.db._get_user_doc(44, 1)["race_state"]["fenix"]["embers"], 1)
        self.assertEqual(self.db.get_user_bonus_chips(44, 1), 30)
        self.assertGreater(self.db.get_user_bonus_chips(44, 2), 10)

    async def test_voice_failure_does_not_block_payout_and_remote_audio_stays_in_place(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        voice = Mock()
        voice.connect = AsyncMock()
        self.guild.voice_client = None
        self.guild.me = SimpleNamespace(voice=SimpleNamespace(channel=voice))
        self.members[1].voice = SimpleNamespace(channel=voice)
        self.members[1].move_to = AsyncMock(side_effect=missing())
        with patch("cogs.games.games.buckshot.random.choice", return_value=1):
            await self.finish(game)
        voice.connect.assert_not_awaited()
        self.assertEqual(self.db.get_user_chips(44, 2), 125)
        self.assertNotIn("saiu da call", str(game.message.view.to_components()))

    async def test_other_games_cannot_overwrite_history_during_payout(self):
        self.seed(1, chips=100, game_stats={"games_played": 1})
        game = await self.open()
        await game.view.join_round(self.interact(2))
        old = self.db._get_user_doc(44, 1)
        old["game_stats"].update(games_played=2, alvo_games=1)
        old["chip_history"] = [*old["chip_history"], {"entry_id": "other", "delta": 1}]
        with patch("cogs.games.games.buckshot.random.choice", return_value=2):
            await self.finish(game)
        await self.db._save_user_doc(44, 1, old)
        doc = self.db._get_user_doc(44, 1)
        self.assertEqual(doc["game_stats"]["games_played"], 3)
        self.assertEqual(doc["game_stats"]["buckshot_survivals"], 1)
        self.assertEqual(doc["game_stats"]["alvo_games"], 1)
        self.assertTrue(any(e.get("entry_id") == "other" for e in doc["chip_history"]))
        self.assertTrue(any(e.get("reason") == "Vitória no buckshot" for e in doc["chip_history"]))

    async def test_lost_entry_ack_confirms_the_original_debit(self):
        game = await self.open()
        self.db.coll.fail_after = lambda d: d["user_id"] == 2 and "entry" in d["buckshot_receipt"]
        clicked = self.interact(2)
        await game.view.join_round(clicked)
        self.assertIn("Você entrou!", clicked.followup.send.await_args.args[0])
        self.assertEqual(self.db.get_user_chips(44, 2), 75)
        self.assertEqual(game.players, {1, 2})

    @patch("config.GAMES_RACES_ENABLED", True)
    async def test_lobby_and_mixed_entry_use_custom_emojis(self):
        self.seed(1, chips=100, bonus_chips=12)
        self.seed(2, chips=100, bonus_chips=3, race_skill_coinflip_temp_bonus=7,
                  race_skill_coinflip_temp_expires_at=time.time()+100)
        game = await self.open()
        self.assertIsNone(game.view.to_components()[0]["accent_color"])
        panel = str(game.view.to_components())
        self.assertIn("<:armavermelha:1578513777492492308> Buckshot", panel)
        self.assertIn("**Entrada** **25 <:emoji_63:1485041721573249135>**", panel)
        self.assertIn("Mín. 2", panel)
        self.assertNotIn("Bônus do grupo", panel)
        self.assertEqual((game.view.join.label, game.view.start.label), ("Entrar", "Atirar"))
        self.assertEqual((game.view.join.emoji.id, game.view.start.emoji.id), (1485041721573249135, 1578513777492492308))
        clicked = self.interact(2)
        await game.view.join_round(clicked)
        self.assertEqual(
            clicked.followup.send.await_args.args[0],
            "Você entrou! **−15** <:emoji_65:1485043671077228786> · **−3** <:laranja:1487076933819830443>"
            " · **−7** <:laranja:1487076933819830443> temp.",
        )
        self.assertNotIn("Bônus do grupo", str(game.view.to_components()))
        await game.view.join_round(self.interact(3))
        panel = str(game.view.to_components())
        self.assertIn("**Bônus do grupo** +6 <:laranja:1487076933819830443>", panel)
        with patch("cogs.games.games.buckshot.random.choice", return_value=1):
            await self.finish(game)
        result = str(game.message.view.to_components())
        self.assertIn("**+12 a +13** <:emoji_64:1485043651292827788> do pote", result)
        self.assertIn("**+3** <:laranja:1487076933819830443> de bônus", result)

    async def test_unknown_button_emoji_uses_fallback_and_keeps_entry(self):
        send = self.channel.send
        sent_emojis = []

        async def reject_custom_buttons(**kwargs):
            view = kwargs["view"]
            sent_emojis.append(view.join.emoji.id)
            if view.join.emoji.id:
                raise discord.HTTPException(
                    SimpleNamespace(status=400, reason="Bad Request"),
                    {"code": 50035, "message": "Invalid emoji in component"},
                )
            return await send(**kwargs)

        with patch.object(self.channel, "send", reject_custom_buttons):
            game = await self.open()
        self.assertEqual(sent_emojis, [1485041721573249135, None])
        self.assertEqual(game.view.start.emoji.name, "💥")
        await game.view.join_round(self.interact(2))
        self.assertEqual(set(await paid_entries(self.db, game)), {1, 2})
        self.assertEqual(self.db.get_user_chips(44, 1), 75)
        lobby = game.message.edit.await_args.kwargs["view"]
        self.assertEqual(lobby.start.label, "Atirar")
        self.assertEqual(lobby.start.emoji.name, "💥")

    @patch("config.GAMES_RACES_ENABLED", True)
    async def test_cancel_shows_expired_bonus_only_when_refund_lost_it(self):
        expiry = time.time()+100
        self.seed(1, chips=100, race_skill_coinflip_temp_bonus=25,
                  race_skill_coinflip_temp_expires_at=expiry)
        game = await self.open()
        with patch("cogs.games.services.base.time.time", return_value=expiry+1):
            await self.finish(game)
        result = str(game.message.view.to_components())
        self.assertIn("Bônus temporário expirou", result)
        self.assertNotIn("devolvida", result)
        self.assertEqual(self.db.get_user_chips(44, 1), 100)
        self.assertEqual(self.db.get_user_bonus_chips(44, 1), 0)

    async def test_button_edits_directly_to_two_red_frames_and_settles_once(self):
        self.seed(1, chips=100, bonus_chips=25)
        game = await self.open()
        await game.view.join_round(self.interact(2))
        self.members[3].guild_permissions = SimpleNamespace(kick_members=True)
        clicked = self.interact(3)
        frames = []
        first_edit = asyncio.Event()

        async def record_edit(**kwargs):
            record = await self.db.buckshot_rounds.find_one(game.identity)
            frames.append((time.monotonic(), kwargs["view"].to_components()[0], record, kwargs["allowed_mentions"].to_dict()))
            first_edit.set()

        game.message.edit = AsyncMock(side_effect=record_edit)
        with patch("cogs.games.games.buckshot.random.choice", return_value=1) as draw:
            await game.view.start_round(clicked)
            finishing = game.finish
            self.assertIsNotNone(finishing)
            self.cog._begin_buckshot_finish(game, "deadline")
            shortcut = self.message(mid=101)
            shortcut.content = "atirar"
            await self.cog._handle_gincana_message(shortcut)
            late = self.interact(1)
            await game.view.start_round(late)
            self.assertIs(game.finish, finishing)
            await asyncio.wait_for(first_edit.wait(), 1)
            await asyncio.wait_for(asyncio.shield(finishing), 3)

        clicked.response.defer.assert_awaited_once_with(ephemeral=True, thinking=False)
        clicked.followup.send.assert_not_awaited()
        self.assertEqual(late.followup.send.await_args.args[0], "As inscrições fecharam.")
        draw.assert_called_once_with([1, 2])
        self.assertEqual(len(self.channel.posts), 1)
        self.assertEqual([card["accent_color"] for _, card, _, _ in frames], [0xED4245, 0xED4245, 0x992D22])
        for _, card, record, mentions in frames:
            self.assertEqual([item["type"] for item in card["components"]], [10])
            self.assertEqual(mentions["parse"], [])
            self.assertEqual((record["phase"], record["fired_by"]), ("draw", 3))
        first, second, final = [card["components"][0]["content"] for _, card, _, _ in frames]
        self.assertIn("<@3> está com a mão no gatilho...", first)
        self.assertIn("💥<:armavermelha:1578513777492492308> <@3> disparou!", second)
        self.assertIn("**Eliminado** <@1>", final)
        self.assertIn("**+25** <:emoji_64:1485043651292827788> do pote", final)
        self.assertNotIn("de bônus", final)
        self.assertGreaterEqual(frames[1][0] - frames[0][0], 0.98)
        self.assertGreaterEqual(frames[2][0] - frames[0][0], 1.98)
        self.assertEqual(self.db.get_user_chips(44, 2), 125)
        self.assertEqual(self.db.get_user_bonus_chips(44, 2), 0)
        self.assertEqual(self.db.get_user_game_stats(44, 2)["buckshot_survivals"], 1)

    async def test_atirar_goes_straight_to_shot_with_sound_and_result(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        call = SimpleNamespace(id=11)
        target = self.members[2]
        before = target.voice = SimpleNamespace(channel=call)
        voice, _ = self.lobby_voice(call)
        self.guild.voice_client = voice
        shortcut = self.message(mid=101)
        shortcut.content = "Atirar"
        played, kicked, settle_now = asyncio.Event(), asyncio.Event(), asyncio.Event()
        frames = []
        edit = game.message.edit
        settle = self.cog._settle_buckshot

        async def record(**kwargs):
            frames.append(kwargs["view"].to_components()[0])
            return await edit(**kwargs)

        def sound(source):
            self.assertIn("💥<:armavermelha:1578513777492492308> <@1> disparou!", frames[-1]["components"][0]["content"])
            voice.source = source
            played.set()

        async def kick(channel, *, reason):
            self.assertTrue(voice.source.impact_at.done())
            target.voice = SimpleNamespace(channel=None)
            await self.cog.on_voice_state_update(target, before, target.voice)
            kicked.set()

        async def delayed_settlement(*args):
            await settle_now.wait()
            return await settle(*args)

        voice.play.side_effect = sound
        target.move_to = AsyncMock(side_effect=kick)
        self.cog._settle_buckshot = delayed_settlement
        game.message.edit = record
        clip = next(clip for clip in self.cog._buckshot_shot_clips if clip.impact_packet == 1)
        with (patch("cogs.games.games.buckshot.SHOT_ANIMATION_SECONDS", 0.6),
              patch("cogs.games.games.buckshot.SHOT_AUDIO_START_TIMEOUT", 0.5),
              patch("cogs.games.games.buckshot.random.choice", return_value=2) as draw,
              patch("cogs.games.services.audio.choice", return_value=clip),
              self.assertLogs("cogs.games.games.buckshot", level="INFO") as logs):
            try:
                await self.cog._handle_gincana_message(shortcut)
                await asyncio.wait_for(played.wait(), 1)
                await asyncio.to_thread(voice.source.read)
                target.move_to.assert_not_awaited()
                await asyncio.to_thread(voice.source.read)
                await asyncio.wait_for(kicked.wait(), 0.15)
                active_finish = game.finish
                await self.cog._handle_gincana_message(shortcut)
                self.assertIs(game.finish, active_finish)
                await game.view.join_round(self.interact(3))
            finally:
                settle_now.set()
            await asyncio.wait_for(asyncio.shield(game.finish), 2)

        draw.assert_called_once_with([1, 2])
        voice.play.assert_called_once()
        target.move_to.assert_awaited_once_with(None, reason="Buckshot")
        self.assertTrue(any("evento=saida pedido_ate_saida_ms=" in line for line in logs.output))
        self.assertTrue(any("evento=api som=" in line and "sucesso=True" in line for line in logs.output))
        self.assertNotIn((44, 2), self.cog._buckshot_voice_requests)
        self.assertEqual([frame["accent_color"] for frame in frames], [0xED4245, 0x992D22])
        self.assertIn("**Eliminado** <@2>", frames[1]["components"][0]["content"])
        self.assertEqual(len(self.channel.posts), 1)
        self.assertEqual(self.db.get_user_chips(44, 1), 125)
        self.assertEqual(self.db.get_user_chips(44, 3), 100)

    async def test_atirar_stays_silent_without_a_round_or_permission(self):
        shortcut = self.message(mid=101)
        shortcut.content = "atirar"
        ctx = SimpleNamespace(message=shortcut, reply=AsyncMock())
        await self.cog._handle_gincana_message(shortcut)
        await GamesCog.atirar_command.callback(self.cog, ctx)
        self.assertEqual(self.channel.posts, [])

        game = await self.open()
        await self.cog._handle_gincana_message(shortcut)
        self.assertIsNone(game.finish)
        await game.view.join_round(self.interact(2))
        shortcut.author = self.members[2]
        await self.cog._handle_gincana_message(shortcut)
        await GamesCog.atirar_command.callback(self.cog, ctx)
        self.assertIsNone(game.finish)

        shortcut.author = self.members[1]
        other_channel = Channel()
        other_channel.id = 11
        other_channel.guild = self.guild
        shortcut.channel = other_channel
        await self.cog._handle_gincana_message(shortcut)
        await GamesCog.atirar_command.callback(self.cog, ctx)
        self.assertEqual(other_channel.posts, [])
        self.assertIsNone(game.finish)

        shortcut.channel = self.channel
        game.closes_at = time.time() - 1
        await self.cog._handle_gincana_message(shortcut)
        self.assertIsNone(game.finish)
        self.assertEqual(len(self.channel.posts), 1)
        ctx.reply.assert_not_awaited()

    async def test_atirar_prefix_allows_staff_in_commands_mode(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        self.members[3].guild_permissions = SimpleNamespace(kick_members=True)
        shortcut = self.message(uid=3, mid=101)
        shortcut.content = "atirar"
        with (patch.object(self.cog, "_gincana_input_mode", return_value="commands"),
              patch("cogs.games.games.buckshot.SHOT_ANIMATION_SECONDS", 0.08),
              patch("cogs.games.games.buckshot.random.choice", return_value=2)):
            await self.cog._handle_gincana_message(shortcut)
            self.assertIsNone(game.finish)
            shortcut.content = "_atirar"
            with patch.object(game.message, "edit", wraps=game.message.edit) as edit:
                await GamesCog.atirar_command.callback(self.cog, SimpleNamespace(message=shortcut))
                await asyncio.wait_for(asyncio.shield(game.finish), 1)
            self.assertEqual(edit.await_count, 2)
        first = edit.await_args_list[0].kwargs["view"].to_components()[0]["components"][0]["content"]
        self.assertIn("<@3> disparou!", first)

    async def test_deadline_closes_before_late_manual_click(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        game.message.edit.reset_mock()
        game.closes_at = time.time() - 1
        self.cog._arm_buckshot_timer(game)
        clicked = self.interact(1)
        await asyncio.gather(game.view.start_round(clicked), game.timer)
        await asyncio.wait_for(asyncio.shield(game.finish), 1)

        self.assertEqual(clicked.followup.send.await_args.args[0], "As inscrições fecharam.")
        game.message.edit.assert_awaited_once()
        final = game.message.edit.await_args.kwargs["view"].to_components()[0]
        self.assertEqual(final["accent_color"], 0x992D22)
        self.assertNotIn("gatilho", final["components"][0]["content"])

    async def test_restart_finishes_legacy_arming_round_without_replay(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        await self.db.buckshot_rounds.update_one(
            game.identity, {"$set": {"phase": "arming", "fired_by": 1}},
        )
        game.message.edit.reset_mock()
        await self.cog._close_buckshot_tasks()
        other = self.make_cog()
        with patch("cogs.games.games.buckshot.random.choice", return_value=1):
            await other._recover_buckshot_rounds()
            finishing = other._buckshot_sessions[44].finish
            await asyncio.wait_for(asyncio.shield(finishing), 1)
        game.message.edit.assert_awaited_once()
        self.assertEqual(game.message.view.to_components()[0]["accent_color"], 0x992D22)
        self.assertEqual(self.db.get_user_chips(44, 2), 125)
        self.assertEqual(self.db.get_user_game_stats(44, 2)["buckshot_survivals"], 1)
        self.assertFalse(self.db.buckshot_rounds.documents)

    async def test_manual_result_can_appear_before_a_slow_voice_move(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        in_voice, allow_voice, finalized = (asyncio.Event() for _ in range(3))
        edit = game.message.edit.side_effect

        async def move(*args):
            in_voice.set()
            await allow_voice.wait()
            return True

        async def observe(**kwargs):
            await edit(**kwargs)
            if kwargs["view"].to_components()[0]["accent_color"] == 0x992D22:
                finalized.set()

        game.message.edit.side_effect = observe
        self.cog._buckshot_voice = AsyncMock(side_effect=move)
        with patch("cogs.games.games.buckshot.SHOT_ANIMATION_SECONDS", 0.10):
            await game.view.start_round(self.interact(1))
            await asyncio.wait_for(in_voice.wait(), 1)
            await asyncio.wait_for(finalized.wait(), 1)
            self.assertNotIn("saiu da call", str(game.message.view.to_components()))
            self.assertFalse(game.finish.done())
            allow_voice.set()
            await asyncio.wait_for(asyncio.shield(game.finish), 1)
        self.cog._buckshot_voice.assert_awaited_once()

    async def test_button_keeps_target_in_a_new_call_if_they_switch_before_impact(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        call = SimpleNamespace(id=11)
        target = self.members[2]
        target.voice = SimpleNamespace(channel=call)
        target.move_to = AsyncMock()
        voice, _ = self.lobby_voice(call)
        self.guild.voice_client = voice
        played = asyncio.Event()

        def play(source):
            voice.source = source
            played.set()

        voice.play.side_effect = play
        with (patch("cogs.games.games.buckshot.SHOT_ANIMATION_SECONDS", 0.2),
              patch("cogs.games.games.buckshot.SHOT_AUDIO_START_TIMEOUT", 0.5),
              patch("cogs.games.games.buckshot.random.choice", return_value=2)):
            await game.view.start_round(self.interact(1))
            await asyncio.wait_for(played.wait(), 1)
            target.voice = SimpleNamespace(channel=SimpleNamespace(id=12))
            for _ in range(2):
                await asyncio.to_thread(voice.source.read)
            await asyncio.wait_for(asyncio.shield(game.finish), 1)

        voice.play.assert_called_once()
        target.move_to.assert_not_awaited()
        self.assertIn("**Eliminado** <@2>", str(game.message.view.to_components()))

    async def test_automatic_shot_releases_the_target_when_the_audio_stalls(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        call = SimpleNamespace(id=11)
        voice, _ = self.lobby_voice(call)
        self.guild.voice_client = voice
        target = self.members[2]
        target.voice = SimpleNamespace(channel=call)
        kicked, allow_kick, published = asyncio.Event(), asyncio.Event(), asyncio.Event()
        edit = game.message.edit.side_effect

        async def kick(channel, *, reason):
            voice.stop.assert_called_once()
            kicked.set()
            await allow_kick.wait()

        async def observe(**kwargs):
            await edit(**kwargs)
            if kwargs["view"].to_components()[0]["accent_color"] == 0x992D22:
                published.set()

        target.move_to = AsyncMock(side_effect=kick)
        game.message.edit.side_effect = observe
        with (patch("cogs.games.games.buckshot.SHOT_AUDIO_START_TIMEOUT", 0.02),
              patch("cogs.games.games.buckshot.random.choice", return_value=2)):
            self.cog._begin_buckshot_finish(game, "deadline")
            try:
                await asyncio.wait_for(kicked.wait(), 1)
                await asyncio.wait_for(published.wait(), 1)
                self.assertEqual(self.db.get_user_chips(44, 1), 125)
                self.assertNotIn("saiu da call", str(game.message.view.to_components()))
            finally:
                allow_kick.set()
            await asyncio.wait_for(asyncio.shield(game.finish), 1)
        voice.play.assert_called_once()
        voice.disconnect.assert_not_awaited()
        target.move_to.assert_awaited_once_with(None, reason="Buckshot")

    async def test_button_accepts_entries_until_the_shot_is_confirmed(self):
        game = await self.open()
        await game.view.join_round(self.interact(2))
        before_shot = self.interact(3)
        await game.view.join_round(before_shot)
        self.assertIn("Você entrou!", before_shot.followup.send.await_args.args[0])
        self.assertIn("**Bônus do grupo** +6", str(game.view.to_components()))

        self.members[4] = user(4)
        self.members[4].guild = self.guild
        with (patch("cogs.games.games.buckshot.SHOT_ANIMATION_SECONDS", 0.04),
              patch("cogs.games.games.buckshot.random.choice", return_value=3) as draw):
            await game.view.start_round(self.interact(1))
            late = self.interact(4)
            await game.view.join_round(late)
            await asyncio.wait_for(asyncio.shield(game.finish), 1)

        self.assertEqual(late.followup.send.await_args.args[0], "As inscrições fecharam.")
        draw.assert_called_once_with([1, 2, 3])
        self.assertEqual(self.db.get_user_chips(44, 3), 75)
        self.assertEqual(self.db.get_user_chips(44, 4), 100)
        self.assertEqual([self.db.get_user_bonus_chips(44, uid) for uid in (1, 2, 3)], [3, 3, 0])
        self.assertIn("**Eliminado** <@3>", str(game.message.view.to_components()))
