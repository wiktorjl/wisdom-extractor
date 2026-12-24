from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import youtube_transcript as yt  # noqa: E402
from youtube_transcript import TranscriptError  # noqa: E402

VIDEO_ID = "dQw4w9WgXcQ"


def cue(start, text, duration=2000):
    return {"start_ms": start, "duration_ms": duration, "text": text}


class VideoIdTests(unittest.TestCase):
    def test_recognizes_video_urls(self):
        for url in (
            f"https://www.youtube.com/watch?v={VIDEO_ID}",
            f"https://youtube.com/watch?v={VIDEO_ID}&t=42s&list=PL123",
            f"https://m.youtube.com/watch?feature=share&v={VIDEO_ID}",
            f"https://music.youtube.com/watch?v={VIDEO_ID}",
            f"https://youtu.be/{VIDEO_ID}?si=abc",
            f"https://www.youtube.com/shorts/{VIDEO_ID}",
            f"https://www.youtube.com/live/{VIDEO_ID}?feature=share",
            f"https://www.youtube.com/embed/{VIDEO_ID}",
            f"http://www.youtube.com/v/{VIDEO_ID}",
        ):
            with self.subTest(url=url):
                self.assertEqual(yt.video_id_from_url(url), VIDEO_ID)

    def test_rejects_other_urls(self):
        for url in (
            None, "", 5, "not a url", f"ftp://youtube.com/watch?v={VIDEO_ID}",
            "https://www.youtube.com/watch?v=short",
            "https://www.youtube.com/@channel",
            "https://www.youtube.com/playlist?list=PL123",
            f"https://notyoutube.com/watch?v={VIDEO_ID}",
            f"https://youtube.com.evil.example/watch?v={VIDEO_ID}",
            f"https://www.youtube.com/watch/extra?v={VIDEO_ID}",
        ):
            with self.subTest(url=url):
                self.assertIsNone(yt.video_id_from_url(url))


