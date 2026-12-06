"""The sound from a link.

yt-dlp does the downloading, ffmpeg pulls the audio out of what came back.
Neither is required for the program to work: without yt-dlp the window says so
and the file picker is still there.
"""

from __future__ import annotations

import datetime
import glob
import json
import os
import re
import shlex
import shutil
import site
import subprocess
import sys
import sysconfig
import tempfile
import time
from typing import Callable, Optional

from . import audio as AU
from . import settings as SET
from .i18n import tr

# A download that never ends is worse than one that fails: the window would sit
# on it forever. Fifteen minutes is far more than audio ever needs.
TIMEOUT = int(os.environ.get("KARAOKE_FETCH_TIMEOUT") or 900)
MAX_MB = 600                      # the same ceiling a dropped file has
CLIP_MAX_MB = 80                  # a backdrop is blurred to a field: the worst copy will do

# yt-dlp leaves these behind while it works; they are not the download.
LEFTOVERS = (".part", ".ytdl", ".temp", ".info.json", ".jpg", ".webp", ".png")

# “Song (Official Video) [HD]” is a name for a page, not for a song: the words
# in brackets and the marks that come with them only get in the way of looking
# the lyrics up.
NOISE = re.compile(
    r"""[\(\[]\s*
        (?:official\s*|music\s*|the\s*)*
        (?:video|audio|lyrics?|lyric\s*video|visuali[sz]er|clip|mv|live|
           hd|hq|4k|8k|full\s*hd|remaster(?:ed)?(?:\s*\d{4})?|
           audio\s*only|sound|explicit|cover|karaoke)
        [^)\]]*[\)\]]""",
    re.I | re.X)


# YouTube answers a client it does not like with a refusal that says nothing
# about the video: “The page needs to be reloaded”, a format list with nothing
# in it, a bot check. Another client walks straight in, so it is worth asking
# again as a different one instead of handing that to a person as the answer.
CLIENTS = ("", "android", "ios", "tv")

TRY_AGAIN = re.compile(
    r"page needs to be reloaded|sign in to confirm|not a bot|"
    r"format is not available|unable to extract|player response|"
    r"precondition check failed|sabr|failed to extract any player response", re.I)

# What is left to try when every client was refused: almost always the
# downloader itself is older than the site it is talking to.
# yt-dlp is released by date — “2026.08.11” — so the downloader says outright
# how far behind the site it is, and the program no longer has to guess. The
# site changes every few weeks; three is already behind.
STALE_DAYS = 21


class FetchError(RuntimeError):
    pass


def extra_args() -> list:
    """Whatever the person adds to the downloader themselves.

    A locked-down video needs cookies, and that is not something the program
    can decide for anyone: the way in is `yt-dlp-args` in settings.ini, or
    KARAOKE_YTDLP_ARGS in the environment. For example:
        yt-dlp-args = --cookies-from-browser firefox
    """
    raw = ((os.environ.get("KARAOKE_YTDLP_ARGS") or "").strip()
           or SET.get("yt-dlp-args", "ключи-загрузчика"))
    return _split_args(raw, os.name == "nt")


def _split_args(raw: str, windows: bool) -> list:
    """The person's own keys, split the way a shell would split them.

    shlex splits POSIX-style and reads a backslash as an escape, so on Windows
    a path in there — C:\\Users\\me\\cookies.txt — came out as
    C:Usersmecookies.txt, and yt-dlp went looking for a file that never
    existed. Doubling the backslashes first keeps them; quotes around a path
    with a space in it still work as they always did.
    """
    if windows:
        raw = raw.replace("\\", "\\\\")
    try:
        return shlex.split(raw)
    except ValueError:
        return []


