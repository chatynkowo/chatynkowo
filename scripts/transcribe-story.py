#!/usr/bin/env python3
"""Drafts the text of a tale from its recording, for proofreading.

usage: scripts/transcribe-story.py RECORDING [-o FILE] [--language CODE] [--threads N]

    scripts/transcribe-story.py packages/content/public/assets/stories/pl/tupak.mp3

The first run installs what the script needs, and later runs reuse it:

  - a Python environment of its own with faster-whisper, outside the
    repository, in ~/.cache/chatynkowo-stt (CHATYNKOWO_STT_HOME moves it);
  - the Whisper large-v3 model, about 3 GB, which faster-whisper downloads
    into the Hugging Face cache at the first transcription.

ffmpeg and Python's venv module are not installed by the script: it says how
to get them when they are missing.

The recording is transcribed twice with different settings, because the two
runs make different mistakes: once with voice detection and with each
sentence read in the context of the previous ones, once without either. The
first run is the text. Every place where the second one heard something else
is marked, and so is every word the model itself was unsure of:

    [?word]         the model was not sure of this word
    [?one / other]  the runs heard different things (a dash: one heard nothing)

Lines the model invents over the music at the edges of a recording
("subtitles by ...") are dropped, a sentence repeated in a loop is kept once,
and a new paragraph starts where the narrator pauses after a sentence.

The result is a draft. On tales whose text was known the marks caught about
half of the real mistakes, so the whole text has to be read against the
recording, names and place names first.
"""
import argparse
import difflib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
COTTAGES = REPO / "packages" / "content" / "public" / "cottages"

STT_HOME = Path(
    os.environ.get("CHATYNKOWO_STT_HOME")
    or Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "chatynkowo-stt"
)
VENV = STT_HOME / "venv"
# The releases the settings below were tuned and checked with.
REQUIREMENTS = ("faster-whisper==1.2.1", "ctranslate2==4.9.3")

MODEL = "large-v3"
# 8-bit weights on the processor: float32 took twice as long and heard the
# tales it was tried on no better.
COMPUTE_TYPE = "int8"
BEAM_SIZE = 5
# The source language of the content; packages/core/src/languages.ts has the rest.
DEFAULT_LANGUAGE = "pl"
# A first line that tells the model what it is listening to, and how the
# project's name is spelled.
PROMPTS = {
    "pl": "Chatynkowo. Bajka o elfie i jego chatynce.",
    "en": "Chatynkowo. A tale about an elf and its cottage.",
}
# (what the run is, voice detection, each sentence in the context of the previous ones)
RUNS = (
    ("with voice detection, in context", True, True),
    ("without voice detection, sentence by sentence", False, False),
)

LOW_CONFIDENCE = 0.5  # words below it get a mark even when both runs agree
PAUSE = 0.6           # a silence this long (seconds) after a sentence starts a new paragraph
SENTENCE_ENDS = (".", "?", "!", "…")
# Lines Whisper invents over music or silence at the edges of a recording.
INVENTED = re.compile(
    r"napisy|transkrypcj|tłumaczeni|(dziękuj\w*|dzięki) za (uwagę|oglądanie)|subskryb|"
    r"subtitles|subscribe|thank(s| you) for watching|\.com|www\.|amara",
    re.I,
)

FFMPEG_MISSING = """ffmpeg is not installed; it decodes the recording.
  Debian, Ubuntu:  sudo apt install ffmpeg
  macOS:           brew install ffmpeg"""
VENV_MISSING = """Python could not create a virtual environment.
  Debian, Ubuntu:  sudo apt install python3-venv"""


def say(message):
    print(message, file=sys.stderr, flush=True)


# Installation -------------------------------------------------------------

def venv_python():
    if os.name == "nt":
        return VENV / "Scripts" / "python.exe"
    return VENV / "bin" / "python"


def in_own_environment():
    return Path(sys.prefix).resolve() == VENV.resolve()


def install():
    """The script's own environment with the pinned packages; a no-op once it is there."""
    installed = VENV / "installed.txt"
    wanted = "\n".join(REQUIREMENTS) + "\n"
    if not venv_python().exists():
        say(f"Creating the Python environment in {VENV}")
        STT_HOME.mkdir(parents=True, exist_ok=True)
        if subprocess.run([sys.executable, "-m", "venv", str(VENV)]).returncode != 0:
            # A half-made environment would pass for a finished one next time.
            shutil.rmtree(VENV, ignore_errors=True)
            sys.exit(VENV_MISSING)
    if not installed.exists() or installed.read_text(encoding="utf-8") != wanted:
        say("Installing " + ", ".join(REQUIREMENTS))
        subprocess.run([str(venv_python()), "-m", "pip", "install", "--quiet", *REQUIREMENTS], check=True)
        installed.write_text(wanted, encoding="utf-8")


