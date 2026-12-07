"""Hybrid music search.

1. ``parse_query`` understands English / Hindi / Hinglish requests locally (no paid API needed):
   artist aliases + typos, mood words, era words, "<song> <movie> wala" and "<artist> ka <mood> song".
2. A normal catalogue search is run for the generated queries.
3. ``score_candidates`` ranks results; ``decide`` plays automatically ONLY when one clear song matches,
   otherwise the user is asked to pick.
4. If an OpenAI-compatible endpoint is configured (optional), it is asked to rewrite hard queries.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Awaitable, Callable

from .models import Track

log = logging.getLogger("unlogical.search")

# --------------------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------------------

ARTISTS: dict[str, tuple[str, ...]] = {
    "Arijit Singh": ("arijit", "arjit", "arijeet", "arijit singh", "arjit singh", "अरिजीत", "अरिजीत सिंह"),
    "Salman Khan": ("salman", "salman khan", "salmaan", "sallu bhai", "सलमान", "सलमान खान"),
    "Shah Rukh Khan": ("srk", "shahrukh", "shah rukh", "sharukh", "shahrukh khan", "शाहरुख", "शाहरुख खान"),
    "Aamir Khan": ("aamir khan", "amir khan", "aamir", "आमिर खान"),
    "Akshay Kumar": ("akshay kumar", "akshay", "अक्षय कुमार"),
    "Hrithik Roshan": ("hrithik", "hritik", "hrithik roshan"),
    "Ranbir Kapoor": ("ranbir", "ranbir kapoor"),
    "Kumar Sanu": ("kumar sanu", "kumar shanu", "sanu", "कुमार सानू"),
    "Udit Narayan": ("udit narayan", "udit", "उदित नारायण"),
    "Alka Yagnik": ("alka yagnik", "alka", "अलका याज्ञनिक"),
    "Lata Mangeshkar": ("lata", "lata mangeshkar", "लता मंगेशकर"),
    "Kishore Kumar": ("kishore kumar", "kishore", "किशोर कुमार"),
    "Mohammed Rafi": ("rafi", "mohd rafi", "mohammad rafi", "mohammed rafi", "मोहम्मद रफ़ी"),
    "Mukesh": ("mukesh",),
    "Sonu Nigam": ("sonu nigam", "sonu", "सोनू निगम"),
    "Shreya Ghoshal": ("shreya ghoshal", "shreya", "श्रेया घोषाल"),
    "Atif Aslam": ("atif aslam", "atif", "आतिफ असलम"),
    "Jubin Nautiyal": ("jubin nautiyal", "jubin", "जुबिन नौटियाल"),
    "Darshan Raval": ("darshan raval", "darshan"),
    "B Praak": ("b praak", "bpraak", "praak"),
    "Neha Kakkar": ("neha kakkar", "neha", "नेहा कक्कड़"),
    "Badshah": ("badshah", "बादशाह"),
    "Yo Yo Honey Singh": ("honey singh", "yo yo honey singh", "yoyo honey singh", "हनी सिंह"),
    "Diljit Dosanjh": ("diljit", "diljeet", "diljit dosanjh", "दिलजीत"),
    "AP Dhillon": ("ap dhillon", "a p dhillon"),
    "Sidhu Moose Wala": ("sidhu moose wala", "sidhu moosewala", "moose wala", "moosewala", "sidhu"),
    "Karan Aujla": ("karan aujla", "aujla"),
    "Guru Randhawa": ("guru randhawa", "randhawa"),
    "Mika Singh": ("mika singh", "mika"),
    "KK": ("kk", "krishnakumar kunnath", "केके"),
    "Armaan Malik": ("armaan malik", "arman malik", "armaan"),
    "Pritam": ("pritam",),
    "A. R. Rahman": ("ar rahman", "a r rahman", "rahman", "ए आर रहमान"),
    "Vishal Mishra": ("vishal mishra",),
    "Kailash Kher": ("kailash kher", "kailash"),
    "Sunidhi Chauhan": ("sunidhi chauhan", "sunidhi"),
    "Asha Bhosle": ("asha bhosle", "asha"),
    "Rahat Fateh Ali Khan": ("rahat fateh ali khan", "rahat fateh ali", "rahat"),
    "Nusrat Fateh Ali Khan": ("nusrat fateh ali khan", "nusrat"),
    "Mohit Chauhan": ("mohit chauhan",),
    "Shaan": ("shaan",),
    "Sukhwinder Singh": ("sukhwinder singh", "sukhwinder"),
    "Anuv Jain": ("anuv jain", "anuv"),
    "Prateek Kuhad": ("prateek kuhad", "prateek"),
    "Ankit Tiwari": ("ankit tiwari",),
    "Jasleen Royal": ("jasleen royal", "jasleen"),
    "Taylor Swift": ("taylor swift", "taylor"),
    "Ed Sheeran": ("ed sheeran", "sheeran"),
    "The Weeknd": ("the weeknd", "weeknd"),
    "Justin Bieber": ("justin bieber", "bieber"),
    "Dua Lipa": ("dua lipa",),
    "Eminem": ("eminem",),
    "Coldplay": ("coldplay",),
    "Imagine Dragons": ("imagine dragons",),
    "Billie Eilish": ("billie eilish", "billie"),
    "Arctic Monkeys": ("arctic monkeys",),
    "Post Malone": ("post malone",),
}

MOODS: dict[str, tuple[str, ...]] = {
    "sad": ("sad", "udaas", "udas", "dard", "dardbhare", "dardbhara", "broken", "heartbreak", "bewafa", "judai",
            "rona", "gam", "gum", "सैड", "उदास", "दर्द", "दुखी"),
    "romantic": ("romantic", "romance", "love", "pyar", "pyaar", "ishq", "mohabbat", "prem", "romantik",
                 "रोमांटिक", "प्यार", "इश्क़", "इश्क"),
    "party": ("party", "dance", "nacho", "club", "dj", "parti", "पार्टी"),
    "chill": ("chill", "lofi", "lo-fi", "relax", "relaxing", "sukoon", "calm", "सुकून"),
    "motivational": ("motivational", "motivation", "josh", "gym", "workout", "inspirational", "जोश"),
    "bhajan": ("bhajan", "devotional", "aarti", "bhakti", "भजन", "आरती"),
    "wedding": ("shaadi", "wedding", "vivah", "शादी"),
    "rain": ("barish", "baarish", "rain", "monsoon", "बारिश"),
    "friendship": ("dosti", "friendship", "yaari", "दोस्ती"),
}
def _norm_keys(words):
    return {unicodedata.normalize("NFKC", w).lower() for w in words}


MOOD_WORDS = {unicodedata.normalize("NFKC", w).lower(): mood for mood, words in MOODS.items() for w in words}
MOOD_PHRASE = {"sad": "sad", "romantic": "romantic", "party": "party", "chill": "chill lofi", "motivational": "motivational",
               "bhajan": "bhajan", "wedding": "wedding", "rain": "rain", "friendship": "friendship"}

ERA_WORDS = {
    "purana": "old", "purane": "old", "puraana": "old", "puraane": "old", "old": "old", "oldies": "old",
    "retro": "old", "classic": "old", "golden": "old", "पुराना": "old", "पुराने": "old",
    "90s": "90s", "90's": "90s", "nineties": "90s", "80s": "80s", "70s": "70s", "2000s": "2000s",
    "naya": "new", "naye": "new", "new": "new", "latest": "new", "नया": "new", "नए": "new",
}
ERA_WORDS = {unicodedata.normalize("NFKC", k).lower(): v for k, v in ERA_WORDS.items()}
ERA_PHRASE = {"old": "old", "90s": "90s", "80s": "80s", "70s": "70s", "2000s": "2000s", "new": "latest"}

GENERIC_WORDS = {
    "song", "songs", "gana", "gaana", "gane", "gaane", "geet", "track", "tracks", "music", "audio", "play",
    "sunao", "sunaao", "sunaiye", "suna", "sunana", "bajao", "baja", "bajaao", "bajana", "chalao", "chala",
    "laga", "lagao", "lagado", "lagana", "please", "plz", "pls", "bhai", "bro", "yaar", "mujhe", "mujhko",
    "गाना", "गाने", "गीत", "सुनाओ", "बजाओ", "चलाओ", "लगाओ",
}
GENERIC_WORDS = _norm_keys(GENERIC_WORDS)
# Only meaningful when the sentence already has structure (artist / mood / era / generic word).
CONNECTORS = {"ka", "ki", "ke", "ko", "wala", "wali", "wale", "vala", "vali", "vale", "ek", "koi", "का", "की", "के",
              "वाला", "वाली", "वाले", "एक"}
CONNECTORS = _norm_keys(CONNECTORS)
MOVIE_MARKERS = _norm_keys({"wala", "wali", "wale", "vala", "vali", "vale", "वाला", "वाली", "वाले"})

NOISE_WORDS = {
    "official", "video", "audio", "lyrical", "lyrics", "lyric", "full", "song", "hd", "4k", "1080p", "feat", "ft",
    "from", "movie", "film", "music", "new", "latest", "hindi", "version", "with", "the", "a", "an", "of", "and",
    "t-series", "tseries", "records", "original", "soundtrack", "ost", "visualizer", "visualiser", "mv", "m/v",
}
PENALTY_WORDS = (
    "cover", "remix", "slowed", "reverb", "karaoke", "instrumental", "8d", "sped", "mashup", "jukebox", "nonstop",
    "non-stop", "live", "unplugged", "reaction", "tutorial", "status", "shorts", "ringtone", "trailer", "teaser",
    "reprise", "lofi", "lo-fi", "mix", "dj",
)
OFFICIAL_HINTS = (
    "t-series", "t series", "tseries", "zee music", "sony music", "saregama", "tips official", "tips music",
    "eros now", "yrf", "think music", "speed records", "white hill", "times music", "lahari", "venus", "vevo",
    "- topic", "official", "t-series",
)


# --------------------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------------------

def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub(r"[“”\"„]", " ", text)
    text = re.sub(r"[‘’`´]", "'", text)
    return re.sub(r"\s+", " ", text).strip()


_W = r"(?:[^\W_]|[\u0900-\u097F])"  # letters/digits plus the whole Devanagari block (matras are not \w)
_TOKEN_RE = re.compile(rf"{_W}+(?:['’\-.]{_W}+)*", re.UNICODE)


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(normalize(text))


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def clean_title(title: str) -> str:
    """Strip brackets and noise so 'Kesariya (Full Video) | Brahmastra' compares well with 'kesariya brahmastra'."""
    text = normalize(title)
    text = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", text)
    tokens = [t for t in tokenize(text) if t not in NOISE_WORDS]
    return " ".join(tokens)


def _build_alias_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for canon, aliases in ARTISTS.items():
        for alias in (canon, *aliases):
            index[normalize(alias)] = canon
    return index


ALIAS_INDEX = _build_alias_index()
_FUZZY_ALIASES = [a for a in ALIAS_INDEX if len(a) >= 5 and a.isascii()]


@lru_cache(maxsize=4096)
def match_artist(phrase: str) -> str | None:
    phrase = normalize(phrase)
    if phrase in ALIAS_INDEX:
        return ALIAS_INDEX[phrase]
    if len(phrase) < 5 or not phrase.isascii():
        return None
    best, best_score = None, 0.0
    for alias in _FUZZY_ALIASES:
        if abs(len(alias) - len(phrase)) > 3:
            continue
        score = similarity(phrase, alias)
        if score > best_score:
            best, best_score = alias, score
    if best and best_score >= 0.85:
        return ALIAS_INDEX[best]
    return None


# --------------------------------------------------------------------------------------
# Query parsing
# --------------------------------------------------------------------------------------

@dataclass
class ParsedQuery:
    raw: str
    title_terms: list[str] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)
    movie: str | None = None
    mood: str | None = None
    era: str | None = None
    queries: list[str] = field(default_factory=list)
    vague: bool = False       # user described a kind of song, not a specific one
    lyric_like: bool = False  # long free text; probably lyrics / a description
    structured: bool = False  # some Hinglish structure was recognised
    wants_variant: bool = False  # user explicitly asked for remix/live/etc.

    @property
    def needs_ai(self) -> bool:
        return self.lyric_like or (self.vague and not self.artists)

    @property
    def title(self) -> str:
        return " ".join(self.title_terms)

    @property
    def summary(self) -> str:
        bits = []
        if self.title:
            bits.append(f"title≈“{self.title}”")
        if self.artists:
            bits.append("artist: " + ", ".join(self.artists))
        if self.movie:
            bits.append(f"movie: {self.movie}")
        if self.mood:
            bits.append(f"mood: {self.mood}")
        if self.era:
            bits.append(f"era: {self.era}")
        return " · ".join(bits)


def parse_query(raw: str) -> ParsedQuery:
    raw = (raw or "").strip()
    toks = tokenize(raw)
    parsed = ParsedQuery(raw=raw)
    if not toks:
        return parsed

    used = [False] * len(toks)
    lowered_raw = normalize(raw)
    parsed.wants_variant = any(w in toks for w in PENALTY_WORDS)

    # 1) artists (longest window first so "arijit singh" beats "arijit")
    for size in (3, 2, 1):
        for i in range(0, len(toks) - size + 1):
            if any(used[i:i + size]):
                continue
            canon = match_artist(" ".join(toks[i:i + size]))
            if canon:
                if canon not in parsed.artists:
                    parsed.artists.append(canon)
                for j in range(i, i + size):
                    used[j] = True

    # 2) moods / eras / generic words
    generic_hit = False
    for i, tok in enumerate(toks):
        if used[i]:
            continue
        if tok in MOOD_WORDS:
            parsed.mood = parsed.mood or MOOD_WORDS[tok]
            used[i] = True
        elif tok in ERA_WORDS:
            parsed.era = parsed.era or ERA_WORDS[tok]
            used[i] = True
        elif tok in GENERIC_WORDS:
            generic_hit = True
            used[i] = True

    has_marker = any(t in MOVIE_MARKERS for t in toks)
    parsed.structured = bool(parsed.artists or parsed.mood or parsed.era or generic_hit or has_marker)

    if not parsed.structured:
        # Plain song name (or lyric text). Keep everything: titles legitimately contain words like "ki"/"ke".
        parsed.title_terms = [t for t in toks]
        if len(toks) >= 5:
            parsed.lyric_like = True
            parsed.queries = [raw, f"{raw} lyrics"]
        else:
            parsed.queries = [raw]
        return parsed

    # 3) structured: handle "<song> <movie> wala"
    movie_tokens: list[str] = []
    for i, tok in enumerate(toks):
        if tok in MOVIE_MARKERS:
            used[i] = True
            left = [j for j in range(i) if not used[j] and toks[j] not in CONNECTORS]
            if left:
                if len(left) == 1:
                    movie_tokens = [toks[left[0]]]
                    used[left[0]] = True
                elif len(left) == 2:
                    movie_tokens = [toks[left[1]]]
                    used[left[1]] = True
                # 3+ tokens: ambiguous ("kal ho na ho wala") -> keep them all as title/movie text
            break

    # connector words are dropped only because the sentence is structured
    leftovers = [t for i, t in enumerate(toks) if not used[i] and t not in CONNECTORS]
    parsed.title_terms = leftovers
    if movie_tokens:
        parsed.movie = " ".join(movie_tokens)

    subject = parsed.artists[0] if parsed.artists else ""
    era = ERA_PHRASE.get(parsed.era or "", "")
    mood = MOOD_PHRASE.get(parsed.mood or "", "")

    if parsed.title_terms:
        base = " ".join(parsed.title_terms)
        specific = " ".join(x for x in (base, subject, parsed.movie or "") if x)
        parsed.queries = [f"{specific} song".strip()]
        if specific != base:
            parsed.queries.append(f"{base} song")
    else:
        parsed.vague = True
        anchor = subject or (parsed.movie or "")
        phrase = " ".join(x for x in (era, anchor, mood, "songs") if x)
        parsed.queries = [phrase]
        if era == "old" and anchor:
            parsed.queries.append(" ".join(x for x in ("90s", anchor, mood, "songs") if x))
        if not anchor and not mood and not era:
            parsed.queries = [lowered_raw]
    return parsed


# --------------------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------------------

@dataclass
class Scored:
    track: Track
    score: float
    recall: float


def _term_matches(term: str, cand_tokens: list[str]) -> bool:
    if term in cand_tokens:
        return True
    if len(term) >= 4:
        return any(abs(len(c) - len(term)) <= 2 and similarity(term, c) >= 0.8 for c in cand_tokens)
    return False


def score_candidate(parsed: ParsedQuery, track: Track, rank: int) -> Scored:
    title_clean = clean_title(track.title)
    uploader = normalize(track.uploader or "")
    cand_tokens = tokenize(title_clean) + tokenize(uploader)
    cand_text = f"{title_clean} {uploader}"

    terms = [t for t in parsed.title_terms if t not in NOISE_WORDS] or parsed.title_terms
    if terms:
        hits = sum(1 for t in terms if _term_matches(t, cand_tokens))
        recall = hits / len(terms)
    else:
        recall = 0.0
    title_tokens = tokenize(title_clean)
    precision = 0.0
    if title_tokens and terms:
        precision = sum(1 for t in title_tokens if any(_term_matches(q, [t]) for q in terms)) / len(title_tokens)

    extra = 0.0
    wanted = [normalize(a) for a in parsed.artists] + ([normalize(parsed.movie)] if parsed.movie else [])
    if wanted:
        got = 0
        for item in wanted:
            parts = tokenize(item)
            if parts and sum(1 for p in parts if _term_matches(p, cand_tokens)) / len(parts) >= 0.6:
                got += 1
        extra = got / len(wanted)

    official = 1.0 if any(h in uploader or h in normalize(track.title) for h in OFFICIAL_HINTS) else 0.0
    rank_bonus = {0: 0.06, 1: 0.03}.get(rank, 0.0)

    penalty = 0.0
    if not parsed.wants_variant:
        lowered = normalize(track.title)
        lowered_tokens = set(tokenize(lowered))
        for word in PENALTY_WORDS:
            if word in lowered_tokens or (" " in word and word in lowered):
                penalty += 0.12
        penalty = min(penalty, 0.3)

    if terms:
        score = 0.62 * recall + 0.10 * min(1.0, 2 * precision) + 0.10 * extra + 0.10 * official + rank_bonus - penalty
    else:  # vague request: artist / movie match matters most
        score = 0.55 * extra + 0.20 * official + 0.15 + rank_bonus - penalty
    return Scored(track=track, score=max(0.0, min(1.0, score)), recall=recall)


def rank_candidates(parsed: ParsedQuery, tracks: list[Track]) -> list[Scored]:
    seen: set[str] = set()
    unique: list[Track] = []
    for t in tracks:
        key = t.uid
        if key in seen:
            continue
        seen.add(key)
        unique.append(t)

    # Prefer real songs over hour-long compilations and live streams, unless that leaves nothing.
    max_len = 600 if parsed.vague else 900
    song_like = [t for t in unique if t.duration and 45 <= t.duration <= max_len]
    if parsed.wants_variant:
        song_like = [t for t in unique if t.duration and t.duration >= 45] or song_like
    pool = song_like or [t for t in unique if t.duration] or unique

    scored = [score_candidate(parsed, t, i) for i, t in enumerate(pool)]
    scored.sort(key=lambda s: s.score, reverse=True)
    return scored


@dataclass
class SearchOutcome:
    kind: str  # "play" | "choose" | "none"
    items: list[Track] = field(default_factory=list)
    parsed: ParsedQuery | None = None
    ai_used: bool = False
    note: str = ""


def same_song(a: str, b: str) -> bool:
    """Two cleaned titles describe the same song when one's words are (mostly) contained in the other."""
    ta, tb = set(tokenize(a)), set(tokenize(b))
    if not ta or not tb:
        return False
    containment = len(ta & tb) / min(len(ta), len(tb))
    return containment >= 0.7 or similarity(a, b) >= 0.75


