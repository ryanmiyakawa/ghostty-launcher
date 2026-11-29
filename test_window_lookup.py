"""Tests for the Launcher's existing-window lookup (find_ghostty_pid & co.).

PS_CAPTURE is a real `ps -axo pid=,command=` listing (ghostty lines verbatim,
plus surrounding noise), extended with synthetic lines for the per-host
"<name> · Minerva" titles and a long `-e mosh …` command.
"""
import unittest
from unittest.mock import patch

import ghostty_dashboard as gd

PS_CAPTURE = """\
  977 /Applications/Xcode.app/Contents/Developer/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python /Users/rhmiyakawa/.claude/ghostty_dashboard.py --no-browser
 1768 /Applications/Ghostty.app/Contents/MacOS/ghostty --background=#123206 --foreground=#ffffff --title=openlith --working-directory=/Users/rhmiyakawa/Documents/EUVT/openlith
 1769 /usr/bin/login -flp rhmiyakawa /bin/bash --noprofile --norc -c exec -l /bin/zsh
 2400 claude
 3063 /Applications/Ghostty.app/Contents/MacOS/ghostty --background=#610000 --foreground=#ffffff --title=HP3 Pitch Player --working-directory=/Users/rhmiyakawa/Documents/Sites/Hooktheory/hp3
 4266 /Applications/Ghostty.app/Contents/MacOS/ghostty --background=#750050 --foreground=#ffffff --title=www-next --working-directory=/Users/rhmiyakawa/Documents/Sites/Hooktheory/www-next
50559 /Applications/Ghostty.app/Contents/MacOS/ghostty --background=#4d3000 --foreground=#ffffff --title=Hookpad --working-directory=/Users/rhmiyakawa/Documents/Sites/Hooktheory/hookpad2/hooktheory_web.hookpad2
76411 /Applications/Ghostty.app/Contents/MacOS/ghostty --background=#3a2a00 --foreground=#ffffff --title=VPN euvtech @mini -e mosh --server=/opt/homebrew/bin/mosh-server rm-mini -- /bin/zsh -lc cd ~ && exec tmux new-session -A -s VPN-euvtech-mini 'euvtech-split; exec "$SHELL" -l'
76500 /Applications/Ghostty.app/Contents/MacOS/ghostty --background=#610000 --foreground=#ffffff --title=HP3 · Laptop --working-directory=/Users/rhmiyakawa/Documents/Sites/Hooktheory/hp3
76501 /Applications/Ghostty.app/Contents/MacOS/ghostty --background=#1a1a2e --foreground=#ffffff --title=Caravan · Minerva -e mosh --server=/opt/homebrew/bin/mosh-server rm-mini -- /bin/zsh -lc cd ~/Documents/Sites/caravan && exec tmux new-session -A -s Caravan --title=Hookpad
76502 /Applications/Ghostty.app/Contents/MacOS/ghostty --background=#1a1a2e --foreground=#ffffff --title=Mini home -e mosh --server=/opt/homebrew/bin/mosh-server rm-mini -- /bin/zsh -lc cd ~ && exec tmux new-session -A -s Home-mini
76503 /usr/bin/grep --title=www-next
76504 /Applications/Ghostty.app/Contents/MacOS/ghostty --title=Ghostty Launcher
"""


class FindGhosttyPidTests(unittest.TestCase):
    def find(self, title):
        return gd.find_ghostty_pid(title, PS_CAPTURE)

    def test_simple_titles(self):
        self.assertEqual(self.find("openlith"), 1768)
        self.assertEqual(self.find("Hookpad"), 50559)
        self.assertEqual(self.find("www-next"), 4266)

    def test_titles_with_spaces(self):
        self.assertEqual(self.find("HP3 Pitch Player"), 3063)
        self.assertEqual(self.find("HP3 · Laptop"), 76500)
        self.assertEqual(self.find("Mini home"), 76502)

    def test_title_at_end_of_argv(self):
        self.assertEqual(self.find("Ghostty Launcher"), 76504)

    def test_no_prefix_matches(self):
        # "HP3" must not match "HP3 Pitch Player" or "HP3 · Laptop".
        self.assertIsNone(self.find("HP3"))
        self.assertIsNone(self.find("Mini"))
        self.assertIsNone(self.find("VPN euvtech"))
        self.assertIsNone(self.find("www"))

    def test_title_followed_by_dash_e_mosh(self):
        self.assertEqual(self.find("VPN euvtech @mini"), 76411)
        self.assertEqual(self.find("Caravan · Minerva"), 76501)

    def test_ignores_title_inside_dash_e_command(self):
        # 76501's -e command ends with "--title=Hookpad": not a ghostty flag.
        self.assertEqual(gd.find_ghostty_pids("Hookpad", PS_CAPTURE), [50559])

    def test_ignores_non_ghostty_processes(self):
        procs = dict(gd._ghostty_processes(PS_CAPTURE))
        self.assertNotIn(76503, procs)   # grep --title=www-next
        self.assertNotIn(977, procs)     # the dashboard itself
        self.assertEqual(gd.find_ghostty_pids("www-next", PS_CAPTURE), [4266])

    def test_case_insensitive_fallback(self):
        self.assertEqual(self.find("hookpad"), 50559)
        self.assertEqual(self.find("OPENLITH"), 1768)

    def test_empty(self):
        self.assertIsNone(self.find(""))
        self.assertIsNone(gd.find_ghostty_pid("openlith", ""))


