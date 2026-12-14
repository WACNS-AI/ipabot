"""bot/access.py: roles, hierarchy, settings, features, decisions, limits, requests, audit, stats.

Stdlib only (no aiogram). Every test uses its own temporary STATE_DIR and an injected clock.
"""

import json
import os
import sys
import tempfile
import unittest

from bot import access as ac
from common import options as opt

MB = 1024 * 1024
OWNER = 1000
OWNER2 = 1001
HARD = ac.Hard(upload_mb=1536, max_files=20, max_queue=3)
T0 = 1_765_000_000.0      # a fixed UTC moment; the tests move the clock by hand


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "state")   # missing: created on the first write
        self.clock = Clock()

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, owners=(OWNER, OWNER2)):
        return ac.Store(self.dir, owners, HARD, now=self.clock)

    def write(self, name, data):
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def staffed(self):
        """owner 1000, admin 2, admin 3, manager 4, manager 5, user 6, user 7, guest 8."""
        s = self.store()
        for uid in (2, 3, 4, 5, 6, 7, 8):
            s.seen(uid, f"n{uid}")
        for uid, role in ((2, "admin"), (3, "admin"), (4, "manager"), (5, "manager"),
                          (6, "user"), (7, "user")):
            ok, why = s.set_role(OWNER, uid, role)
            self.assertTrue(ok, why)
        return s


class DefaultsTest(Base):
    def test_missing_dir_means_defaults_owners_only(self):
        s = self.store()
        self.assertFalse(s.degraded)
        self.assertEqual(s.settings, ac.defaults(HARD))
        self.assertEqual(s.access(OWNER), ac.OK)
        self.assertEqual(s.access(OWNER2), ac.OK)
        self.assertEqual(s.access(42), ac.CLOSED)
        self.assertEqual(s.role_of(42), ac.GUEST)
        self.assertFalse(os.path.exists(self.dir))  # nothing written by just loading

    def test_default_limits(self):
        d = ac.defaults(HARD)["limits"]
        self.assertEqual(d["user"], {"upload_mb": 1536, "daily_jobs": 20, "staging": 1, "addons": 20})
        self.assertEqual(d["guest"], {"upload_mb": 1024, "daily_jobs": 5, "staging": 1, "addons": 10})
        self.assertEqual(d["queue"], 3)
        small = ac.defaults(ac.Hard(upload_mb=500, max_files=4, max_queue=1))["limits"]
        self.assertEqual(small["guest"]["upload_mb"], 500)
        self.assertEqual(small["guest"]["addons"], 4)

    def test_hard_from_config(self):
        class Cfg:
            max_upload = 1536 * MB
            max_files = 20
            max_queue = 3
        self.assertEqual(ac.Hard.from_config(Cfg()), HARD)

    def test_every_feature_everyone_by_default(self):
        s = self.store()
        self.assertEqual(set(s.settings["features"].values()), {"everyone"})
        self.assertEqual(s.allowed_features(42), frozenset(ac.FEATURE_CODES))


class NormalizeTest(unittest.TestCase):
    def test_never_raises_on_garbage(self):
        for raw in (None, [], "x", 3, {"access": []}, {"limits": {"user": "x", "queue": "9"}},
                    {"features": ["tweaks"]}, {"channels": {"id": 1}},
                    {"maintenance": {"on": "yes", "text": 5}}, {"texts": None}):
            self.assertEqual(set(ac.normalize(raw, HARD)), set(ac.defaults(HARD)))

    def test_wrong_types_default_and_unknown_dropped(self):
        n = ac.normalize({"access": {"guests": "everyone", "terms": 1, "deny_reply": "message",
                                     "extra": 1},
                          "evil": True,
                          "limits": {"user": {"daily_jobs": True, "staging": 2.0, "addons": 3}}},
                         HARD)
        self.assertNotIn("evil", n)
        self.assertEqual(n["access"]["guests"], "none")
        self.assertIs(n["access"]["terms"], True)           # 1 is not a bool
        self.assertEqual(n["access"]["deny_reply"], "message")
        self.assertNotIn("extra", n["access"])
        self.assertEqual(n["limits"]["user"]["daily_jobs"], 20)   # bool is not an int
        self.assertEqual(n["limits"]["user"]["staging"], 1)       # float is not an int
        self.assertEqual(n["limits"]["user"]["addons"], 3)

    def test_clamped_to_env(self):
        n = ac.normalize({"limits": {"user": {"upload_mb": 999999, "addons": 500, "daily_jobs": -3,
                                              "staging": 99},
                                     "guest": {"upload_mb": 0},
                                     "queue": 50}}, HARD)
        self.assertEqual(n["limits"]["user"]["upload_mb"], 1536)
        self.assertEqual(n["limits"]["user"]["addons"], 20)
        self.assertEqual(n["limits"]["user"]["daily_jobs"], 0)
        self.assertEqual(n["limits"]["user"]["staging"], ac.STAGING_MAX)
        self.assertEqual(n["limits"]["guest"]["upload_mb"], 1)
        self.assertEqual(n["limits"]["queue"], 3)

    def test_strings_cleaned_and_clipped(self):
        n = ac.normalize({"maintenance": {"on": True, "text": "Back‮ soon\x00\x07" + "x" * 400},
                          "texts": {"welcome_extra": "a\n\n\n\nb‏\tc"}}, HARD)
        self.assertTrue(n["maintenance"]["on"])
        self.assertNotIn("‮", n["maintenance"]["text"])
        self.assertNotIn("\x00", n["maintenance"]["text"])
        self.assertLessEqual(len(n["maintenance"]["text"]), ac.MAINT_TEXT_MAX)
        self.assertEqual(n["texts"]["welcome_extra"], "a\n\nb c")

    def test_channels(self):
        chans = [{"id": -1001, "title": "A‮" + "t" * 100, "link": "https://t.me/abc"},
                 {"id": -1001, "title": "dup"},
                 {"id": True, "title": "bool"}, {"id": "x"}, {"id": 0},
                 {"id": -1002, "title": "B", "link": "javascript:alert(1)"},
                 {"id": -1003}, {"id": -1004}, {"id": -1005}, {"id": -1006}, {"id": -1007}]
        n = ac.normalize({"channels": chans}, HARD)["channels"]
        self.assertEqual([c["id"] for c in n], [-1001, -1002, -1003, -1004, -1005])
        self.assertLessEqual(len(n[0]["title"]), ac.CHANNEL_TITLE_MAX)
        self.assertNotIn("‮", n[0]["title"])
        self.assertEqual(n[0]["link"], "https://t.me/abc")
        self.assertEqual(n[1]["link"], "")
        self.assertEqual(n[2]["title"], "-1003")

    def test_features(self):
        n = ac.normalize({"features": {"tweaks": "owners", "icon": "nobody", "zzz": "staff"}}, HARD)
        self.assertEqual(n["features"]["tweaks"], "owners")
        self.assertEqual(n["features"]["icon"], "everyone")
        self.assertNotIn("zzz", n["features"])
        self.assertEqual(list(n["features"]), list(ac.FEATURE_CODES))

    def test_idempotent(self):
        n = ac.normalize({"limits": {"queue": 2}, "access": {"guests": "open"}}, HARD)
        self.assertEqual(ac.normalize(n, HARD), n)


