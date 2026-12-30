"""Local controls. Only a complete command can interrupt a turn."""
from __future__ import annotations

import re

import numpy as np

_NAME = r"(?:квазар|ква зар|квасар|qu?a[sz]ar|kvazar|эра|ера|era)"
_POLITE = r"(?:пожалуйста|пожалуй|сейчас же|немедленно|срочно|сейчас|ну|так|ладно|давай|эй|прошу|тебя прошу|да|прошу тебя)"
_PREFIX = re.compile(rf"^(?:(?:{_NAME}|{_POLITE}) )+")
_SUFFIX = re.compile(rf"(?: (?:{_NAME}|{_POLITE}))+$")
_VERB = (r"(?:останови(?:сь|те|ть)?|останавливай(?:ся)?|остановка|прекрати(?:ть|те)?|прекращай|"
         r"прерывай|прерви(?:те)?|прервать|отмени(?:те|ть)?|отмена|заверши(?:ть)?|"
         r"выключи|выключить|приостанови(?:ть)?|приостановись|стоп|хватит)")
_JOB = r"(?:задачу|задачи|задание|поручение|операцию|выполнение|генерацию|работу|поиск|обработку|рендер|сборку|процесс|загрузку)"
_COMMAND = re.compile(
    rf"(?:стоп+|стой+|стойте|стопэ|стопай|остановись|остановить|останови|остановитесь|остановка|"
    rf"останови это|останови все это|останови выполнение задачи|останавливай(?:ся)?|"
    rf"хватит(?: уже| работать| делать это| с меня)?|достаточно|все хватит|все стоп|"
    rf"(?:прекрати(?:ть|те)?|прекращай)(?: уже| работать| это| это делать| выполнение задачи)?|"
    rf"отмена|отбой|отмени(?:ть)?|отмени это|прерви(?:сь)?|прервать|перестань(?: уже| работать)?|"
    rf"подожди(?: секунду| немного)?|погоди|приостанови(?:сь|ть)?|не продолжай|"
    rf"больше не надо|ничего не делай|не надо дальше|не делай больше ничего|"
    rf"прекрати это немедленно|перестань это делать|хватит это делать|останови выполнение задания|"
    rf"{_VERB} (?:(?:текущую|текущее|текущий|эту|это|этот) )?(?:{_JOB}|запрос|ответ))")
_QUIET = re.compile(
    rf"(?:(?:замолчи|помолчи|тише|потише|тихо|тишина|замолчать|не говори|не читай|не озвучивай)"
    rf"(?: уже| немного)?|(?:хватит|перестань|прекрати|не надо) (?:говорить|читать|озвучивать|болтать)|"
    rf"{_VERB} (?:озвучку|озвучивание|голос|речь|звук|воспроизведение|чтение))")
_ALL = re.compile(rf"{_VERB} (?:все|все задачи|все задания|всю работу|все процессы|все фоновые задачи)")
_BACKGROUND = re.compile(rf"{_VERB} (?:фоновую (?:задачу|работу|операцию)|фоновое задание|задачу в фоне)")
_QUOTED = re.compile(r"""["«»“”„\x60]|(?<!\w)['‘’]|['‘’](?!\w)""")
# STT can join a remark and a separate, emphatic request to stop. Do not
# expand this shortcut to job scopes or ambiguous words like «остановка».
_LAST_SENTENCE = re.compile(r"(.+)[.?!…]+\s*([^.!?…]+)[.!…]*$")
_IMPERATIVE = re.compile(r"(?:стоп+|стой+|стойте|остановись|остановите(?:сь)?|останови|"
                         r"прекрати(?:те)?|перестань|прерви(?:те)?|отмени(?:те)?|не продолжай)\b")
_MENTION = re.compile(
    r"\b(?:если|когда|пока|вдруг|бы|слов\w*|фраз\w*|команд\w*|пример\w*|цитат\w*|"
    r"(?:за|про)?чита\w*|(?:за|про)чти\w*|озвуч\w*|(?:рас)?скаж\w*|сказа\w*|"
    r"говор\w*|крик\w*|произно\w*|произнес\w*|повтор\w*|(?:на|за)пиши|переведи|"
    r"значит|означа\w*|сработа\w*|пишется|объясни)\b")


def normalized(text: str) -> str:
    return " ".join(re.findall(r"[\w]+", text.casefold().replace("ё", "е").replace("\u0301", "")))


