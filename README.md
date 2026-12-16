# IMAX watchdog

Hlídá rozpis Cinema City Flora a pošle zprávu na Telegram, jakmile kino vypíše
nové termíny filmu „Duna: část třetí“ v IMAX 70mm. Kontroluje každých 10 minut,
běží na GitHub Actions a nepotřebuje vlastní server.

```
🎬 DUNA 3 — nová vlna IMAX termínů!
Nově vypsáno: 31. 12.–6. 1., 28 projekcí
čt 31. 12.: 9:00, 12:20, 15:40
pá 1. 1.: 10:40, 14:00, 17:20, 20:40
…
Kupuj: https://www.cinemacity.cz/films/duna-cast-treti/8105s2r
Nejlepší místa (střed sálu) mizí první.
```

Každý čas ve zprávě je odkaz rovnou na výběr sedadel dané projekce (Telegram
jich zobrazí nejvýš 100, u mimořádně dlouhých zpráv je zbytek prostý text).

## Nastavení

1. **Repo.** Forkni tohle repo, nebo ho nahraj jako vlastní **veřejné** repo.
   V soukromém by měsíční limit minut zdarma došel za pár dnů. V kódu ani ve
   stavu nic citlivého není.
2. **Bot.** V Telegramu napiš [@BotFather](https://t.me/BotFather) příkaz
   `/newbot`, zvol jméno a ulož si token. Pak otevři chat se svým novým botem
   a pošli mu `/start`, jinak ti nesmí psát.
3. **Chat ID.** V prohlížeči otevři `https://api.telegram.org/bot<TOKEN>/getUpdates`
   a najdi číslo v `"chat":{"id":…}`. Když je výsledek prázdný, pošli botovi
   ještě jednu zprávu a stránku obnov.
4. **Secrets.** V repu Settings → Secrets and variables → Actions → New
   repository secret. Založ `TELEGRAM_BOT_TOKEN` a `TELEGRAM_CHAT_ID`.
   Nikdy je nepiš do souborů v repu.
5. **Actions.** Na záložce Actions povol workflows (u forku jsou vypnuté).
6. **Zkouška.** Actions → IMAX watchdog → Run workflow → `test-zpravy`.
   Do minuty má přijít zpráva „IMAX watchdog je připojený“.
7. **Start.** Run workflow → `hlidat`. Od té chvíle se hlídání udržuje samo.

První kontrola s prázdným stavem (seed) jen uloží, co je vypsané, a nic nepošle.
Repo už uložený stav obsahuje. Pokud začínáš výrazně později, smaž `state.json`,
ať první zpráva neohlásí termíny, které jsou dávno venku.

## Jak to funguje

| Soubor | K čemu je |
|---|---|
| `watchdog.py` | jedna kontrola: stáhnout, porovnat, poslat, uložit |
| `loop.sh` | opakuje kontrolu po 10 minutách a commituje stav |
| `.github/workflows/watch.yml` | spouští smyčku a po 5 hodinách a 20 minutách na ni naváže dalším během |
| `state.json` | co už watchdog viděl |
| `config.yaml` | filmy, kino a přepínače |

- **Nová vlna** je hrací den, který ve stavu ještě není. Všechny novinky jedné
  kontroly přijdou v jedné zprávě.
- **Stav jen přibývá.** Když projekce zmizí a vrátí se, nic se nestane.
- **Hrací den** se bere z `businessDay`. Projekce v 0:01 tak patří
  k předchozímu dni a nevypadá jako nové datum.
- **IMAX projekce** má atribut `70-mm`, nebo se hraje v sále s „IMAX“ v názvu.
  Atribut `imax` u 70mm projekcí v API chybí.
- **Stav se ukládá až po doručení zprávy.** Když Telegram neodpoví, další
  kontrola to zkusí znovu.
- **Výpadek zdroje** se přeskočí potichu. Po 8 neúspěšných kontrolách v řadě
  (asi 80 minut) přijde jedna servisní zpráva. Za výpadek se počítá i to, když
  naráz zmizí všechny známé budoucí projekce.

### Proč smyčka, a ne cron každých 15 minut

GitHub plánované běhy vynechává. U dvou veřejných watchdogů s cronem 4× za
hodinu vycházel na přelomu listopadu a prosince 2026 medián rozestupů 109
a 263 minut, nejdelší mezera měla 26 hodin. Jeden dlouhý běh, který si sám spustí další, drží interval přesně.
Cron zůstal jako záloha, která řetěz obnoví, kdyby se přetrhl.

Smyčka drží jeden runner GitHubu obsazený nepřetržitě. Veřejné repo za to nic
neplatí, ale podmínky GitHub Actions počítají hlavně s prací na softwaru, takže
GitHub může takové použití omezit. Skript na Actions nezávisí: na vlastním
serveru stačí cron, který každých 10 minut pustí `python watchdog.py`.

## Provoz

- **Změna configu nebo `state.json`** přímo na GitHubu se projeví do další
  kontroly, tedy do 10 minut. Po změně `loop.sh` nebo workflow spusť znovu
  `hlidat`, nový běh nahradí ten starý.
- **Vypnutí:** Actions → IMAX watchdog → ⋯ → Disable workflow a zruš běžící běh.
- **Červený běh** znamená chybné nastavení, opakovaně nedoručenou zprávu, nebo
  potíž s během samotným. GitHub o něm pošle e-mail, důvod je v logu. Po opravě
  nastavení spusť `hlidat` ručně, v ostatních případech hlídání naváže samo.
- **Log:** u každé kontroly je počet stažených projekcí, rozdíl proti stavu
  a rozhodnutí, jestli se něco poslalo.
- **60 dnů bez commitu:** GitHub by plánovaný workflow vypnul. Watchdog proto
  aspoň jednou měsíčně commitne stav.

### Další film

Otevři stránku filmu na cinemacity.cz. Z adresy
`cinemacity.cz/films/<slug>/<cc_film_id>` přepiš obě hodnoty do `config.yaml`
podle vzoru, který tam je zakomentovaný. Nový film se poprvé jen potichu načte.
Když ještě nemá vypsané termíny, ohlásí se hned první vlna.

### Zkouška nanečisto

Simulace vlny naostro: v `state.json` smaž z `dates` několik posledních dnů
a commitni. Do 10 minut přijde jedna zpráva přesně s těmi dny a další kontrola
už mlčí.

Lokálně (Windows PowerShell):

```powershell
pip install -r requirements.txt
$env:DRY_RUN = "1"; python watchdog.py
python -m unittest discover tests
```

## Zdroje

Data pocházejí z veřejného JSON API webu cinemacity.cz. Inspirace:
[tolinofc](https://github.com/tolinofc/cinemacity-watchdog),
[Endiiik](https://github.com/Endiiik/duna-imax-watchdog),
[kytart](https://github.com/kytart/cinemacity-watchdog).
Kinomaniak.cz jako záložní zdroj použitý není: týden po vlně z 9. 12. 2026 její
termíny (24.–30. 12.) pořád neukazoval, takže by novou vlnu nezachytil.
