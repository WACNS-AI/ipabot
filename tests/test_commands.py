"""Reply commands: name derivation, renames, the tokenizer (stdlib only)."""
import unittest

from common import commands as cmd
from common import options as opt


class DeriveTest(unittest.TestCase):
    def test_igg(self):
        self.assertEqual(cmd.derive("iGameGod.deb"), "igg")
        self.assertEqual(cmd.derive("com.gamegod.igg_3.2.1_iphoneos-arm.deb"), "igg")
        self.assertEqual(cmd.derive("iGameGod_Jailed_v2.dylib"), "igg")

    def test_versions_and_words_dropped(self):
        self.assertEqual(cmd.derive("Speed_1.2.3_iphoneos-arm64.deb"), "speed")
        self.assertEqual(cmd.derive("CoolTweak-v1.4b2-rootless.dylib"), "cooltweak")
        self.assertEqual(cmd.derive("my-tweak 2.0 jailed.deb"), "my")
        self.assertEqual(cmd.derive("com.example.ninja_1.0_iphoneos-arm.deb"), "ninja")
        self.assertEqual(cmd.derive("Charm.dylib"), "charm")  # whole words only: 'arm' stays inside
        self.assertEqual(cmd.derive("My_Cool_Thing.zip"), "mycoolthing")

    def test_fallback_and_shape(self):
        self.assertEqual(cmd.derive("tweak_1.0_iphoneos-arm.deb"), "tweak")
        self.assertEqual(cmd.derive("123.deb"), "tweak")
        self.assertEqual(cmd.derive("x.deb"), "tweak")  # one letter is not a valid name
        self.assertEqual(cmd.derive("\u0644\u0639\u0628\u0629.deb"), "tweak")
        self.assertEqual(cmd.derive(""), "tweak")
        self.assertEqual(cmd.derive("9lives.dylib"), "lives")
        long = cmd.derive("Supercalifragilisticexpialidocious.deb")
        self.assertEqual(long, "supercalifragilistic")
        for n in ("a.deb", "Z9.dylib", "a b c.deb", "__.deb", "com.x.y.deb", "v1.deb"):
            self.assertTrue(cmd.is_valid(cmd.derive(n)), n)

    def test_unique_and_not_reserved(self):
        self.assertEqual(cmd.derive("iGameGod.deb", ["igg"]), "igg2")
        self.assertEqual(cmd.derive("iGameGod.deb", ["igg", "igg2"]), "igg3")
        self.assertEqual(cmd.derive("thin.dylib"), "thin2")
        self.assertEqual(cmd.derive("Library.deb"), "library2")
        self.assertEqual(cmd.derive("go.deb"), "go2")
        base = "supercalifragilistic"
        got = cmd.derive("Supercalifragilisticexpialidocious.deb", [base])
        self.assertEqual(got, base[:19] + "2")
        self.assertTrue(cmd.is_valid(got) and len(got) <= 20)
        taken = [base] + [base[:19] + str(i) for i in range(2, 10)]
        got = cmd.derive("Supercalifragilisticexpialidocious.deb", taken)
        self.assertEqual(got, base[:18] + "10")


class DerivePresetTest(unittest.TestCase):
    def test_names(self):
        self.assertEqual(cmd.derive_preset("Free Fire"), "freefire")
        self.assertEqual(cmd.derive_preset("PUBG 2"), "pubg2")
        self.assertEqual(cmd.derive_preset("2048 Game"), "game")
        self.assertEqual(cmd.derive_preset("iGameGod setup"), "igamegodsetup")  # no file-name rules
        self.assertEqual(cmd.derive_preset("A very long preset name x"), "averylongpresetnamex")

    def test_fallback(self):
        for name in ("", "x", "123", "\u0644\u0639\u0628\u0629", "!!", None):
            self.assertEqual(cmd.derive_preset(name), "preset", repr(name))

    def test_unique_and_not_reserved(self):
        self.assertEqual(cmd.derive_preset("Thin"), "thin2")
        self.assertEqual(cmd.derive_preset("Go"), "go2")
        self.assertEqual(cmd.derive_preset("igg", ["igg"]), "igg2")  # a library command is taken
        self.assertEqual(cmd.derive_preset("", ["preset", "preset2"]), "preset3")
        got = cmd.derive_preset("Supercalifragilisticexpialidocious", ["supercalifragilistic"])
        self.assertEqual(got, "supercalifragilisti2")
        self.assertTrue(cmd.is_valid(got))