class FailClosedTest(Base):
    def assert_owners_only(self, s, name):
        self.assertTrue(s.degraded)
        self.assertIn(name, s.bad)
        self.assertEqual(s.access(OWNER), ac.OK)
        self.assertEqual(s.access(2), ac.CLOSED)
        self.assertEqual(s.role_of(2), ac.GUEST)
        self.assertFalse(s.is_staff(2))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, name + ".bad")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, name)))

    def users_with_admin(self):
        self.write(ac.USERS_FILE, {"2": {"role": "admin", "name": "a"}})

    def test_corrupt_settings(self):
        self.users_with_admin()
        self.write(ac.SETTINGS_FILE, "{not json")
        with self.assertLogs("access", "ERROR") as cm:
            s = self.store()
        self.assert_owners_only(s, ac.SETTINGS_FILE)
        self.assertEqual(len(cm.output), 1)
        self.assertNotIn("not json", cm.output[0])

    def test_wrong_type_settings(self):
        self.write(ac.SETTINGS_FILE, "[1, 2]")
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assert_owners_only(s, ac.SETTINGS_FILE)

    def test_future_version_settings(self):
        self.write(ac.SETTINGS_FILE, {"v": 2, "access": {"guests": "open"}})
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assert_owners_only(s, ac.SETTINGS_FILE)

    def test_oversized_settings(self):
        self.write(ac.SETTINGS_FILE, json.dumps({"access": {"guests": "open"}, "pad": "x" * (MB + 10)}))
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assert_owners_only(s, ac.SETTINGS_FILE)

    def test_not_utf8_settings(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, ac.SETTINGS_FILE), "wb") as f:
            f.write(b"\xff\xfe{}")
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assert_owners_only(s, ac.SETTINGS_FILE)

    def test_corrupt_users(self):
        self.write(ac.SETTINGS_FILE, {"v": 1, "access": {"guests": "open", "terms": False}})
        self.write(ac.USERS_FILE, '{"2": {"role": "admin"')
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assert_owners_only(s, ac.USERS_FILE)
        self.assertEqual(s.access(99), ac.CLOSED)     # even with guests open
        self.assertFalse(s.feature_ok(99, "tweaks") and s.access(99) == ac.OK)

    def test_wrong_type_users(self):
        self.write(ac.USERS_FILE, '"hello"')
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assert_owners_only(s, ac.USERS_FILE)

    def test_json_null_users_is_bad_not_missing(self):
        self.write(ac.SETTINGS_FILE, {"v": 1, "access": {"guests": "open", "terms": False}})
        self.write(ac.USERS_FILE, "null")
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assert_owners_only(s, ac.USERS_FILE)
        self.assertEqual(s.access(99), ac.CLOSED)     # not an empty registry with guests open

    def test_json_null_settings_is_bad_not_missing(self):
        self.write(ac.SETTINGS_FILE, "null")
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assert_owners_only(s, ac.SETTINGS_FILE)

    def test_older_bad_kept_as_bad_1(self):
        """A second incident must not destroy the first copy: it moves to .bad.1 (two at most)."""
        for i in (1, 2, 3):
            self.write(ac.SETTINGS_FILE, "{bad %d" % i)
            with self.assertLogs("access", "ERROR"):
                self.store()
        bads = sorted(n for n in os.listdir(self.dir) if n.startswith(ac.SETTINGS_FILE))
        self.assertEqual(bads, [ac.SETTINGS_FILE + ".bad", ac.SETTINGS_FILE + ".bad.1"])
        self.assertEqual(read(os.path.join(self.dir, ac.SETTINGS_FILE + ".bad")), "{bad 3")
        self.assertEqual(read(os.path.join(self.dir, ac.SETTINGS_FILE + ".bad.1")), "{bad 2")

    def test_users_bad_survives_second_incident(self):
        self.write(ac.USERS_FILE, '{"7": {"banned": true}, "2": {"role": "admin"')
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        first = read(os.path.join(self.dir, ac.USERS_FILE + ".bad"))
        self.assertTrue(s.clear_bad(OWNER))
        self.write(ac.USERS_FILE, "garbage")
        with self.assertLogs("access", "ERROR"):
            self.store()
        self.assertEqual(read(os.path.join(self.dir, ac.USERS_FILE + ".bad.1")), first)
        self.assertEqual(read(os.path.join(self.dir, ac.USERS_FILE + ".bad")), "garbage")

    def test_lone_bad_1_is_not_degraded(self):
        self.write(ac.USERS_FILE + ".bad.1", "{old")
        self.write(ac.SETTINGS_FILE + ".bad.1", "{old")
        self.assertFalse(self.store().degraded)

    def test_degraded_survives_restart_until_cleared(self):
        self.users_with_admin()
        self.write(ac.SETTINGS_FILE, "{bad")
        with self.assertLogs("access", "ERROR"):
            self.store()
        s = self.store()                     # restart: .bad without settings.json
        self.assertTrue(s.degraded)
        self.assertEqual(s.access(2), ac.CLOSED)
        self.assertFalse(s.clear_bad(2))     # not an owner
        self.assertTrue(s.clear_bad(OWNER))
        self.assertFalse(s.degraded)
        self.assertEqual(s.role_of(2), ac.ADMIN)
        s2 = self.store()
        self.assertFalse(s2.degraded)
        self.assertEqual(s2.role_of(2), ac.ADMIN)

    def test_degraded_nobody_but_owners_can_act(self):
        self.users_with_admin()
        self.write(ac.SETTINGS_FILE, "{bad")
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assertEqual(s.set_role(2, 9, "user"), (False, "perm"))
        self.assertEqual(s.set_setting(2, ("access", "guests"), "open"), (False, "perm"))
        self.assertEqual(s.set_setting(OWNER, ("access", "guests"), "open"), (False, "degraded"))
        self.assertEqual(s.add_channel(OWNER, -1001, "A"), (False, "degraded"))
        self.assertEqual(s.remove_channel(OWNER, -1001), (False, "degraded"))
        self.assertTrue(s.set_role(OWNER, 9, "user")[0])
        self.assertEqual(s.access(9), ac.CLOSED)
        self.assertFalse(s.needs_membership(9))

    def test_degraded_users_never_written_away(self):
        """A bad users.json must not be replaced by a fresh one before an owner clears it, or the
        next restart would forget the bans and leave owners-only mode by itself."""
        self.write(ac.SETTINGS_FILE, {"v": 1, "access": {"guests": "open", "terms": False}})
        self.write(ac.USERS_FILE, '{"7": {"banned": true}')
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        s.seen(OWNER, "o")
        s.seen(7, "x")
        self.clock.t += ac.SEEN_SAVE_SEC * 2
        s.seen(7, "x")
        self.assertTrue(s.set_role(OWNER, 9, "user")[0])
        s.count_job(OWNER)
        s.flush()
        self.assertFalse(os.path.exists(os.path.join(self.dir, ac.USERS_FILE)))
        s2 = self.store()
        self.assertTrue(s2.degraded)
        self.assertEqual(s2.access(7), ac.CLOSED)
        self.assertEqual(s2.access(9), ac.CLOSED)
        self.assertEqual(s2.access(OWNER), ac.OK)
        self.assertTrue(s2.clear_bad(OWNER))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, ac.USERS_FILE)))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, ac.USERS_FILE + ".bad")))
        self.assertFalse(self.store().degraded)

    def accept_and_restart(self, s):
        self.assertTrue(s.clear_bad(OWNER))
        s2 = self.store()
        self.assertFalse(s2.degraded)
        return s2

    def test_truncated_users_keeps_roles_and_bans_on_accept(self):
        self.write(ac.SETTINGS_FILE, {"v": 1, "access": {"guests": "open", "terms": False}})
        full = json.dumps({"2": {"role": "admin", "name": "a"}, "4": {"role": "manager"},
                           "7": {"banned": True, "banned_at": T0}, "9": {"role": "user", "name": "cut"}})
        self.write(ac.USERS_FILE, full[:full.index('"9"') + 12])      # cut inside the last entry
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assertEqual(s.salvaged, {"entries": 3, "roles": 2, "bans": 1})
        self.assertEqual(s.role_of(2), ac.GUEST)          # degraded: salvaged staff wait for the owner
        self.assertEqual(s.access(7), ac.CLOSED)
        self.assertTrue(s.is_banned(7))
        s.seen(7, "x")
        s.seen(11, "new")
        for st in (s, self.accept_and_restart(s)):
            self.assertEqual(st.role_of(2), ac.ADMIN)
            self.assertEqual(st.role_of(4), ac.MANAGER)
            self.assertTrue(st.is_banned(7))
            self.assertNotEqual(st.access(7), ac.OK)     # guests open, still banned
            self.assertEqual(st.role_of(9), ac.GUEST)     # its entry was cut: not recovered
            self.assertIn(11, st.users)

    def test_hand_edit_error_in_the_middle(self):
        self.write(ac.USERS_FILE, '{"2": {"role": "admin"}, "3": {"role": "user",, }, '
                                  '"5": {"banned": true}, "6": {"role": "manager"}}')
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        s2 = self.accept_and_restart(s)
        self.assertEqual(s2.role_of(2), ac.ADMIN)
        self.assertTrue(s2.is_banned(5))
        self.assertEqual(s2.role_of(6), ac.MANAGER)
        self.assertEqual(s2.role_of(3), ac.GUEST)

    def test_not_utf8_users_salvaged(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, ac.USERS_FILE), "wb") as f:
            f.write(b'{"2": {"role": "admin", "name": "\xff\xfe"}, "5": {"banned": true}}')
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        s2 = self.accept_and_restart(s)
        self.assertEqual(s2.role_of(2), ac.ADMIN)
        self.assertTrue(s2.is_banned(5))

    def test_salvage_after_restart_with_only_bad(self):
        self.write(ac.USERS_FILE, '{"2": {"role": "admin"}, "5": {"banned": true}')
        with self.assertLogs("access", "ERROR"):
            self.store()
        s = self.store()                                   # restart: only users.json.bad
        self.assertTrue(s.degraded)
        self.assertEqual(s.salvaged["bans"], 1)
        self.assertTrue(s.is_banned(5))
        s2 = self.accept_and_restart(s)
        self.assertEqual(s2.role_of(2), ac.ADMIN)
        self.assertTrue(s2.is_banned(5))

    def test_unsalvageable_users_accept_gives_empty_registry(self):
        for junk in ("garbage \x00 not json", "[1, 2, 3]", '"hello"', ""):
            with self.subTest(junk=junk):
                for n in list(os.listdir(self.dir)) if os.path.isdir(self.dir) else []:
                    os.remove(os.path.join(self.dir, n))
                self.write(ac.USERS_FILE, junk)
                with self.assertLogs("access", "ERROR"):
                    s = self.store()
                self.assertEqual(s.users, {})
                self.assertEqual(s.salvaged, {"entries": 0, "roles": 0, "bans": 0})
                s2 = self.accept_and_restart(s)
                self.assertEqual(s2.users, {})

    def test_salvage_owner_gets_no_role_or_ban(self):
        self.write(ac.USERS_FILE, '{"%d": {"role": "admin", "banned": true}, "2": {"role": "user"}' % OWNER)
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assertNotIn("role", s.users[OWNER])
        self.assertNotIn("banned", s.users[OWNER])
        self.assertEqual(s.access(OWNER), ac.OK)
        self.assertEqual(s.salvaged["bans"], 0)

    def test_salvage_duplicate_keeps_most_restrictive(self):
        self.write(ac.USERS_FILE, '{"2": {"role": "admin"}, "2": {"role": "user"}, '
                                  '"3": {"role": "admin"}, "3": {"banned": true}, "4": {"role": "user"}, "4": {"role": "admin"}')
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        s2 = self.accept_and_restart(s)
        self.assertEqual(s2.role_of(2), ac.USER)
        self.assertTrue(s2.is_banned(3))
        self.assertEqual(s2.role_of(4), ac.USER)

    def test_salvage_name_cannot_fake_an_entry(self):
        """A name holding '"5": {"role": "admin"}' is escaped by json.dump: no entry for 5."""
        evil = '", "5": {"role": "admin"}, "x": "'
        text = json.dumps({"2": {"name": evil}, "3": {"name": '5": {"role": "admin"'}}, ensure_ascii=False)
        self.write(ac.USERS_FILE, text[:-1])                  # break it so salvage scans
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assertNotIn(5, s.users)
        self.assertEqual(s.salvaged["roles"], 0)

    def test_salvage_logs_no_contents(self):
        self.write(ac.USERS_FILE, '{"2": {"role": "admin", "name": "secretname"}')
        with self.assertLogs("access") as cm:
            self.store()
        self.assertFalse(any("secretname" in line or '"2"' in line for line in cm.output))

    def test_valid_users_has_no_salvage(self):
        self.write(ac.USERS_FILE, {"2": {"role": "admin"}})
        self.assertIsNone(self.store().salvaged)

    def test_degraded_settings_never_written_away(self):
        self.write(ac.SETTINGS_FILE, "{bad")
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        s.save_settings()
        self.assertFalse(os.path.exists(os.path.join(self.dir, ac.SETTINGS_FILE)))
        self.assertTrue(self.store().degraded)

    def test_stored_role_on_owner_ignored(self):
        self.write(ac.USERS_FILE, {str(OWNER): {"role": "user", "banned": True, "name": "o"}})
        s = self.store()
        self.assertEqual(s.role_of(OWNER), ac.OWNER)
        self.assertFalse(s.is_banned(OWNER))
        self.assertNotIn("role", s.entry(OWNER))

    def test_garbage_entries_dropped(self):
        self.write(ac.USERS_FILE, {"abc": {"role": "admin"}, "-5": {}, "7": "x",
                                   "8": {"role": "owner", "today": -1, "total": True, "day": "x",
                                         "username": "bad name", "name": "n‮\x00ame"},
                                   "9": {"role": "admin", "banned": True}})
        s = self.store()
        self.assertEqual(sorted(s.users), [8, 9])
        e = s.entry(8)
        self.assertNotIn("role", e)
        self.assertEqual((e["today"], e["total"], e["day"]), (0, 0, ""))
        self.assertNotIn("username", e)
        self.assertEqual(e["name"], "name")
        self.assertEqual(s.role_of(9), ac.GUEST)   # banned drops the role
        self.assertTrue(s.is_banned(9))