class NormalizeCuesTests(unittest.TestCase):
    def test_cleans_sorts_and_drops_sound_only_cues(self):
        cues = yt.normalize_cues([
            cue(5000, "second   line\n"),
            cue(0, "[Music]"),
            cue(1000, "it&#39;s the  first &amp; best"),
            cue(2000, "♪ ♪"),
            cue(3000, "(applause) [laughter]"),
            cue(4000, "   "),
        ])
        self.assertEqual([c["text"] for c in cues], ["it's the first & best", "second line"])
        self.assertEqual([c["start_ms"] for c in cues], [1000, 5000])

    def test_removes_sound_tags_inside_speech(self):
        cues = yt.normalize_cues([
            cue(0, "[Music] welcome back"),
            cue(1000, "it has always been easier than people think it [music] is,\u00a0\u00a0"),
            cue(2000, "[music]"),
            cue(3000, "[Speaker 2] and [FOREIGN] then"),
        ])
        self.assertEqual([c["text"] for c in cues], [
            "welcome back",
            "it has always been easier than people think it is,",
            "[Speaker 2] and then",
        ])

    def test_long_rows_of_music_notes_are_fast(self):
        notes = "♪" * 1990
        started = time.monotonic()
        cues = yt.normalize_cues([cue(0, notes + " la"), cue(1, notes), cue(2, "♪ " * 900 + "la"),
                                  cue(3, "♪ [Music] (laughs)♫")])
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual([c["start_ms"] for c in cues], [0, 2])

    def test_rejects_malformed_cues(self):
        for raw in (
            None, [], "text", [5], [{"text": 5}], [{"start_ms": 0}],
            [cue(-1, "x")], [cue(10 ** 400, "x")], [cue(True, "x")], [cue(float("nan"), "x")],
            [cue(0, "x", duration=-5)], [cue(0, "x" * (yt.MAX_CUE_CHARS + 1))],
            [cue(0, "[Music]")],
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(TranscriptError):
                    yt.normalize_cues(raw)

    def test_rejects_too_many_cues(self):
        with self.assertRaises(TranscriptError):
            yt.normalize_cues([cue(i, "x") for i in range(yt.MAX_CUES + 1)])


class TranscriptTextTests(unittest.TestCase):
    def test_short_punctuated_cues_share_a_line(self):
        text = yt.transcript_text(yt.normalize_cues([
            cue(0, "Hello everyone."), cue(2000, "Today we talk about soil."),
        ]))
        self.assertEqual(text, "Hello everyone. Today we talk about soil.")

    def test_breaks_at_speaker_changes_and_pauses(self):
        text = yt.transcript_text(yt.normalize_cues([
            cue(0, "So what got you started?"),
            cue(2000, ">> Honestly, my grandfather."),
            cue(4000, "He kept bees."),
            cue(20_000, "Anyway, back to the question."),
        ]))
        self.assertEqual(text.splitlines(), [
            "So what got you started?",
            "Honestly, my grandfather. He kept bees.",
            "Anyway, back to the question.",
        ])

    def test_long_punctuated_text_breaks_at_sentence_ends(self):
        sentence = "This sentence about compost is long enough to matter here."
        text = yt.transcript_text(yt.normalize_cues(
            [cue(i * 2000, sentence) for i in range(12)]))
        lines = text.splitlines()
        self.assertGreater(len(lines), 1)
        for line in lines:
            self.assertTrue(line.endswith("."))
            self.assertLessEqual(len(line), yt.SOFT_LINE_CHARS + len(sentence) + 1)

    def test_unpunctuated_text_is_cut_at_the_hard_limit(self):
        words = "and then we moved the hives up the hill because the clover was better"
        cues = yt.normalize_cues([cue(i * 2000, words) for i in range(60)])
        text = yt.transcript_text(cues)
        lines = text.splitlines()
        self.assertGreater(len(lines), 3)
        for line in lines:
            self.assertLessEqual(len(line), yt.HARD_LINE_CHARS + len(words) + 1)
        self.assertEqual(" ".join(lines), " ".join(c["text"] for c in cues))

    def test_speaker_marker_alone_is_skipped(self):
        text = yt.transcript_text(yt.normalize_cues([cue(0, "Yes."), cue(1000, ">>")]))
        self.assertEqual(text, "Yes.")


class BuildSourceTests(unittest.TestCase):
    def payload(self, **overrides):
        data = {
            "video_id": VIDEO_ID,
            "title": "Keeping  bees\nin cities",
            "channel": "Urban Apiary",
            "published": "2026-03-01",
            "duration_seconds": 3725,
            "language": "en",
            "caption_kind": "asr",
            "cues": [cue(0, "so today we are"), cue(2000, "talking about bees")],
        }
        data.update(overrides)
        return data

    def test_builds_text_context_and_metadata(self):
        source = yt.build_source(self.payload())
        self.assertEqual(source["text"], "so today we are talking about bees")
        self.assertEqual(source["title"], "Keeping  bees in cities")
        self.assertEqual(source["url"], f"https://www.youtube.com/watch?v={VIDEO_ID}")
        self.assertIn('YouTube video "Keeping  bees in cities"', source["context"])
        self.assertIn("channel (publisher): Urban Apiary", source["context"])
        self.assertIn("length: 1:02:05", source["context"])
        self.assertIn("speech recognition", source["context"])
        self.assertEqual(source["meta"], {
            "type": "youtube", "video_id": VIDEO_ID, "channel": "Urban Apiary",
            "language": "en", "caption_kind": "asr", "duration_seconds": 3725.0, "cues": 2,
        })

    def test_manual_captions_and_missing_metadata(self):
        source = yt.build_source({"video_id": VIDEO_ID, "caption_kind": "manual",
                                  "cues": [cue(0, "Hi.")], "duration_seconds": 75})
        self.assertIsNone(source["title"])
        self.assertIn("transcript of a YouTube video", source["context"])
        self.assertIn("length: 1:15", source["context"])
        self.assertNotIn("speech recognition", source["context"])

    def test_rejects_bad_requests(self):
        for overrides in (
            {"video_id": "short"}, {"video_id": None}, {"video_id": "../../etc/pas"},
            {"caption_kind": "robot"}, {"language": "en; drop"}, {"title": 5},
            {"duration_seconds": -1}, {"duration_seconds": True}, {"duration_seconds": "60"},
            {"cues": []}, {"cues": None},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(TranscriptError):
                    yt.build_source(self.payload(**overrides))
        with self.assertRaises(TranscriptError):
            yt.build_source(["not", "an", "object"])

    def test_transcript_error_is_a_value_error(self):
        self.assertTrue(issubclass(TranscriptError, ValueError))


if __name__ == "__main__":
    unittest.main()
