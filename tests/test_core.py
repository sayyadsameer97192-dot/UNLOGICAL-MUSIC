import asyncio
import logging
import unittest

from unlogical.audio import EffectState, build_ffmpeg_options, EQ_PRESETS
from unlogical.config import RedactFilter
from unlogical.db import Database, Store
from unlogical.models import Track
from unlogical.utils import Throttle, fmt_time, is_http_url, is_public_url, md_escape, parse_time, valid_name


def run(coro):
    return asyncio.run(coro)


class UtilTests(unittest.TestCase):
    def test_time(self):
        self.assertEqual(fmt_time(65), "1:05")
        self.assertEqual(fmt_time(3725), "1:02:05")
        self.assertEqual(fmt_time(None), "LIVE")
        self.assertEqual(parse_time("90"), 90)
        self.assertEqual(parse_time("1:30"), 90)
        self.assertEqual(parse_time("1:02:03"), 3723)
        self.assertEqual(parse_time("1m30s"), 90)
        self.assertEqual(parse_time("2m"), 120)
        for bad in ("", "abc", "1:xx", "1:2:3:4", "5x"):
            with self.assertRaises(ValueError):
                parse_time(bad)

    def test_name_validation(self):
        self.assertEqual(valid_name("  My   Mix "), "My Mix")
        for bad in ("", "x" * 33, "a@everyone", "a`b"):
            with self.assertRaises(ValueError):
                valid_name(bad)

    def test_urls(self):
        self.assertTrue(is_http_url("https://youtu.be/abc"))
        self.assertFalse(is_http_url("javascript:alert(1)"))
        self.assertFalse(is_http_url("file:///etc/passwd"))
        for bad in ("http://127.0.0.1/x", "http://localhost/x", "http://169.254.169.254/latest", "http://10.0.0.5/a",
                    "http://[::1]/x", "http://foo.internal/x", "ftp://example.com/x"):
            self.assertFalse(run(is_public_url(bad)), bad)
        self.assertTrue(run(is_public_url("http://8.8.8.8/audio.mp3")))

    def test_md_escape(self):
        self.assertEqual(md_escape("[a](b) *x*"), "\\[a\\](b) \\*x\\*")

    def test_throttle(self):
        t = Throttle(10)
        self.assertTrue(t.hit(1))
        self.assertFalse(t.hit(1))
        self.assertTrue(t.hit(2))


class EffectTests(unittest.TestCase):
    def test_no_effects_means_no_chain(self):
        s = EffectState()
        self.assertIsNone(s.chain())
        self.assertEqual(s.active_labels(), [])

    def test_labels_match_chain(self):
        s = EffectState()
        s.set_bass("high")
        s.eight_d = True
        s.set_speed(1.25)
        chain = s.chain()
        self.assertIn("bass=g=14.0", chain)
        self.assertIn("apulsator", chain)
        self.assertIn("atempo=1.2500", chain)
        self.assertEqual(s.active_labels(), ["Bass Boost (high)", "8D", "Speed x1.25"])

    def test_nightcore_vaporwave_exclusive(self):
        s = EffectState()
        s.set_nightcore(True)
        s.set_vaporwave(True)
        self.assertFalse(s.nightcore)
        self.assertTrue(s.vaporwave)
        self.assertAlmostEqual(s.tempo_factor(), 0.8)

    def test_validation(self):
        s = EffectState()
        for fn, arg in ((s.set_speed, 3.0), (s.set_pitch, 20), (s.set_bass, "ultra"), (s.set_eq_preset, "nope")):
            with self.assertRaises(ValueError):
                fn(arg)
        with self.assertRaises(ValueError):
            s.set_eq_band("1khz", 30)

    def test_roundtrip_and_bad_json(self):
        s = EffectState()
        s.set_eq_preset("rock")
        s.set_pitch(-3)
        again = EffectState.from_json(s.to_json())
        self.assertEqual(again.chain(), s.chain())
        self.assertIsNone(EffectState.from_json("{broken").chain())
        self.assertIsNone(EffectState.from_json('{"speed": 99}').chain())

    def test_ffmpeg_options_quote_and_filter_headers(self):
        before, options = build_ffmpeg_options("aresample=48000", 12.5, {"User-Agent": 'evil" -i /etc/passwd', "Referer": "https://x.test/"})
        self.assertNotIn("passwd", before)
        self.assertIn("-ss 12.50", before)
        self.assertIn("Referer: https://x.test/", before)
        self.assertIn('-af "aresample=48000"', options)

    def test_presets_listed_in_one_place(self):
        self.assertIn("flat", EQ_PRESETS)
        self.assertTrue(all(len(v) == 5 for v in EQ_PRESETS.values()))