# Transcription ------------------------------------------------------------

def decode(recording):
    """16 kHz mono float32 samples through ffmpeg: the decoder bundled with
    this faster-whisper release fails on the PyAV it installs."""
    import numpy

    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(recording), "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
        check=True,
        capture_output=True,
    ).stdout
    return numpy.frombuffer(raw, dtype=numpy.float32)


def transcribe(model, samples, language, voice_detection, in_context):
    """The segments of one run, each with its words, their times and the model's confidence."""
    segments, _ = model.transcribe(
        samples,
        language=language,
        beam_size=BEAM_SIZE,
        vad_filter=voice_detection,
        word_timestamps=True,
        condition_on_previous_text=in_context,
        initial_prompt=PROMPTS.get(language),
    )
    result = []
    for segment in segments:
        words = []
        for word in segment.words or []:
            if words and not word.word.startswith(" "):
                # No space before it: the rest of the previous word ("elfowo" + "-bobrza").
                words[-1]["w"] += word.word
                words[-1]["end"] = word.end
                words[-1]["p"] = min(words[-1]["p"], word.probability)
            else:
                words.append({"w": word.word.strip(), "start": word.start, "end": word.end, "p": word.probability})
        result.append({"text": segment.text.strip(), "words": words})
    return result


# Merging the two runs ------------------------------------------------------

def cleaned(segments):
    """The words of a run without the invented lines at its edges and without
    loops. Returns the words, the dropped lines and whether a loop was cut."""
    segments = list(segments)
    dropped = []
    while segments and INVENTED.search(segments[-1]["text"]):
        dropped.insert(0, segments.pop()["text"])
    while segments and INVENTED.search(segments[0]["text"]):
        dropped.append(segments.pop(0)["text"])
    # A sentence of three or more words said twice in a row is a decoding
    # loop: keep its first occurrence only.
    kept, looped = [], False
    for segment in segments:
        if kept and segment["text"] == kept[-1]["text"] and len(segment["text"].split()) >= 3:
            looped = True
            continue
        kept.append(segment)
    return [word for segment in kept for word in segment["words"]], dropped, looped


def bare(token):
    """A word as it is compared: lower case, no punctuation."""
    return re.sub(r"[^\w]", "", token.lower())


def edges(text):
    """Leading punctuation, the core, trailing punctuation."""
    return re.match(r"^(\W*)(.*?)(\W*)$", text, re.S).groups()


def merge(base, other):
    """The paragraphs of the base run with the doubtful places marked, and the number of marks."""
    keyed = [(index, bare(word["w"])) for index, word in enumerate(base) if bare(word["w"])]
    others = [word["w"] for word in other if bare(word["w"])]
    matcher = difflib.SequenceMatcher(None, [key for _, key in keyed], [bare(word) for word in others], autojunk=False)
    replaced, inserted = {}, {}
    for operation, i1, i2, j1, j2 in matcher.get_opcodes():
        if operation == "equal":
            continue
        alternative = edges(" ".join(others[j1:j2]))[1] or "–"
        if operation == "insert":
            inserted[keyed[i1][0] if i1 < len(keyed) else len(base)] = alternative
        else:
            replaced[keyed[i1][0]] = (keyed[i2 - 1][0], alternative)

    paragraphs, current, marks = [], [], 0
    index = 0
    while index <= len(base):
        if index in inserted:
            current.append(f"[?– / {inserted[index]}]")
            marks += 1
        if index == len(base):
            break
        if index > 0 and current:
            previous = base[index - 1]
            if previous["w"].endswith(SENTENCE_ENDS) and base[index]["start"] - previous["end"] >= PAUSE:
                paragraphs.append(" ".join(current))
                current = []
        if index in replaced:
            last, alternative = replaced[index]
            lead, core, tail = edges(" ".join(word["w"] for word in base[index:last + 1]))
            current.append(f"{lead}[?{core} / {alternative}]{tail}")
            marks += 1
            index = last + 1
            continue
        text = base[index]["w"]
        lead, core, tail = edges(text)
        if base[index]["p"] < LOW_CONFIDENCE and core:
            text = f"{lead}[?{core}]{tail}"
            marks += 1
        current.append(text)
        index += 1
    if current:
        paragraphs.append(" ".join(current))
    return paragraphs, marks