def _browser_homes() -> dict:
    """Where each browser keeps the profile yt-dlp would read.

    Firefox stands first on purpose: its cookies lie in a file of its own,
    while the rest are locked to the system keyring and ask for it out loud —
    and Safari wants full disk access on top of that, so it stands last.
    """
    if sys.platform == "darwin":
        sup = "~/Library/Application Support/"
        return {"firefox": [sup + "Firefox"],
                "chrome": [sup + "Google/Chrome"],
                "brave": [sup + "BraveSoftware/Brave-Browser"],
                "edge": [sup + "Microsoft Edge"],
                "chromium": [sup + "Chromium"],
                "vivaldi": [sup + "Vivaldi"],
                "opera": [sup + "com.operasoftware.Opera"],
                "safari": ["~/Library/Safari"]}
    if os.name == "nt":
        app = os.environ.get("APPDATA") or ""
        loc = os.environ.get("LOCALAPPDATA") or ""
        return {"firefox": [os.path.join(app, "Mozilla", "Firefox")],
                "chrome": [os.path.join(loc, "Google", "Chrome", "User Data")],
                "brave": [os.path.join(loc, "BraveSoftware", "Brave-Browser",
                                      "User Data")],
                "edge": [os.path.join(loc, "Microsoft", "Edge", "User Data")],
                "chromium": [os.path.join(loc, "Chromium", "User Data")],
                "vivaldi": [os.path.join(loc, "Vivaldi", "User Data")],
                "opera": [os.path.join(app, "Opera Software")]}
    return {"firefox": ["~/.mozilla/firefox",
                        "~/snap/firefox/common/.mozilla/firefox"],
            "chrome": ["~/.config/google-chrome"],
            "brave": ["~/.config/BraveSoftware/Brave-Browser"],
            "edge": ["~/.config/microsoft-edge"],
            "chromium": ["~/.config/chromium"],
            "vivaldi": ["~/.config/vivaldi"],
            "opera": ["~/.config/opera"]}


def browsers() -> list:
    """The browsers on this machine yt-dlp could take cookies from."""
    return [name for name, homes in _browser_homes().items()
            if any(h and os.path.isdir(os.path.expanduser(h)) for h in homes)]


def cookie_advice() -> str:
    """What to write, in this person's settings.ini, on this machine.

    “A video that asks you to sign in needs cookies” is true and useless: it
    was the whole answer to a locked video, and it pointed at a line that a
    settings.ini made before that setting did not contain. So the advice
    spells the line out, and names a browser that is actually installed here.
    """
    if any(a.startswith("--cookies") for a in extra_args()):
        return tr("Cookies are already set in settings.ini, so they have "
                  "probably gone stale: sign in to the site again in that "
                  "browser.",
                  "Куки в settings.ini уже прописаны — значит, скорее всего "
                  "протухли: войдите на сайт в том браузере ещё раз.")
    found = browsers()
    if not found:
        return tr("A video that asks you to sign in needs cookies from a "
                  "browser you are signed in with — see yt-dlp-args in "
                  "settings.ini.",
                  "Видео, которое просит войти, требует куки из браузера, в "
                  "котором вы залогинены, — см. yt-dlp-args в settings.ini.")
    line = f"yt-dlp-args = --cookies-from-browser {found[0]}"
    rest = ((tr(f" ({', '.join(found[1:])} would do as well)",
                f" ({', '.join(found[1:])} тоже подойдут)"))
            if len(found) > 1 else "")
    return tr(f"A video that asks you to sign in needs cookies: put "
              f"“{line}” into settings.ini{rest} — being signed in to the "
              f"site in that browser.",
              f"Видео, которое просит войти, требует куки: впишите в "
              f"settings.ini «{line}»{rest} — и будьте в том браузере "
              f"залогинены.")