class RedactTests(unittest.TestCase):
    def test_secrets_removed(self):
        f = RedactFilter(["supersecrettoken123"])
        rec = logging.LogRecord("x", logging.INFO, "f", 1, "login with %s ok", ("supersecrettoken123",), None)
        f.filter(rec)
        self.assertNotIn("supersecret", rec.getMessage())
        self.assertIn("***", rec.getMessage())


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.db = Database("", ":memory:")
        self.store = Store(self.db, default_volume=55)
        run(self.db.connect())
        run(self.store.init())

    def tearDown(self):
        run(self.db.close())

    def test_settings(self):
        async def go():
            s = await self.store.get_settings(1)
            self.assertEqual(s["default_volume"], 55)
            await self.store.update_settings(1, dj_only=1, dj_role_id=42, repeat_mode="queue")
            s = await self.store.get_settings(1)
            self.assertEqual((s["dj_only"], s["dj_role_id"], s["repeat_mode"]), (1, 42, "queue"))
            other = await self.store.get_settings(2)  # isolation between guilds
            self.assertEqual(other["dj_only"], 0)
            with self.assertRaises(ValueError):
                await self.store.update_settings(1, evil="x; DROP TABLE x")
            await self.store.reset_settings(1)
            self.assertEqual((await self.store.get_settings(1))["dj_only"], 0)
        run(go())

    def test_playlists_and_favorites(self):
        async def go():
            await self.store.create_playlist(7, "Road Trip")
            with self.assertRaises(ValueError):
                await self.store.create_playlist(7, "road trip")
            pl = await self.store.get_playlist(7, "ROAD TRIP")
            tracks = [Track(title=f"S{i}", url=f"https://x/{i}", id=str(i)) for i in range(3)]
            self.assertEqual(await self.store.add_playlist_tracks(pl["id"], tracks), 3)
            self.assertTrue(await self.store.remove_playlist_track(pl["id"], 1))
            self.assertFalse(await self.store.remove_playlist_track(pl["id"], 9))
            self.assertEqual([t.title for t in await self.store.playlist_tracks(pl["id"])], ["S0", "S2"])
            self.assertEqual((await self.store.list_playlists(7))[0]["tracks"], 2)
            self.assertEqual(await self.store.list_playlists(8), [])
            await self.store.rename_playlist(7, pl["id"], "Trip")
            await self.store.delete_playlist(pl["id"])
            self.assertEqual(await self.store.list_playlists(7), [])

            t = tracks[0]
            self.assertTrue(await self.store.add_favorite(7, t))
            self.assertFalse(await self.store.add_favorite(7, t))
            self.assertEqual(len(await self.store.list_favorites(7)), 1)
            self.assertTrue(await self.store.remove_favorite(7, 0))
        run(go())

    def test_history_stats_snapshots_blacklist(self):
        async def go():
            t = Track(title="Kesariya", url="https://x/k", uploader="Arijit", duration=200, id="k")
            await self.store.add_history(1, 5, t)
            await self.store.add_history(1, 5, t)
            stats = await self.store.user_stats(5)
            self.assertEqual((stats["plays"], stats["seconds"]), (2, 400))
            self.assertEqual(stats["top_artists"][0]["artist"], "Arijit")
            self.assertEqual(len(await self.store.recent_history(1, 5)), 2)
            self.assertEqual(await self.store.recent_history(2, 5), [])

            await self.store.save_snapshot(1, 10, 11, {"queue": [t.to_dict()]})
            await self.store.save_snapshot(1, 12, 11, {"queue": []})
            snaps = await self.store.load_snapshots(3600)
            self.assertEqual((len(snaps), snaps[0]["voice_channel_id"]), (1, 12))
            await self.store.delete_snapshot(1)
            self.assertEqual(await self.store.load_snapshots(3600), [])

            await self.store.add_blacklist(99, "user", "spam")
            self.assertIn(99, self.store.blacklist)
            self.assertTrue(await self.store.remove_blacklist(99))
            self.assertFalse(await self.store.remove_blacklist(99))
        run(go())

    def test_postgres_placeholder_rewrite(self):
        self.assertEqual(Database._pg_sql("SELECT * FROM t WHERE a = ? AND b = ?"), "SELECT * FROM t WHERE a = $1 AND b = $2")


if __name__ == "__main__":
    unittest.main()