@unittest.skipIf(sys.platform == "win32", "POSIX file modes")
class ModesTest(Base):
    def test_files_0600_dir_0700(self):
        s = self.staffed()
        s.record_job(6, "done")
        for name in (ac.SETTINGS_FILE, ac.USERS_FILE, ac.AUDIT_FILE, ac.STATS_FILE):
            if name == ac.SETTINGS_FILE:
                s.set_setting(OWNER, ("access", "guests"), "open")
            self.assertEqual(os.stat(os.path.join(self.dir, name)).st_mode & 0o777, 0o600, name)
        self.assertEqual(os.stat(self.dir).st_mode & 0o777, 0o700)


class PermsTest(unittest.TestCase):
    def test_table(self):
        table = {
            "settings": (1, 1, 0), "admins": (1, 0, 0), "managers": (1, 1, 0), "users": (1, 1, 1),
            "broadcast": (1, 1, 0), "stats": (1, 1, 1), "queue": (1, 1, 1), "cancel_any": (1, 1, 1),
            "audit": (1, 1, 0),
        }
        self.assertEqual(set(table), set(ac.PERMS))
        for perm, row in table.items():
            for role, want in zip(("owner", "admin", "manager"), row):
                self.assertEqual(ac.has_perm(role, perm), bool(want), (perm, role))
            self.assertFalse(ac.has_perm("user", perm))
            self.assertFalse(ac.has_perm("guest", perm))

    def test_tiers(self):
        self.assertEqual([ac.tier_of(r) for r in ("owner", "admin", "manager", "user", "guest")],
                         ["staff", "staff", "staff", "user", "guest"])


class HierarchyTest(Base):
    def test_roles_after_setup(self):
        s = self.staffed()
        self.assertEqual([s.role_of(u) for u in (OWNER, 2, 4, 6, 8)],
                         ["owner", "admin", "manager", "user", "guest"])
        self.assertTrue(s.is_staff(4))
        self.assertFalse(s.is_staff(6))

    def test_nobody_touches_owners(self):
        s = self.staffed()
        for actor in (OWNER2, 2, 4, 6, 8):
            self.assertEqual(s.set_role(actor, OWNER, None), (False, "owner"))
            self.assertEqual(s.set_role(actor, OWNER, "user"), (False, "owner"))
            self.assertEqual(s.set_banned(actor, OWNER, True), (False, "owner"))
            self.assertEqual(s.reset_today(actor, OWNER), (False, "owner"))
            self.assertFalse(s.can_manage(actor, OWNER))
        self.assertEqual(s.access(OWNER), ac.OK)
        self.assertFalse(s.is_banned(OWNER))

    def test_nobody_changes_own_role(self):
        s = self.staffed()
        for actor, role in ((OWNER, "user"), (2, None), (2, "manager"), (4, "user"), (6, None)):
            self.assertEqual(s.set_role(actor, actor, role), (False, "self"))
            self.assertEqual(s.set_banned(actor, actor, True), (False, "self"))
        self.assertEqual(s.role_of(2), ac.ADMIN)

    def test_manager_limits(self):
        s = self.staffed()
        self.assertEqual(s.set_role(4, 2, None), (False, "perm"))     # admin: needs 'admins'
        self.assertEqual(s.set_role(4, 5, None), (False, "perm"))     # manager: needs 'managers'
        self.assertEqual(s.set_role(4, 6, "manager"), (False, "perm"))
        self.assertEqual(s.set_banned(4, 5, True), (False, "perm"))
        self.assertEqual(s.set_banned(4, 2, True), (False, "perm"))
        self.assertTrue(s.set_role(4, 8, "user")[0])
        self.assertTrue(s.set_role(4, 8, None)[0])
        self.assertTrue(s.set_banned(4, 6, True)[0])
        self.assertTrue(s.can_manage(4, 7))
        self.assertFalse(s.can_manage(4, 5))
        self.assertFalse(s.can_manage(4, 2))

    def test_admin_limits(self):
        s = self.staffed()
        self.assertEqual(s.set_role(2, 3, None), (False, "perm"))     # other admin
        self.assertEqual(s.set_role(2, 6, "admin"), (False, "perm"))
        self.assertEqual(s.set_banned(2, 3, True), (False, "perm"))
        self.assertFalse(s.can_manage(2, 3))
        self.assertTrue(s.set_role(2, 6, "manager")[0])               # managers + users perms
        self.assertTrue(s.set_role(2, 4, "user")[0])                  # manager -> user
        self.assertTrue(s.set_banned(2, 5, True)[0])                  # ban a manager: role removed
        self.assertEqual(s.role_of(5), ac.GUEST)
        self.assertNotIn("role", s.entry(5))

    def test_owner_makes_admins(self):
        s = self.staffed()
        self.assertTrue(s.set_role(OWNER, 8, "admin")[0])
        self.assertEqual(s.role_of(8), ac.ADMIN)
        self.assertTrue(s.set_role(OWNER2, 8, None)[0])
        self.assertEqual(s.role_of(8), ac.GUEST)

    def test_reasons(self):
        s = self.staffed()
        self.assertEqual(s.set_role(OWNER, 8, "owner"), (False, "bad_role"))
        self.assertEqual(s.set_role(OWNER, 6, "user"), (False, "same"))
        self.assertEqual(s.set_role(6, 8, "user"), (False, "perm"))   # a user is not staff
        self.assertEqual(s.set_role(8, 7, None), (False, "perm"))
        s.set_banned(OWNER, 8, True)
        self.assertEqual(s.set_role(OWNER, 8, "user"), (False, "banned"))
        self.assertEqual(s.set_banned(OWNER, 8, True), (False, "same"))

    def test_demoted_admin_loses_power_at_once(self):
        s = self.staffed()
        self.assertTrue(s.perm(2, "settings"))
        s.set_role(OWNER, 2, "user")
        self.assertFalse(s.perm(2, "settings"))
        self.assertFalse(s.perm(2, "users"))
        self.assertEqual(s.set_role(2, 8, "user"), (False, "perm"))
        self.assertEqual(s.set_setting(2, ("access", "guests"), "open"), (False, "perm"))

    def test_ban_unban(self):
        s = self.staffed()
        self.assertTrue(s.set_banned(OWNER, 6, True)[0])
        self.assertEqual(s.access(6), ac.BANNED)
        self.assertEqual(s.role_of(6), ac.GUEST)
        self.assertTrue(s.set_banned(OWNER, 6, False)[0])
        self.assertEqual(s.access(6), ac.CLOSED)   # role was removed by the ban

    def test_persisted(self):
        s = self.staffed()
        s.set_banned(OWNER, 8, True)
        s2 = self.store()
        self.assertEqual([s2.role_of(u) for u in (2, 4, 6, 8)], ["admin", "manager", "user", "guest"])
        self.assertTrue(s2.is_banned(8))

    def test_can_cancel(self):
        s = self.staffed()
        self.assertTrue(s.can_cancel(6, 6))
        self.assertFalse(s.can_cancel(6, 7))
        self.assertTrue(s.can_cancel(4, 6))
        self.assertFalse(s.can_cancel(4, 2))       # manager: not a staff job
        self.assertFalse(s.can_cancel(4, OWNER))
        self.assertFalse(s.can_cancel(4, 5))
        self.assertTrue(s.can_cancel(2, 3))
        self.assertTrue(s.can_cancel(OWNER, 2))

    def test_reset_today(self):
        s = self.staffed()
        s.count_job(6)
        self.assertEqual(s.jobs_today(6), 1)
        self.assertEqual(s.reset_today(7, 6), (False, "perm"))
        self.assertTrue(s.reset_today(4, 6)[0])
        self.assertEqual(s.jobs_today(6), 0)
        self.assertEqual(s.entry(6)["total"], 1)