def places() -> list:
    """Folders where pip leaves the command when PATH knows nothing about them.

    On macOS `pip install yt-dlp` writes into ~/Library/Python/3.x/bin, which a
    double-clicked window has never heard of; Homebrew has its own two. Looking
    there is the difference between “it works” and “not installed”.
    """
    out = []
    try:
        out.append(sysconfig.get_path("scripts"))
    except (KeyError, ValueError):
        pass
    # “posix_user” is the wrong question to ask a macOS framework build — the
    # answer is ~/.local/bin, while pip actually writes to
    # ~/Library/Python/3.x/bin, which belongs to a scheme of its own. Ask the
    # Python which scheme it prefers where it can say, and name the macOS one
    # outright where it cannot: get_preferred_scheme arrived in 3.10, and the
    # Python a Mac hands a double-clicked window is often older than that.
    schemes = []
    try:
        schemes.append(sysconfig.get_preferred_scheme("user"))
    except (AttributeError, KeyError, ValueError):
        pass
    schemes += ["osx_framework_user", f"{os.name}_user"]
    for scheme in schemes:
        try:
            out.append(sysconfig.get_path("scripts", scheme))
        except (KeyError, ValueError):
            continue
    try:
        out.append(os.path.join(site.getuserbase(), "bin"))
    except Exception:
        pass
    if sys.executable:
        out.append(os.path.dirname(sys.executable))
    out += ["/opt/homebrew/bin", "/usr/local/bin",
            os.path.expanduser("~/.local/bin")]
    # The version that pip used is very often not the version that is running.
    # A double-clicked window takes whatever python3 the shell offers it, while
    # `pip install` in a terminal may belong to another one entirely — and then
    # yt-dlp sits in a folder one digit away from the one we just looked in.
    # So every sibling is looked at, not only our own.
    for pattern in ("~/Library/Python/*/bin",
                    "/Library/Frameworks/Python.framework/Versions/*/bin",
                    "/opt/homebrew/opt/python@*/libexec/bin",
                    "~/.local/pipx/venvs/yt-dlp/bin",
                    "~/Library/Application Support/pipx/venvs/yt-dlp/bin"):
        out += sorted(glob.glob(os.path.expanduser(pattern)), reverse=True)
    seen, uniq = set(), []
    for folder in out:
        if folder and folder not in seen:
            seen.add(folder)
            uniq.append(folder)
    return uniq


def update_command() -> str:
    """How to update the downloader here, bound to the Python that runs it.

    A machine holds several Pythons, and pip puts yt-dlp beside whichever it
    belongs to; a bare “pip install -U yt-dlp” updates a copy this window may
    never see.
    """
    return f'"{sys.executable or "python3"}" -m pip install -U yt-dlp'


_VERSION: Optional[tuple] = None


def version() -> tuple:
    """What the downloader calls itself, and how many days old that is.

    ("", None) when it will not say. Asked once and remembered: the answer
    cannot change while the program runs, and asking costs a process.
    """
    global _VERSION
    if _VERSION is not None:
        return _VERSION
    _VERSION = ("", None)
    cmd = tool()
    if cmd:
        try:
            out = subprocess.run(cmd + ["--version"], capture_output=True,
                                 text=True, timeout=30).stdout or ""
        except (OSError, ValueError, subprocess.SubprocessError):
            out = ""
        said = out.strip().splitlines()[0].strip() if out.strip() else ""
        m = re.match(r"^(\d{4})\.(\d{2})\.(\d{2})", said)
        days = None
        if m:
            try:
                born = datetime.date(*(int(x) for x in m.groups()))
                days = (datetime.date.today() - born).days
            except ValueError:
                days = None
        _VERSION = (said, days)
    return _VERSION


def stale_advice() -> str:
    """What to say about the downloader's age when every player was refused.

    “The downloader is probably older than the site” was a guess the program
    never checked, though the answer was one command away — and it sent people
    to update something that had been updated yesterday.
    """
    said, days = version()
    how = update_command()
    if days is None:
        return tr(f"The downloader may be older than the site — update it: {how}.",
                  f"Загрузчик может быть старше сайта — обновите: {how}.")
    if days >= STALE_DAYS:
        return tr(f"The downloader is {days} days old ({said}) and the site "
                  f"changes every few weeks — update it: {how}.",
                  f"Загрузчику {days} дней (версия {said}), а сайт меняется "
                  f"каждые несколько недель — обновите: {how}.")
    return tr(f"The downloader is fresh ({said}, {days} days old), so its age "
              f"is probably not the trouble.",
              f"Загрузчик свежий ({said}, {days} дн.), так что дело, скорее "
              f"всего, не в его возрасте.")


