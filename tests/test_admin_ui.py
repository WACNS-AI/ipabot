"""Tests for bot/admin_ui.py: the adm:/acc: callback grammar, every panel view for every staff role,
Telegram limits with 5000 users and hostile names, and the access-gate messages.
Needs aiogram (skipped without it)."""

from __future__ import annotations

import importlib.util
import random
import unittest

HAVE_AIOGRAM = importlib.util.find_spec("aiogram") is not None

if HAVE_AIOGRAM:
    from bot import access
    from bot import admin_ui as A  # imported unguarded: a broken module must fail, not skip
    from bot import ui
    from tests.test_ui import BIDI, EVIL, check_html

OWNER = 9999999999999          # 13 digits: the largest user ids in use
ADMIN = 9999999999998
MANAGER = 9999999999997
USER = 9999999999996
GUEST = 9999999999995
BIG = 9999999999999999         # 16 digits: the grammar's ceiling
CHANNEL = -1009999999999999    # channel ids are negative, 16 digits after the sign
GROUP = -1009999999999998      # supergroup ids look the same
NOW = 1_800_000_000.0
FAKE_FILE_ID = "BQACAgFAKEfileIDdoNotShow"


def perms_of(role):
    return frozenset(p for p, roles in access.PERMS.items() if role in roles)


def registry(n=5000, hostile=EVIL if HAVE_AIOGRAM else ""):
    """n users with long hostile names: every role, bans, requests; int and str keys mixed."""
    users = {}
    for i in range(n):
        uid = 1000000000000 + i * 7919
        ent = {"name": (hostile * 20)[:60] + str(i), "username": "u" * 31 + "x", "first": NOW - 9 * 86400,
               "last": NOW - i * 60, "day": "2027-01-15", "today": i % 7, "total": i, "file_id": FAKE_FILE_ID}
        if i % 11 == 0:
            ent["role"] = "user"
        elif i % 97 == 0:
            ent["role"] = "manager"
        elif i % 101 == 0:
            ent["role"] = "admin"
        if i % 13 == 0:
            ent["banned"] = True
        if i % 17 == 0 and "role" not in ent:
            ent["req"] = NOW - i
        users[uid if i % 2 else str(uid)] = ent
    users[ADMIN] = {"name": hostile + "admin", "role": "admin", "last": NOW}
    users[MANAGER] = {"name": hostile + "manager", "role": "manager", "last": NOW}
    users[USER] = {"name": hostile + "user", "role": "user", "last": NOW, "today": 3, "day": "2027-01-15",
                   "terms": True}
    users[GUEST] = {"name": hostile + "guest", "last": NOW, "req": NOW - 60, "blocked": True}
    users[OWNER] = {"name": hostile + "owner", "role": "admin", "banned": True}   # role/ban ignored
    users["junk"] = {"name": "x"}
    users["123"] = "not a dict"
    return users


def settings(hostile=""):
    hard = access.Hard(upload_mb=1536, max_files=20, max_queue=3)
    raw = access.defaults(hard)
    raw["access"]["guests"] = "members"
    raw["access"]["users_need_membership"] = True
    raw["channels"] = [{"id": CHANNEL + i, "title": (hostile or "T") * 64, "link": "https://t.me/+abcDEF_12"}
                       for i in range(4)] + [{"id": -1001, "title": hostile + "c", "link": ""}]
    raw["features"]["tweaks"] = "owners"
    raw["features"]["icon"] = "staff"
    raw["maintenance"] = {"on": True, "text": (hostile or "m") * 300}
    raw["texts"] = {"welcome_extra": (hostile or "w") * 500}
    raw["groups"] = {"enabled": True, "leave_unknown": False,
                     "list": [{"id": GROUP - i, "title": (hostile or "G") * 64, "rule": ("members", "roles")[i % 2],
                               "deliver": ("private", "group")[i % 2], "paused": i % 3 == 0,
                               "can_read": (True, False, None)[i % 3], "gone": i % 4 == 0}
                              for i in range(access.MAX_GROUPS)],
                     "pending": [{"id": GROUP - 100 - i, "title": (hostile or "P") * 64}
                                 for i in range(access.MAX_PENDING_GROUPS)]}
    return access.normalize(raw, hard)


