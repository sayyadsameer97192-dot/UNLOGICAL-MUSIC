import asyncio
import unittest

from unlogical.models import Track
from unlogical.smart_search import (
    SmartSearch,
    clean_title,
    decide,
    match_artist,
    parse_ai_response,
    parse_query,
    rank_candidates,
)


def T(title, uploader="T-Series", duration=240, vid=None):
    return Track(title=title, url=f"https://youtu.be/{vid or title}", uploader=uploader, duration=duration, id=vid or title)


class ParseTests(unittest.TestCase):
    def test_artist_mood(self):
        p = parse_query("Arijit ka sad song")
        self.assertEqual(p.artists, ["Arijit Singh"])
        self.assertEqual(p.mood, "sad")
        self.assertTrue(p.vague)
        self.assertEqual(p.queries[0], "Arijit Singh sad songs")

    def test_era_actor_mood(self):
        p = parse_query("purana Salman Khan romantic song")
        self.assertEqual((p.artists, p.mood, p.era), (["Salman Khan"], "romantic", "old"))
        self.assertTrue(p.vague)
        self.assertEqual(p.queries[0], "old Salman Khan romantic songs")

    def test_movie_wala(self):
        p = parse_query("Kesariya Brahmastra wala")
        self.assertEqual(p.title_terms, ["kesariya"])
        self.assertEqual(p.movie, "brahmastra")
        self.assertFalse(p.vague)
        self.assertEqual(p.queries[0], "kesariya brahmastra song")

    def test_typo_artist(self):
        self.assertEqual(match_artist("arjit singh"), "Arijit Singh")
        self.assertEqual(match_artist("arijeet"), "Arijit Singh")
        self.assertEqual(match_artist("shahrukh khan"), "Shah Rukh Khan")
        self.assertIsNone(match_artist("kesariya"))
        p = parse_query("arjit sing kesariya")
        self.assertEqual(p.artists, ["Arijit Singh"])
        self.assertEqual(p.title_terms, ["kesariya"])

    def test_titles_with_connectors_are_untouched(self):
        for title in ("Dil Ke Paas", "Mere Sapno Ki Rani", "Ek Ladki Ko Dekha", "Tum Hi Ho"):
            p = parse_query(title)
            self.assertFalse(p.structured, title)
            self.assertEqual(p.queries[0], title)

    def test_devanagari(self):
        p = parse_query("अरिजीत सिंह का सैड गाना")
        self.assertEqual(p.artists, ["Arijit Singh"])
        self.assertEqual(p.mood, "sad")
        self.assertTrue(p.vague)

    def test_lyrics_like(self):
        p = parse_query("jis gaane me kehte hain tere bina jeena nahi")
        self.assertTrue(p.lyric_like or p.structured)

    def test_empty(self):
        self.assertEqual(parse_query("   ").queries, [])

    def test_clean_title(self):
        self.assertEqual(clean_title("Kesariya (Full Video) | Brahmastra"), "kesariya | brahmastra".replace("|", "").replace("  ", " ").strip())


class RankTests(unittest.TestCase):
    def test_clear_match_plays(self):
        p = parse_query("kesariya")
        cands = [
            T("Kesariya (Full Video) Brahmastra | Ranbir Kapoor, Alia Bhatt | Arijit Singh", vid="a"),
            T("Kesariya - Official Audio", uploader="Sony Music India", vid="b"),
            T("Kesariya Tera Ishq Hai Piya (Slowed + Reverb)", uploader="LoFi Guy", vid="c"),
            T("Kesariya Lofi remix", uploader="Chill", vid="d"),
        ]
        out = decide(p, rank_candidates(p, cands))
        self.assertEqual(out.kind, "play")
        self.assertIn(out.items[0].id, ("a", "b"))

    def test_different_songs_ask(self):
        p = parse_query("tum")
        cands = [T("Tum Hi Ho - Aashiqui 2", vid="a"), T("Tum Se Hi - Jab We Met", vid="b"), T("Tum Mile", vid="c")]
        self.assertEqual(decide(p, rank_candidates(p, cands)).kind, "choose")

    def test_vague_always_asks(self):
        p = parse_query("Arijit ka sad song")
        cands = [T("Tum Hi Ho - Arijit Singh", vid="a"), T("Channa Mereya - Arijit Singh", vid="b")]
        out = decide(p, rank_candidates(p, cands))
        self.assertEqual(out.kind, "choose")
        self.assertEqual(len(out.items), 2)

    def test_compilations_dropped(self):
        p = parse_query("Arijit ka sad song")
        cands = [T("Best of Arijit Singh Sad Songs JUKEBOX", duration=3600, vid="long"), T("Agar Tum Saath Ho - Arijit Singh", vid="s")]
        out = decide(p, rank_candidates(p, cands))
        self.assertEqual([t.id for t in out.items], ["s"])

    def test_none(self):
        self.assertEqual(decide(parse_query("zzzz"), []).kind, "none")

    def test_movie_hint_prefers_matching_movie(self):
        p = parse_query("Kesariya Brahmastra wala")
        cands = [T("Kesariya Cover - Someone", uploader="Singer", vid="x"), T("Kesariya (From Brahmastra)", uploader="Sony Music India", vid="y")]
        ranked = rank_candidates(p, cands)
        self.assertEqual(ranked[0].track.id, "y")


class OrchestratorTests(unittest.TestCase):
    def test_find_with_fake_search(self):
        async def fake(query, limit):
            return [T("Kesariya (From Brahmastra)", uploader="Sony Music India", vid="y")]

        out = asyncio.run(SmartSearch(fake).find("kesariya brahmastra wala"))
        self.assertEqual(out.kind, "play")

    def test_ai_hint_used_when_unsure(self):
        calls = []

        async def fake(query, limit):
            calls.append(query)
            if "tum hi ho" in query.lower():
                return [T("Tum Hi Ho - Aashiqui 2 Arijit Singh", vid="th")]
            return [T("Random Thing", vid="r1"), T("Another Thing", vid="r2")]

        class FakeAI:
            async def suggest(self, raw):
                from unlogical.smart_search import AiHint
                return AiHint(["Tum Hi Ho Arijit Singh"], "Tum Hi Ho", "Arijit Singh", None, True)

        out = asyncio.run(SmartSearch(fake, FakeAI()).find("woh gaana jisme tere bina jeena nahi hai hindi"))
        self.assertTrue(out.ai_used)
        self.assertEqual(out.items[0].id, "th")

    def test_parse_ai_response(self):
        hint = parse_ai_response('```json\n{"queries": ["a", "b"], "title": "T", "artist": null, "specific": true}\n```')
        self.assertEqual(hint.queries, ["a", "b"])
        self.assertIsNone(parse_ai_response("not json"))
        self.assertIsNone(parse_ai_response('{"queries": [], "title": null}'))


if __name__ == "__main__":
    unittest.main()
