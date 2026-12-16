#!/usr/bin/env python3
"""Hlídač nových IMAX termínů v Cinema City.

Jedno spuštění = jedna kontrola: stáhnout rozpis, porovnat se state.json,
případně poslat JEDNU zprávu na Telegram a teprve potom uložit stav.
Opakování a commit stavu řeší loop.sh. Popis provozu je v README.md.

Návratové kódy: 0 v pořádku (i při výpadku zdroje), 1 neočekávaná chyba,
2 zprávu se nepodařilo doručit (stav se neuložil), 3 chybné nastavení.
"""

import argparse
import copy
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

API = "https://www.cinemacity.cz/cz/data-api-service/v1/quickbook/10101"
USER_AGENT = "imax-watchdog/1.0 (personal schedule checker)"
TZ = ZoneInfo("Europe/Prague")
ROOT = Path(__file__).resolve().parent
CZ_DAYS = ["po", "út", "st", "čt", "pá", "so", "ne"]

# Kolik sekund smí trvat stahování jednotlivých dnů. Při výpadku by se jinak
# čekalo na timeout u každého dne zvlášť.
FETCH_BUDGET = 240
# Telegram bere nejvýš 4096 znaků textu a 100 odkazů na zprávu. Delší zprávu
# odmítne celou, takže by se vlna neohlásila vůbec.
MAX_TEXT = 3900
MAX_DAY_LINES = 40
MAX_LINKS = 90


class SourceError(Exception):
    """Cinema City API neodpovědělo, nebo odpovědělo něčím jiným, než čekáme."""


class NotifyError(Exception):
    """Zprávu se nepodařilo doručit."""


class ConfigError(Exception):
    """Chybí nebo je rozbité nastavení (config, stav, tokeny)."""


@dataclass(frozen=True)
class Screening:
    film_id: str
    event_id: str
    day: str  # hrací den (businessDay), ne kalendářní datum začátku
    time: str  # HH:MM
    attributes: frozenset
    auditorium: str
    sold_out: bool


# --- Zdroj dat -------------------------------------------------------------


def api_get(path, attempts=3):
    last = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(5 * attempt)
        try:
            request = urllib.request.Request(API + path, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)["body"]
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
            last = exc
    raise SourceError(f"{path.split('?')[0]}: {last!r}")


def parse_event(event, queried_day):
    start = datetime.fromisoformat(event["eventDateTime"])
    # Projekce v 0:01 patří v programu k předchozímu dni. Kdyby se den bral
    # z eventDateTime, vypadala by jako termín na dosud nevypsané datum.
    day = date.fromisoformat(event.get("businessDay") or queried_day)
    if not event["id"]:
        raise ValueError("projekce bez id")
    return Screening(
        film_id=str(event["filmId"]).lower(),
        event_id=str(event["id"]),
        day=day.isoformat(),
        time=start.strftime("%H:%M"),
        attributes=frozenset(event["attributeIds"]),
        auditorium=event.get("auditorium") or "",
        sold_out=bool(event.get("soldOut")) or event.get("availabilityRatio") == 0,
    )


def fetch_screenings(cinema_id, today, window_days, known_days=frozenset()):
    """Vrátí (projekce, chyby). Neprázdné chyby = data nejsou úplná.

    Dosud neviděné dny jdou první a nepovedené se opakují až po projití všech,
    aby novou vlnu nezdržely chyby u jiných dnů.
    """
    until = today + timedelta(days=window_days)
    try:
        days = api_get(f"/dates/in-cinema/{cinema_id}/until/{until}?attr=&lang=cs_CZ")["dates"]
        days = sorted(date.fromisoformat(d).isoformat() for d in days)
        if not days:
            raise SourceError("kino podle API nemá v programu ani jeden den")
    except (SourceError, KeyError, TypeError, ValueError) as exc:
        return [], [f"seznam dnů: {exc}"]

    found, failed = {}, {}
    pending = sorted(days, key=lambda d: (d in known_days, d))
    deadline = time.monotonic() + FETCH_BUDGET
    for attempt in range(3):
        if attempt:
            time.sleep(5 * attempt)
        failed = {}
        for day in pending:
            if time.monotonic() > deadline:
                failed[day] = "na stažení nezbyl čas"
                continue
            path = f"/film-events/in-cinema/{cinema_id}/at-date/{day}?attr=&lang=cs_CZ"
            try:
                events = list(api_get(path, attempts=1)["events"])
            except (SourceError, KeyError, TypeError) as exc:
                failed[day], events = exc, []
            for event in events:
                # Jeden vadný záznam nesmí schovat ostatní projekce dne.
                try:
                    screening = parse_event(event, day)
                    found[screening.event_id] = screening
                except (KeyError, TypeError, ValueError, AttributeError) as exc:
                    failed[day] = f"nečitelná projekce ({exc!r})"
            time.sleep(0.2)
        pending = list(failed)
        if not pending:
            break
    return list(found.values()), [f"den {day}: {exc}" for day, exc in failed.items()]