def refusal_advice() -> str:
    """Why every player may have been turned away — the likeliest first.

    An old downloader is the usual answer and goes first; when it turns out to
    be yesterday's, saying so first would only waste the reader's time, and
    the sign-in wall takes the lead instead.
    """
    _, days = version()
    fresh = days is not None and days < STALE_DAYS
    said = ([cookie_advice(), stale_advice()] if fresh
            else [stale_advice(), cookie_advice()])
    return " ".join(x for x in said if x)


def tool() -> Optional[list]:
    """The command that downloads, or None if there is nothing to run.

    KARAOKE_YTDLP comes first: it is how a person points at their own copy —
    and how the checks put a stand-in there instead of the real internet.
    """
    own = (os.environ.get("KARAOKE_YTDLP") or "").strip()
    if not own:
        # …and settings.ini says the same thing without an environment to set.
        own = SET.get("yt-dlp", "загрузчик")
    if own:
        own = os.path.expanduser(own)
        return [own]
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    for folder in places():                 # installed, but not where PATH looks
        path = os.path.join(folder, "yt-dlp.exe" if os.name == "nt" else "yt-dlp")
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return [path]
    try:                                    # installed as a library, no command
        import yt_dlp  # noqa: F401
    except ImportError:
        return None
    # A Python that cannot say where it lives cannot be asked to run a module;
    # passing that emptiness on gives a crash about NoneType instead of an
    # answer about the song.
    return [sys.executable, "-m", "yt_dlp"] if sys.executable else None


def available() -> bool:
    return tool() is not None


def check_url(url: str) -> str:
    """Only an ordinary web link, and never something that reads as an option."""
    url = (url or "").strip()
    if not url:
        raise FetchError(tr("No link given.", "Ссылка не введена."))
    if not re.match(r"^https?://", url, re.I):
        raise FetchError(tr("A link has to start with http:// or https://",
                            "Ссылка должна начинаться с http:// или https://"))
    return url


def how_to_install() -> str:
    """Why there is nothing to download with, in the words that fit the case.

    “Install it with pip” is useless advice to somebody who just did. A
    machine holds several Pythons — the one a terminal reaches and the one a
    double-clicked window finds are often not the same — and pip puts yt-dlp
    beside whichever it belongs to. So the command named here is bound to the
    very Python that is doing the looking, and it says which one that is.
    """
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        me = sys.executable or "python3"
        return tr(
            f"yt-dlp is not installed for this Python — it is what takes the "
            f"sound out of a link. If you installed it already, it is not "
            f"where this window looks: it runs {me}, and pip may have put the "
            f"downloader beside a different Python, or in a folder this one "
            f"never has on its PATH. Install it here:\n"
            f'  {update_command()}\n'
            f"Or write the path to your own copy in settings.ini as "
            f"“yt-dlp = /path/to/yt-dlp”.",
            f"Для этого Python не установлен yt-dlp — он и достаёт звук из "
            f"ссылки. Если вы его уже ставили, он лежит не там, где смотрит "
            f"это окно: оно работает на {me}, а pip мог положить загрузчик "
            f"рядом с другим Python — или в папку, которой у этого нет в "
            f"PATH. Поставить сюда:\n"
            f'  {update_command()}\n'
            f"Либо впишите путь к своей копии в settings.ini: "
            f"«yt-dlp = /путь/к/yt-dlp».")
    # The library is here and the command is not, and this Python cannot even
    # say where it lives itself — so it cannot be asked to run the library.
    return tr("yt-dlp is installed as a library, but the command is nowhere to "
              "be found and this Python cannot say where it lives. Install the "
              "command: pip install -U yt-dlp — or point KARAOKE_YTDLP at it.",
              "yt-dlp стоит как библиотека, но команды нигде нет, а этот Python "
              "не может сказать, где он сам лежит. Поставьте команду: "
              "pip install -U yt-dlp — или укажите путь в KARAOKE_YTDLP.")


def _reason(lines: list, code: int) -> str:
    """What to show a person out of everything the downloader said."""
    for line in reversed(lines):
        s = line.strip()
        if s.upper().startswith("ERROR:"):
            # “ERROR: [youtube] zzz123: Video unavailable” — the tail is the
            # point; the site and the id of the video say nothing to anyone.
            s = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?", "", s, flags=re.I)
            return re.sub(r"^[\w-]{6,}:\s*", "", s).strip()
    for line in reversed(lines):
        if line.strip():
            return line.strip()
    return tr(f"the downloader stopped with code {code}",
              f"загрузчик завершился с кодом {code}")