class FeaturesTest(Base):
    def test_every_option_key_has_a_feature(self):
        keys = list(opt.TOGGLES) + list(opt.ADVANCED_TOGGLES) + list(opt.PLIST_TOGGLES) + list(opt.VALUES)
        keys.append("compress")
        for key in keys:
            self.assertIn(ac.feature_of_option(key), ac.FEATURES, key)
        self.assertEqual(ac.feature_of_option("fakesign"), "basic")
        self.assertEqual(ac.feature_of_option("thin"), "basic")
        self.assertEqual(ac.feature_of_option("ignore_encrypted"), "advanced")
        self.assertEqual(ac.feature_of_option("compress"), "advanced")
        self.assertEqual(ac.feature_of_option("promotion"), "game")
        self.assertEqual(ac.feature_of_option("bundle_id"), "edits")
        self.assertEqual(ac.feature_of_option("min_os"), "edits")
        self.assertIsNone(ac.feature_of_option("evil"))

    def test_kinds(self):
        self.assertEqual(ac.feature_of_kind("files"), "tweaks")
        self.assertEqual(ac.feature_of_kind("icon"), "icon")
        self.assertEqual(ac.feature_of_kind("plist"), "plists")
        self.assertEqual(ac.feature_of_kind("entitlements"), "plists")
        self.assertEqual(ac.feature_of_kind("cyan"), "tweaks")
        self.assertEqual(ac.features_of_kind("cyan"), ac.CYAN_FEATURES)
        self.assertIsNone(ac.feature_of_kind("ipa"))
        self.assertEqual(ac.features_of_kind("nope"), frozenset())

    def test_features_used(self):
        self.assertEqual(ac.features_used({}), set())
        self.assertEqual(ac.features_used("x"), set())
        spec = {"ipa": "app.ipa", "files": ["a.deb"], "cyan": [], "icon": None, "plist": "merge.plist",
                "options": {"thin": True, "promotion": True, "name": "X", "compress": 9,
                            "ignore_encrypted": True, "evil": True}, "touched": []}
        self.assertEqual(ac.features_used(spec), {"tweaks", "plists", "game", "edits", "advanced"})

    def test_auto_thin_is_part_of_the_tweak(self):
        spec = {"files": ["a.deb"], "options": {"thin": True}}
        self.assertEqual(ac.features_used(spec), {"tweaks"})
        spec["touched"] = ["thin"]
        self.assertEqual(ac.features_used(spec), {"tweaks", "basic"})
        self.assertEqual(ac.features_used({"options": {"thin": True}}), {"basic"})

    def test_cyan_needs_everything_it_can_carry(self):
        self.assertEqual(ac.features_used({"cyan": ["o.cyan"]}), set(ac.CYAN_FEATURES))

    def test_used_marker(self):
        self.assertEqual(ac.features_used({"used": ["library", "zzz", 3]}), {"library"})

    def test_audiences(self):
        s = self.staffed()
        cases = {"everyone": (1, 1, 1, 1, 1), "users": (1, 1, 1, 1, 0), "staff": (1, 1, 1, 0, 0),
                 "owners": (1, 0, 0, 0, 0)}
        for aud, row in cases.items():
            s.set_setting(OWNER, ("features", "icon"), aud)
            got = tuple(int(s.feature_ok(u, "icon")) for u in (OWNER, 2, 4, 6, 8))
            self.assertEqual(got, row, aud)
        self.assertFalse(s.feature_ok(6, "nope"))

    def test_missing_features(self):
        s = self.staffed()
        s.set_setting(OWNER, ("features", "tweaks"), "staff")
        s.set_setting(OWNER, ("features", "game"), "owners")
        spec = {"files": ["a.deb"], "options": {"promotion": True, "fakesign": True}}
        self.assertEqual(s.missing_features(6, spec), ["tweaks", "game"])
        self.assertEqual(s.missing_features(2, spec), ["game"])
        self.assertEqual(s.missing_features(OWNER, spec), [])

    def test_cycle(self):
        self.assertEqual([ac.next_audience(a) for a in ac.AUDIENCES], ["users", "staff", "owners", "everyone"])
        self.assertEqual(ac.next_audience("junk"), "everyone")


class DecisionTest(Base):
    def set(self, s, path, value):
        ok, why = s.set_setting(OWNER, path, value)
        self.assertTrue(ok, why)

    def test_mode_none(self):
        s = self.staffed()
        self.assertEqual(s.access(8), ac.CLOSED)
        self.assertEqual(s.access(6), ac.TERMS)
        s.accept_terms(6)
        self.assertEqual(s.access(6), ac.OK)
        self.assertEqual(s.access(4), ac.OK)   # staff never see the terms
        self.assertEqual(s.access(2), ac.OK)

    def test_terms_off(self):
        s = self.staffed()
        self.set(s, ("access", "terms"), False)
        self.assertEqual(s.access(6), ac.OK)

    def test_mode_open(self):
        s = self.staffed()
        self.set(s, ("access", "guests"), "open")
        self.assertEqual(s.access(8), ac.TERMS)
        self.assertEqual(s.access(12345), ac.TERMS)   # never seen before
        s.accept_terms(8)
        self.assertEqual(s.access(8), ac.OK)
        self.assertFalse(s.needs_membership(8))

    def test_mode_members(self):
        s = self.staffed()
        self.set(s, ("access", "guests"), "members")
        self.set(s, ("access", "terms"), False)
        self.assertFalse(s.needs_membership(8))
        self.assertEqual(s.access(8, True), ac.CLOSED)    # no channel configured
        self.assertTrue(s.add_channel(OWNER, -100123, "Chan", "https://t.me/chan")[0])
        self.assertTrue(s.needs_membership(8))
        self.assertFalse(s.needs_membership(4))
        self.assertFalse(s.needs_membership(6))           # users: only with users_need_membership
        self.assertEqual(s.access(8, True), ac.OK)
        self.assertEqual(s.access(8, False), ac.NEED_MEMBER)
        self.assertEqual(s.access(8, None), ac.NEED_MEMBER)   # unknown counts as no
        self.assertEqual(s.access(4, False), ac.OK)

    def test_users_need_membership(self):
        s = self.staffed()
        s.accept_terms(6)
        self.set(s, ("access", "users_need_membership"), True)
        self.assertFalse(s.needs_membership(6))           # no channels: nothing to check
        self.assertEqual(s.access(6), ac.OK)
        s.add_channel(OWNER, -100123, "Chan")
        self.assertTrue(s.needs_membership(6))
        self.assertEqual(s.access(6, False), ac.NEED_MEMBER)
        self.assertEqual(s.access(6, True), ac.OK)

    def test_mode_request(self):
        s = self.staffed()
        self.set(s, ("access", "guests"), "request")
        self.assertEqual(s.access(8), ac.REQUEST)
        self.assertEqual(s.request_access(8), (True, ""))
        self.assertEqual(s.access(8), ac.PENDING)
        self.assertEqual(s.request_access(8), (False, "pending"))
        self.assertEqual([u for u, _ in s.pending_requests()], [8])
        self.assertEqual(s.approve(7, 8), (False, "perm"))
        self.assertEqual(s.approve(4, 8), (True, ""))
        self.assertEqual(s.role_of(8), ac.USER)
        self.assertEqual(s.access(8), ac.TERMS)
        self.assertEqual(s.pending_requests(), [])
        self.assertEqual(s.approve(4, 8), (False, "none"))

    def test_request_deny_and_24h(self):
        s = self.staffed()
        self.set(s, ("access", "guests"), "request")
        s.request_access(8)
        self.assertEqual(s.deny(4, 8), (True, ""))
        self.assertEqual(s.access(8), ac.REQUEST)
        self.assertEqual(s.request_access(8), (False, "too_soon"))
        self.clock.t += ac.REQUEST_EVERY + 1
        self.assertEqual(s.request_access(8), (True, ""))
        self.assertEqual(s.deny(4, 8, ban=True), (True, ""))
        self.assertEqual(s.access(8), ac.BANNED)
        self.assertEqual(s.request_access(8), (False, "banned"))

    def test_request_rules(self):
        s = self.staffed()
        self.assertEqual(s.request_access(8), (False, "mode"))
        self.set(s, ("access", "guests"), "request")
        self.assertEqual(s.request_access(6), (False, "not_guest"))
        self.assertEqual(s.request_access(OWNER), (False, "not_guest"))
        for uid in range(100, 100 + ac.MAX_PENDING):
            self.assertEqual(s.request_access(uid), (True, ""))
        self.assertEqual(s.request_access(8), (False, "full"))

    def test_request_survives_restart(self):
        s = self.staffed()
        self.set(s, ("access", "guests"), "request")
        s.request_access(8)
        self.assertEqual(self.store().access(8), ac.PENDING)

    def test_maintenance(self):
        s = self.staffed()
        s.accept_terms(6)
        self.set(s, ("access", "guests"), "open")
        self.set(s, ("maintenance", "on"), True)
        self.set(s, ("maintenance", "text"), "Upgrading")
        self.assertEqual(s.access(6), ac.MAINTENANCE)
        self.assertEqual(s.access(8), ac.MAINTENANCE)
        self.assertEqual(s.access(4), ac.OK)
        self.assertEqual(s.access(2), ac.OK)
        self.assertEqual(s.access(OWNER), ac.OK)
        s.set_banned(OWNER, 7, True)
        self.assertEqual(s.access(7), ac.BANNED)          # banned wins over maintenance
        self.assertEqual(s.settings["maintenance"]["text"], "Upgrading")

    def test_banned_first(self):
        s = self.staffed()
        self.set(s, ("access", "guests"), "open")
        s.set_banned(OWNER, 8, True)
        self.assertEqual(s.access(8), ac.BANNED)
        self.assertFalse(s.needs_membership(8))

    def test_decisions_are_known(self):
        s = self.staffed()
        for uid in (OWNER, 2, 4, 6, 8, 77):
            self.assertIn(s.access(uid), ac.DECISIONS)