def _command_words(text: str) -> str:
    words = re.sub(r"\bstop\b", "стоп", normalized(text))
    words = _SUFFIX.sub("", _PREFIX.sub("", words))
    words = re.sub(r"^все (?=стоп|стой|останов|прекрат|хватит|отмени)", "", words)
    return re.sub(r"^(?:(?:стоп|стой|хватит|прекрати) )+(?=стоп\b|стой\b|останов|прекрати|хватит|отмени)", "", words)


def command(text: str) -> str:
    """Never treat a quoted word, a question about a command or a substring as an order."""
    if not text or len(text) > 160 or _QUOTED.search(text):
        return ""
    words = _command_words(text)
    if _QUIET.fullmatch(words):
        return "quiet"
    if _ALL.fullmatch(words):
        return "all"
    if _BACKGROUND.fullmatch(words):
        return "background"
    if _COMMAND.fullmatch(words):
        return "current"
    text = text.strip()
    if "\n" in text or ":" in text:
        return ""
    tail = _LAST_SENTENCE.fullmatch(text)
    if tail and not _MENTION.search(normalized(tail[1])):
        words = _command_words(tail[2])
        if _IMPERATIVE.match(words) and _COMMAND.fullmatch(words):
            return "current"
    return ""


def wake_pattern(audio: dict, name: str):
    manual = audio.get("wake_variants") or []
    if isinstance(manual, str):
        manual = [manual]
    native = {"эра", "ера", "эру", "эры", "эре", "эрой", "айра", "айгра", "эр", "era"}
    male = {"квазар", "ква зар", "квасар", "квазара", "quasar", "quazar", "kvazar", "qazar", "qasar"}
    custom = {w.casefold().strip() for w in manual if isinstance(w, str) and w.strip()} - (native | male)
    names = custom | (male if name == "Квазар" else native)
    return re.compile(r"^\s*(?:(?:так|ну|да|а|вот|ладно|теперь|сейчас|эй)\b[,!.:; ]+)?\s*("
                      + "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
                      + r")\b[,!?.:; ]*", re.I)