def clean_title(title: str) -> str:
    """The name of the song as a person would write it, without page furniture."""
    out = NOISE.sub("", title or "")
    out = re.sub(r"\s*\|.*$", "", out)              # “Song | Artist | Label”
    out = re.sub(r"\s*[-–—]\s*topic\s*$", "", out, flags=re.I)
    return re.sub(r"\s{2,}", " ", out).strip(" -–—_")


def split_name(title: str, artist: str = "") -> tuple:
    """Artist and song out of what the video is called.

    yt-dlp knows the two apart only when the upload carries the tags; the rest
    of the time there is “Artist - Song” and nothing else.
    """
    title = clean_title(title)
    if artist:
        # the same dash form, with the artist already known from the tags
        head = re.match(r"^\s*" + re.escape(artist) + r"\s*[-–—]\s*(.+)$", title, re.I)
        return artist.strip(), (head.group(1).strip() if head else title)
    parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    if len(parts) == 2 and all(p.strip() for p in parts):
        return parts[0].strip(), parts[1].strip()
    return "", title


def _info(folder: str) -> dict:
    """What yt-dlp wrote down about the video, if it wrote anything."""
    for name in os.listdir(folder):
        if name.endswith(".info.json"):
            try:
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    return json.load(f) or {}
            except (OSError, ValueError):
                return {}
    return {}


def _pick(folder: str) -> str:
    """What was downloaded: the biggest finished file in the folder."""
    got = []
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if os.path.isfile(path) and not name.endswith(LEFTOVERS):
            got.append((os.path.getsize(path), path))
    if not got:
        raise FetchError(tr("Nothing was downloaded.", "Ничего не скачалось."))
    return max(got)[1]


def _free_name(folder: str, name: str) -> str:
    dst = os.path.join(folder, name)
    stem, ext = os.path.splitext(dst)
    n = 2
    while os.path.exists(dst):
        dst = f"{stem}-{n}{ext}"
        n += 1
    return dst


def _tools(tmp: str) -> tuple:
    """A folder where ffmpeg and ffprobe answer to those very names.

    yt-dlp is handed a folder and looks inside it for “ffmpeg” and “ffprobe”.
    The copy pip installs is one file named after its platform and version, and
    it brings no ffprobe at all — give yt-dlp that folder and it falls over an
    empty path, saying only “expected str, bytes or os.PathLike object, not
    NoneType”, which tells a person nothing about their song.

    Gives back the folder to point at (or None) and whether the sound can be
    pulled out of the video on the spot, which needs ffprobe.
    """
    try:
        ff = AU.ffmpeg()
    except AU.AudioError:
        return None, False
    fp = AU.ffprobe()
    exe = ".exe" if os.name == "nt" else ""
    if (os.path.basename(ff) == "ffmpeg" + exe and fp
            and os.path.basename(fp) == "ffprobe" + exe
            and os.path.dirname(ff) == os.path.dirname(fp)):
        return os.path.dirname(ff), True          # an ordinary install: as is
    # Everything else gets a small folder of its own, with the names yt-dlp
    # expects pointing at whatever was actually found.
    folder = os.path.join(tmp, "bin")
    try:
        os.makedirs(folder, exist_ok=True)
        for src, name in ((ff, "ffmpeg" + exe), (fp, "ffprobe" + exe)):
            if not src:
                continue
            link = os.path.join(folder, name)
            if not os.path.exists(link):      # a second try reuses the folder
                os.symlink(src, link)
    except (OSError, AttributeError, NotImplementedError):
        # No links to be had (Windows without the right, say): better to let
        # yt-dlp look for itself than to point it at half a folder.
        return None, False
    return folder, bool(fp)


