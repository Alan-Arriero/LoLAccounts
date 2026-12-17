from __future__ import annotations

import io
import json
import ssl
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from fastapi import HTTPException

import app
import updater
import riot_login


@contextmanager
def closing_connection(path: Path):
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


class AccountRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_hourly_refresh_deadline_uses_spain_clock(self) -> None:
        spain = ZoneInfo("Europe/Madrid")
        for month in (1, 8):
            now = datetime(2026, month, 18, 12, 17, tzinfo=spain)
            deadline = app._next_rank_refresh_deadline(now.timestamp())
            next_refresh = datetime.fromtimestamp(deadline, spain)

            self.assertEqual(
                (next_refresh.year, next_refresh.month, next_refresh.day, next_refresh.hour,
                 next_refresh.minute, next_refresh.second),
                (2026, month, 18, 13, 0, 0),
            )

    def test_rank_refresh_start_catches_up_after_a_missed_hour(self) -> None:
        spain = ZoneInfo("Europe/Madrid")
        last_success = datetime(2026, 11, 19, 12, 0, 15, tzinfo=spain).timestamp()
        before_deadline = datetime(2026, 11, 19, 12, 59, tzinfo=spain).timestamp()
        after_deadline = datetime(2026, 11, 19, 13, 5, tzinfo=spain).timestamp()

        self.assertEqual(
            app._rank_refresh_start_deadline(last_success, before_deadline),
            datetime(2026, 11, 19, 13, 0, tzinfo=spain).timestamp(),
        )
        self.assertEqual(
            app._rank_refresh_start_deadline(last_success, after_deadline),
            after_deadline,
        )
        self.assertEqual(app._rank_refresh_start_deadline(None, before_deadline), before_deadline)

    def test_rank_refresh_success_timestamp_persists(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"
            timestamp = 1_800_000_000.0
            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
            ):
                app.init_db()
                self.assertIsNone(app._read_rank_refresh_last_success())
                app._write_rank_refresh_last_success(timestamp)
                self.assertEqual(app._read_rank_refresh_last_success(), timestamp)

    async def test_logo_endpoint_serves_the_root_logo(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            logo = Path(temporary) / "image.png"
            logo.write_bytes(b"logo")
            with patch.object(app, "ASSET_ROOT", Path(temporary)):
                response = await app.application_logo()

            self.assertEqual(Path(response.path), logo)
            self.assertEqual(response.media_type, "image/png")

    async def test_accounts_per_row_setting_defaults_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"
            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
            ):
                app.init_db()
                self.assertEqual((await app.get_settings())["accounts_per_row"], 3)

                settings = app.AppSettings(
                    close_after_login=False,
                    launch_on_windows=True,
                    launch_minimized=False,
                    language="es",
                    accounts_per_row=4,
                )
                with patch.object(app, "_set_windows_autostart") as set_autostart:
                    await app.put_settings(settings)
                    set_autostart.assert_called_once_with(True, False)

                settings.launch_minimized = True
                with patch.object(app, "_set_windows_autostart") as set_autostart:
                    saved = await app.put_settings(settings)

            self.assertEqual(saved["accounts_per_row"], 4)
            self.assertTrue(saved["launch_minimized"])
            set_autostart.assert_called_once_with(True, True)

    async def test_sort_order_setting_defaults_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"
            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
            ):
                app.init_db()
                self.assertEqual((await app.get_settings())["sort_order"], "name")
                settings = app.AppSettings(
                    close_after_login=False,
                    launch_on_windows=False,
                    sort_order="rank",
                )
                saved = await app.put_settings(settings)
                self.assertEqual(saved["sort_order"], "rank")
                self.assertEqual((await app.get_settings())["sort_order"], "rank")

    async def test_password_endpoint_reads_keyring_without_caching_response(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"
            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
            ):
                app.init_db()
                with closing_connection(database) as db:
                    cursor = db.execute(
                        "INSERT INTO accounts(game_name, tag_line) VALUES(?, ?)",
                        ("TestAccount", "EUW"),
                    )
                    account_id = cursor.lastrowid

                with patch.object(
                    app.keyring,
                    "get_password",
                    return_value=json.dumps({"username": "player", "password": "stored-secret"}),
                ) as get_password:
                    response = await app.account_password(account_id)

                self.assertEqual(json.loads(response.body), {"password": "stored-secret"})
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["pragma"], "no-cache")
                get_password.assert_called_once_with(app.KEYRING_SERVICE, str(account_id))
                with patch.object(app.keyring, "get_password", return_value=None):
                    with self.assertRaises(HTTPException) as raised:
                        await app.account_password(account_id)

            self.assertEqual(raised.exception.status_code, 409)

    async def test_username_endpoint_returns_only_username_without_caching(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"
            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
            ):
                app.init_db()
                with closing_connection(database) as db:
                    cursor = db.execute(
                        "INSERT INTO accounts(game_name, tag_line) VALUES(?, ?)",
                        ("TestAccount", "EUW"),
                    )
                    account_id = cursor.lastrowid

                with patch.object(
                    app.keyring,
                    "get_password",
                    return_value=json.dumps({"username": "player", "password": "do-not-return"}),
                ) as get_password:
                    response = await app.account_username(account_id)

                self.assertEqual(json.loads(response.body), {"username": "player"})
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["pragma"], "no-cache")
                get_password.assert_called_once_with(app.KEYRING_SERVICE, str(account_id))
                with patch.object(app.keyring, "get_password", return_value=None):
                    with self.assertRaises(HTTPException) as raised:
                        await app.account_username(account_id)

            self.assertEqual(raised.exception.status_code, 409)

    async def test_adds_a_second_account_without_an_euw_rank_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"

            async def riot_get(url: str, **kwargs):
                if "accounts/by-riot-id" in url:
                    if "/Two/" in url:
                        return {"puuid": "second-puuid", "gameName": "Two", "tagLine": "EUW"}
                    return {"puuid": "first-puuid", "gameName": "One", "tagLine": "EUW"}
                if "/league/v4/" in url:
                    if "second-puuid" in url:
                        raise HTTPException(404, "No EUW league entry")
                    return [
                        {"queueType": "RANKED_SOLO_5x5", "tier": "GOLD", "rank": "II",
                         "leaguePoints": 42, "wins": 12, "losses": 8},
                        {"queueType": "RANKED_FLEX_SR", "tier": "PLATINUM", "rank": "IV"},
                    ]
                if "/summoner/v4/" in url:
                    if "second-puuid" in url:
                        raise HTTPException(404, "No EUW summoner")
                    return {"profileIconId": 0, "summonerLevel": 520}
                raise AssertionError(f"Unexpected Riot API URL: {url}")

            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
                patch.object(app, "riot_get", side_effect=riot_get),
                patch.object(app, "get_ddragon_version", new=AsyncMock(return_value="16.1.1")),
                patch.object(app.keyring, "set_password"),
                patch.object(app.keyring, "get_password", return_value="{}"),
            ):
                app.init_db()
                first = await app.add_account(app.AccountCreate(
                    game_name="One", tag_line="EUW", riot_username="one",
                    riot_password="secret",
                ))
                second = await app.add_account(app.AccountCreate(
                    game_name="Two", tag_line="EUW", riot_username="two",
                    riot_password="secret",
                ))
                accounts = await app.list_accounts()

            self.assertEqual(first["summoner_level"], 520)
            self.assertEqual(first["profile_icon_id"], 0)
            self.assertEqual(first["tier"], "GOLD")
            self.assertEqual(first["flex_tier"], "PLATINUM")
            self.assertEqual(first["flex_rank"], "IV")
            self.assertEqual(second["tier"], "UNRANKED")
            self.assertEqual(second["flex_tier"], "UNRANKED")
            self.assertIsNone(second["summoner_level"])
            self.assertEqual(len(accounts), 2)

    async def test_refresh_rank_keeps_solo_and_flex_separate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"
            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
                patch.object(app, "riot_get", new=AsyncMock(return_value=[
                    {"queueType": "RANKED_FLEX_SR", "tier": "GOLD", "rank": "I"},
                ])),
            ):
                app.init_db()
                with app.connect() as db:
                    account_id = db.execute(
                        "INSERT INTO accounts(game_name, tag_line, puuid) VALUES('One', 'EUW', 'p1')"
                    ).lastrowid

                await app._refresh_rank(account_id, "p1")

                with app.connect() as db:
                    account = db.execute(
                        "SELECT tier, rank, flex_tier, flex_rank FROM accounts WHERE id=?",
                        (account_id,),
                    ).fetchone()

            self.assertEqual(account["tier"], "UNRANKED")
            self.assertEqual(account["rank"], "")
            self.assertEqual(account["flex_tier"], "GOLD")
            self.assertEqual(account["flex_rank"], "I")

    async def test_refresh_rank_recovers_stale_puuid_from_riot_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"

            async def riot_get(url: str, **_kwargs):
                if "/league/v4/" in url and "stale-puuid" in url:
                    raise HTTPException(502, app._RIOT_BAD_REQUEST_DETAIL)
                if "accounts/by-riot-id" in url:
                    return {"puuid": "current-puuid"}
                if "/league/v4/" in url and "current-puuid" in url:
                    return [{
                        "queueType": "RANKED_SOLO_5x5", "tier": "EMERALD",
                        "rank": "IV", "leaguePoints": 98, "wins": 20, "losses": 18,
                    }]
                raise AssertionError(f"Unexpected Riot API URL: {url}")

            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
                patch.object(app, "riot_get", new=AsyncMock(side_effect=riot_get)),
            ):
                app.init_db()
                with app.connect() as db:
                    account_id = db.execute(
                        "INSERT INTO accounts(game_name,tag_line,puuid) VALUES(?,?,?)",
                        ("Elensito", "01234", "stale-puuid"),
                    ).lastrowid

                await app._refresh_rank(account_id, "stale-puuid")

                with app.connect() as db:
                    account = db.execute(
                        "SELECT puuid,tier,rank,league_points FROM accounts WHERE id=?",
                        (account_id,),
                    ).fetchone()

            self.assertEqual(
                (account["puuid"], account["tier"], account["rank"], account["league_points"]),
                ("current-puuid", "EMERALD", "IV", 98),
            )

    async def test_linking_riot_id_saves_both_queue_ranks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"

            async def riot_get(url: str, **kwargs):
                if "accounts/by-riot-id" in url:
                    return {"puuid": "linked-puuid", "gameName": "One", "tagLine": "EUW"}
                if "/league/v4/" in url:
                    return [
                        {"queueType": "RANKED_SOLO_5x5", "tier": "SILVER", "rank": "I"},
                        {"queueType": "RANKED_FLEX_SR", "tier": "DIAMOND", "rank": "IV"},
                    ]
                if "/summoner/v4/" in url:
                    return {"profileIconId": 456, "summonerLevel": 42}
                raise AssertionError(f"Unexpected Riot API URL: {url}")

            with (
                patch.object(app, "DB_PATH", database),
                patch.object(app, "connect", side_effect=lambda: closing_connection(database)),
                patch.object(app, "riot_get", side_effect=riot_get),
                patch.object(app, "get_ddragon_version", new=AsyncMock(return_value="16.1.1")),
            ):
                app.init_db()
                with app.connect() as db:
                    account_id = db.execute(
                        "INSERT INTO accounts(game_name, tag_line) VALUES('One', '')"
                    ).lastrowid

                account = await app.update_account(
                    account_id, app.AccountUpdate(game_name="One", tag_line="EUW")
                )

            self.assertEqual(account["tier"], "SILVER")
            self.assertEqual(account["rank"], "I")
            self.assertEqual(account["flex_tier"], "DIAMOND")
            self.assertEqual(account["flex_rank"], "IV")

    def test_existing_database_migrates_summoner_level_column(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "accounts.db"
            db = sqlite3.connect(database)
            try:
                db.execute("""CREATE TABLE accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_name TEXT NOT NULL, tag_line TEXT NOT NULL, puuid TEXT NOT NULL UNIQUE,
                    tier TEXT, rank TEXT, league_points INTEGER, wins INTEGER, losses INTEGER,
                    label TEXT NOT NULL DEFAULT '', is_active INTEGER NOT NULL DEFAULT 0,
                    profile_icon_id INTEGER, icon_version TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""")
                db.execute("INSERT INTO accounts(game_name, tag_line, puuid) VALUES('One', 'EUW', 'p1')")
                db.commit()
            finally:
                db.close()

            with patch.object(app, "DB_PATH", database):
                with patch.object(app, "connect", side_effect=lambda: closing_connection(database)):
                    app.init_db()
                    needs_flex_refresh = app._needs_flex_rank_backfill()
                    with app.connect() as db:
                        columns = {row["name"] for row in db.execute("PRAGMA table_info(accounts)")}
                        account = db.execute("SELECT game_name, summoner_level FROM accounts").fetchone()
                        db.execute("UPDATE accounts SET flex_tier='UNRANKED' WHERE game_name='One'")
                    no_flex_refresh_needed = not app._needs_flex_rank_backfill()

            self.assertIn("summoner_level", columns)
            self.assertIn("flex_tier", columns)
            self.assertIn("flex_rank", columns)
            self.assertTrue(needs_flex_refresh)
            self.assertTrue(no_flex_refresh_needed)
            self.assertEqual(account["game_name"], "One")
            self.assertIsNone(account["summoner_level"])


class RiotLoginRegressionTests(unittest.TestCase):
    def test_existing_client_is_restarted_if_local_api_was_not_ready(self) -> None:
        class FakeApi:
            def __init__(self, ready: bool):
                self.is_ready = ready

            def ready(self) -> bool:
                return self.is_ready

            def username(self) -> None:
                return None

        calls: list[str] = []
        client = Path("C:/Riot Games/Riot Client/RiotClientServices.exe")

        class FakeRenderer:
            def __init__(self, _script: Path):
                pass

            def start(self, _path: Path, _args: list[str]) -> None:
                calls.append("renderer")
                raise riot_login.LoginFailure("stop after renderer launch")

            def close(self) -> None:
                pass

        with (
            patch.object(riot_login, "_client_processes", return_value=[object()]),
            patch.object(riot_login, "_service_args", return_value=[]),
            patch.object(riot_login, "_local_api", return_value=FakeApi(False)),
            patch.object(riot_login, "_quiet_popen", side_effect=lambda *_: calls.append("launch")),
            patch.object(riot_login, "_wait_api", return_value=FakeApi(True)),
            patch.object(riot_login, "_stop_client", side_effect=lambda *_: calls.append("stop")),
            patch.object(riot_login, "_league_is_running", return_value=False),
            patch.object(riot_login, "_renderer_args", return_value=(client, [])),
            patch.object(riot_login, "Renderer", FakeRenderer),
            patch.object(riot_login, "_restore_client"),
        ):
            with self.assertRaisesRegex(riot_login.LoginFailure, "stop after renderer launch"):
                riot_login.run_login(client, "player", "unused", lambda *_: None)

        self.assertEqual(calls, ["launch", "stop", "launch", "renderer"])


class UpdaterRegressionTests(unittest.TestCase):
    def test_update_worker_rechecks_while_app_is_open(self) -> None:
        class StopAfterSecondWait:
            waits = 0

            def is_set(self):
                return self.waits >= 2

            def wait(self, interval):
                self.assert_interval = interval
                self.waits += 1
                return self.waits >= 2

        stop = StopAfterSecondWait()
        with (
            patch.object(updater, "_stop", stop),
            patch.object(updater, "_check_and_download") as check,
        ):
            updater._update_worker()

        self.assertEqual(stop.assert_interval, updater.UPDATE_CHECK_INTERVAL)
        check.assert_has_calls([unittest.mock.call(), unittest.mock.call()])

    def test_start_does_not_restart_update_check_in_same_process(self) -> None:
        worker = Mock()
        with (
            patch.object(updater.sys, "frozen", True, create=True),
            patch.object(updater, "_worker", None),
            patch.object(updater.threading, "Thread", return_value=worker) as thread_factory,
        ):
            updater.start()
            updater.start()

        thread_factory.assert_called_once_with(target=updater._update_worker, name="release-updater", daemon=True)
        worker.start.assert_called_once_with()

    def test_downloads_latest_release_after_skipping_intermediate_versions(self) -> None:
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w") as archive:
            archive.writestr("Rift Vault/Rift Vault.exe", b"exe")
            archive.writestr("Rift Vault/_internal/static/index.html", b"app")
        archive_bytes = archive_buffer.getvalue()
        current_version_parts = updater.CURRENT_VERSION.rsplit(".", 1)
        first_version = f"{current_version_parts[0]}.{int(current_version_parts[1]) + 1}"
        latest_version = f"{current_version_parts[0]}.{int(current_version_parts[1]) + 2}"
        release_tags = iter((f"v{first_version}", f"v{latest_version}", f"v{latest_version}"))
        requested_urls: list[str] = []
        client_options: dict = {}

        class Response:
            def __init__(self, value):
                self.value = value

            def raise_for_status(self):
                return None

            def json(self):
                return self.value

        class Stream:
            headers = {"content-length": str(len(archive_bytes))}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return None

            def raise_for_status(self):
                return None

            def iter_bytes(self, _chunk_size):
                yield archive_bytes

        class Client:
            def __init__(self, **kwargs):
                client_options.update(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return None

            def get(self, url):
                requested_urls.append(url)
                return Response({
                    "tag_name": next(release_tags),
                    "assets": [{
                        "name": "LoLAccounts-windows-x64.zip",
                        "size": len(archive_bytes),
                        "browser_download_url": "https://example.test/latest.zip",
                    }],
                })

            def stream(self, _method, url):
                requested_urls.append(url)
                return Stream()

        with tempfile.TemporaryDirectory() as temporary:
            with (
                patch.object(updater, "ROOT", Path(temporary)),
                patch.object(updater, "httpx") as httpx_mock,
                patch.object(updater.sys, "frozen", True, create=True),
            ):
                httpx_mock.Client = Client
                updater._set(
                    state="idle", progress=0, latest_version=updater.CURRENT_VERSION,
                    error=None, payload=None,
                )
                updater._check_and_download()
                result = updater.status()

        self.assertEqual(requested_urls, [
            updater.API,
            "https://example.test/latest.zip",
            updater.API,
            "https://example.test/latest.zip",
            updater.API,
        ])
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["latest_version"], f"v{latest_version}")
        self.assertEqual(Path(result["payload"]).name, "Rift Vault")
        self.assertIsInstance(client_options["verify"], ssl.SSLContext)
        self.assertTrue(client_options["verify"].check_hostname)
        self.assertEqual(client_options["verify"].verify_mode, ssl.CERT_REQUIRED)


if __name__ == "__main__":
    unittest.main()