def reference(audio, rate: int, speed: float = 1.0) -> np.ndarray:
    """Convert playback to microphone rate. Only pass speed for unprocessed audio."""
    from math import gcd
    from scipy.signal import resample_poly

    signal = np.asarray(audio, dtype=np.float32).reshape(-1)
    if not signal.size:
        return signal
    if speed != 1.0:
        from era.playback_tempo import change_tempo

        signal = change_tempo(signal, rate, speed)
    common = gcd(16000, rate)
    return resample_poly(signal, 16000 // common, rate // common)


def remove_playback(audio: np.ndarray, playback: np.ndarray | None):
    """Fit short acoustic paths to a copy of the assistant's speech in the mic.

    The strongest correlation finds the sound card delay. Fit only nearby
    reflections. Downweight frames containing the user's independent speech.
    The filter and the recording live only for this utterance.
    """
    if playback is None or min(len(audio), len(playback)) < 1600:
        return audio
    from scipy.signal import correlate
    from scipy.linalg import solve_toeplitz

    corr = correlate(audio, playback, mode="full", method="fft")
    anchor = int(np.argmax(np.abs(corr))) - len(playback) + 1
    i, j = max(0, anchor), max(0, -anchor)
    n = min(len(audio) - i, len(playback) - j)
    if n < 1600:
        return audio
    x, y = audio[i:i+n], playback[j:j+n]
    xy = np.sum(x * y, dtype=np.float64)
    if xy * xy < .035 * max(1e-8, np.sum(x*x) * np.sum(y*y)):
        return audio
    # 150 ms room response and 10 ms before the peak.
    left, right = 2400, 160
    ref = np.zeros(len(audio) + left + right, dtype=np.float32)
    i, j = max(0, anchor + left), max(0, -anchor - left)
    count = min(len(ref) - i, len(playback) - j)
    ref[i:i+count] = playback[j:j+count]
    result = audio.copy()
    original = np.sum(audio*audio)
    # Pre-emphasis makes short echoes distinguishable from a periodic vowel.
    high = ref[1:] - .94 * ref[:-1]
    for _ in range(7):
        residual = result[1:] - .94 * result[:-1]
        cross = correlate(high, residual, mode="valid", method="fft")
        at = int(np.argmax(np.abs(cross)))
        if cross[at]**2 < .0015 * np.sum(residual**2) * np.sum(high**2):
            break
        # Estimate the frequency response around the selected delay. Short
        # filters account for the speaker, mic and fractional sample delay.
        lead, taps = 6, 64
        y = ref[at:at+len(audio)]
        size = len(audio) // 320 * 320
        frame = result[:size].reshape(-1, 320)
        weights = 1.0 / np.sqrt(np.mean(frame**2, axis=1) + .00004)
        w = np.pad(np.repeat(weights, 320), (0, len(audio)-size), mode="edge")
        yw, xw = y*w, result*w
        yy = correlate(yw, y, mode="full", method="fft")[len(y)-1:len(y)-1+taps]
        xy = correlate(xw, y, mode="full", method="fft")[len(y)-1-lead:len(y)-1-lead+taps]
        yy[0] *= 1.01
        try:
            kernel = solve_toeplitz(yy, xy).astype(np.float32)
        except (np.linalg.LinAlgError, ValueError):
            break
        filtered = np.convolve(y, kernel)[lead:lead+len(y)]
        candidate = result - filtered
        if not np.isfinite(candidate).all() or np.sum(candidate*candidate) >= np.sum(result*result):
            break
        result = candidate
        if np.sum(result*result) < .008 * original:
            return None
    # A faint residual vowel after the user stops speaking can be decoded
    # as a whole extra word. Attenuate only frames dominated by the echo.
    centers = np.arange(320, len(result), 640)

    def energy(a):
        return np.add.reduceat(a*a, np.arange(0, len(a), 640))[:len(centers)]

    ratio = energy(result) / np.maximum(energy(audio - result), 1e-8)
    gain = np.clip(25 * ratio, .12, 1.)
    result *= np.interp(np.arange(len(result)), centers, gain)
    return result


def cancel_linked(links):
    """Stop only work launched by the interrupted local request, including queued children."""
    from era import jobs

    roots = links.stop() if links else ()
    selected = []
    for store, root in roots:
        with store._lock, jobs._db(store.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Submit and cancellation serialize on this same database. A child
            # cannot slip into the gap between taking a snapshot and flagging it.
            rows = conn.execute("""WITH RECURSIVE owned(id) AS (
                 SELECT id FROM jobs WHERE id=? AND parent_id IS NULL
                 UNION SELECT j.id FROM jobs j JOIN owned p ON j.parent_id=p.id
                )
                SELECT id FROM jobs WHERE id IN (SELECT id FROM owned)
                AND (status IN ('queued','running','waiting_user') OR
                     (status='interrupted' AND kind='shift'))
                AND cancel_requested=0 ORDER BY created_at""", (root,)).fetchall()
            for row in rows:
                conn.execute("""UPDATE jobs SET cancel_requested=1, updated_at=?,
                    progress='Останавливаю связанную задачу' WHERE id=?""", (jobs._now(),row["id"]))
                selected.append((store,row["id"]))
    for store, jid in selected:
        store.request_cancel(jid)
    return len(selected)


def cancel_work(store, scope: str) -> str:
    """Take one snapshot of running jobs. A normal stop never targets an idle queue."""
    from era import jobqueue, jobs

    if scope == "all":
        jobqueue.pause(store, True)
    with store._lock, jobs._db(store.path) as conn:
        rows = conn.execute("SELECT id,parent_id FROM jobs WHERE cancel_requested=0 AND "
                            "(status='running' OR (status='queued' AND pid IS NOT NULL))").fetchall()
    active = {r["id"] for r in rows}
    roots = [r["id"] for r in rows if r["parent_id"] not in active]
    if scope != "all" and len(roots) > 1:
        return "Работают несколько задач. Выбери нужную в «Задачах»."
    if not roots:
        return "Очередь на паузе" if scope == "all" else "Нет активной задачи"
    # Mark the parent first. A terminating child must not trigger a retry.
    children = {}
    for row in rows:
        children.setdefault(row["parent_id"], []).append(row["id"])
    ordered = list(roots)
    for jid in ordered:
        ordered.extend(children.get(jid, ()))
    requested = [jid for jid in ordered if store.request_cancel(jid)]
    statuses = {store.get(jid)["status"] for jid in requested}
    if statuses.intersection({"queued", "running"}):
        text = "Остановка запрошена"
    elif statuses == {"cancelled"}:
        text = "Работа остановлена"
    else:
        text = "Работа уже завершилась. Проверь «Задачи»"
    return text + (". Очередь на паузе" if scope == "all" else "")
