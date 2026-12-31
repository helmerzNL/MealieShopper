"""Startpunt van de container: zet de opties van de Home Assistant-add-on om in omgevingsvariabelen, zorgt dat de server als
gewone gebruiker draait, en start hem.

Zonder `/data/options.json` (het bestand waarin de Supervisor de opties van een add-on zet) komen er geen variabelen bij.

De container begint als root. Dit script maakt de data-map van de gewone gebruiker (`PUID` en `PGID`), geeft de rechten van
root op en start het commando uit de Dockerfile (hypercorn) of het commando dat je zelf meegeeft. Kan de data-map niet van die
gebruiker worden, of kan hij er niet in schrijven, dan start de server als root, zoals voor deze stap, met een regel in het log.
Start de container al als een andere gebruiker (`--user`), dan verandert er niets.

Alleen de standaardbibliotheek, zodat dit ook werkt voordat de app is geladen.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

OPTIONS_FILE = "/data/options.json"

# Optie in config.yaml -> omgevingsvariabele van de app. Een lege of ontbrekende optie zet niets: dan geldt wat de app zelf
# als standaard heeft (en wat de beheerder in de app instelt gaat toch voor).
OPTION_ENV = {
    "mealie_url": "MEALIE_URL",
    "mealie_api_token": "MEALIE_API_TOKEN",
    "public_base_url": "MEALIESHOPPER_PUBLIC_BASE_URL",
    "auth_secret": "MEALIESHOPPER_AUTH_SECRET",
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "openai_api_key": "OPENAI_API_KEY",
    "anthropic_base_url": "ANTHROPIC_BASE_URL",
    "openai_base_url": "OPENAI_BASE_URL",
    "picnic_country_code": "PICNIC_COUNTRY_CODE",
    "offers_schedule": "MEALIESHOPPER_OFFERS_SCHEDULE",
    "offers_sync_hour": "MEALIESHOPPER_OFFERS_SYNC_HOUR",
    "mcp": "MEALIESHOPPER_MCP",
    "update_check": "MEALIESHOPPER_UPDATE_CHECK",
    "audit_log": "MEALIESHOPPER_AUDIT_LOG",
    "audit_retention_days": "MEALIESHOPPER_AUDIT_RETENTION_DAYS",
    "trusted_proxies": "MEALIESHOPPER_TRUSTED_PROXIES",
    "require_https": "MEALIESHOPPER_REQUIRE_HTTPS",
    "frame_ancestors": "MEALIESHOPPER_FRAME_ANCESTORS",
    "allow_local_imports": "MEALIESHOPPER_ALLOW_LOCAL_IMPORTS",
    "rp_id": "RP_ID",
    "rp_origins": "RP_ORIGINS",
    "rp_name": "RP_NAME",
}

# De gebruiker als PUID en PGID niet gezet zijn en de data-map van root is: `nobody:users` van Unraid, waar daar alle mappen in
# appdata van zijn. Op andere systemen hoort 99 bij geen enkel account, dus niemand krijgt er toegang tot de map bij.
DEFAULT_UID = 99
DEFAULT_GID = 100

# Niet van de app: de Supervisor van Home Assistant schrijft zijn opties zelf (als root), en `lost+found` is van het bestandssysteem.
NOT_OURS = frozenset({"options.json", "lost+found"})
# Wat de app in de data-map moet kunnen lezen en schrijven, als het er al is.
APP_FILES = ("auth.sqlite3", "auth.sqlite3-wal", "auth.sqlite3-shm", "auth.sqlite3-journal", "secret.key")
APP_FOLDERS = ("images", "shared-prices")
# Mappen die nooit van een gewone gebruiker worden, ook niet als MEALIESHOPPER_DATA_DIR er per ongeluk naar wijst.
SYSTEM_FOLDERS = frozenset("/ /app /bin /boot /dev /etc /home /lib /lib64 /mnt /opt /proc /root /run /sbin /srv /sys /tmp /usr /var /venv".split())
MAX_CHOWN_FAILURES = 25  # een bestandssysteem dat geen eigenaren kent of wijzigt: dan niet elke start door duizenden bestanden


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


def env_from_options(options: dict[str, Any]) -> dict[str, str]:
    """De omgevingsvariabelen die bij de ingevulde opties horen; onbekende, lege en null-opties vallen weg."""
    env = {}
    for option, name in OPTION_ENV.items():
        value = options.get(option)
        if value is None:
            continue
        text = _text(value)
        if text:
            env[name] = text
    return env


def load_options(path: str = OPTIONS_FILE) -> dict[str, Any]:
    """De opties van de add-on, of {} buiten Home Assistant of als het bestand onleesbaar is."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _log(text: str) -> None:
    print(f"docker-entrypoint.py: {text}", file=sys.stderr, flush=True)