def decide(parsed: ParsedQuery, scored: list[Scored], limit_choose: int = 8) -> SearchOutcome:
    if not scored:
        return SearchOutcome("none", parsed=parsed)
    top = scored[0]
    choose = SearchOutcome("choose", [s.track for s in scored[:limit_choose]], parsed)
    if parsed.vague or parsed.lyric_like:
        return choose
    if top.recall < 0.99 or top.score < 0.62:
        return choose
    top_title = clean_title(top.track.title)
    for other in scored[1:]:
        if top.score - other.score > 0.08:
            break
        if not same_song(top_title, clean_title(other.track.title)):
            return choose  # a different song is nearly as good -> ask
    return SearchOutcome("play", [top.track], parsed)


# --------------------------------------------------------------------------------------
# Optional AI enhancement (any OpenAI-compatible /chat/completions endpoint)
# --------------------------------------------------------------------------------------

AI_SYSTEM_PROMPT = (
    "You convert messy music requests written in English, Hindi, Hinglish or Roman Hindi into search hints. "
    "Reply with JSON only, no prose: "
    '{"queries": [up to 3 short YouTube search strings], "title": string or null, "artist": string or null, '
    '"movie": string or null, "specific": true if the user wants one specific song else false}. '
    "Fix misspellings. Never invent songs; if unsure set specific=false and give descriptive queries."
)


