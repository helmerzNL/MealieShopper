# CLAUDE.md

Afspraken voor het werken aan MealieShopper (voor Claude Code en andere AI-hulpen).

## Branches

**Er gaan geen pull requests meer rechtstreeks naar `main`.** Alle commits en pull requests gaan naar `beta`; daar draait de beta/dev-build, zodat we kunnen blijven ontwikkelen zonder de stabiele versie te raken.

- Werk op een eigen branch en richt de pull request op `beta` (nooit op `main`).
- Elke push naar `beta` bouwt de container `ghcr.io/helmerznl/mealieshopper:beta` (en `X.Y.Z-beta`) en maakt een pre-release `vX.Y.Z-beta` (`docker.yml` en `release.yml`).
- `main` is de stabiele lijn. Die krijgt alleen een pull request vanuit `beta` (de promotie), op verzoek van de gebruiker. Dat bouwt `latest` en de stabiele release `vX.Y.Z`. `pr-target.yml` laat elke andere pull request naar `main` falen, behalve die van Dependabot: zijn beveiligingsupdates gaan altijd naar `main`, dus de check zet ze over naar `beta` (of sluit ze als de update al in `beta` staat).
- De check `Pull request target` en het verbod op rechtstreeks pushen naar `main` zet de eigenaar aan in de branch protection van GitHub; dat kan niet vanuit de code.

## Releases

**Bij elke nieuwe versie bouw je een nieuwe GitHub release.** Een versie ophogen zonder release is niet af.

1. Verhoog `VERSION` (alleen `X.Y.Z`).
   Draai daarna `python scripts/ha_addon.py`: dat zet de versie in de Home Assistant-add-ons (`homeassistant/`). `tests/test_ha_addon.py` faalt als ze afwijken.
2. Schrijf bovenaan `CHANGELOG.md` een kopje `## vX.Y.Z` met alle features en functies, fixes, verwijderde dingen en de pull requests (en eventuele issues) sinds de vorige versie. Die tekst wordt de release-tekst op GitHub.
3. Schrijf `changelog/X.Y.Z.json`: de korte tekst voor wie de app gebruikt. De app toont hem één keer na een update (**Wat is er nieuw**). Dit volgt [`whats-new.md`](https://github.com/Flux76HQ/App-Guidance/blob/main/shared/guidelines/whats-new.md) van Flux76HQ/App-Guidance, in de vorm waarbij de pull request zelf `VERSION` ophoogt.
   - Per regel `type` (`new`, `improved` of `fix`), `nl` en `en`: één zin zonder opmaak, hooguit 300 tekens, over wat iemand ziet of nu kan, niet over de code.
   - Merkt een gebruiker niets van de versie, schrijf dan `"entries": []`.
   - Bestanden van eerdere versies blijven zoals ze zijn. `tests/test_whatsnew.py` faalt als het bestand ontbreekt of niet klopt.
4. Na het mergen naar `beta` maakt `.github/workflows/release.yml` de pre-release `vX.Y.Z-beta`; na de promotie naar `main` de stabiele release `vX.Y.Z`, met de tekst van alle versies sinds de vorige stabiele release (zo staat ook wat alleen als beta uitkwam erin). Controleer dat de release er staat; zo niet, start de workflow dan handmatig (`workflow_dispatch`).

`tests/test_release.py` faalt als `VERSION` geen kopje in `CHANGELOG.md` heeft.

## Werkwijze

- Maak alleen een pull request als de gebruiker erom vraagt (naar `beta`, zie Branches), en merge alleen op verzoek.
- Houd Nederlands en Engels gelijk: de interface (`static/i18n/`), de README's (`README.md` en `README.en.md`), de handleiding (`docs/handleiding.md` en `docs/handleiding.en.md`) en de voorbeeld-`.env`-bestanden.
- De README's volgen de [README-template](https://github.com/Flux76HQ/App-Guidance/tree/main/shared/templates/readme) van Flux76HQ/App-Guidance: dezelfde kopjes in dezelfde volgorde, en wat daar geen plek heeft (de uitleg per functie, de koppelingen, problemen oplossen) staat in de handleiding. `tests/test_readme.py` bewaakt de kopjes, de links en de ankers.
- Draai de tests met `MEALIESHOPPER_TESTING=1 python -m pytest`. De gewone tests kunnen parallel met `-n auto -m "not volume"` (pytest-xdist), met niet meer workers dan fysieke cores: meer workers laten de bewaking stilstanden melden die van de planner van het OS komen (CI draait daarom `-n 2`). Op CI telt bij de gewone tests een stilstand pas vanaf 250 ms (`MEALIESHOPPER_LOOP_GUARD_MS=250`): de gedeelde VM van de runner haalt een worker ook met twee workers soms tot 190 ms van de processor. Lokaal en in de volumetests is de grens 100 ms. De volumetests (`-m volume`) draaien serieel: ze meten stilstanden van de event loop en mogen de processor niet delen.
- Python-code volgt [Ruff](https://docs.astral.sh/ruff/), met de instellingen in `pyproject.toml` (regellengte 150). Draai voor een commit `ruff check --fix .` en `ruff format .`. De versie staat vast in `requirements-dev.txt`, en de workflow `tests.yml` laat een pull request falen als `ruff check .` of `ruff format --check .` iets vindt.
- Een gemelde bug krijgt bij de fix een test in `tests/test_reported_bugs.py`, met de datum en de melding erbij. Zo komt een fix die later wordt teruggedraaid meteen in de tests boven.
- De back-up en het terugzetten in de app (`mealieshopper/backup.py`) volgen [`backup-restore.md`](https://github.com/Flux76HQ/App-Guidance/blob/main/shared/guidelines/backup-restore.md) van Flux76HQ/App-Guidance. Een nieuwe tabel met gegevens hoort in `backup.DATA_TABLES` (of bewust in `EXCLUDED_TABLES`) en in `tests/test_backup.py`; een test dwingt dat af.
- De server blokkeert nooit: een `async def` wacht en geeft door. Een lus over rijen uit de database, een regex over veel namen, sorteren of samenvoegen van duizenden regels staat in een pure synchrone functie die via `compute.run` in een thread loopt. Die functie leest en schrijft geen cache in een module. Een begrensde memo van een pure functie (`name_keys.TextMemo`) mag wel: dezelfde invoer geeft uit elke thread hetzelfde antwoord, en de memo houdt niets vast dat een aanroeper kan zien of veranderen. Buiten de volumetests faalt een test alleen op een stilstand van de event loop boven 100 ms met een regel van de app op de stack (`tests/loop_watch.py`). Een andere thread die de GIL vasthoudt in een lange aanroep in C, of een ronde van de GC, staat op geen stack van de app: die vangt `quiet` in `tests/test_volume.py`, dat de zware paden op een database van productieschaal draait en daar elke stilstand telt. `compute.run` beschermt niet tegen een lange aanroep in C: die houdt de GIL ook in een thread vast, dus die splits je in stukken, zoals `json_pieces.loads` en `price_archive._staged_lines` doen.