def matches(film, screening):
    """Správný film a k tomu 70mm atribut NEBO sál s „IMAX“ v názvu.

    Pozor, 70mm projekce atribut „imax“ nemá. Sál je pojistka pro případ,
    že by u nové vlny atribut chyběl; běžné sály neprojdou ani jednou cestou.
    """
    if screening.film_id != str(film["cc_film_id"]).lower():
        return False
    if screening.attributes & set(film.get("attributes") or []):
        return True
    hall = screening.auditorium.lower()
    return any(name.lower() in hall for name in film.get("auditoriums") or [])


# --- Vyhodnocení -----------------------------------------------------------


def time_key(hhmm):
    """Řazení v rámci hracího dne: časy po půlnoci patří na konec."""
    return (hhmm < "06:00", hhmm)


def evaluate(config, old_state, screenings, errors, today):
    """Porovná rozpis se stavem. Nic neposílá ani neukládá.

    Vrací (nový stav, text zprávy nebo None, řádky do logu).
    """
    state = copy.deepcopy(old_state)
    errors = list(errors)
    sections, log = [], []

    for film in config["films"]:
        slug, label = film["slug"], film["label"]
        hits = sorted(
            (s for s in screenings if matches(film, s)),
            key=lambda s: (s.day, time_key(s.time)),
        )
        log.append(f"{label}: staženo {len(hits)} hlídaných projekcí")

        known = state["films"].get(slug)
        if known is None:
            if errors:
                log.append(f"{label}: první načtení odloženo, data nejsou úplná")
                continue
            known = state["films"][slug] = {"horizon": None, "event_ids": [], "dates": {}}
            remember(known, hits)
            if config.get("notify_freed_seats"):
                known["sold_out"] = sorted(s.event_id for s in hits if s.sold_out)
            log.append(f"{label}: seed, {len(known['dates'])} dnů uloženo bez notifikace")
            continue

        # Jedna projekce zmizet může (běžný šum). Když ale zmizí všechny
        # budoucí naráz, je rozbitý zdroj nebo filtr a mlčet by bylo špatně.
        expected = [d for d in known["dates"] if d > today.isoformat()]
        if expected and not any(s.day > today.isoformat() for s in hits):
            errors.append(f"{label}: zmizely všechny známé budoucí projekce ({len(expected)} dnů)")

        new_days = [s for s in hits if s.day not in known["dates"]]
        new_times = [
            s for s in hits if s.day in known["dates"] and s.time not in known["dates"][s.day]
        ]
        if new_days:
            sections.append(render_wave(film, new_days))
        if new_times and config.get("notify_new_times"):
            sections.append(
                render_list(film, f"🕘 {label} — přidané časy ve známých dnech", new_times)
            )
        if config.get("notify_freed_seats"):
            was_sold_out = set(known.get("sold_out", []))
            freed = [s for s in hits if s.event_id in was_sold_out and not s.sold_out]
            if freed:
                sections.append(
                    render_list(film, f"🎟️ {label} — uvolněná místa na vyprodaných projekcích", freed)
                )
            still = was_sold_out - {s.event_id for s in hits}
            known["sold_out"] = sorted(still | {s.event_id for s in hits if s.sold_out})

        log.append(
            f"{label}: nové dny {sorted({s.day for s in new_days}) or 'žádné'}, "
            f"nové časy ve známých dnech {[f'{s.day} {s.time}' for s in new_times] or 'žádné'}"
            + ("" if config.get("notify_new_times") or not new_times else " (jen uloženo)")
        )
        remember(known, hits)

    if errors:
        log += [f"CHYBA ZDROJE: {e}" for e in errors]
        limit = config["failure_limit"]
        # Počítadlo se zastaví na limitu, ať se stav nemění při každé kontrole.
        state["failures"] = min(state["failures"] + 1, limit)
        if state["failures"] >= limit and not state["outage_notified"]:
            sections.append(render_outage(config, limit, errors[0]))
            state["outage_notified"] = True
    else:
        state["failures"] = 0
        state["outage_notified"] = False

    # GitHub po 60 dnech bez commitu plánovaný workflow vypne. Změna měsíce
    # zajistí aspoň jeden commit měsíčně i v době, kdy se nic neděje.
    state["month"] = today.strftime("%Y-%m")

    return state, fit_telegram(sections) or None, log