def ctx_for(role, actor, hostile="", **kw):
    jobs = [{"tag": f"{i:06x}", "state": ("staging", "queued", "running", "uploading")[i % 4],
             "uid": (USER, ADMIN, GUEST, OWNER)[i % 4], "size": 10 ** 9, "age": 99 * i, "staff": i % 4 in (1, 3)}
            for i in range(20)] + [{"tag": "ZZZ"}, "junk"]
    audit = [{"t": NOW - i, "by": (OWNER, ADMIN, BIG)[i % 3], "act": ("role", "set", "<b>x", "ban")[i % 4],
              "target": USER, "detail": (hostile or "d") * 300} for i in range(40)] + ["junk", {"by": "x"}]
    stats = {"2027-01-15": {"jobs": 9, "ok": 5, "failed": 3, "cancelled": 1, "users": 4,
                            "reasons": {"timeout": 2, hostile or "oom": 1, "x" * 99: 5}}}
    base = dict(actor=actor, role=role, perms=perms_of(role), settings=settings(hostile),
                hard=access.Hard(upload_mb=1536, max_files=20, max_queue=3), owners=frozenset({OWNER}),
                users=registry(hostile=hostile), now=NOW, disk_free_gb=12.345,
                warnings=["settings.json", "users_bad", "state_write", hostile + "weird"],
                channel_status={CHANNEL: "ok", CHANNEL + 1: "not_admin", CHANNEL + 2: "error"},
                jobs=jobs, queue_now=3, stats=stats, audit=audit,
                broadcast={"text": (hostile or "b") * 2000, "audience": "u", "counts": {"e": 5000, "u": 400, "s": 9}},
                notice=(hostile or "n") * 400)
    base.update(kw)
    return A.AdminCtx(**base)


ROLES = (("owner", OWNER), ("admin", ADMIN), ("manager", MANAGER))


def all_views(ctx):
    out = []
    for v in ("home", "card") + tuple(A.SECTIONS):
        out.append((v, *A.render(v, ctx)))
    for tab in A.TABS:
        for page in (0, 1, 3, 10 ** 6):
            ctx.tab, ctx.page = tab, page
            out.append((f"us:{tab}:{page}", *A.render("us", ctx)))
            out.append((f"rq:{page}", *A.render("rq", ctx)))
    for target in (OWNER, ADMIN, MANAGER, USER, GUEST, BIG, 1000000000000, None, ctx.actor):
        ctx.target = target
        out.append((f"card:{target}", *A.render("card", ctx)))
    for b in ({}, {"running": True, "sent": 10, "failed": 1, "blocked": 2, "total": 99},
              {"done": True, "stopped": True, "total": 0}, {"text": "  "}, {"text": EVIL * 2000}):
        ctx.broadcast = b
        out.append(("bc", *A.render("bc", ctx)))
    out.append(("bq", *A.broadcast_confirm(ctx)))
    for code in A.PROMPTS + ("nope",):
        for err in (None, EVIL * 100):
            out.append((f"prompt:{code}", *A.prompt(code, ctx, err)))
    for tag in ("000001", "abcdef"):
        out.append((f"jc:{tag}", *A.job_cancel_confirm(ctx, tag)))
    for gid in (GROUP, GROUP - 1, GROUP - 2, GROUP - 100, -5, None, 5):
        ctx.group = gid
        out.append((f"gcard:{gid}", *A.render("gcard", ctx)))
        out.append((f"gx:{gid}", *A.group_remove_confirm(ctx, gid)))
    for title in ("", EVIL * 30, "&" * 64):
        out.append(("group_added", *A.group_added(GROUP, title)))
        for outcome in ("allowed", "ignored", "gone"):
            out.append(("group_added_done", A.group_added_done(GROUP, title, outcome), None))
    for d in access.GROUP_DECISIONS + ("junk",):
        out.append((f"group_denial:{d}", *A.group_denial(d, ctx.settings, uid=USER, name=EVIL * 20)))
    return out


