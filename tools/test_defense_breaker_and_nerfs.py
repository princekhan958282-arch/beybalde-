"""Unit tests for Trypio/Garuda nerfs, Continuous Defense surcharge, and Defense Breaker."""
import copy
import unittest
from unittest.mock import patch, AsyncMock
from tools.sim_battle_ticks import BattleSession, FakeChannel, FakePlayer, get_beyblade
from cogs.battle.constants import MOVE_ATTACK, MOVE_DEFENSE, MOVE_STAMINA, MOVE_CHARGE


class TestDefenseBreakerAndNerfs(unittest.IsolatedAsyncioTestCase):
    def _create_session(self, name1="Trypio", name2="Eternal Blaze Garuda"):
        blade1 = copy.deepcopy(get_beyblade(name1))
        blade2 = copy.deepcopy(get_beyblade(name2))
        ch = FakeChannel()
        p1 = FakePlayer(1001, "Player1")
        p2 = FakePlayer(1002, "Player2")
        s = BattleSession(
            bot=None, channel=ch, p1=p1, p2=p2,
            blade1=blade1, blade2=blade2,
            payout=False, avatars_enabled=False
        )
        for key in ("1001", "1002"):
            s._prefetch[key] = {
                "profile": {"wins": 0, "losses": 0, "coins": 0, "xp": 0, "inventory": []}
            }
            s.hp[key] = s.max_hp_per_player[key] = 2500
            s.bey_levels[key] = 100
            s.stability_manager.stability[key] = s.stability_manager.max[key] = 1000
            s.stamina_manager.stamina[key] = 10.0
        return s

    async def test_trypio_healing_nerf_to_112(self):
        """Trypio's stamina action heal is capped at 112 HP (previously ~198 HP)."""
        s = self._create_session("Trypio", "Eternal Blaze Garuda")
        k1, k2 = "1001", "1002"
        s.hp[k1] = 1000
        # Normal stamina stat at level 100 is > 200 (283), which would heal 198 without cap
        heal, _, _ = s.type_gimmicks.recovery(k1, 283)
        self.assertEqual(heal, 112, "Trypio recovery() should be capped at 112 HP")

        # Set effective stamina stat to 283
        s.stamina_manager._eff = {k1: {"stamina": 283}, k2: {"stamina": 283}}

        # Test in stamina_manager.apply_stamina_action
        hp_dict = {k1: 1000}
        logs = s.stamina_manager.apply_stamina_action(
            k1, hp_dict, s.type_mods.get(k1), attacked=False, max_hp=2500, gimmicks=s.type_gimmicks
        )
        # Should have healed exactly 112 HP (1000 + 112 = 1112)
        self.assertEqual(hp_dict[k1], 1112)
        self.assertTrue(any("112 HP" in l for l in logs))

        # Non-Trypio beyblade should still heal normal 70% of stamina stat
        heal_other, _, _ = s.type_gimmicks.recovery(k2, 283)
        self.assertAlmostEqual(heal_other, 283 * 0.70, delta=1)
        self.assertGreater(heal_other, 190)

    async def test_continuous_defense_surcharge(self):
        """Continuous defense increases stamina cost: 2nd round +1.0, 3rd +1.5, 4th +2.0, etc."""
        s = self._create_session("Victory Valkyrie", "Aegis Valorian")
        k1, k2 = "1001", "1002"
        sm = s.stamina_manager

        base_def_cost = sm.cost_for(k1, MOVE_DEFENSE)

        # Round 1: streak = 0 -> base cost
        self.assertEqual(sm.consecutive_defense.get(k1, 0), 0)
        self.assertEqual(sm.cost_for(k1, MOVE_DEFENSE), base_def_cost)

        # Execute Round 1 with Defense
        s.moves = {k1: MOVE_DEFENSE, k2: MOVE_DEFENSE}
        await s._BattleSession__resolve_round_body()

        # After Round 1: streak should be 1
        self.assertEqual(sm.consecutive_defense.get(k1), 1)
        # Round 2 cost: base + 1.0
        self.assertAlmostEqual(sm.cost_for(k1, MOVE_DEFENSE), base_def_cost + 1.0, places=2)

        # Execute Round 2 with Defense
        s.moves = {k1: MOVE_DEFENSE, k2: MOVE_DEFENSE}
        await s._BattleSession__resolve_round_body()

        # After Round 2: streak should be 2
        self.assertEqual(sm.consecutive_defense.get(k1), 2)
        # Round 3 cost: base + 1.5
        self.assertAlmostEqual(sm.cost_for(k1, MOVE_DEFENSE), base_def_cost + 1.5, places=2)

        # Execute Round 3 with Defense
        s.moves = {k1: MOVE_DEFENSE, k2: MOVE_DEFENSE}
        await s._BattleSession__resolve_round_body()

        # After Round 3: streak should be 3
        self.assertEqual(sm.consecutive_defense.get(k1), 3)
        # Round 4 cost: base + 2.0
        self.assertAlmostEqual(sm.cost_for(k1, MOVE_DEFENSE), base_def_cost + 2.0, places=2)

        # Execute Round 4 with Attack (switching moves resets streak)
        s.moves = {k1: MOVE_ATTACK, k2: MOVE_DEFENSE}
        await s._BattleSession__resolve_round_body()

        # Streak should now reset to 0
        self.assertEqual(sm.consecutive_defense.get(k1), 0)
        self.assertEqual(sm.cost_for(k1, MOVE_DEFENSE), base_def_cost)

    def _get_round_desc(self, s):
        for item in reversed(s.channel.sent):
            emb = item.get("embed")
            if emb and emb.description:
                return emb.description
        return ""

    async def test_garuda_passive_stamina_canceled_when_hit(self):
        """Garuda's Eternal Flame & Iron Wing Veil stamina gains are canceled if Garuda was hit."""
        s = self._create_session("Victory Valkyrie", "Eternal Blaze Garuda")
        k_valt, k_garuda = "1001", "1002"
        sm = s.stamina_manager

        # Case 1: Garuda defends, Valt attacks -> Garuda is hit!
        sm.stamina[k_garuda] = 10.0
        s.moves = {k_valt: MOVE_ATTACK, k_garuda: MOVE_DEFENSE}
        with patch("random.random", return_value=0.99):
            await s._BattleSession__resolve_round_body()

        # Check logs for cancellation message
        desc = self._get_round_desc(s)
        found_ef_cancel = any("Eternal Flame" in l and "stamina recovery canceled" in l for l in desc.split("\n"))
        self.assertTrue(found_ef_cancel, "Eternal Flame cancellation should be logged when hit")

        # Case 2: Garuda defends, Valt uses Stamina -> Garuda is NOT hit!
        sm.stamina[k_garuda] = 10.0
        s.channel.sent.clear()
        s.moves = {k_valt: MOVE_STAMINA, k_garuda: MOVE_DEFENSE}
        with patch("random.random", return_value=0.99):
            await s._BattleSession__resolve_round_body()

        desc = self._get_round_desc(s)
        self.assertNotIn("stamina recovery canceled", desc)

    async def test_trypio_passive_stamina_canceled_when_hit(self):
        """Trypio's Updraft Glide passive stamina gain is canceled if Trypio was hit."""
        s = self._create_session("Trypio", "Victory Valkyrie")
        k_trypio, k_valt = "1001", "1002"
        sm = s.stamina_manager

        # Case 1: Trypio defends, Valt attacks -> Trypio is hit!
        sm.stamina[k_trypio] = 10.0
        s.moves = {k_trypio: MOVE_DEFENSE, k_valt: MOVE_ATTACK}
        with patch("random.random", return_value=0.99):
            await s._BattleSession__resolve_round_body()

        desc = self._get_round_desc(s)
        found_trypio_cancel = any("Updraft Glide" in l and "stamina recovery canceled" in l for l in desc.split("\n"))
        self.assertTrue(found_trypio_cancel, "Updraft Glide cancellation should be logged when hit")

        # Case 2: Trypio defends, Valt uses Stamina -> Trypio is NOT hit!
        sm.stamina[k_trypio] = 10.0
        s.channel.sent.clear()
        s.moves = {k_trypio: MOVE_DEFENSE, k_valt: MOVE_STAMINA}
        with patch("random.random", return_value=0.99):
            await s._BattleSession__resolve_round_body()

        desc = self._get_round_desc(s)
        self.assertNotIn("stamina recovery canceled", desc)

    async def test_defense_breaker_mechanic(self):
        """Defense Breaker triggers on 3rd consecutive Attack vs Defense clash (50% base chance)."""
        s = self._create_session("Victory Valkyrie", "Aegis Valorian")
        k_atk, k_def = "1001", "1002"

        # Turn 1: Attack vs Defense -> streak becomes 1
        s.moves = {k_atk: MOVE_ATTACK, k_def: MOVE_DEFENSE}
        with patch("random.random", return_value=0.10):  # Even if low roll, no proc on turn 1
            await s._BattleSession__resolve_round_body()
        self.assertEqual(s.atk_vs_def_streak.get((k_atk, k_def)), 1)
        self.assertEqual(s.defense_locked_turns.get(k_def, 0), 0)

        # Turn 2: Attack vs Defense -> streak becomes 2
        s.moves = {k_atk: MOVE_ATTACK, k_def: MOVE_DEFENSE}
        with patch("random.random", return_value=0.10):  # No proc on turn 2
            await s._BattleSession__resolve_round_body()
        self.assertEqual(s.atk_vs_def_streak.get((k_atk, k_def)), 2)
        self.assertEqual(s.defense_locked_turns.get(k_def, 0), 0)

        # Turn 3: Attack vs Defense -> streak becomes 3 -> 50% chance!
        # Roll 0.40 (< 0.50) -> PROC Guard Break!
        s.moves = {k_atk: MOVE_ATTACK, k_def: MOVE_DEFENSE}
        with patch("random.random", return_value=0.40):
            await s._BattleSession__resolve_round_body()

        # Streak resets
        self.assertEqual(s.atk_vs_def_streak.get((k_atk, k_def)), 0)
        # Defense locked for next turn
        self.assertEqual(s.defense_locked_turns.get(k_def), 1)

        # Check Guard Break in logs
        desc = self._get_round_desc(s)
        self.assertTrue(any("GUARD BREAK!" in l for l in desc.split("\n")))
        # Check -15% defense debuff applied
        def_buff = sum(b["amount"] for b in s.status.active_buffs.get(k_def, []) if b["stat"] == "defense")
        self.assertLess(def_buff, 0, "Defender should have received a Defense debuff (-15%)")

        # Turn 4: Defender attempts to use Defense -> blocked!
        mock_interaction = AsyncMock()
        mock_interaction.user.id = 1002
        await s.submit_move(mock_interaction, mock_interaction.user, MOVE_DEFENSE)
        mock_interaction.response.send_message.assert_called_with(
            "🛡️ **Defense is broken!** You cannot use Defense this turn.", ephemeral=True
        )

        # Defender uses Stamina instead on Turn 4
        s.moves = {k_atk: MOVE_ATTACK, k_def: MOVE_STAMINA}
        await s._BattleSession__resolve_round_body()

        # After Turn 4 finishes, lockout decrements to 0
        self.assertEqual(s.defense_locked_turns.get(k_def), 0)

    async def test_defense_breaker_scaling_chance(self):
        """If turn 3 fails (50%), turn 4 clash scales to 55% chance."""
        s = self._create_session("Victory Valkyrie", "Aegis Valorian")
        k_atk, k_def = "1001", "1002"

        # Turn 1
        s.moves = {k_atk: MOVE_ATTACK, k_def: MOVE_DEFENSE}
        await s._BattleSession__resolve_round_body()

        # Turn 2
        s.moves = {k_atk: MOVE_ATTACK, k_def: MOVE_DEFENSE}
        await s._BattleSession__resolve_round_body()

        # Turn 3: 50% chance, roll 0.52 (fails to proc)
        s.moves = {k_atk: MOVE_ATTACK, k_def: MOVE_DEFENSE}
        with patch("random.random", return_value=0.52):
            await s._BattleSession__resolve_round_body()
        self.assertEqual(s.atk_vs_def_streak.get((k_atk, k_def)), 3)
        self.assertEqual(s.defense_locked_turns.get(k_def, 0), 0)

        # Turn 4: 55% chance, roll 0.53 (< 0.55, procs!)
        s.moves = {k_atk: MOVE_ATTACK, k_def: MOVE_DEFENSE}
        with patch("random.random", return_value=0.53):
            await s._BattleSession__resolve_round_body()
        self.assertEqual(s.defense_locked_turns.get(k_def), 1)
        self.assertEqual(s.atk_vs_def_streak.get((k_atk, k_def)), 0)