class SettingsChangeTest(Base):
    def test_set_setting_paths_and_audit(self):
        s = self.staffed()
        self.assertEqual(s.set_setting(4, ("access", "guests"), "open"), (False, "perm"))
        self.assertEqual(s.set_setting(2, ("evil",), 1), (False, "bad_path"))
        self.assertEqual(s.set_setting(2, ("limits", "user", "upload_mb"), 10 ** 9), (True, ""))
        self.assertEqual(s.settings["limits"]["user"]["upload_mb"], 1536)
        self.assertEqual(s.set_setting(2, ("access", "guests"), "bogus"), (True, ""))
        self.assertEqual(s.settings["access"]["guests"], "none")
        for path in ac.SETTING_PATHS:
            self.assertTrue(s.set_setting(OWNER, path, None)[0], path)
        self.assertEqual(self.store().settings, s.settings)
        a = s.read_audit(3)
        self.assertEqual(a[0]["act"], "set")
        self.assertEqual(a[0]["by"], OWNER)
        s.set_setting(OWNER, ("limits", "queue"), 10 ** 9)
        self.assertEqual(s.read_audit(1)[0]["detail"], "limits.queue=3")   # the stored value

    def test_texts_not_in_audit(self):
        s = self.staffed()
        s.set_setting(OWNER, ("texts", "welcome_extra"), "secret words here")
        self.assertNotIn("secret", json.dumps(s.read_audit(5)))

    def test_channels(self):
        s = self.staffed()
        self.assertEqual(s.add_channel(4, -1001, "A"), (False, "perm"))
        self.assertEqual(s.add_channel(2, True, "A"), (False, "bad"))
        for i in range(ac.MAX_CHANNELS):
            self.assertTrue(s.add_channel(2, -1001 - i, f"C{i}")[0])
        self.assertEqual(s.add_channel(2, -2000, "X"), (False, "full"))
        self.assertTrue(s.add_channel(2, -1001, "Renamed", "https://t.me/x")[0])   # update in place
        self.assertEqual(s.channels()[0]["title"], "Renamed")
        self.assertEqual(s.remove_channel(2, -9), (False, "none"))
        self.assertTrue(s.remove_channel(2, -1001)[0])
        self.assertEqual(len(self.store().channels()), ac.MAX_CHANNELS - 1)


class LimitsTest(Base):
    def test_tiers(self):
        s = self.staffed()
        self.assertEqual(s.limits(OWNER), ac.Limits(1536 * MB, 0, 0, 20, 0, 3))
        self.assertEqual(s.limits(4), ac.Limits(1536 * MB, 0, 0, 20, 0, 3))
        self.assertEqual(s.limits(6), ac.Limits(1536 * MB, 20, 1, 20, 1, 3))
        self.assertEqual(s.limits(8), ac.Limits(1024 * MB, 5, 1, 10, 1, 3))
        s.set_setting(OWNER, ("limits", "guest", "upload_mb"), 100)
        s.set_setting(OWNER, ("limits", "queue"), 1)
        self.assertEqual(s.limits(8).upload, 100 * MB)
        self.assertEqual(s.limits(8).queue, 1)
        self.assertEqual(s.limits(2).queue, 3)

    def test_daily_count_resets_at_utc_midnight(self):
        s = self.staffed()
        self.clock.t = 1_765_065_600.0 - 10          # 10 s before 00:00 UTC
        self.assertEqual(ac.seconds_to_utc_midnight(self.clock.t), 10)
        self.assertEqual(s.daily_left(6), 20)
        for _ in range(3):
            s.count_job(6)
        self.assertEqual(s.jobs_today(6), 3)
        self.assertEqual(s.daily_left(6), 17)
        self.clock.t += 11                            # the next UTC day
        self.assertEqual(s.jobs_today(6), 0)
        self.assertEqual(s.daily_left(6), 20)
        s.count_job(6)
        self.assertEqual(s.jobs_today(6), 1)
        self.assertEqual(s.entry(6)["total"], 4)
        self.assertEqual(self.store().jobs_today(6), 1)

    def test_daily_zero_and_staff(self):
        s = self.staffed()
        s.set_setting(OWNER, ("limits", "user", "daily_jobs"), 0)
        self.assertIsNone(s.daily_left(6))
        self.assertIsNone(s.daily_left(OWNER))
        s.set_setting(OWNER, ("limits", "guest", "daily_jobs"), 1)
        s.count_job(8)
        self.assertEqual(s.daily_left(8), 0)


class RegistryTest(Base):
    def test_seen_cleans_and_throttles(self):
        s = self.store()
        e = s.seen(5, "Bad‮Name\x00" + "x" * 50, "good_name")
        self.assertNotIn("‮", e["name"])
        self.assertLessEqual(len(e["name"]), ac.NAME_MAX)
        self.assertEqual(e["username"], "good_name")
        self.assertEqual(s.seen(5, "n", "bad name!").get("username"), None)
        path = os.path.join(self.dir, ac.USERS_FILE)
        self.assertTrue(os.path.isfile(path))        # the first save
        mtime_data = read(path)
        self.clock.t += 5
        s.seen(6, "other")
        self.assertEqual(read(path), mtime_data)   # throttled
        self.clock.t += ac.SEEN_SAVE_SEC
        s.seen(6, "other")
        self.assertIn('"6"', read(path))

    def test_flush(self):
        s = self.store()
        s.seen(5, "a")
        self.clock.t += 1
        s.seen(6, "b")
        s.flush()
        self.assertIn(6, self.store().users)

    def test_important_saves_at_once(self):
        s = self.store()
        s.seen(5, "a")
        self.clock.t += 1
        s.seen(6, "b")
        s.accept_terms(6)
        self.assertTrue(self.store().entry(6).get("terms"))

    def test_cap_evicts_oldest_plain_guest(self):
        s = self.store()
        s.users = {}
        for uid in range(1, ac.MAX_USERS + 1):
            s.users[uid] = {"name": "", "first": 0, "last": uid, "day": "", "today": 0, "total": 0}
        s.users[1]["role"] = "user"
        s.users[2]["banned"] = True
        s.users[3]["req"] = 5
        s.seen(999999, "new")
        self.assertEqual(len(s.users), ac.MAX_USERS)
        self.assertNotIn(4, s.users)                  # the oldest without role/ban/request
        for keep in (1, 2, 3, 999999):
            self.assertIn(keep, s.users)

    def test_full_registry_with_long_names_fits_the_cap(self):
        s = self.store()
        s.users = {}
        for uid in range(10 ** 12, 10 ** 12 + ac.MAX_USERS):
            s.users[uid] = ac.clean_entry({"role": "user", "name": "\U0001F600" * 40, "username": "u" * 32,
                                           "first": T0, "last": T0, "day": "2026-12-14", "today": 999,
                                           "total": 99999, "terms": True, "req": T0, "asked": T0,
                                           "blocked": True})
        s.save_users()
        self.assertLess(os.path.getsize(os.path.join(self.dir, ac.USERS_FILE)), ac.USERS_MAX_BYTES)
        s2 = self.store()
        self.assertFalse(s2.degraded)
        self.assertEqual(len(s2.users), ac.MAX_USERS)

    def test_find_user(self):
        s = self.store()
        s.seen(5, "a", "Alice_1")
        self.assertEqual(s.find_user("@alice_1"), 5)
        self.assertEqual(s.find_user("ALICE_1"), 5)
        self.assertEqual(s.find_user(" 77 "), 77)
        self.assertIsNone(s.find_user("@nobody"))
        self.assertIsNone(s.find_user("@bad name"))
        self.assertIsNone(s.find_user(None))

    def test_lists_and_counts(self):
        s = self.staffed()
        s.set_banned(OWNER, 7, True)
        s.set_setting(OWNER, ("access", "guests"), "request")
        s.seen(9, "g9")
        s.request_access(9)
        self.assertEqual([u for u, _ in s.users_by("staff")][:2], sorted([OWNER, OWNER2])[:2])
        self.assertEqual({u for u, _ in s.users_by("staff")}, {OWNER, OWNER2, 2, 3, 4, 5})
        self.assertEqual([u for u, _ in s.users_by("users")], [6])
        self.assertEqual([u for u, _ in s.users_by("banned")], [7])
        self.assertEqual([u for u, _ in s.users_by("requests")], [9])
        self.assertEqual([u for u, _ in s.users_by("guests")], [8])
        c = s.counts()
        self.assertEqual((c["staff"], c["users"], c["banned"], c["requests"], c["guests"]), (6, 1, 1, 1, 1))

    def test_blocked(self):
        s = self.staffed()
        s.mark_blocked(6)
        self.assertTrue(self.store().entry(6).get("blocked"))
        self.assertNotIn(6, s.broadcast_targets("everyone"))
        s.seen(6, "back")
        self.assertNotIn("blocked", self.store().entry(6))
        s.mark_blocked(6)
        s.seen(6, "in a group", keep_blocked=True)      # group activity never clears it
        self.assertTrue(self.store().entry(6).get("blocked"))
        self.assertEqual(s.entry(6).get("name"), "in a group")