# The draft ----------------------------------------------------------------

def title_of(slug, language):
    """The cottage's name from its page, or the slug when there is no page yet."""
    pages = [COTTAGES / f"{slug}.md"]
    if language != DEFAULT_LANGUAGE:
        pages.insert(0, COTTAGES / language / f"{slug}.md")
    for page in pages:
        if page.is_file():
            match = re.search(r'^title:\s*"?(.*?)"?\s*$', page.read_text(encoding="utf-8"), re.M)
            if match:
                return match.group(1)
    return slug


def heading(recording, slug, language, seconds):
    """The top of the draft. It is read by the people who proofread the tales,
    the Polish content team, so it is in Polish like the editor's own copy."""
    minutes, rest = divmod(round(seconds), 60)
    return [
        f"{title_of(slug, language)} ({slug}) - transkrypcja z nagrania, do korekty",
        f"Nagranie: {recording.name} ({minutes}:{rest:02d})",
        "",
        "Tekst przepisał program, dwa razy, niezależnie. Oznaczenia:",
        "  [?słowo]           - program nie był pewny tego słowa",
        "  [?jedno / drugie]  - za każdym razem usłyszał co innego (– znaczy: raz nie usłyszał nic)",
        "Błędy mogą być też poza oznaczeniami, zwłaszcza w imionach i nazwach miejsc.",
        "Podział na akapity wynika z pauz lektora.",
        "",
        "-" * 60,
    ]


def draft(recording, output, language, threads):
    # Installed by install(); the script runs here only inside its own environment.
    from faster_whisper import WhisperModel

    samples = decode(recording)
    seconds = len(samples) / 16000
    say(f"{recording.name}: {seconds:.0f} s of sound; loading {MODEL} (the first time it is downloaded, about 3 GB)")
    model = WhisperModel(MODEL, device="cpu", compute_type=COMPUTE_TYPE, cpu_threads=threads)

    runs = []
    for number, (name, voice_detection, in_context) in enumerate(RUNS, start=1):
        started = time.time()
        words, dropped, looped = cleaned(transcribe(model, samples, language, voice_detection, in_context))
        runs.append((words, looped))
        say(f"Run {number} of {len(RUNS)} ({name}): {len(words)} words in {time.time() - started:.0f} s")
        for line in dropped:
            say(f"  dropped as invented: {line}")
        if looped:
            say("  a repeated sentence was cut down to one")

    (first, first_looped), (second, second_looped) = runs
    # The first run is the text, unless it fell into a loop and the second did not.
    base, other = (second, first) if first_looped and not second_looped else (first, second)
    if first_looped and second_looped:
        say("Both runs repeated a sentence: check that place against the recording.")
    if not base:
        sys.exit("No speech was recognised in the recording.")
    paragraphs, marks = merge(base, other)

    body = "\n\n".join(paragraphs)
    slug = recording.stem
    output.write_text("\n".join(heading(recording, slug, language, seconds)) + "\n\n" + body + "\n", encoding="utf-8")
    say(f"{output}: {len(body.split())} words, {len(paragraphs)} paragraphs, {marks} marked places")


def main():
    parser = argparse.ArgumentParser(
        description="Drafts the text of a tale from its recording, for proofreading.",
        epilog="The first run installs faster-whisper into an environment of the script's own and downloads the model.",
    )
    parser.add_argument("recording", type=Path, help="the recording, e.g. packages/content/public/assets/stories/pl/tupak.mp3")
    parser.add_argument("-o", "--output", type=Path, help="the draft to write (default: <recording name>.transcript.txt in the current directory)")
    parser.add_argument("--language", default=DEFAULT_LANGUAGE, help="the language spoken in the recording (default: %(default)s)")
    parser.add_argument("--threads", type=int, default=min(os.cpu_count() or 4, 16), help="processor threads to use (default: %(default)s)")
    arguments = parser.parse_args()

    if not arguments.recording.is_file():
        sys.exit(f"{arguments.recording}: no such recording")
    if shutil.which("ffmpeg") is None:
        sys.exit(FFMPEG_MISSING)
    if not in_own_environment():
        install()
        sys.exit(subprocess.call([str(venv_python()), str(Path(__file__).resolve()), *sys.argv[1:]]))

    output = arguments.output or Path.cwd() / f"{arguments.recording.stem}.transcript.txt"
    draft(arguments.recording, output, arguments.language, arguments.threads)


if __name__ == "__main__":
    main()