def remember(known, hits):
    """Stav jen přibývá: co už jsme jednou viděli, se nikdy nemaže."""
    for s in hits:
        times = known["dates"].setdefault(s.day, [])
        if s.time not in times:
            times.append(s.time)
            times.sort(key=time_key)
    known["dates"] = dict(sorted(known["dates"].items()))
    known["event_ids"] = sorted(set(known["event_ids"]) | {s.event_id for s in hits})
    known["horizon"] = max(known["dates"], default=None)


# --- Texty zpráv -----------------------------------------------------------


def film_url(film):
    return f"https://www.cinemacity.cz/films/{film['slug']}/{film['cc_film_id']}"


def fmt_day(iso):
    d = date.fromisoformat(iso)
    return f"{d.day}. {d.month}."


def plural_screenings(n):
    return f"{n} projekce" if n < 5 else f"{n} projekcí"


def day_lines(hits):
    """„čt 31. 12.: 9:00, 12:20“, každý čas je odkaz rovnou na výběr sedadel."""
    by_day = {}
    for s in hits:
        by_day.setdefault(s.day, []).append(s)
    lines = []
    for day, items in list(by_day.items())[:MAX_DAY_LINES]:
        times = []
        for s in items:
            hour, minute = s.time.split(":")
            text = f"{int(hour)}:{minute}"
            if re.fullmatch(r"\w+", s.event_id):
                text = f'<a href="https://tickets.cinemacity.cz/order/{s.event_id}">{text}</a>'
            if s.time < "06:00":
                text += " (po půlnoci)"
            times.append(text)
        weekday = CZ_DAYS[date.fromisoformat(day).weekday()]
        lines.append(f"{weekday} {fmt_day(day)}: {', '.join(times)}")
    if len(by_day) > MAX_DAY_LINES:
        lines.append(f"… a další dny ({len(by_day) - MAX_DAY_LINES})")
    return lines


def render_wave(film, hits):
    first, last = fmt_day(hits[0].day), fmt_day(hits[-1].day)
    span = first if first == last else f"{first}–{last}"
    return "\n".join(
        [
            f"🎬 <b>{html.escape(film['label'])} — nová vlna IMAX termínů!</b>",
            f"Nově vypsáno: {span}, {plural_screenings(len(hits))}",
            *day_lines(hits),
            f"Kupuj: {html.escape(film_url(film))}",
            "Nejlepší místa (střed sálu) mizí první.",
        ]
    )


def render_list(film, title, hits):
    return "\n".join(
        [f"<b>{html.escape(title)}</b>", *day_lines(hits), f"Kupuj: {html.escape(film_url(film))}"]
    )


def visible_length(text):
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def fit_telegram(sections):
    """Složí zprávu tak, aby ji Telegram přijal.

    Když je moc dlouhá, zkrátí každou část zvlášť po celých řádcích (žádná
    značka nepřesahuje řádek). Nadpis a souhrn každé části tak vždy zůstanou.
    """
    if visible_length("\n\n".join(sections)) > MAX_TEXT:
        limit = MAX_TEXT // len(sections)
        sections = [cut_lines(section, limit) for section in sections]
    lines, links = [], 0
    for line in "\n\n".join(sections).split("\n"):
        links += line.count("<a ")
        if links > MAX_LINKS:
            line = re.sub(r"</?a\b[^>]*>", "", line)
        lines.append(line)
    return "\n".join(lines)


def cut_lines(text, limit):
    note = "… zkráceno, zbytek je na webu Cinema City."
    lines, size = [], len(note)
    for line in text.split("\n"):
        size += visible_length(line) + 1
        if size > limit:
            return "\n".join([*lines, note])
        lines.append(line)
    return text


def render_outage(config, limit, error):
    urls = "\n".join(html.escape(film_url(f)) for f in config["films"])
    return (
        "⚠️ <b>IMAX watchdog nevidí data</b>\n"
        f"Selhalo {limit} kontrol po sobě, nové termíny teď nemusím zachytit. "
        "Dokud se to neopraví, další upozornění na výpadek nepošlu.\n"
        f"Poslední chyba: {html.escape(error[:300])}\n"
        f"Zkontroluj ručně:\n{urls}"
    )


# --- Telegram --------------------------------------------------------------


def telegram_credentials():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise ConfigError("chybí TELEGRAM_BOT_TOKEN nebo TELEGRAM_CHAT_ID (viz README)")
    return token, chat_id