class BroadcastTargetsTest(Base):
    def test_audiences(self):
        s = self.staffed()
        s.set_banned(OWNER, 7, True)
        self.assertEqual(set(s.broadcast_targets("staff")), {OWNER, OWNER2, 2, 3, 4, 5})
        self.assertEqual(set(s.broadcast_targets("users")), {OWNER, OWNER2, 2, 3, 4, 5, 6})
        self.assertEqual(set(s.broadcast_targets("everyone")), {OWNER, OWNER2, 2, 3, 4, 5, 6, 8})
        self.clock.t += ac.BROADCAST_STALE + 1
        s.seen(8, "g")
        self.assertEqual(set(s.broadcast_targets("everyone")), {OWNER, OWNER2, 8})
        self.assertEqual(s.broadcast_targets("junk"), sorted([OWNER, OWNER2]))


class KeepUserFilesTest(Base):
    def test_decisions(self):
        s = self.staffed()
        s.set_banned(OWNER, 7, True)
        self.assertTrue(s.keep_user_files(OWNER))
        self.assertTrue(s.keep_user_files(8))          # seen just now
        self.assertTrue(s.keep_user_files(7))          # banned just now
        self.assertTrue(s.keep_user_files(424242))     # unknown: kept (lost or evicted registry)
        self.clock.t += ac.JANITOR_BANNED + 1
        s.seen(7, "still talking")                     # seeing a banned user does not reset the ban clock
        self.assertFalse(s.keep_user_files(7))
        self.clock.t += ac.JANITOR_GONE
        for uid in (OWNER, 2, 4, 6):
            self.assertTrue(s.keep_user_files(uid))
        self.assertFalse(s.keep_user_files(8))
        s.set_setting(OWNER, ("access", "guests"), "open")
        self.assertTrue(s.keep_user_files(8))
        s.set_setting(OWNER, ("access", "guests"), "members")
        self.assertTrue(s.keep_user_files(8))

    def test_degraded_keeps_everything(self):
        self.write(ac.USERS_FILE, "{broken")
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assertTrue(s.keep_user_files(424242))


class AuditTest(Base):
    def test_trim_and_order(self):
        s = self.store()
        for i in range(1250):
            s.audit(OWNER, "act", i, "d" * 300)
        with open(os.path.join(self.dir, ac.AUDIT_FILE), encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertLessEqual(len(lines), 1200)
        self.assertGreaterEqual(len(lines), 1000)
        last = s.read_audit(20)
        self.assertEqual(len(last), 20)
        self.assertEqual(last[0]["target"], 1249)
        self.assertEqual(last[1]["target"], 1248)
        self.assertLessEqual(len(last[0]["detail"]), 120)
        self.assertEqual(self.store()._audit_lines, len(lines))

    def test_garbage_lines_skipped(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, ac.AUDIT_FILE), "w", encoding="utf-8") as f:
            f.write('nope\n[1]\n{"by": "x", "act": "a"}\n{"t": 1, "by": 5, "act": "ok"}\n')
        self.assertEqual([r["act"] for r in self.store().read_audit()], ["ok"])

    def test_role_changes_are_audited(self):
        s = self.staffed()
        acts = [r["act"] for r in s.read_audit(50)]
        self.assertEqual(acts.count("role"), 6)


class StatsTest(Base):
    def test_record_and_summary(self):
        s = self.store()
        s.record_job(6, "done")
        s.record_job(6, "failed", "timeout")
        s.record_job(7, "cancelled")
        s.record_job(7, "failed", "Bad Reason!")      # not a reason code: not counted by reason
        today = s.stats_summary(1)
        self.assertEqual((today["jobs"], today["ok"], today["failed"], today["cancelled"], today["users"]),
                         (4, 1, 2, 1, 2))
        self.assertEqual(today["reasons"], {"timeout": 1})
        self.clock.t += ac.DAY
        s.record_job(6, "done")
        self.assertEqual(s.stats_summary(1)["jobs"], 1)
        self.assertEqual(s.stats_summary(7)["jobs"], 5)
        s2 = self.store()
        self.assertEqual(s2.stats_summary(7)["jobs"], 5)
        self.assertTrue(all("u" not in r for d, r in s2.stats.items() if d != ac.utc_day(self.clock.t)))

    def test_keeps_30_days(self):
        s = self.store()
        for _ in range(40):
            s.record_job(6, "done")
            self.clock.t += ac.DAY
        self.assertEqual(len(s.stats), 30)

    def test_bad_stats_file_starts_over(self):
        self.write(ac.STATS_FILE, "{bad")
        with self.assertLogs("access", "ERROR"):
            s = self.store()
        self.assertEqual(s.stats, {})
        self.assertFalse(s.degraded)                   # stats are not access state

G1 = -1001234567890       # supergroup ids: 14 characters
G2 = -1009876543210
G3 = -4321                # a basic group


class GroupsNormalizeTest(unittest.TestCase):
    def test_defaults_off(self):
        g = ac.defaults(HARD)["groups"]
        self.assertEqual(g, {"enabled": False, "leave_unknown": True, "list": [], "pending": []})
        self.assertEqual(ac.normalize({}, HARD)["groups"], g)
        self.assertEqual(ac.PRIVATE_ONLY, frozenset({"library", "presets", "again", "commands"}))
        self.assertTrue(ac.PRIVATE_ONLY <= set(ac.FEATURE_CODES))

    def test_garbage(self):
        for raw in (None, [], "x", {"enabled": "yes", "leave_unknown": 0, "list": {"id": G1},
                                    "pending": "x"}):
            n = ac.normalize({"groups": raw}, HARD)["groups"]
            self.assertEqual(n, ac.defaults(HARD)["groups"], raw)

    def test_entries_cleaned(self):
        lst = [{"id": G1, "title": "A\u202e" + "t" * 100, "rule": "roles", "deliver": "group",
                "paused": True, "can_read": True, "gone": True, "evil": 1},
               {"id": G1, "title": "dup"},
               {"id": 5, "title": "private id"}, {"id": 0}, {"id": True}, {"id": "x"},
               {"id": -10 ** 16}, "x",
               {"id": G2, "rule": "anyone", "deliver": "chan", "paused": "no", "can_read": 1}]
        n = ac.normalize({"groups": {"enabled": True, "leave_unknown": False, "list": lst}}, HARD)
        g = n["groups"]
        self.assertTrue(g["enabled"])
        self.assertFalse(g["leave_unknown"])
        self.assertEqual([x["id"] for x in g["list"]], [G1, G2])
        a, b = g["list"]
        self.assertNotIn("evil", a)
        self.assertNotIn("\u202e", a["title"])
        self.assertLessEqual(len(a["title"]), ac.GROUP_TITLE_MAX)
        self.assertEqual((a["rule"], a["deliver"], a["paused"], a["can_read"], a["gone"]),
                         ("roles", "group", True, True, True))
        # a bad rule fails closed to "roles"; the rest to their defaults
        self.assertEqual((b["rule"], b["deliver"], b["paused"], b["can_read"], b["gone"]),
                         ("roles", "private", False, None, False))
        self.assertEqual(b["title"], str(G2))
        self.assertEqual(ac.normalize(n, HARD), n)

    def test_caps_and_pending(self):
        lst = [{"id": -100 - i, "rule": "members"} for i in range(ac.MAX_GROUPS + 5)]
        pend = [{"id": -100, "title": "listed"}] + [{"id": -500 - i, "title": f"p{i}"} for i in range(15)]
        pend.append({"id": -500, "title": "dup"})
        g = ac.normalize({"groups": {"list": lst, "pending": pend}}, HARD)["groups"]
        self.assertEqual(len(g["list"]), ac.MAX_GROUPS)
        self.assertEqual(len(g["pending"]), ac.MAX_PENDING_GROUPS)
        self.assertNotIn(-100, [x["id"] for x in g["pending"]])    # already allowed
        self.assertEqual(set(g["pending"][0]), {"id", "title"})

    def test_helpers(self):
        self.assertTrue(ac.is_group_chat(G1))
        self.assertFalse(ac.is_group_chat(42))
        self.assertFalse(ac.is_group_chat(None))
        self.assertFalse(ac.is_group_chat(True))
        self.assertFalse(ac.is_group_chat(0))
        self.assertTrue(ac.valid_group_id(G3))
        self.assertFalse(ac.valid_group_id(-10 ** 16))

    def test_setting_paths(self):
        self.assertIn(("groups", "enabled"), ac.SETTING_PATHS)
        self.assertIn(("groups", "leave_unknown"), ac.SETTING_PATHS)
        self.assertNotIn(("groups", "list"), ac.SETTING_PATHS)


