"""Run the existing game rules in memory, then commit one player's changes and receipt together."""
from copy import deepcopy
from dataclasses import dataclass

from db import SettingsDB
from .base import GincanaBase


class _Profile(SettingsDB):
    def __init__(self, key, profile, guild_cache):
        self.user_cache = {key: deepcopy(profile)}
        self.guild_cache = guild_cache

    async def _save_user_doc(self, guild_id, user_id, doc, *, unset_fields=()):
        self.user_cache[guild_id, user_id] = dict(doc)


class _Wallet(GincanaBase):
    def __init__(self, db, reservations):
        self.db = db
        self._achievement_locks = {}
        self._race_progress_locks = {}
        self._chip_economy_locks = {}
        self._changefate_golden_reservations = reservations.copy()


async def apply_step(cog, game, uid, step, apply):
    gid = game.guild_id
    db = cog.db
    key = (gid, uid)
    identity = {"type": "user", "guild_id": gid, "user_id": uid}
    async with (cog._achievement_lock(gid, uid), cog._race_progress_lock(gid, uid),
                cog._chip_economy_lock(gid, uid), db._user_tts_write_lock(gid, uid)):
        raw = await db.coll.find_one(identity, {"_id": 0})
        profile = dict(raw if raw is not None else db.user_cache.get(key, identity))
        profile.pop("_id", None)
        previous = profile.pop("buckshot_receipt", None)
        if previous and previous["round_id"] == game.round_id:
            receipt = dict(previous)
            if step in receipt:
                db._cache_user_profile(gid, uid, profile)
                return receipt[step]
        else:
            if step != "entry" or (previous and previous["round_id"] > game.round_id):
                raise RuntimeError("Comprovante de entrada de outra rodada.")
            receipt = {"round_id": game.round_id}
        staged = _Profile(key, profile, db.guild_cache)
        result = await apply(_Wallet(staged, cog._changefate_golden_reservations))
        if step == "entry" and not result["paid"]:
            return result
        receipt[step] = result
        after = staged.user_cache[key]
        updates = {k: v for k, v in after.items() if raw is None or k not in profile or profile[k] != v}
        updates["buckshot_receipt"] = receipt
        update = {"$set": updates}
        removed = {k: "" for k in profile if k not in after}
        if removed:
            update["$unset"] = removed
        guard = {**identity, "buckshot_receipt": previous if previous else {"$exists": False}}
        db._uncertain_profiles.add(key)
        ack = await db.coll.update_one(guard, update, upsert=raw is None)
        if not ack.matched_count and ack.upserted_id is None:
            raise RuntimeError("Comprovante alterado durante a rodada.")
        db._cache_user_profile(gid, uid, after)
        db._uncertain_profiles.discard(key)
        return result


async def paid_entries(db, game):
    query = {"type": "user", "guild_id": game.guild_id, "buckshot_receipt.round_id": game.round_id}
    return {doc["user_id"]: doc["buckshot_receipt"]["entry"]["spend"]
            async for doc in db.coll.find(query, {"user_id": 1, "buckshot_receipt.entry": 1})}


def split_entry(spend, reduction):
    """Refund the last funds used first, retaining the original temporary expiry."""
    used = dict(spend)
    refund = dict(spend)
    normal = min(reduction, spend["chips"])
    permanent = min(reduction - normal, spend["bonus"] - spend["temporary_bonus"])
    temporary = reduction - normal - permanent
    refund.update(chips=normal, bonus=permanent + temporary, temporary_bonus=temporary)
    for key in ("chips", "bonus", "temporary_bonus"):
        used[key] -= refund[key]
    return used, refund


@dataclass(frozen=True)
class _Prize:
    pot_chips: int
    pot_bonus: int
    round_bonus: int


def buckshot_group_bonus(player_count: int) -> int:
    return 6 * max(0, player_count - 2)


def awards(entries, eliminated, golden, *, common_pot=True, group_bonus=True):
    """Split the gains by source, excluding each winner's returned entry."""
    winners = sorted(set(entries) - {eliminated})
    count = len(winners)
    if group_bonus and not golden:
        fixed_bonus = 0
        extra = buckshot_group_bonus(len(entries))
    else:
        fixed_bonus = 25 if golden else 10
        extra = 10 if count >= 4 else 5 if count >= 2 else 0
    lost_entry = entries[eliminated]
    pot_chips, pot_bonus = lost_entry["chips"], lost_entry["bonus"]
    if common_pot:
        pot_chips += pot_bonus
        pot_bonus = 0

    def share(total, index):
        amount, remainder = divmod(total, count)
        return amount + int(index < remainder)

    return {
        uid: _Prize(
            pot_chips=share(pot_chips, index),
            pot_bonus=share(pot_bonus, index),
            round_bonus=fixed_bonus + share(extra, index),
        )
        for index, uid in enumerate(winners)
    }