def buttons(kb):
    return [] if kb is None else [b for row in kb.inline_keyboard for b in row]


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Grammar(unittest.TestCase):
    def test_every_verb_round_trips_at_max_size(self):
        big = {A._UID: str(BIG), A._CHAT: str(CHANNEL), A._GID: str(CHANNEL), A._NUM: "9999999", A._TAG: "abcdef",
               A._FEATURE: "advanced"}
        for verb, args in A.VERBS.items():
            vals = []
            for a in args:
                if a in big:
                    vals.append(big[a])
                else:
                    vals.append(max(a.split("|"), key=len).replace("\\", ""))
            data = A.cb(verb, *vals)
            self.assertLessEqual(len(data.encode()), 64, data)
            self.assertEqual(A.parse(data), (verb, vals), data)
            self.assertIsNone(ui.parse_cb(data), data)

    def test_parse_rejects(self):
        for data in (None, 5, "", "adm", "adm:", "adm:zz", "adm:h:1", "adm:v", "adm:v:nope",
                     "adm:uc:0", "adm:uc:01", f"adm:uc:{BIG}0", "adm:uc:-5", "adm:ur:5:q", "adm:ur:5",
                     "adm:ub:5:2", "adm:fc:nofeature:e", "adm:fc:tweaks:z", "adm:lm:uup:-1", "adm:lm:zz:5",
                     "adm:jk:ABCDEF", "adm:jk:abcde", "adm:cx:0", "adm:cx:--5", "ADM:h", "adm:h ", "adm::h",
                     "xyz:h", "acc:rq", "adm:ul:s", "adm:ul:s:1:2", "adm:" + "h" * 70, "adm:uc:5\n",
                     "adm:gm:none", "adm:v:acc:x"):
            self.assertIsNone(A.parse(data), repr(data))
        with self.assertRaises(ValueError):
            A.cb("uc", 0)
        with self.assertRaises(ValueError):
            A.cb("nope")

    def test_fuzz_never_raises(self):
        rnd = random.Random(8)
        alphabet = "adm:acc0123456789-abcdefxyz!:" + EVIL
        for _ in range(20000):
            s = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 70)))
            for data in (s, "adm:" + s, "acc:" + s):
                r = A.parse(data)
                if r is not None:
                    self.assertEqual(A.cb(r[0], *r[1]), data)
                A.parse_gate(data)

    def test_gate(self):
        for v in A.GATE_VERBS:
            d = A.gate_cb(v)
            self.assertEqual(A.parse_gate(d), v)
            self.assertIsNone(A.parse(d))
            self.assertIsNone(ui.parse_cb(d))
        for d in ("acc:", "acc:xx", "acc:rq:1", "adm:rq", None, "acc:ok "):
            self.assertIsNone(A.parse_gate(d))
        with self.assertRaises(ValueError):
            A.gate_cb("xx")

    def test_perm_for(self):
        self.assertEqual(A.perm_for("ur", ["5", "a"]), "admins")
        self.assertEqual(A.perm_for("ur", ["5", "m"]), "managers")
        self.assertEqual(A.perm_for("ur", ["5", "u"]), "users")
        self.assertEqual(A.perm_for("v", ["acc"]), "settings")
        self.assertEqual(A.perm_for("v", ["st"]), "stats")
        self.assertEqual(A.perm_for("v", ["au"]), "audit")
        self.assertEqual(A.perm_for("wc", []), "admins")
        self.assertIsNone(A.perm_for("h", []))
        for verb in A.VERBS:
            self.assertIn(verb, A.VERB_PERMS)
            p = A.perm_for(verb, ["acc", "a"])
            self.assertTrue(p is None or p in access.PERMS, verb)
        for code, (_label, perm) in A.SECTIONS.items():
            self.assertIn(perm, access.PERMS)

    def test_codes_match_access(self):
        self.assertEqual(set(A.GUEST_CODES.values()), set(access.GUEST_MODES))
        self.assertEqual(set(A.AUD_CODES.values()), set(access.AUDIENCES))
        self.assertEqual({v for v in A.ROLE_CODES.values() if v}, set(access.STORED_ROLES))
        self.assertEqual({f for t, f in A.LIMIT_KEYS.values() if f}, set(access.LIMIT_KEYS))
        for key in A.LIMIT_KEYS:
            tier, fld = A.LIMIT_KEYS[key]
            path = ("limits", "queue") if tier == "queue" else ("limits", tier, fld)
            self.assertIn(path, access.SETTING_PATHS)


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Views(unittest.TestCase):
    def check_view(self, label, text, kb):
        self.assertLessEqual(ui.ulen(text), A.MAX_TEXT, label)
        check_html(self, text, label)
        self.assertNotIn(FAKE_FILE_ID, text, label)
        for b in buttons(kb):
            self.assertNotIn(FAKE_FILE_ID, b.text)
            for ch in BIDI:
                self.assertNotIn(ch, b.text, label)
            if b.url is not None:
                self.assertRegex(b.url, r"^https://t\.me/")
                continue
            d = b.callback_data
            self.assertLessEqual(len(d.encode()), 64, (label, d))
            self.assertTrue(A.parse(d) is not None or A.parse_gate(d) is not None, (label, d))

    def test_every_view_every_role_hostile(self):
        for hostile in ("", EVIL, "&" * 3):
            for role, actor in ROLES:
                ctx = ctx_for(role, actor, hostile)
                for label, text, kb in all_views(ctx):
                    self.check_view(f"{role}:{label}", text, kb)

    def test_empty_ctx(self):
        ctx = A.AdminCtx()
        for label, text, kb in all_views(ctx):
            self.check_view(label, text, kb)
        junk = A.AdminCtx(role="admin", perms=perms_of("admin"), settings={"access": 5, "channels": "x",
                          "features": [], "limits": {"user": 7}}, users={"1": 5, 2: None}, jobs="x",
                          audit=None, stats={"days": 5}, broadcast=[], warnings="x", channel_status=None,
                          tab="zz", page=-3)
        for label, text, kb in all_views(junk):
            self.check_view("junk:" + label, text, kb)

    def test_sections_by_role(self):
        for role, actor in ROLES:
            ctx = ctx_for(role, actor)
            text, kb = A.render("home", ctx)
            got = {A.parse(b.callback_data)[1][0] for b in buttons(kb) if A.parse(b.callback_data)[0] == "v"}
            want = {c for c, (_l, p) in A.SECTIONS.items() if p in ctx.perms}
            self.assertEqual(got, want, role)
        mgr = ctx_for("manager", MANAGER)
        self.assertEqual({c for c in A.SECTIONS if A.section_ok(c, mgr.perms)}, {"us", "rq", "st"})
        for code in ("acc", "ch", "ft", "lm", "mt", "bc", "au", "tx"):
            self.assertEqual(A.render(code, mgr)[0], A.render("home", mgr)[0], code)

    def test_home_warnings(self):
        ctx = ctx_for("owner", OWNER)
        text, kb = A.render("home", ctx)
        self.assertIn("settings.json.bad", text)
        self.assertIn("users.json.bad", text)
        self.assertIn("not an admin", text)
        self.assertIn("adm:wc", [b.callback_data for b in buttons(kb)])
        text, kb = A.render("home", ctx_for("admin", ADMIN))
        self.assertNotIn("adm:wc", [b.callback_data for b in buttons(kb)])
        clean = ctx_for("owner", OWNER, warnings=[], channel_status={})
        clean.settings["channels"] = []
        text, kb = A.render("home", clean)
        self.assertIn("no channel is set", text)
        self.assertNotIn("adm:wc", [b.callback_data for b in buttons(kb)])

    def test_card_hierarchy(self):
        def verbs(role, actor, target):
            ctx = ctx_for(role, actor, target=target)
            return {(A.parse(b.callback_data)[0], tuple(A.parse(b.callback_data)[1][1:]))
                    for b in buttons(A.render("card", ctx)[1])
                    if A.parse(b.callback_data) and A.parse(b.callback_data)[0] in ("ur", "ub", "uz", "ra", "rd")}

        for role, actor in ROLES:
            self.assertEqual(verbs(role, actor, OWNER), set(), role)      # nobody acts on owners
            self.assertEqual(verbs(role, actor, actor), set(), role)      # nor on themselves
        self.assertEqual(verbs("manager", MANAGER, ADMIN), set())
        m_user = verbs("manager", MANAGER, USER)
        self.assertIn(("ur", ("n",)), m_user)
        self.assertIn(("ub", ("1",)), m_user)
        self.assertIn(("uz", ()), m_user)
        self.assertNotIn(("ur", ("m",)), m_user)
        self.assertNotIn(("ur", ("a",)), m_user)
        a_mgr = verbs("admin", ADMIN, MANAGER)
        self.assertIn(("ur", ("n",)), a_mgr)
        self.assertIn(("ur", ("u",)), a_mgr)
        self.assertNotIn(("ur", ("a",)), a_mgr)
        o_admin = verbs("owner", OWNER, ADMIN)
        self.assertIn(("ur", ("m",)), o_admin)
        self.assertIn(("ub", ("1",)), o_admin)
        self.assertNotIn(("ur", ("a",)), o_admin)       # already an admin
        g = verbs("manager", MANAGER, GUEST)
        self.assertIn(("ra", ()), g)
        self.assertIn(("ur", ("u",)), g)
        # an admin can't act on another admin
        other = ctx_for("admin", ADMIN)
        other.users[ADMIN + 1] = {"name": "x", "role": "admin"}
        other.target = ADMIN + 1
        self.assertFalse([b for b in buttons(A.render("card", other)[1]) if A.parse(b.callback_data)[0] in ("ur", "ub")])

    def test_card_owner_from_env(self):
        ctx = ctx_for("admin", ADMIN, target=OWNER)
        text, _ = A.render("card", ctx)
        self.assertIn("Role: <b>owner</b>", text)
        self.assertNotIn("Banned", text)

    def test_card_back_returns_where_it_came_from(self):
        def back(**kw):
            kb = A.render("card", ctx_for("manager", MANAGER, target=GUEST, **kw))[1]
            return [b.callback_data for b in buttons(kb) if b.text == "⬅️ Back"]

        self.assertEqual(back(), ["adm:ul:s:0"])                                  # default: Users
        self.assertEqual(back(tab="b", page=2), ["adm:ul:b:2"])
        self.assertEqual(back(came_from="us", tab="r", page=1), ["adm:ul:r:1"])
        self.assertEqual(back(came_from="rq", tab="b", page=2), ["adm:rl:2"])     # from Requests
        self.assertEqual(back(came_from="rq", page=-4), ["adm:rl:0"])
        self.assertEqual(back(came_from="zz", tab="zz", page="x"), ["adm:ul:s:0"])  # junk: Users
        # the no-such-user card goes back the same way
        kb = A.render("card", ctx_for("manager", MANAGER, target=None, came_from="rq", page=3))[1]
        self.assertEqual([b.callback_data for b in buttons(kb)], ["adm:rl:3"])

    def test_users_bad_warning_says_what_accepting_does(self):
        def home(salvaged):
            return A.render("home", ctx_for("owner", OWNER, warnings=["users.json"], salvaged=salvaged))[0]

        self.assertIn("3 roles and 1 ban recovered", home({"entries": 9, "roles": 3, "bans": 1}))
        self.assertIn("accepting keeps them", home({"entries": 9, "roles": 3, "bans": 1}))
        for junk in (None, {}, {"roles": 0, "bans": 0}, {"roles": "x", "bans": -5}, "junk"):
            self.assertIn("accepting resets all roles and bans", home(junk))
        self.assertNotIn("recovered", A.render("home", ctx_for("owner", OWNER, warnings=["settings.json"],
                                                               salvaged={"roles": 3, "bans": 1}))[0])
        self.assertIn("1 role and 2 bans recovered", A.salvage_text({"roles": 1, "bans": 2}, done=True))
        self.assertIn("they were kept", A.salvage_text({"roles": 1, "bans": 2}, done=True))
        self.assertIn("were reset", A.salvage_text(None, done=True))

    def test_counts(self):
        ctx = ctx_for("owner", OWNER)
        c = A.counts(ctx)
        self.assertEqual(c["known"], 5000 + 5)
        rows = A.tab_rows(ctx, "s")
        self.assertEqual(rows[0][0], OWNER)
        self.assertTrue(all(A.role_of(ctx, u) in access.STAFF_ROLES for u, _ in rows))
        self.assertTrue(all(e.get("banned") for _, e in A.tab_rows(ctx, "b")))
        self.assertNotIn(OWNER, [u for u, _ in A.tab_rows(ctx, "b")])

    def test_features_cycle(self):
        ctx = ctx_for("owner", OWNER)
        _, kb = A.render("ft", ctx)
        seen = {}
        for b in buttons(kb):
            p = A.parse(b.callback_data)
            if p and p[0] == "fc":
                seen[p[1][0]] = A.AUD_CODES[p[1][1]]
        self.assertEqual(set(seen), set(access.FEATURES))
        self.assertEqual(seen["tweaks"], "everyone")   # owners -> everyone
        self.assertEqual(seen["icon"], "owners")       # staff -> owners
        self.assertEqual(seen["basic"], "users")       # everyone -> users

    def test_limits(self):
        hard = access.Hard(upload_mb=1536, max_files=20, max_queue=3)
        ctx = ctx_for("owner", OWNER)
        _, kb = A.render("lm", ctx)
        for b in buttons(kb):
            p = A.parse(b.callback_data)
            if p and p[0] == "lm":
                lo, hi = A.limit_bounds(p[1][0], hard)
                self.assertTrue(lo <= int(p[1][1]) <= hi, p)
        self.assertEqual(A.parse_limit("uup", "1.5 GB", hard), 1536)
        self.assertEqual(A.parse_limit("uup", "800", hard), 800)
        self.assertIsNone(A.parse_limit("uup", "2 GB", hard))
        self.assertIsNone(A.parse_limit("uup", "0", hard))
        self.assertEqual(A.parse_limit("udj", "0", hard), 0)
        self.assertIsNone(A.parse_limit("udj", "1.5", hard))
        self.assertIsNone(A.parse_limit("q", "4", hard))
        self.assertEqual(A.parse_limit("q", " 3 ", hard), 3)
        self.assertIsNone(A.parse_limit("gad", "x", hard))
        self.assertIsNone(A.parse_limit("zz", "1", hard))

    def test_stats_cancel_rules(self):
        mgr = ctx_for("manager", MANAGER)
        _, kb = A.render("st", mgr)
        tags = {A.parse(b.callback_data)[1][0] for b in buttons(kb) if A.parse(b.callback_data)[0] == "jc"}
        by_tag = {j["tag"]: j for j in mgr.jobs if isinstance(j, dict) and "state" in j}
        self.assertTrue(tags)
        self.assertTrue(all(not by_tag[t]["staff"] for t in tags))
        own = ctx_for("owner", OWNER)
        _, kb = A.render("st", own)
        tags2 = {A.parse(b.callback_data)[1][0] for b in buttons(kb) if A.parse(b.callback_data)[0] == "jc"}
        self.assertTrue(tags < tags2)
        self.assertNotIn("000003", tags2)   # uploading: not cancellable here

    def test_broadcast(self):
        self.assertEqual(A.clean_broadcast("  hi\r\nthere" + BIDI + "\n\n\n\nend  "), "hi\nthere\n\nend")
        self.assertIsNone(A.clean_broadcast("x" * 2001))
        self.assertIsNone(A.clean_broadcast("   \n "))
        self.assertIsNone(A.clean_broadcast(None))
        self.assertEqual(A.clean_broadcast("<b>&</b>"), "<b>&</b>")   # plain text: sent without parse mode
        ctx = ctx_for("admin", ADMIN, broadcast={"running": True, "sent": 5, "total": 10})
        self.assertIn("adm:bx", [b.callback_data for b in buttons(A.render("bc", ctx)[1])])
        ctx.broadcast = {"text": "a\nb", "audience": "s", "counts": {"s": 3}}
        text, kb = A.render("bc", ctx)
        self.assertIn("a\nb", text)
        self.assertIn("adm:bq", [b.callback_data for b in buttons(kb)])
        self.assertIn("3 people", A.broadcast_confirm(ctx)[0])


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Gate(unittest.TestCase):
    def test_every_decision(self):
        for hostile in ("", EVIL):
            st = settings(hostile)
            st["channels"].append({"id": -5, "title": "bad", "link": "javascript:alert(1)"})
            for d in access.DECISIONS:
                text, kb = A.denial(d, st)
                check_html(self, text, d)
                self.assertLessEqual(ui.ulen(text), A.MAX_TEXT)
                for b in buttons(kb):
                    if b.url is not None:
                        self.assertRegex(b.url, r"^https://t\.me/")
                    else:
                        self.assertIsNotNone(A.parse_gate(b.callback_data))
                a = A.denial_alert(d, st)
                self.assertLessEqual(len(a), 200)
                self.assertNotIn("\n", a)
        verbs = lambda kb: [A.parse_gate(b.callback_data) for b in buttons(kb) if b.callback_data]
        self.assertEqual(verbs(A.denial("terms")[1]), ["ok"])
        self.assertEqual(verbs(A.denial("request")[1]), ["rq"])
        self.assertEqual(verbs(A.denial("need_member", settings())[1]), ["jn"])
        self.assertEqual(len([b for b in buttons(A.denial("need_member", settings())[1]) if b.url]), 4)
        self.assertIsNone(A.denial("pending")[1])
        self.assertIn("m" * 50, A.denial("maintenance", settings())[0])
        self.assertIn("I agree", A.denial("terms")[0])

    def test_request_notice(self):
        for hostile in ("", EVIL):
            text, kb = A.request_notice(BIG, {"name": hostile * 50, "username": hostile, "first": NOW}, NOW)
            check_html(self, text)
            got = {A.parse(b.callback_data)[0] for b in buttons(kb)}
            self.assertEqual(got, {"ra", "rd", "rb", "uc"})
            for outcome in ("approved", "denied", "banned", "gone"):
                t = A.request_done(BIG, {"name": hostile * 50}, outcome, by_name=hostile * 40)
                check_html(self, t)
        self.assertIn("@abc_1", A.request_notice(5, {"username": "abc_1"})[0])
        self.assertNotIn("@", A.request_notice(5, {"username": "bad name<"})[0])


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Groups(unittest.TestCase):
    def test_section_and_verbs_need_settings(self):
        self.assertEqual(A.SECTIONS["gr"][1], "settings")
        self.assertNotIn("manager", access.PERMS["settings"])
        for verb in ("ge", "gl", "gc", "gq", "gd", "gp", "gx", "gk", "ga", "gi"):
            self.assertEqual(A.perm_for(verb, [str(GROUP), "m"]), "settings", verb)
        mgr = ctx_for("manager", MANAGER)
        home = A.render("home", mgr)[0]
        self.assertEqual(A.render("gr", mgr)[0], home)
        mgr.group = GROUP
        self.assertEqual(A.render("gcard", mgr)[0], home)
        self.assertNotIn(A.cb("v", "gr"), [b.callback_data for b in buttons(A.render("home", mgr)[1])])
        adm = ctx_for("admin", ADMIN)
        self.assertIn(A.cb("v", "gr"), [b.callback_data for b in buttons(A.render("home", adm)[1])])

    def test_group_ids_in_callbacks(self):
        for verb, args in (("gc", [GROUP]), ("gq", [GROUP, "r"]), ("gd", [GROUP, "g"]), ("gp", [GROUP, 1]),
                           ("gx", [GROUP]), ("gk", [GROUP]), ("ga", [-1001234567890]), ("gi", [-1001234567890])):
            data = A.cb(verb, *args)
            self.assertLessEqual(len(data.encode()), 64)
            self.assertEqual(A.parse(data), (verb, [str(a) for a in args]))
        for data in ("adm:gc:5", "adm:gc:-0", "adm:gc:-05", f"adm:gc:{GROUP}0", "adm:gq:-5:x", "adm:gd:-5:m",
                     "adm:gp:-5:2", "adm:ge:2", "adm:gl", "adm:ga:", "adm:gk:-5:1"):
            self.assertIsNone(A.parse(data), data)

    def test_groups_view(self):
        for hostile in ("", EVIL):
            ctx = ctx_for("owner", OWNER, hostile)
            text, kb = A.render("gr", ctx)
            self.assertIn("👪 <b>Groups</b> (20 of 20)", text)
            self.assertIn("/setprivacy", text)
            self.assertIn("admin of the group", text)
            self.assertIn("⚠️ sees replies only", text)
            self.assertIn("✓ sees all messages", text)
            self.assertIn("🚪 bot was removed", text)
            self.assertIn("Waiting for you", text)
            data = [b.callback_data for b in buttons(kb)]
            self.assertIn(A.cb("ge", 0), data)
            self.assertIn(A.cb("gl", 1), data)
            for i in range(access.MAX_GROUPS):
                self.assertIn(A.cb("gc", GROUP - i), data)
            for i in range(access.MAX_PENDING_GROUPS):
                self.assertIn(A.cb("ga", GROUP - 100 - i), data)
                self.assertIn(A.cb("gi", GROUP - 100 - i), data)
            self.assertLessEqual(len(buttons(kb)), 100)   # Telegram's keyboard limit
        off = A.AdminCtx(role="owner", perms=perms_of("owner"), settings=access.defaults(access.Hard(1536, 20, 3)))
        text, kb = A.render("gr", off)
        self.assertIn("every group is ignored", text)
        self.assertIn("No groups allowed yet", text)
        self.assertIn(A.cb("ge", 1), [b.callback_data for b in buttons(kb)])
        self.assertNotIn("Groups:", A.render("home", off)[0])   # nothing new on home with defaults
        self.assertIn("Groups: <b>on</b> · 20 allowed · 10 waiting", A.render("home", ctx_for("owner", OWNER))[0])

    def test_group_card(self):
        ctx = ctx_for("admin", ADMIN)
        ctx.group = GROUP            # i=0: members, private, paused, can_read True, gone
        text, kb = A.render("gcard", ctx)
        data = [b.callback_data for b in buttons(kb)]
        for want in (A.cb("gq", GROUP, "m"), A.cb("gq", GROUP, "r"), A.cb("gd", GROUP, "p"),
                     A.cb("gd", GROUP, "g"), A.cb("gp", GROUP, 0), A.cb("gx", GROUP), A.cb("v", "gr")):
            self.assertIn(want, data)
        self.assertIn("everyone in the group", text)
        self.assertIn("in private", text)
        self.assertIn("⏸ paused", text)
        ctx.group = GROUP - 1        # roles, group, not paused, can_read False
        text, kb = A.render("gcard", ctx)
        self.assertIn("users and staff only", text)
        self.assertIn("in the group", text)
        self.assertIn("/setprivacy", text)
        self.assertIn(A.cb("gp", GROUP - 1, 1), [b.callback_data for b in buttons(kb)])
        ctx.group = -5
        self.assertIn("no longer allowed", A.render("gcard", ctx)[0])
        # can_read None (not checked yet): one separator only, in the list and on the card
        adm = ctx_for("admin", ADMIN)
        adm.settings["groups"]["list"][0]["can_read"] = None
        adm.group = GROUP
        text = A.render("gcard", adm)[0]
        self.assertIn("Reading: ❔ not checked yet", text)
        self.assertIn("Privacy mode unknown", text)
        self.assertIn("/setprivacy", text)
        listing = A.render("gr", adm)[0]
        self.assertIn("apps in private · ❔ not checked yet", listing)
        _, lkb = A.render("gr", adm)
        self.assertTrue(any(b.text.startswith("❔ ") and b.callback_data == A.cb("gc", GROUP)
                            for b in buttons(lkb)) or adm.settings["groups"]["list"][0].get("paused") is True)
        for t in (text, listing):
            self.assertNotIn("· ·", t)
            self.assertNotIn(": ·", t)
        text, kb = A.group_remove_confirm(ctx, GROUP)
        self.assertIn(A.cb("gk", GROUP), [b.callback_data for b in buttons(kb)])

    def test_group_added_and_denials(self):
        text, kb = A.group_added(GROUP, EVIL)
        self.assertEqual([b.callback_data for b in buttons(kb)], [A.cb("ga", GROUP), A.cb("gi", GROUP)])
        check_html(self, text, "group_added")
        self.assertIn("&lt;b&gt;&amp;", text)
        text, kb = A.group_denial("terms", uid=USER, name="Ann")
        self.assertIn("Ann", text)
        (btn,) = buttons(kb)
        self.assertEqual(A.parse_gate(btn.callback_data), "ok")
        self.assertEqual(A.gate_uid(btn.callback_data), USER)
        self.assertEqual(A.group_denial("banned")[0], A.BANNED_HTML)
        self.assertIn("users", A.group_denial("roles_only")[0])
        self.assertIn("Maintenance", A.group_denial("maintenance", settings(""))[0])
        for d in access.GROUP_DECISIONS + ("junk",):
            a = A.group_denial_alert(d, settings(""))
            self.assertLessEqual(len(a), A.MAX_ALERT, d)
            self.assertNotIn("<", a, d)

    def test_gate_uid(self):
        self.assertEqual(A.gate_cb("ok", USER), f"acc:ok:{USER}")
        self.assertEqual(A.gate_uid(A.gate_cb("ok", BIG)), BIG)
        self.assertLessEqual(len(A.gate_cb("ok", BIG)), 64)
        self.assertIsNone(A.gate_uid("acc:ok"))
        for d in ("acc:ok:0", "acc:ok:-5", "acc:ok:05", "acc:ok:", "acc:rq:5", "acc:jn:5", f"acc:ok:{BIG}0",
                  "acc:ok:5:6", "acc:ok:5 "):
            self.assertIsNone(A.gate_uid(d), d)
            self.assertIsNone(A.parse_gate(d), d)
        with self.assertRaises(ValueError):
            A.gate_cb("rq", USER)
        with self.assertRaises(ValueError):
            A.gate_cb("ok", 0)

    def test_queue_marks_group_jobs_and_audit_names_the_bot(self):
        ctx = ctx_for("owner", OWNER)
        ctx.jobs = [{"tag": "abcdef", "state": "queued", "uid": USER, "size": 5, "age": 3, "group": True},
                    {"tag": "abcde0", "state": "queued", "uid": USER, "size": 5, "age": 3}]
        text = A.render("st", ctx)[0]
        self.assertEqual(text.count("👪"), 1)
        ctx.audit = [{"t": NOW, "by": 0, "act": "group_state", "detail": f"group {GROUP} can_read=True"},
                     {"t": NOW, "by": OWNER, "act": "group_allow", "detail": f"group={GROUP}"}]
        text = A.render("au", ctx)[0]
        self.assertIn("the bot", text)
        self.assertIn("allowed a group", text)
        self.assertIn(str(GROUP), text)