def _id_from_env(name: str) -> int | None:
    """PUID of PGID als getal, of None als hij leeg of ongeldig is."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdigit() and len(raw) <= 10 and int(raw) < 2**32 - 1:
        return int(raw)
    _log(f"{name}={raw!r} is geen gebruikers- of groepsnummer en telt niet mee / is not a user or group number and is ignored")
    return None


def _host_root(uid_map: str = "/proc/self/uid_map") -> bool:
    """Of root in deze container ook root op de host is. Bij rootless Docker, userns-remap en een unprivileged LXC niet: daar
    hoort de root van de container al bij een gewone gebruiker, en zou een ander nummer de data-map juist van die gebruiker
    afnemen."""
    try:
        first = Path(uid_map).read_text(encoding="ascii").split()
    except (OSError, ValueError):
        return True
    return first[:2] == ["0", "0"]


def target_ids(folder: str) -> tuple[int, int] | None:
    """De gebruiker en groep waaronder de server draait, of None om root te blijven (`PUID=0`, of een container waarvan root al
    een gewone gebruiker op de host is). `PUID` en `PGID` gaan voor; anders de eigenaar die de data-map al heeft als dat niet
    root is, en anders 99:100."""
    uid, gid = _id_from_env("PUID"), _id_from_env("PGID")
    if uid is None:
        if not _host_root():
            return None
        info = os.stat(folder)
        if info.st_uid != 0:
            uid = info.st_uid
            gid = (info.st_gid or DEFAULT_GID) if gid is None else gid
        else:
            uid = DEFAULT_UID
    if uid == 0:
        return None
    return uid, DEFAULT_GID if gid is None else gid


def _as_user(uid: int, gid: int, check: Callable[[], bool]) -> bool:
    """Draait `check` in een kindproces als `uid:gid`, zonder de rechten van dit proces aan te raken. False als dat niet lukt."""
    child = os.fork()
    if child == 0:
        code = 1
        try:
            become(uid, gid)
            code = 0 if check() else 1
        except BaseException:  # noqa: BLE001 - het kind eindigt altijd hier, nooit in de code van de ouder
            code = 1
        finally:
            os._exit(code)
    return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0


def become(uid: int, gid: int) -> None:
    """Geeft root definitief op: eerst de groepen, dan de gebruiker (andersom mag het niet meer)."""
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


class _GiveUp(Exception):
    """Te veel mislukte pogingen om een eigenaar te wijzigen."""


def take_ownership(folder: str, uid: int, gid: int) -> int:
    """Maakt `folder` en alles erin van `uid:gid`. Geeft het aantal dat niet lukte.

    Een map krijgt zijn nieuwe eigenaar na zijn inhoud. Een submap die al klopt is dus klaar en wordt overgeslagen: een gewone
    start bekijkt alleen wat direct in de data-map staat, en een onderbroken ronde gaat verder waar hij was. Symlinks worden
    niet gevolgd: de link zelf krijgt de eigenaar, waar hij naar wijst blijft zoals het is.
    """
    failures = 0

    def give(name: str, info: os.stat_result, parent: int) -> None:
        nonlocal failures
        if (info.st_uid, info.st_gid) == (uid, gid):
            return
        try:
            os.chown(name, uid, gid, dir_fd=parent, follow_symlinks=False)
            now = os.stat(name, dir_fd=parent, follow_symlinks=False)
            changed = (now.st_uid, now.st_gid) == (uid, gid)
        except FileNotFoundError:
            return
        except OSError:
            changed = False
        if not changed:
            failures += 1
            if failures >= MAX_CHOWN_FAILURES:
                raise _GiveUp

    def walk(fd: int, top: bool) -> None:
        nonlocal failures
        try:
            names = os.listdir(fd)
        except OSError:
            failures += 1
            return
        for name in names:
            if top and name in NOT_OURS:
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode) and (info.st_uid, info.st_gid) != (uid, gid):
                try:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError:
                    failures += 1
                    continue
                try:
                    walk(child, False)
                finally:
                    os.close(child)
            give(name, info, fd)

    root = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        walk(root, True)
        give(".", os.stat(root), root)
    except _GiveUp:
        pass
    finally:
        os.close(root)
    return failures


def usable(folder: str) -> bool:
    """Kan de huidige gebruiker met de data-map werken: een bestand maken, en de database, het geheim en de mappen van de app
    lezen en schrijven? Echt openen: `os.access` zegt op een netwerkschijf niet altijd wat er straks gebeurt."""
    probe = os.path.join(folder, f".write-check-{os.getpid()}")
    try:
        os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        os.unlink(probe)
        for name in APP_FILES:
            # Het geheim leest de app alleen: een secret dat alleen-lezen is gemount, is goed.
            mode = os.O_RDONLY if name == "secret.key" else os.O_RDWR
            try:
                os.close(os.open(os.path.join(folder, name), mode))
            except FileNotFoundError:
                continue
    except OSError:
        return False
    paths = [os.path.join(folder, name) for name in APP_FOLDERS]
    return all(os.access(path, os.R_OK | os.W_OK | os.X_OK) for path in paths if os.path.isdir(path))


def leave_root() -> None:
    """Draai verder als gewone gebruiker. Lukt dat niet zonder de gegevens kwijt te raken, dan blijft het proces root."""
    if os.geteuid() != 0:
        return
    folder = os.path.realpath(os.environ.get("MEALIESHOPPER_DATA_DIR", "data"))
    stays = "de server draait als root, zoals voorheen / the server runs as root, as before"
    if folder in SYSTEM_FOLDERS:
        _log(f"{folder} is een systeemmap / is a system folder; {stays}")
        return
    try:
        os.makedirs(folder, exist_ok=True)
        ids = target_ids(folder)
        if ids is None:
            return
        # Eerst of het wisselen mag (`cap_drop: ALL` staat het niet toe): anders zou de map al van een ander zijn terwijl root blijft.
        if not _as_user(*ids, lambda: True):
            _log(f"wisselen naar gebruiker {ids[0]}:{ids[1]} mag hier niet / switching user is not allowed here; {stays}")
            return
        failures = take_ownership(folder, *ids)
        if not _as_user(*ids, lambda: usable(folder)):
            _log(
                f"gebruiker {ids[0]}:{ids[1]} kan niet in {folder} schrijven / cannot write to {folder}; {stays}. "
                "Zet PUID en PGID op de eigenaar van de map / Set PUID and PGID to the owner of the folder."
            )
            return
        if failures:
            _log(f"niet alles in {folder} kreeg eigenaar {ids[0]}:{ids[1]} / not everything got this owner (at least {failures})")
        become(*ids)
    except (OSError, RecursionError) as exc:
        _log(f"{exc}; {stays}")
        return
    os.environ["HOME"] = "/"  # zoals bij `docker run --user`: /root is niet meer leesbaar
    _log(f"de server draait als gebruiker {ids[0]}:{ids[1]} / the server runs as user {ids[0]}:{ids[1]}")


def main(argv: list[str]) -> None:
    os.environ.update(env_from_options(load_options(os.environ.get("MEALIESHOPPER_OPTIONS_FILE", OPTIONS_FILE))))
    command = argv[1:]
    if not command:
        sys.exit("docker-entrypoint.py: geen commando om te starten")
    leave_root()
    os.execvp(command[0], command)


if __name__ == "__main__":
    main(sys.argv)