class TestCyclicDefenseKits(unittest.IsolatedAsyncioTestCase):
    """Run the corrected Legendary defenders through actual rounds and gates."""

    async def build(self, name, *, level=100, legacy=False, opponent="Victory Valkyrie"):
        from tools.sim_battle_ticks import STORE
        from utils import database as DB
        blade = copy.deepcopy(get_beyblade(name))
        if legacy:
            blade["abilities"][0].pop("rules", None)
            blade["ability"] = copy.deepcopy(blade["abilities"][0])
        enemy = copy.deepcopy(get_beyblade(opponent))
        enemy["abilities"], enemy["ability"] = [], {}
        for key, card in (("5011", blade), ("5012", enemy)):
            profile = DB._default_profile(key)
            profile.update(inventory=[card["name"]], active_beyblade=card["name"])
            STORE.put_one(key, profile)
        s = await BattleSession.create(
            None, FakeChannel(), FakePlayer(5011, "Defender"), FakePlayer(5012, "Attacker"),
            blade, enemy, payout=False, avatars_enabled=False, bey_level=level)
        s.type_gimmicks.rng = lambda: .99
        for key in ("5011", "5012"):
            s.stability_manager.max[key] = 500
        s.hp["5011"] -= 300  # leave room for actual healing
        return s

    def desc(self, s):
        return "\n".join(item["embed"].description or "" for item in s.channel.sent
                         if item.get("embed") is not None)

    async def play(self, s, dmove=MOVE_DEFENSE, emove=MOVE_ATTACK):
        d, e = "5011", "5012"
        # Replenish test gauges only, so repeated rounds isolate the kit rather
        # than a premature stamina/ring-out. The actual combat stats remain
        # level-normalized and the ordinary move resolver does all damage.
        for key in (d,e):
            s.stamina_manager.stamina[key] = s.stamina_manager.cap_for(key)
            s.stability_manager.stability[key] = s.stability_manager.max[key]
            s.stamina_manager.gauge[key] = 150
        s.moves = {d:dmove, e:emove}
        s.channel.sent.clear()
        with patch("random.random", return_value=.99), \
                patch.object(s.ability, "_heal", wraps=s.ability._heal) as heal, \
                patch.object(s.status, "add_shield", wraps=s.status.add_shield) as shield:
            await s._resolve_round()
        self.assertFalse(s.finished, self.desc(s))
        return heal.call_args_list, shield.call_args_list, self.desc(s)

    async def test_legacy_dynamite_reproduces_permanent_growth(self):
        # Removing only explicitly corrected rules reproduces the exact
        # unchanged legacy metadata converter, not a made-up baseline.
        s = await self.build("Dynamite Kerbeus", legacy=True)
        for _ in range(3):
            await self.play(s)
        self.assertGreaterEqual(s.status.get_buff_bonus("5011", "attack"), 60)
        self.assertTrue(any(b["rounds_left"] > 90 for b in s.status.active_buffs["5011"]))

    async def test_dynamite_real_cycle_and_scaling(self):
        import math
        d, name = "5011", "triple_head_cycle"
        for lv in (1, 50, 100):
            with self.subTest(level=lv):
                s = await self.build("Dynamite Kerbeus", level=lv)
                mx=s.max_hp_per_player[d]
                h, shield, log=await self.play(s)
                self.assertEqual(s.ability.counters[(d,name)],1)
                self.assertEqual([call.args[1] for call in h if call.args[0]==d], [math.ceil(mx*.03)])
                self.assertFalse(shield)
                self.assertNotIn("TRUE damage!", log)
                self.assertEqual(s.status.get_buff_bonus(d,"attack"),0)

                # A Defense mirror and unrelated move must not advance the head.
                await self.play(s,MOVE_DEFENSE,MOVE_DEFENSE)
                await self.play(s,MOVE_CHARGE,MOVE_STAMINA)
                self.assertEqual(s.ability.counters[(d,name)],1)
                h, shield, log=await self.play(s)
                self.assertEqual(s.ability.counters[(d,name)],2)
                self.assertFalse(h)
                self.assertEqual([call.args[1] for call in shield if call.args[0]==d], [math.ceil(mx*.04)])
                self.assertNotIn("TRUE damage!", log)
                self.assertEqual(s.status.get_buff_bonus(d,"attack"),0)

                h, shield, log=await self.play(s)
                self.assertEqual(s.ability.counters[(d,name)],0)
                self.assertFalse(h)
                self.assertFalse(shield)
                self.assertIn("30 TRUE damage!",log)
                self.assertIn("TRIPLE FURY",log)
                for stat in ("attack","defense","stamina"):
                    self.assertEqual(s.status.get_buff_bonus(d,stat),20)
                entries=[b for b in s.status.active_buffs[d] if b["source"].startswith("triple_fury:")]
                self.assertEqual(len(entries),3)
                self.assertEqual({b["rounds_left"] for b in entries},{3})
                # Buffs age at the next round boundary; both following full
                # rounds see +20 and the third sees none.
                for rounds in (2,1):
                    await self.play(s,MOVE_CHARGE,MOVE_CHARGE)
                    self.assertEqual(s.status.get_buff_bonus(d,"attack"),20)
                    self.assertEqual({b["rounds_left"] for b in s.status.active_buffs[d]
                                      if b["source"].startswith("triple_fury:")},{rounds})
                await self.play(s,MOVE_CHARGE,MOVE_CHARGE)
                self.assertEqual(s.status.get_buff_bonus(d,"attack"),0)

    async def test_dynamite_cooldown_refresh_cap_and_copy(self):
        import math
        from cogs.story.unknown import original_bey
        d,e,name="5011","5012","triple_head_cycle"
        s=await self.build("Dynamite Kerbeus")
        b=s.blades[d]
        # The first actual Defense win arms the 1-round dispatch cooldown.
        # Repeating the same callback cannot advance another head or heal twice.
        await self.play(s)
        s.ability._fire("on_defense_win",d,e,b,"defense","win",0,0,[])
        s.ability._fire("on_defense_win",d,e,b,"defense","win",0,0,[])
        self.assertEqual(s.ability.counters[(d,name)],2)
        # The new round can run once, but its duplicate cannot run again.
        s.ability.tick_extras()
        s.ability.counters[(d,name)]=1
        cap=math.floor(s.max_hp_per_player[d]*.08)
        s.status.shield_hp[d]=cap-1
        s.ability._fire("on_defense_win",d,e,b,"defense","win",0,0,[])
        self.assertEqual(s.status.get_shield(d),cap)
        s.ability.tick_extras()
        s.ability._fire("on_defense_win",d,e,b,"defense","win",0,0,[])
        s.status.add_buff(d,"attack",11,99,source="unrelated")
        s.ability.tick_extras()
        s.ability.counters[(d,name)]=2  # force an overlapping third head
        s.ability._fire("on_defense_win",d,e,b,"defense","win",0,0,[])
        self.assertEqual(s.status.get_buff_bonus(d,"attack"),31)
        self.assertEqual(s.status.get_buff_bonus(d,"defense"),20)
        self.assertEqual(len([x for x in s.status.active_buffs[d]
                              if x["source"].startswith("triple_fury:")]),3)
        fresh=await self.build("Dynamite Kerbeus")
        self.assertEqual(fresh.ability.counters.get((d,name),0),0)
        self.assertEqual(fresh.status.get_buff_bonus(d,"attack"),0)
        copied,_=original_bey(1,b)
        self.assertEqual(copied["abilities"][0]["rules"],b["abilities"][0]["rules"])

    async def test_wind_guard_and_one_use_bank(self):
        d,e="5011","5012"
        s=await self.build("Wind Knight",opponent="Draciel G")
        b=s.blades[d]
        s.moves={d:"defense",e:"attack"}
        dmg,_=s.ability._fire_defensive(d,e,b,"attack","lose",100,0,[])
        self.assertEqual(dmg,67)  # 25 flat, then 10% of the remaining 75 (ceil)
        s.moves={d:"charge",e:"attack"}
        dmg,_=s.ability._fire_defensive(d,e,b,"attack","win",100,0,[])
        self.assertEqual(dmg,75)
        for count in (1,2,0):
            await self.play(s)
            self.assertEqual(s.ability.counters[("5011","wing_guard_streak")],count)
        self.assertEqual(s.ability.counters[(d,"wing_dive_ready")],1)
        self.assertEqual(s.status.get_buff_bonus(d,"attack"),35)
        # Special must not steal a banked normal Attack pierce.
        await self.play(s,"special",MOVE_STAMINA)
        self.assertEqual(s.ability.counters[(d,"wing_dive_ready")],1)
        self.assertEqual(s.status.get_buff_bonus(d,"attack"),35)
        await self.play(s,MOVE_CHARGE,MOVE_CHARGE)
        self.assertEqual(s.ability.counters[(d,"wing_dive_ready")],1)
        self.assertEqual(s.status.get_buff_bonus(d,"attack"),35)
        manager=s.defense_manager
        original=manager.preprocess_defender_stats
        observations=[]
        def inspect(*args,**kwargs):
            result=original(*args,**kwargs)
            if args[0]==d:
                observations.append(result[0].get("_ignore_defense",False))
            return result
        with patch.object(manager,"preprocess_defender_stats",side_effect=inspect):
            await self.play(s,MOVE_ATTACK,MOVE_DEFENSE)
            self.assertEqual(s.ability.counters[(d,"wing_dive_ready")],0)
            self.assertEqual(s.status.get_buff_bonus(d,"attack"),0)
            await self.play(s,MOVE_ATTACK,MOVE_CHARGE)
        self.assertEqual(observations,[True,False])

    def test_legacy_coop_approximation_is_unchanged(self):
        from cogs.battle.boss.blade_abilities import kit_for
        for name in ("Dynamite Kerbeus","Wind Knight"):
            b=copy.deepcopy(get_beyblade(name))
            old=copy.deepcopy(b)
            old["abilities"][0].pop("rules",None)
            old["ability"]=copy.deepcopy(old["abilities"][0])
            before,after=kit_for(old),kit_for(b)
            for attr in ("stat_mult","low_hp_mult","reduction","dmg_amp","reflect",
                         "heal_pct","true_damage","flat_damage","flat_reduction"):
                self.assertEqual(getattr(before,attr),getattr(after,attr), (name,attr))


if __name__ == "__main__":
    unittest.main()