class ReservedTest(unittest.TestCase):
    def test_reserved(self):
        for name in ("start", "help", "status", "cancel", "library", "go", "admin", "thin", "noext",
                     "noenc", "nowatch", "fakesign", "nolimits", "docs", "120hz", "gamemode", "fullscreen",
                     "noglass", "randomid"):
            self.assertIn(name, cmd.RESERVED)
        self.assertEqual(len(cmd.OPTION_COMMANDS), 12)
        self.assertNotIn("admin", cmd.BASE_COMMANDS)  # staff only: never named in a refusal
        self.assertEqual(cmd.derive("admin.deb"), "admin2")
        self.assertEqual(cmd.derive_preset("Admin"), "admin2")

    def test_option_keys_are_real_options(self):
        known = set(opt.SHORT.values())
        for name, (key, label) in cmd.OPTION_COMMANDS.items():
            if name == cmd.RANDOM_ID:
                self.assertEqual(key, "bundle_id")
            else:
                self.assertIn(key, known, name)
            self.assertTrue(label)
        self.assertNotIn("ignore_encrypted", [k for k, _ in cmd.OPTION_COMMANDS.values()])


class RenameTest(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(cmd.check_rename("igg", []), ("igg", None))
        self.assertEqual(cmd.check_rename("  /My_Hack2 ", ["igg"]), ("my_hack2", None))

    def test_invalid(self):
        for bad in ("", "a", "1abc", "a" * 21, "has space", "dash-x", "//x", "\u0639\u0631\u0628", None):
            self.assertEqual(cmd.check_rename(bad, []), (None, "bad"), repr(bad))

    def test_reserved_and_duplicate(self):
        self.assertEqual(cmd.check_rename("/thin", []), (None, "reserved"))
        self.assertEqual(cmd.check_rename("GO", []), (None, "reserved"))
        self.assertEqual(cmd.check_rename("igg", {"igg", "esp"}), (None, "taken"))

    def test_normalize(self):
        self.assertEqual(cmd.normalize(" /Thin "), "thin")
        self.assertEqual(cmd.normalize(None), "")


class TokenizeTest(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(cmd.tokenize("/igg /thin"), ["igg", "thin"])
        self.assertEqual(cmd.tokenize("/IGG\n/120hz\t/go"), ["igg", "120hz", "go"])
        self.assertEqual(cmd.tokenize("/my_hack"), ["my_hack"])

    def test_bot_username(self):
        self.assertEqual(cmd.tokenize("/igg@Ipa_Bot /thin", "ipa_bot"), ["igg", "thin"])
        self.assertEqual(cmd.tokenize("/igg@any_bot"), ["igg"])  # username unknown: accepted
        self.assertIsNone(cmd.tokenize("/igg@other_bot", "ipa_bot"))
        self.assertEqual(cmd.tokenize("/igg@Second_Bot", ("ipa_bot", "second_bot")), ["igg"])
        self.assertEqual(cmd.tokenize("/igg@x_bot", ()), ["igg"])

    def test_not_commands(self):
        for text in ("", "   ", "hello", "/igg please", "igg /thin", "/igg,/thin", "/", "/igg@",
                     "/ig-g", "/igg/thin", None, " ".join(["/a"] * 21)):
            self.assertIsNone(cmd.tokenize(text), repr(text))
        self.assertEqual(len(cmd.tokenize(" ".join(["/ab"] * 20))), 20)

    def test_option_key(self):
        self.assertEqual(cmd.option_key("thin"), "thin")
        self.assertEqual(cmd.option_key("120hz"), "promotion")
        self.assertIsNone(cmd.option_key("igg"))


if __name__ == "__main__":
    unittest.main()