@dataclass
class AiHint:
    queries: list[str]
    title: str | None
    artist: str | None
    movie: str | None
    specific: bool


def _clean_ai_str(value: object, limit: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    value = re.sub(r"[\x00-\x1f]", " ", value).strip()
    return value[:limit] if value else None


def parse_ai_response(text: str) -> AiHint | None:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    queries = [q for q in (_clean_ai_str(x) for x in (data.get("queries") or [])[:3]) if q]
    title, artist, movie = (_clean_ai_str(data.get(k)) for k in ("title", "artist", "movie"))
    if not queries and not title:
        return None
    return AiHint(queries, title, artist, movie, bool(data.get("specific")))


class AiEnhancer:
    def __init__(self, session, api_key: str, base_url: str, model: str) -> None:
        self._session = session
        self._key = api_key
        self._url = f"{base_url}/chat/completions"
        self._model = model

    async def suggest(self, raw: str) -> AiHint | None:
        payload = {
            "model": self._model,
            "temperature": 0,
            "max_tokens": 200,
            "messages": [
                {"role": "system", "content": AI_SYSTEM_PROMPT},
                {"role": "user", "content": raw[:200]},
            ],
        }
        try:
            async with self._session.post(
                self._url,
                json=payload,
                headers={"Authorization": f"Bearer {self._key}"},
                timeout=_timeout(10),
            ) as resp:
                if resp.status != 200:
                    log.warning("AI enhancer returned HTTP %s", resp.status)
                    return None
                data = await resp.json(content_type=None)
            content = data["choices"][0]["message"]["content"]
        except (asyncio.TimeoutError, KeyError, IndexError, TypeError, ValueError) as exc:
            log.warning("AI enhancer failed: %s", type(exc).__name__)
            return None
        except Exception as exc:  # noqa: BLE001 - network errors must never break /play
            log.warning("AI enhancer error: %s", type(exc).__name__)
            return None
        return parse_ai_response(content)


def _timeout(seconds: float):
    import aiohttp

    return aiohttp.ClientTimeout(total=seconds)


# --------------------------------------------------------------------------------------
# Orchestrator
# --------------------------------------------------------------------------------------

SearchFn = Callable[[str, int], Awaitable[list[Track]]]


class SmartSearch:
    def __init__(self, search_fn: SearchFn, ai: AiEnhancer | None = None) -> None:
        self._search = search_fn
        self._ai = ai

    async def _gather(self, queries: list[str], per_query: int = 8) -> list[Track]:
        queries = list(dict.fromkeys(q for q in queries if q))[:2]
        results = await asyncio.gather(*(self._search(q, per_query) for q in queries), return_exceptions=True)
        tracks: list[Track] = []
        errors: list[BaseException] = []
        for res in results:
            if isinstance(res, BaseException):
                errors.append(res)
            else:
                tracks.extend(res or [])  # a misbehaving search function may return None
        if not tracks and errors:
            raise errors[0]
        return tracks

    async def find(self, raw: str, *, force_choose: bool = False) -> SearchOutcome:
        """Search and decide. ``force_choose`` never auto-plays: the caller always shows a picker."""
        parsed = parse_query(raw)
        if not parsed.queries:
            return SearchOutcome("none", parsed=parsed)

        tracks = await self._gather(parsed.queries)
        scored = rank_candidates(parsed, tracks)
        outcome = decide(parsed, scored)

        wants_ai = self._ai is not None and (
            outcome.kind == "none" or parsed.needs_ai or (outcome.kind == "choose" and not parsed.vague)
        )
        if wants_ai:
            hint = await self._ai.suggest(raw)  # type: ignore[union-attr]
            if hint is not None:
                enhanced = ParsedQuery(raw=raw, structured=True)
                if hint.title:
                    enhanced.title_terms = tokenize(hint.title)
                if hint.artist:
                    enhanced.artists = [match_artist(hint.artist) or hint.artist]
                enhanced.movie = hint.movie
                enhanced.vague = not (hint.specific and hint.title)
                enhanced.queries = hint.queries or [" ".join(x for x in (hint.title, hint.artist, "song") if x)]
                more = await self._gather(enhanced.queries)
                scored = rank_candidates(enhanced, tracks + more)
                outcome = decide(enhanced, scored)
                outcome.ai_used = True

        if force_choose and outcome.kind == "play":
            outcome = SearchOutcome("choose", [s.track for s in scored[:8]], outcome.parsed, outcome.ai_used)
        return outcome