class WindowTitleTests(unittest.TestCase):
    def test_home_host_is_bare_name(self):
        p = {"name": "HP3", "home": "mini"}
        self.assertEqual(gd.window_title(p), "HP3")
        self.assertEqual(gd.window_title(p, "mini"), "HP3")
        self.assertEqual(gd.window_title(p, "local"), "HP3 · Laptop")

    def test_laptop_home(self):
        p = {"name": "Caravan", "home": "local"}
        self.assertEqual(gd.window_title(p, "local"), "Caravan")
        self.assertEqual(gd.window_title(p, "mini"), "Caravan · Minerva")
        self.assertEqual(gd.window_title_candidates(p, "mini"),
                         ["Caravan · Minerva", "Caravan @mini"])

    def test_legacy_mini_alias(self):
        p = {"name": "VPN euvtech", "home": "mini", "hosts": ["mini"]}
        self.assertEqual(gd.window_title_candidates(p),
                         ["VPN euvtech", "VPN euvtech @mini"])

    def test_generic_remote(self):
        p = {"name": "AP3", "ssh": "ap3-gateway"}
        self.assertEqual(gd.window_title(p, "mini"), "AP3")


class FocusOrLaunchTests(unittest.TestCase):
    P = {"name": "Hookpad", "directory": "/tmp", "home": "local"}

    def run_it(self, hs_reply, force=False):
        with patch.object(gd, "_ps_listing", return_value=PS_CAPTURE), \
             patch.object(gd, "hs_focus", return_value=hs_reply) as hs, \
             patch.object(gd, "launch_ghostty", return_value=True) as launch:
            return gd.focus_or_launch(self.P, None, force=force), hs, launch

    def test_existing_window_is_focused(self):
        res, hs, launch = self.run_it({"ok": True, "method": "pid"})
        self.assertTrue(res["focused"])
        self.assertEqual(res["pid"], 50559)
        hs.assert_called_once_with(pid=50559)
        launch.assert_not_called()

    def test_hammerspoon_unreachable_falls_back_to_launch(self):
        res, _, launch = self.run_it({"ok": False, "error": "x", "hs_unreachable": True})
        self.assertTrue(res["launched"])
        self.assertTrue(res["hs_unreachable"])
        self.assertEqual(res["existing_pid"], 50559)
        launch.assert_called_once()

    def test_force_always_launches(self):
        res, hs, launch = self.run_it({"ok": True}, force=True)
        self.assertTrue(res["launched"])
        hs.assert_not_called()
        launch.assert_called_once()

    def test_non_home_host_gets_distinct_title(self):
        p = {"name": "Caravan", "directory": "/tmp", "home": "local"}
        with patch.object(gd, "_ps_listing", return_value=PS_CAPTURE), \
             patch.object(gd, "hs_focus", return_value={"ok": True}) as hs, \
             patch.object(gd, "launch_ghostty", return_value=True) as launch:
            res = gd.focus_or_launch(p, "mini")
        self.assertEqual(res["pid"], 76501)          # "Caravan · Minerva"
        launch.assert_not_called()
        with patch.object(gd, "_ps_listing", return_value=PS_CAPTURE), \
             patch.object(gd, "launch_ghostty", return_value=True) as launch:
            res = gd.focus_or_launch(p, "local")     # no bare "Caravan" window
        self.assertTrue(res["launched"])
        self.assertEqual(launch.call_args.kwargs["title"], "Caravan")





class WindowHostTests(unittest.TestCase):
    """A Minerva card must only focus Minerva windows (and vice versa)."""

    PS = (
        " 1768 /Applications/Ghostty.app/Contents/MacOS/ghostty --title=openlith --working-directory=/Users/x/openlith\n"
        " 2000 /Applications/Ghostty.app/Contents/MacOS/ghostty --title=openlith -e mosh --server=/opt/homebrew/bin/mosh-server rm-mini -- /bin/zsh -lc cd\n"
        " 3000 /Applications/Ghostty.app/Contents/MacOS/ghostty --title=EGIL -e ssh -t cxrodev@cxro-dev2.dhcp.lbl.gov cd\n"
    )

    def test_window_host(self):
        self.assertEqual(gd._window_host("--title=a --working-directory=/x"), "local")
        self.assertEqual(gd._window_host("--title=a -e mosh --server=/s rm-mini -- zsh"), "mini")
        self.assertEqual(gd._window_host("--title=a -e ssh rhmiyakawa@minerva"), "mini")
        self.assertEqual(gd._window_host("--title=a -e ssh -t cxrodev@cxro-dev2 cd"), "remote")

    def test_host_filter(self):
        self.assertEqual(gd.find_ghostty_pids("openlith", self.PS, host="mini"), [2000])
        self.assertEqual(gd.find_ghostty_pids("openlith", self.PS, host="local"), [1768])
        self.assertEqual(gd.find_ghostty_pids("openlith", self.PS), [1768, 2000])
        self.assertEqual(gd.find_ghostty_pids("EGIL", self.PS, host="mini"), [])


if __name__ == "__main__":
    unittest.main()