def send_telegram(text):
    """Pošle zprávu, při neúspěchu to zkusí ještě jednou."""
    token, chat_id = telegram_credentials()
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
    ).encode()
    problem = None
    for attempt in range(2):
        if attempt:
            time.sleep(5)
        try:
            request = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                if json.load(response).get("ok"):
                    return
                problem = "Telegram odpověděl ok=false"
        except urllib.error.HTTPError as exc:
            detail = exc.read(300).decode("utf-8", "replace").replace(token, "***")
            problem = f"HTTP {exc.code}: {detail}"
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # Jen typ chyby: její text může obsahovat URL i s tokenem.
            problem = type(exc).__name__
        print(f"Telegram, pokus {attempt + 1}/2: {problem}")
    raise NotifyError(problem)


# --- Soubory a spuštění ----------------------------------------------------


def load_config(path):
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        for key in ("cinema_id", "window_days", "failure_limit"):
            config[key] = int(config[key])
            if config[key] < 1:
                raise ValueError(f"{key} musí být aspoň 1")
        slugs = [film["slug"] for film in config["films"]]
        if not slugs or len(slugs) != len(set(slugs)):
            raise ValueError("films musí mít aspoň jeden film a každý jiný slug")
        for film in config["films"]:
            film["label"], film["cc_film_id"]  # povinné klíče
            rules = [*(film.get("attributes") or []), *(film.get("auditoriums") or [])]
            if not rules or not all(rules):
                raise ValueError(f"{film['slug']}: attributes/auditoriums chybí nebo jsou prázdné")
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"{path.name}: {exc!r}") from exc
    return config


def load_state(path):
    """Chybějící soubor = prázdný stav (seed). Rozbitý soubor je chyba:
    tichý nový seed by mohl spolknout právě vypsanou vlnu."""
    if not path.exists():
        return {"failures": 0, "outage_notified": False, "month": None, "films": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if type(state["failures"]) is not int or type(state["outage_notified"]) is not bool:
            raise ValueError("failures musí být číslo a outage_notified true/false")
        for known in state["films"].values():
            known["event_ids"], known["dates"].items()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ConfigError(f"{path.name}: {exc!r}") from exc
    return state


def save_state(path, state):
    tmp = path.with_suffix(".tmp")
    text = json.dumps(state, ensure_ascii=False, indent=1) + "\n"
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def run_check(config, state_path, dry_run, now=None):
    now = now or datetime.now(TZ)
    print(f"Kontrola {now:%Y-%m-%d %H:%M} (Praha){' [DRY RUN]' if dry_run else ''}")
    old_state = load_state(state_path)
    known = [set(film["dates"]) for film in old_state["films"].values()]
    screenings, errors = fetch_screenings(
        config["cinema_id"],
        now.date(),
        config["window_days"],
        set.intersection(*known) if known else frozenset(),
    )
    state, message, log = evaluate(config, old_state, screenings, errors, now.date())
    print("\n".join(log))

    if dry_run:
        print(f"Rozhodnutí: DRY RUN, nic neposílám ani neukládám. Zpráva by byla:\n{message}")
        return
    if message:
        print(f"Rozhodnutí: posílám zprávu\n{message}")
        send_telegram(message)
        print("Zpráva doručena.")
    else:
        print("Rozhodnutí: notifikace ne, není co hlásit.")
    if state != old_state:
        save_state(state_path, state)
        print("Stav uložen.")


def main():
    parser = argparse.ArgumentParser(description="Hlídač nových IMAX termínů v Cinema City")
    parser.add_argument("--test-message", action="store_true", help="jen pošle zkušební zprávu")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")

    dry_run = os.environ.get("DRY_RUN") == "1"
    try:
        if not dry_run:
            telegram_credentials()  # ať se chybějící token pozná hned, ne až při vlně
        config = load_config(ROOT / "config.yaml")
        if args.test_message:
            labels = ", ".join(html.escape(f["label"]) for f in config["films"])
            text = f"✅ IMAX watchdog je připojený. Hlídám: {labels}."
            if dry_run:
                print(f"DRY RUN, neposílám: {text}")
            else:
                send_telegram(text)
                print("Zkušební zpráva doručena.")
        else:
            run_check(config, ROOT / "state.json", dry_run)
    except NotifyError as exc:
        print(f"::error::Zprávu se nepodařilo doručit ({exc}). Stav neukládám, zkusím to příště.")
        return 2
    except ConfigError as exc:
        print(f"::error::Chybné nastavení: {exc}")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