def _base_args(cmd: list, tmp: str) -> list:
    args = list(cmd) + [
        "--no-playlist",          # a link that also holds a playlist: one song
        "--newline",              # progress in whole lines, not rewritten ones
        "--no-colors",
        "--retries", "3",
        "--socket-timeout", "30",
        "--max-filesize", f"{MAX_MB}m",
        "--write-info-json",      # the name and the artist, for looking the lyrics up
        # the video's cover, for an optional backdrop behind the lyrics
        "--write-thumbnail", "--convert-thumbnails", "jpg",
        "-f", "bestaudio/best",   # no audio-only format on offer: take the video's
        "--restrict-filenames",   # Latin letters, like everywhere else here
        "-o", os.path.join(tmp, "%(title).60s [%(id)s].%(ext)s"),
    ]
    where, can_extract = _tools(tmp)
    if where:                     # a pip-installed ffmpeg is not on PATH
        args += ["--ffmpeg-location", where]
    if can_extract:
        # The sound alone; no format named = no re-encoding. Without ffprobe
        # yt-dlp cannot do this at all, and the video comes down whole — the
        # program takes the sound out of it later anyway.
        args.append("-x")
    return args


def _attempt(args: list, say: Callable, deadline: float) -> tuple:
    """Run the downloader once and give back its code and its last words."""
    try:
        p = subprocess.Popen(args, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace", bufsize=1)
    except OSError as e:
        raise FetchError(tr(f"could not start the downloader: {e}",
                            f"не вышло запустить загрузчик: {e}"))
    lines = []
    for line in p.stdout:
        line = line.rstrip()
        if line:
            lines.append(line)
            del lines[:-40]
            say(line)
        if time.time() > deadline:
            p.kill()
            raise FetchError(tr(f"the download took longer than {TIMEOUT // 60} minutes",
                                f"загрузка идёт дольше {TIMEOUT // 60} минут"))
    return p.wait(), lines


def _empty(folder: str) -> None:
    """Wipe what a failed attempt left, so the next one starts on clean ground."""
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            os.remove(path) if os.path.isfile(path) else shutil.rmtree(path, True)
        except OSError:
            pass


def _ask_every_client(base: Callable[[], list], url: str, say: Callable,
                      deadline: float, tmp: str) -> None:
    """Run the downloader as each client in turn until one gets through.

    A refusal aimed at the client rather than at the video — “the page needs
    to be reloaded”, a bot check, a sign-in wall — is not passed on until
    every client has been turned away: YouTube says it to one player and hands
    the sound to the next. `base` builds the arguments of one attempt; the
    client and the person's own keys are added here. Sound and clip used to
    carry this loop each, and the advice at the end of it was on one only.
    """
    for i, client in enumerate(CLIENTS):
        args = base()
        if client:
            args += ["--extractor-args", f"youtube:player_client={client}"]
        args += extra_args() + ["--", url]
        code, lines = _attempt(args, say, deadline)
        if code == 0:
            return
        reason = _reason(lines, code)
        again = bool(TRY_AGAIN.search("\n".join(lines[-8:])))
        if again and i + 1 < len(CLIENTS):
            say(tr(f"The site turned this client away ({reason}) — "
                   f"asking again as “{CLIENTS[i + 1]}”…",
                   f"Сайт отказал этому клиенту ({reason}) — "
                   f"спрашиваю ещё раз как «{CLIENTS[i + 1]}»…"))
            _empty(tmp)
            continue
        if again:
            raise FetchError(reason + tr(" — and every player was turned away. ",
                                         " — и отказано каждому клиенту. ")
                             + refusal_advice())
        raise FetchError(reason)


def download(url: str, dest_dir: str, log: Optional[Callable] = None) -> dict:
    """Put the sound of `url` into `dest_dir` and say what came out.

    Raises FetchError with something readable: a link that leads nowhere, a
    video that is private or age-walled, no yt-dlp at all. The window shows
    that as it is — there is nothing better to say than what the downloader
    saw.

    A refusal aimed at the client rather than at the video is not passed on
    until every client has been turned away: YouTube says “the page needs to
    be reloaded” to one and hands the sound over to the next.
    """
    say = log or (lambda _m: None)
    url = check_url(url)
    cmd = tool()
    if not cmd:
        raise FetchError(how_to_install())

    os.makedirs(dest_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".fetch-", dir=dest_dir)
    deadline = time.time() + TIMEOUT
    say(tr("Taking the sound from the link…", "Достаю звук по ссылке…"))
    try:
        _ask_every_client(lambda: _base_args(cmd, tmp), url, say, deadline, tmp)
        info = _info(tmp)
        got = _pick(tmp)
        dst = _free_name(dest_dir, os.path.basename(got))
        shutil.move(got, dst)
        # the cover rides along under the same name, if the site gave one.
        # The conversion promises a jpg, but some downloaders keep the
        # original beside it — when both survive, the real jpeg is the one
        # that must not end up as webp bytes under a .jpg name.
        cover = None
        frames = sorted(
            (n for n in os.listdir(tmp)
             if n.lower().endswith((".jpg", ".jpeg", ".webp", ".png"))),
            key=lambda n: not n.lower().endswith((".jpg", ".jpeg")))
        if frames:
            cover = _free_name(dest_dir,
                               os.path.splitext(os.path.basename(dst))[0] + ".jpg")
            shutil.move(os.path.join(tmp, frames[0]), cover)
    except FetchError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        # Not a refusal from the site but a fault of ours: name the kind of it,
        # because “not NoneType” alone leaves nobody anywhere to look.
        raise FetchError(f"{type(e).__name__}: {e}")
    shutil.rmtree(tmp, ignore_errors=True)

    mb = os.path.getsize(dst) / 1024 / 1024
    say(tr(f"Got it: {os.path.basename(dst)} ({mb:.1f} MB)",
           f"Готово: {os.path.basename(dst)} ({mb:.1f} МБ)"))
    shown = info.get("title") or os.path.splitext(os.path.basename(dst))[0]
    artist, track = split_name(shown, info.get("artist") or info.get("creator") or "")
    if info.get("track"):
        track = info["track"]
    return {"path": dst, "name": os.path.basename(dst),
            "title": clean_title(shown), "track": track, "artist": artist,
            "cover": cover, "duration": info.get("duration") or 0}


def clip(url: str, dest_dir: str, log: Optional[Callable] = None) -> str:
    """The video behind the link, at its smallest, to stand behind the lyrics.

    The backdrop is taken 160 pixels wide and blurred past recognising, so the
    worst copy a site offers is worth exactly as much as the best one — and it
    is a few megabytes instead of several hundred. A stream with no sound in
    it is asked for first, since the song already has its own.

    Gives back the path of what came down.
    """
    say = log or (lambda _m: None)
    url = check_url(url)
    cmd = tool()
    if not cmd:
        raise FetchError(how_to_install())

    os.makedirs(dest_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".clip-", dir=dest_dir)
    deadline = time.time() + TIMEOUT
    say(tr("Taking the clip from the link, at its smallest…",
           "Достаю клип по ссылке, в самом мелком виде…"))
    try:
        _ask_every_client(lambda: list(cmd) + [
            "--no-playlist", "--newline", "--no-colors",
            "--retries", "3", "--socket-timeout", "30",
            "--max-filesize", f"{CLIP_MAX_MB}m",
            # smallest picture, and no sound: the song brought its own
            "-f", "worstvideo[height>=144]/worstvideo/worst",
            "--restrict-filenames",
            "-o", os.path.join(tmp, "clip.%(ext)s"),
        ], url, say, deadline, tmp)
        got = sorted(os.listdir(tmp))
        if not got:
            raise FetchError(tr("the link gave no picture",
                                "по ссылке не пришло картинки"))
        src = os.path.join(tmp, got[0])
        dst = os.path.join(dest_dir, "backdrop" + os.path.splitext(got[0])[1])
        if os.path.exists(dst):
            os.remove(dst)
        shutil.move(src, dst)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    mb = os.path.getsize(dst) / 1024 / 1024
    say(tr(f"Got the clip: {os.path.basename(dst)} ({mb:.1f} MB)",
           f"Клип получен: {os.path.basename(dst)} ({mb:.1f} МБ)"))
    return dst