class GroupsBase(Base):
    def grouped(self, rule="members", enabled=True):
        s = self.staffed()
        if enabled:
            self.assertTrue(s.set_setting(OWNER, ("groups", "enabled"), True)[0])
        self.assertEqual(s.allow_group(OWNER, G1, "Group one", rule=rule), (True, ""))
        return s


class GroupAccessTest(GroupsBase):
    def test_defaults_everything_off(self):
        s = self.staffed()
        self.assertFalse(s.groups_enabled())
        for uid in (OWNER, 2, 4, 6, 8, 99):
            self.assertEqual(s.group_access(uid, G1), ac.GROUP_OFF)
        self.assertIsNone(s.group(G1))
        self.assertEqual(s.groups(), [])

    def test_allowed_but_disabled(self):
        s = self.grouped(enabled=False)
        for uid in (OWNER, 2, 6, 8):
            self.assertEqual(s.group_access(uid, G1), ac.GROUP_OFF)

    def test_enabled_unknown_group(self):
        s = self.grouped()
        for uid in (OWNER, 2, 6, 8):
            self.assertEqual(s.group_access(uid, G2), ac.GROUP_OFF)
            self.assertEqual(s.group_access(uid, uid), ac.GROUP_OFF)   # a private chat id

    def test_rule_members(self):
        s = self.grouped("members")
        self.assertEqual(s.group_access(OWNER, G1), ac.OK)
        self.assertEqual(s.group_access(2, G1), ac.OK)
        self.assertEqual(s.group_access(4, G1), ac.OK)
        self.assertEqual(s.group_access(6, G1), ac.TERMS)     # terms on by default for non-staff
        self.assertEqual(s.group_access(8, G1), ac.TERMS)
        self.assertEqual(s.group_access(99, G1), ac.TERMS)    # never seen: a guest
        s.accept_terms(8)
        s.accept_terms(6)
        self.assertEqual(s.group_access(8, G1), ac.OK)
        self.assertEqual(s.group_access(6, G1), ac.OK)
        s.set_setting(OWNER, ("access", "terms"), False)
        self.assertEqual(s.group_access(99, G1), ac.OK)
        # the private access mode is not the group's gate
        self.assertEqual(s.access(99), ac.CLOSED)

    def test_rule_members_needs_no_channel(self):
        s = self.grouped("members")
        s.set_setting(OWNER, ("access", "guests"), "members")
        s.set_setting(OWNER, ("access", "users_need_membership"), True)
        s.add_channel(OWNER, -1005, "C")
        s.accept_terms(8)
        s.accept_terms(6)
        self.assertEqual(s.access(8), ac.NEED_MEMBER)
        self.assertEqual(s.group_access(8, G1), ac.OK)
        self.assertEqual(s.group_access(6, G1), ac.OK)

    def test_rule_roles(self):
        s = self.grouped("roles")
        s.accept_terms(8)
        s.accept_terms(6)
        self.assertEqual(s.group_access(8, G1), ac.ROLES_ONLY)
        self.assertEqual(s.group_access(99, G1), ac.ROLES_ONLY)
        self.assertEqual(s.group_access(6, G1), ac.OK)
        self.assertEqual(s.group_access(4, G1), ac.OK)
        self.assertEqual(s.group_access(OWNER, G1), ac.OK)
        self.assertEqual(s.group_access(7, G1), ac.TERMS)

    def test_banned(self):
        s = self.grouped("members")
        s.accept_terms(8)
        self.assertTrue(s.set_banned(OWNER, 8, True)[0])
        self.assertTrue(s.set_banned(OWNER, 6, True)[0])
        self.assertEqual(s.group_access(8, G1), ac.BANNED)
        self.assertEqual(s.group_access(6, G1), ac.BANNED)
        self.assertEqual(s.group_access(8, G2), ac.GROUP_OFF)   # unknown group: off first

    def test_paused(self):
        s = self.grouped("members")
        self.assertEqual(s.set_group(OWNER, G1, "paused", True), (True, ""))
        for uid in (OWNER, 2, 6, 8):
            self.assertEqual(s.group_access(uid, G1), ac.GROUP_OFF)
        self.assertEqual(s.set_group(OWNER, G1, "paused", False), (True, ""))
        self.assertEqual(s.group_access(OWNER, G1), ac.OK)

    def test_maintenance(self):
        s = self.grouped("members")
        s.accept_terms(8)
        s.accept_terms(6)
        s.set_setting(OWNER, ("maintenance", "on"), True)
        self.assertEqual(s.group_access(8, G1), ac.MAINTENANCE)
        self.assertEqual(s.group_access(6, G1), ac.MAINTENANCE)
        self.assertEqual(s.group_access(4, G1), ac.OK)
        self.assertEqual(s.group_access(OWNER, G1), ac.OK)
        s.set_group(OWNER, G1, "rule", "roles")
        self.assertEqual(s.group_access(8, G1), ac.ROLES_ONLY)   # the rule before maintenance
        self.assertEqual(s.group_access(6, G1), ac.MAINTENANCE)

    def test_gone_is_informational(self):
        s = self.grouped("members")
        self.assertTrue(s.set_group_gone(G1, True))
        self.assertFalse(s.set_group_gone(G1, True))        # no change
        self.assertTrue(s.group(G1)["gone"])
        self.assertEqual(s.group_access(OWNER, G1), ac.OK)
        self.assertTrue(s.allow_group(OWNER, G1)[0])        # re-allowing clears it
        self.assertFalse(s.group(G1)["gone"])
        self.assertEqual(s.group(G1)["title"], "Group one")   # an empty title keeps the old one

    def test_degraded_owners_only(self):
        self.write(ac.SETTINGS_FILE, {"v": 1, "groups": {"enabled": True, "list": [
            {"id": G1, "rule": "members"}]}})
        self.write(ac.USERS_FILE, "{broken")
        s = self.store()
        self.assertTrue(s.degraded)
        self.assertEqual(s.group_access(OWNER, G1), ac.OK)
        self.assertEqual(s.group_access(8, G1), ac.GROUP_OFF)
        self.assertEqual(s.allow_group(OWNER, G2, "x"), (False, "degraded"))
        self.assertFalse(s.migrate_group(G1, G2))
        self.assertFalse(s.set_group_can_read(G1, True))

    def test_bad_settings_file_means_off(self):
        self.write(ac.SETTINGS_FILE, "{broken")
        s = self.store()
        self.assertEqual(s.group_access(OWNER, G1), ac.GROUP_OFF)

    def test_decisions_listed(self):
        s = self.grouped("roles")
        for uid in (OWNER, 2, 6, 8, 99):
            for chat in (G1, G2):
                self.assertIn(s.group_access(uid, chat), ac.GROUP_DECISIONS)


class GroupRegistryTest(GroupsBase):
    def test_perm(self):
        s = self.staffed()
        for uid in (4, 6, 8, 99):
            self.assertEqual(s.allow_group(uid, G1, "x"), (False, "perm"))
            self.assertEqual(s.add_pending_group(uid, G1, "x"), (False, "perm"))
        self.assertTrue(s.allow_group(2, G1, "x")[0])       # admin may
        for uid in (4, 6, 8):
            self.assertEqual(s.remove_group(uid, G1), (False, "perm"))
            self.assertEqual(s.set_group(uid, G1, "rule", "roles"), (False, "perm"))
            self.assertEqual(s.remove_pending_group(uid, G1), (False, "perm"))
        self.assertEqual(s.set_setting(4, ("groups", "enabled"), True), (False, "perm"))

    def test_allow_and_defaults(self):
        s = self.staffed()
        self.assertEqual(s.allow_group(OWNER, 5, "x"), (False, "bad"))       # a user id
        self.assertEqual(s.allow_group(OWNER, True, "x"), (False, "bad"))
        self.assertEqual(s.allow_group(OWNER, G1, "x", rule="any"), (False, "bad"))
        self.assertEqual(s.allow_group(OWNER, G1, "x", deliver="chan"), (False, "bad"))
        self.assertEqual(s.allow_group(OWNER, G1, "T\u202eitle"), (True, ""))
        g = s.group(G1)
        self.assertEqual(g, {"id": G1, "title": "Title", "rule": ac.GROUP_RULE_DEFAULT,
                             "deliver": "private", "paused": False, "can_read": None, "gone": False})
        g["rule"] = "evil"                                   # a copy
        self.assertEqual(s.group(G1)["rule"], ac.GROUP_RULE_DEFAULT)
        self.assertEqual(self.store().group(G1)["title"], "Title")   # saved
        self.assertTrue(s.allow_group(OWNER, G1, "New")[0])          # title update in place
        self.assertEqual(len(s.groups()), 1)
        self.assertEqual(s.group(G1)["title"], "New")

    def test_full(self):
        s = self.staffed()
        for i in range(ac.MAX_GROUPS):
            self.assertTrue(s.allow_group(OWNER, -100 - i, f"g{i}")[0])
        self.assertEqual(s.allow_group(OWNER, -999, "x"), (False, "full"))
        self.assertTrue(s.allow_group(OWNER, -100, "renamed")[0])   # an existing one still updates

    def test_remove(self):
        s = self.grouped()
        self.assertEqual(s.remove_group(OWNER, G2), (False, "none"))
        self.assertEqual(s.remove_group(2, G1), (True, ""))
        self.assertIsNone(s.group(G1))
        self.assertEqual(s.group_access(OWNER, G1), ac.GROUP_OFF)
        self.assertIsNone(self.store().group(G1))

    def test_set_group(self):
        s = self.grouped()
        self.assertEqual(s.set_group(OWNER, G2, "rule", "roles"), (False, "none"))
        self.assertEqual(s.set_group(OWNER, G1, "id", G2), (False, "bad_key"))
        self.assertEqual(s.set_group(OWNER, G1, "can_read", True), (False, "bad_key"))
        self.assertEqual(s.set_group(OWNER, G1, "rule", "anyone"), (False, "bad_value"))
        self.assertEqual(s.set_group(OWNER, G1, "deliver", ["group"]), (False, "bad_value"))
        self.assertEqual(s.set_group(OWNER, G1, "paused", 1), (False, "bad_value"))
        self.assertEqual(s.set_group(OWNER, G1, "title", None), (False, "bad_value"))
        self.assertEqual(s.set_group(2, G1, "rule", "roles"), (True, ""))
        self.assertEqual(s.set_group(2, G1, "deliver", "group"), (True, ""))
        self.assertEqual(s.set_group(2, G1, "title", "Renamed \x00 here"), (True, ""))
        g = self.store().group(G1)
        self.assertEqual((g["rule"], g["deliver"], g["title"]), ("roles", "group", "Renamed here"))
        self.assertEqual(s.set_group(2, G1, "title", ""), (True, ""))
        self.assertEqual(s.group(G1)["title"], str(G1))

    def test_pending(self):
        s = self.staffed()
        self.assertEqual(s.add_pending_group(OWNER, 5, "x"), (False, "bad"))
        self.assertEqual(s.add_pending_group(2, G1, "One"), (True, ""))
        self.assertTrue(s.is_pending_group(G1))
        self.assertEqual(s.pending_groups(), [{"id": G1, "title": "One"}])
        self.assertEqual(self.store().pending_groups(), [{"id": G1, "title": "One"}])
        self.assertEqual(s.group_access(OWNER, G1), ac.GROUP_OFF)   # pending is not allowed
        self.assertTrue(s.add_pending_group(OWNER, G1, "One again")[0])   # no duplicate
        self.assertEqual(len(s.pending_groups()), 1)
        self.assertEqual(s.remove_pending_group(OWNER, G2), (False, "none"))
        self.assertEqual(s.remove_pending_group(OWNER, G1), (True, ""))
        self.assertEqual(s.pending_groups(), [])
        # allowing drops it from pending; an allowed group is never pending
        s.add_pending_group(OWNER, G2, "Two")
        self.assertTrue(s.allow_group(OWNER, G2, "Two")[0])
        self.assertFalse(s.is_pending_group(G2))
        self.assertEqual(s.add_pending_group(OWNER, G2, "Two"), (False, "allowed"))

    def test_pending_cap_drops_oldest(self):
        s = self.staffed()
        for i in range(ac.MAX_PENDING_GROUPS + 3):
            self.assertTrue(s.add_pending_group(OWNER, -200 - i, f"p{i}")[0])
        ids = [x["id"] for x in s.pending_groups()]
        self.assertEqual(len(ids), ac.MAX_PENDING_GROUPS)
        self.assertNotIn(-200, ids)
        self.assertEqual(ids[-1], -200 - ac.MAX_PENDING_GROUPS - 2)

    def test_migrate(self):
        s = self.grouped("roles")
        s.set_group(OWNER, G1, "deliver", "group")
        self.assertFalse(s.migrate_group(G2, G3))          # unknown
        self.assertFalse(s.migrate_group(G1, G1))
        self.assertFalse(s.migrate_group(G1, 5))
        self.assertTrue(s.migrate_group(G1, G2))
        self.assertIsNone(s.group(G1))
        g = s.group(G2)
        self.assertEqual((g["rule"], g["deliver"], g["title"]), ("roles", "group", "Group one"))
        self.assertEqual(self.store().group(G2)["rule"], "roles")
        self.assertEqual(s.group_access(OWNER, G2), ac.OK)
        a = s.read_audit(1)[0]
        self.assertEqual((a["by"], a["act"]), (0, "group_migrate"))

    def test_migrate_onto_existing_and_pending(self):
        s = self.grouped("roles")
        s.allow_group(OWNER, G2, "Other", rule="members")
        self.assertTrue(s.migrate_group(G1, G2))
        self.assertEqual(len(s.groups()), 1)
        self.assertEqual(s.group(G2)["rule"], "roles")     # the migrating group's settings win
        s.add_pending_group(OWNER, G3, "P")
        self.assertTrue(s.migrate_group(G3, -1005555555555))
        self.assertEqual([x["id"] for x in s.pending_groups()], [-1005555555555])
        s.add_pending_group(OWNER, G3, "P2")
        self.assertTrue(s.migrate_group(G3, G2))           # pending onto allowed: just allowed
        self.assertFalse(s.is_pending_group(G2))
        self.assertIsNotNone(s.group(G2))

    def test_can_read(self):
        s = self.grouped()
        self.assertFalse(s.set_group_can_read(G2, True))   # not allowed
        self.assertFalse(s.set_group_can_read(G1, 1))
        self.assertFalse(s.set_group_can_read(G1, None))   # unchanged (None already)
        self.assertTrue(s.set_group_can_read(G1, True))
        self.assertFalse(s.set_group_can_read(G1, True))
        self.assertTrue(s.set_group_can_read(G1, False))
        self.assertIs(self.store().group(G1)["can_read"], False)
        self.assertTrue(s.set_group_can_read(G1, None))
        self.assertIsNone(s.group(G1)["can_read"])

    def test_audit_has_no_titles(self):
        s = self.staffed()
        s.allow_group(OWNER, G1, "Secret title")
        s.set_group(OWNER, G1, "title", "Another secret")
        s.add_pending_group(OWNER, G2, "Hidden name")
        s.migrate_group(G1, G3)
        s.set_group_can_read(G3, True)
        s.set_group_gone(G3, True)
        s.remove_group(OWNER, G3)
        recs = s.read_audit(20)
        text = json.dumps(recs)
        for word in ("Secret", "secret", "Hidden"):
            self.assertNotIn(word, text)
        acts = [r["act"] for r in recs]
        for act in ("group_allow", "group_set", "group_pending", "group_migrate", "group_state",
                    "group_remove"):
            self.assertIn(act, acts)
        self.assertIn(str(G1), text)

    def test_io_error_keeps_memory(self):
        s = self.grouped()
        orig = ac.write_json_atomic

        def boom(*a, **k):
            raise OSError("disk")
        ac.write_json_atomic = boom
        try:
            self.assertEqual(s.allow_group(OWNER, G2, "x"), (False, "io"))
            self.assertFalse(s.migrate_group(G1, G2))
        finally:
            ac.write_json_atomic = orig
        self.assertIsNone(s.group(G2))
        self.assertIsNotNone(s.group(G1))


class GroupFeaturesTest(GroupsBase):
    def test_private_only_never_in_groups(self):
        s = self.grouped()
        for uid in (OWNER, 2, 4, 6, 8):
            allowed = s.allowed_features(uid, G1)
            self.assertFalse(allowed & ac.PRIVATE_ONLY, uid)
            self.assertEqual(allowed, s.allowed_features(uid) - ac.PRIVATE_ONLY)
            for code in ac.PRIVATE_ONLY:
                self.assertFalse(s.feature_ok(uid, code, G1))
        self.assertEqual(s.allowed_features(OWNER), frozenset(ac.FEATURE_CODES))
        self.assertEqual(s.allowed_features(OWNER, OWNER), frozenset(ac.FEATURE_CODES))  # private

    def test_audience_still_applies(self):
        s = self.grouped()
        s.set_setting(OWNER, ("features", "icon"), "users")
        self.assertFalse(s.feature_ok(8, "icon", G1))
        self.assertTrue(s.feature_ok(6, "icon", G1))
        self.assertFalse(s.feature_ok(8, "nope", G1))
        self.assertTrue(s.feature_ok(OWNER, "nope"))          # as before: owners pass first

    def test_missing_features(self):
        s = self.grouped()
        spec = {"files": [{"n": 1}], "used": ["library", "again"]}
        self.assertEqual(s.missing_features(OWNER, spec), [])
        self.assertEqual(s.missing_features(OWNER, spec, G1), ["library", "again"])

    def test_limits_in_groups(self):
        s = self.grouped()
        for uid in (OWNER, 4, 6, 8, 99):
            self.assertEqual(s.limits(uid, G1), s.limits(uid))
        self.assertEqual(s.limits(99, G1), ac.Limits(1024 * MB, 5, 1, 10, 1, 3))   # guest tier
        self.assertEqual(s.limits(6, G1).daily, 20)


class CleanTextTest(unittest.TestCase):
    def test_clean(self):
        self.assertEqual(ac.clean_text(" a\tb\r\nc ", 10), "a b c")
        self.assertEqual(ac.clean_text("x‎⁦y", 10), "xy")
        self.assertEqual(ac.clean_text(None, 10), "")
        self.assertEqual(ac.clean_text("abcdef", 3), "abc")
        self.assertEqual(ac.clean_text("a\n\n\n\nb", 10, multiline=True), "a\n\nb")
        self.assertEqual(ac.clean_text("a\nb", 10), "a b")


if __name__ == "__main__":
    unittest.main()
