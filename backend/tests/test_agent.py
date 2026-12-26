"""The Expert Advisor protocol: report state, receive commands, report results.

This is the copier's execution path with no MetaTrader anywhere — the EA is
just an HTTP client, so the entire loop can be driven from a test.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.models import Account, CopyEvent, CopyLink


def account_payload(login, server, **kwargs):
    body = {
        "login": login,
        "server": server,
        "name": "Test",
        "currency": "USD",
        "balance": 10_000.0,
        "equity": 10_000.0,
        "positions": [],
        "symbols": [
            {
                "symbol": "EURUSD",
                "volume_min": 0.01,
                "volume_max": 100.0,
                "volume_step": 0.01,
                "value_per_unit": 100_000.0,
                "digits": 5,
            }
        ],
        "results": [],
    }
    body.update(kwargs)
    return body


def master_payload(**kwargs):
    """The master is ten times the slave, so a copy is a tenth of the size."""
    return account_payload("5000", "Master-Server", balance=100_000.0, equity=100_000.0, **kwargs)


def position(position_id=1, ticket=1, symbol="EURUSD", direction="long",
             volume=1.0, price=1.1000, sl=1.0980, tp=1.1060, comment=""):
    return {
        "position_id": position_id,
        "ticket": ticket,
        "symbol": symbol,
        "direction": direction,
        "volume": volume,
        "open_price": price,
        "stop_loss": sl,
        "take_profit": tp,
        "profit": 0.0,
        "comment": comment,
    }


@pytest.fixture()
def master(db):
    account = db.scalar(select(Account).where(Account.role == "master"))
    account.login = "5000"
    account.server = "Master-Server"
    account.balance = account.equity = 100_000.0
    db.commit()
    return account


@pytest.fixture()
def slave(db, auth_client):
    created = auth_client.post(
        "/api/accounts",
        json={"login": "9001", "server": "Slave-Server", "name": "Slave",
              "password": "trade-password"},
    ).json()
    account = db.get(Account, created["id"])
    account.copy_settings = {**(account.copy_settings or {}), "mode": "balance_ratio"}
    db.commit()
    return account


def arm(auth_client, slave, *, dry_run=False):
    return auth_client.post(
        f"/api/accounts/{slave.id}/arm", json={"enabled": True, "dry_run": dry_run}
    )


class TestIdentification:
    def test_an_unknown_terminal_is_refused(self, auth_client):
        response = auth_client.post(
            "/api/agent/poll", json=account_payload("999999", "Nowhere-Live")
        )
        assert response.status_code == 404
        assert "Accounts" in response.json()["detail"]

    def test_the_master_is_recognised(self, auth_client, master):
        response = auth_client.post("/api/agent/poll", json=account_payload("5000", "Master-Server"))
        assert response.status_code == 200
        assert response.json()["role"] == "master"

    def test_a_server_name_matches_case_insensitively(self, auth_client, master):
        response = auth_client.post("/api/agent/poll", json=account_payload("5000", "master-server"))
        assert response.status_code == 200

    def test_the_same_login_at_a_different_broker_is_not_confused(self, auth_client, master, db):
        db.add(Account(login="5000", server="Other-Broker", role="slave"))
        db.commit()
        response = auth_client.post("/api/agent/poll", json=account_payload("5000", "Other-Broker"))
        assert response.json()["role"] == "slave"


class TestMaster:
    def test_the_master_is_never_given_commands(self, auth_client, master, slave):
        arm(auth_client, slave)
        response = auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position()]),
        )
        assert response.json()["commands"] == []

    def test_its_positions_are_recorded_for_the_slaves(self, auth_client, master, db):
        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position()]),
        )
        db.refresh(master)
        stored = (master.copy_settings or {}).get("_positions")
        assert stored and stored[0]["symbol"] == "EURUSD"

    def test_a_positions_age_survives_the_next_heartbeat(self, auth_client, master, db):
        """The snapshot is replaced wholesale every few hundred milliseconds.

        When each position was opened is the one thing that must not be, or
        every position would read as having just been taken and no slave could
        ever tell a fresh trade from one the master has held all morning.
        """
        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position()]),
        )
        db.refresh(master)
        first = (master.copy_settings or {})["_positions"][0]["opened_at"]

        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position()]),
        )
        db.refresh(master)
        assert (master.copy_settings or {})["_positions"][0]["opened_at"] == first

    def _stored(self, master, db):
        db.refresh(master)
        return (master.copy_settings or {}).get("_positions") or []

    def test_a_disconnected_terminal_cannot_retract_the_positions(
        self, auth_client, master, db
    ):
        """It is told nothing about positions, so it cannot report their absence.

        Every slave reads a position missing from the snapshot as one the
        master has closed, and closes its copy to match -- for good, because a
        closed link is never re-entered. One heartbeat from a terminal that has
        lost its link would flatten the whole fleet while the master still held
        everything.
        """
        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position()]),
        )
        assert len(self._stored(master, db)) == 1

        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[], connected=False),
        )
        assert len(self._stored(master, db)) == 1, "a blind terminal is not a witness"

    def test_going_flat_has_to_be_said_twice(self, auth_client, master, db):
        """The one retraction that costs everything, so it wants confirming.

        Not a timer: the master polls twice a second while a slave is armed, so
        the second opinion arrives in about half a second. This is the defence
        that works whatever build of the Expert Advisor is in the field, since
        it asks nothing of it.
        """
        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position()]),
        )
        auth_client.post("/api/agent/poll", json=account_payload("5000", "Master-Server"))
        assert len(self._stored(master, db)) == 1, "one empty report is not enough"

        auth_client.post("/api/agent/poll", json=account_payload("5000", "Master-Server"))
        assert self._stored(master, db) == [], "the second one is believed"

    def test_a_position_reappearing_cancels_the_doubt(self, auth_client, master, db):
        """The ordinary case: one dropped heartbeat, and nothing comes of it."""
        for _ in range(2):
            auth_client.post(
                "/api/agent/poll",
                json=account_payload("5000", "Master-Server", positions=[position()]),
            )
        auth_client.post("/api/agent/poll", json=account_payload("5000", "Master-Server"))
        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position()]),
        )
        # And now a fresh pair of empties has to start the count again.
        auth_client.post("/api/agent/poll", json=account_payload("5000", "Master-Server"))
        assert len(self._stored(master, db)) == 1

    def test_a_partial_close_is_never_held_up(self, auth_client, master, db):
        """Only a retraction of everything waits. Closing one of two does not."""
        auth_client.post(
            "/api/agent/poll",
            json=account_payload(
                "5000", "Master-Server",
                positions=[position(position_id=1), position(position_id=2, ticket=2)],
            ),
        )
        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position(position_id=1)]),
        )
        assert [p["position_id"] for p in self._stored(master, db)] == [1]

    def test_account_state_is_updated(self, auth_client, master, db):
        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", balance=123_456.0, equity=123_000.0),
        )
        db.refresh(master)
        assert master.balance == pytest.approx(123_456.0)


class TestSlaveCommands:
    def test_a_master_trade_becomes_an_open_command(self, auth_client, master, slave):
        arm(auth_client, slave)
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))

        response = auth_client.post("/api/agent/poll",
                                    json=account_payload("9001", "Slave-Server"))
        commands = response.json()["commands"]
        assert len(commands) == 1
        assert commands[0]["action"] == "open"
        assert commands[0]["symbol"] == "EURUSD"
        assert commands[0]["volume"] == pytest.approx(0.10)  # 10k / 100k
        assert commands[0]["id"]

    def test_nothing_is_sent_while_disabled(self, auth_client, master, slave):
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        response = auth_client.post("/api/agent/poll",
                                    json=account_payload("9001", "Slave-Server"))
        assert response.json()["commands"] == []

    def test_dry_run_sends_no_commands_but_records_the_decision(self, auth_client, master, slave, db):
        arm(auth_client, slave, dry_run=True)
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        response = auth_client.post("/api/agent/poll",
                                    json=account_payload("9001", "Slave-Server"))

        assert response.json()["commands"] == []
        events = db.scalars(
            select(CopyEvent).where(CopyEvent.slave_account_id == slave.id,
                                    CopyEvent.action == "open")
        ).all()
        assert any(e.outcome == "dry_run" for e in events)

    def test_a_halted_account_gets_nothing(self, auth_client, master, slave, db):
        arm(auth_client, slave)
        slave.copy_halted = True
        db.commit()
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        response = auth_client.post("/api/agent/poll",
                                    json=account_payload("9001", "Slave-Server"))
        assert response.json()["commands"] == []

    def test_both_ends_poll_fast_while_copying(self, auth_client, master, slave):
        """The master used to be the slow one, and it is the one every copy
        waits on: a slave cannot be told to open a position the server has not
        heard about yet."""
        arm(auth_client, slave)
        slave_reply = auth_client.post("/api/agent/poll",
                                       json=account_payload("9001", "Slave-Server")).json()
        master_reply = auth_client.post("/api/agent/poll",
                                        json=account_payload("5000", "Master-Server")).json()
        assert slave_reply["poll_ms"] == master_reply["poll_ms"] == 500


class TestResults:
    def test_a_successful_open_creates_the_link(self, auth_client, master, slave, db):
        arm(auth_client, slave)
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        command = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()["commands"][0]

        auth_client.post("/api/agent/poll", json=account_payload(
            "9001", "Slave-Server",
            results=[{
                "id": command["id"], "action": "open", "ok": True, "ticket": 777,
                "master_position_id": 1, "symbol": "EURUSD", "direction": "long",
                "volume": 0.10, "price": 1.1001, "message": "filled",
            }],
            positions=[position(ticket=777, volume=0.10)],
        ))

        link = db.scalar(select(CopyLink).where(CopyLink.slave_account_id == slave.id))
        assert link is not None
        assert link.slave_position_id == 777
        assert link.status == "open"

    def test_a_failed_open_is_never_tried_again(self, auth_client, master, slave, db):
        """A refusal is an answer, not a reason to have another go.

        The master's price is gone by the time the refusal comes back, so a
        second attempt would be a different trade at a price nobody chose. The
        link is written off and the position is never offered again, however
        long the master holds it.
        """
        arm(auth_client, slave)
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        command = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()["commands"][0]

        auth_client.post("/api/agent/poll", json=account_payload(
            "9001", "Slave-Server",
            results=[{
                "id": command["id"], "action": "open", "ok": False,
                "master_position_id": 1, "retcode": 10019,
                "message": "not enough money",
            }],
        ))

        link = db.scalar(select(CopyLink).where(CopyLink.slave_account_id == slave.id))
        assert link.status == "expired"
        assert link.slave_position_id == 0
        assert "not enough money" in link.close_reason
        event = db.scalar(
            select(CopyEvent).where(CopyEvent.slave_account_id == slave.id,
                                    CopyEvent.outcome == "failed")
        )
        assert "not enough money" in event.message

        again = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()["commands"]
        assert [c for c in again if c["action"] == "open"] == []

    def test_the_same_trade_is_not_sent_twice(self, auth_client, master, slave):
        arm(auth_client, slave)
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        first = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()["commands"]

        auth_client.post("/api/agent/poll", json=account_payload(
            "9001", "Slave-Server",
            results=[{
                "id": first[0]["id"], "action": "open", "ok": True, "ticket": 777,
                "master_position_id": 1, "symbol": "EURUSD", "direction": "long",
                "volume": 0.10, "price": 1.1001,
            }],
            positions=[position(ticket=777, volume=0.10)],
        ))

        second = auth_client.post(
            "/api/agent/poll",
            json=account_payload("9001", "Slave-Server", positions=[position(ticket=777, volume=0.10)]),
        ).json()["commands"]
        assert [c for c in second if c["action"] == "open"] == []

    def test_a_closed_master_position_produces_a_close(self, auth_client, master, slave):
        arm(auth_client, slave)
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        command = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()["commands"][0]
        auth_client.post("/api/agent/poll", json=account_payload(
            "9001", "Slave-Server",
            results=[{"id": command["id"], "action": "open", "ok": True, "ticket": 777,
                      "master_position_id": 1, "symbol": "EURUSD", "direction": "long",
                      "volume": 0.10, "price": 1.1001}],
            positions=[position(ticket=777, volume=0.10)],
        ))

        # Master goes flat. Twice, because a snapshot that retracts everything
        # is only believed on the second telling -- see
        # TestMaster.test_going_flat_has_to_be_said_twice.
        auth_client.post("/api/agent/poll", json=master_payload(positions=[]))
        auth_client.post("/api/agent/poll", json=master_payload(positions=[]))
        commands = auth_client.post(
            "/api/agent/poll",
            json=account_payload("9001", "Slave-Server", positions=[position(ticket=777, volume=0.10)]),
        ).json()["commands"]

        assert any(c["action"] == "close" and c["ticket"] == 777 for c in commands)


class TestAnOrderInFlight:
    """Between the command going out and the terminal saying what happened.

    The window is milliseconds and the answer normally arrives on the next
    heartbeat -- but a poll lands in that window often enough, and everything
    that can be decided in it has to be decided once. Sending the order again
    is never the answer: the master's price has gone, and two positions where
    the master has one is a worse outcome than none.
    """

    def _command(self, auth_client):
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        return auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()["commands"][0]

    def test_it_is_not_sent_a_second_time_while_waiting(self, auth_client, master, slave):
        arm(auth_client, slave)
        assert self._command(auth_client)["action"] == "open"

        for _ in range(5):
            again = auth_client.post(
                "/api/agent/poll", json=account_payload("9001", "Slave-Server")
            ).json()["commands"]
            assert [c for c in again if c["action"] == "open"] == []

    def test_a_fill_whose_reply_was_lost_is_adopted(self, auth_client, master, slave, db):
        """The terminal opened it and then the answer never arrived -- a restart
        mid-order, a dropped connection. The position is there under the
        copier's own comment, so it is taken over rather than opened again."""
        arm(auth_client, slave)
        self._command(auth_client)

        auth_client.post("/api/agent/poll", json=account_payload(
            "9001", "Slave-Server",
            positions=[position(ticket=777, volume=0.10, comment="TZ 1")],
        ))

        link = db.scalar(select(CopyLink).where(CopyLink.slave_account_id == slave.id))
        assert link.status == "open"
        assert link.slave_position_id == 777

    def test_one_that_never_appears_is_written_off(self, auth_client, master, slave, db):
        arm(auth_client, slave)
        self._command(auth_client)

        link = db.scalar(select(CopyLink).where(CopyLink.slave_account_id == slave.id))
        link.opened_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        db.commit()

        commands = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()["commands"]

        db.refresh(link)
        assert link.status == "expired"
        assert [c for c in commands if c["action"] == "open"] == []


class TestAuth:
    def test_the_endpoint_needs_a_token(self, client):
        response = client.post("/api/agent/poll", json=account_payload("5000", "Master-Server"))
        assert response.status_code == 401

    def test_the_ingest_token_is_accepted(self, client, master):
        response = client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server"),
            headers={"X-API-Key": "test-ingest-token"},
        )
        assert response.status_code == 200


class TestTheProvisioningPlan:
    """What the machine running MetaTrader is told to have."""

    def _plan(self, client):
        return client.get(
            "/api/agent/terminals", headers={"X-API-Key": "test-ingest-token"}
        ).json()

    def test_an_account_with_no_password_gets_no_terminal(self, client, db, master):
        """A terminal that cannot log in sits at a prompt looking like it works."""
        assert self._plan(client)["terminals"] == []

    def test_every_account_is_named_whether_or_not_it_has_one(self, client, db, master, slave):
        """The list that says what has been forgotten and what merely has no password.

        Without it the orchestrator cannot tell the two apart, and the only safe
        reading of "no terminal asked for" is to leave the MetaTrader install
        alone — which is how a forgotten account's terminal kept running for
        good, polling an account this server no longer had.
        """
        plan = self._plan(client)
        assert plan["known_accounts"] == [master.id, slave.id]
        assert [t["account_id"] for t in plan["terminals"]] == [slave.id]

    def test_a_forgotten_account_leaves_the_list(self, auth_client, client, db, master, slave):
        auth_client.delete(f"/api/accounts/{slave.id}")
        assert self._plan(client)["known_accounts"] == [master.id]


class TestEquityPoints:
    """Balance and equity are only knowable as they happen."""

    def test_a_sample_is_recorded_on_the_first_report(self, db):
        from app.models import Account, EquityPoint
        from app.services.copier.agent import record_equity_point

        account = Account(login="1", server="X", balance=1000.0, equity=1010.0)
        db.add(account)
        db.flush()

        record_equity_point(db, account, open_positions=2)
        db.flush()
        rows = db.query(EquityPoint).all()
        assert len(rows) == 1
        assert rows[0].balance == 1000.0
        assert rows[0].equity == 1010.0
        assert rows[0].open_positions == 2

    def test_samples_are_not_kept_for_every_poll(self, db):
        """A master polls every ten seconds; that is 8,640 rows a day for a
        line nobody can read that finely."""
        from app.models import Account, EquityPoint
        from app.services.copier.agent import record_equity_point

        account = Account(login="2", server="X", balance=1000.0, equity=1000.0)
        db.add(account)
        db.flush()

        for _ in range(5):
            record_equity_point(db, account)
            db.flush()
        assert db.query(EquityPoint).count() == 1


class TestLinkReuse:
    """A closed link must not stop a new one being recorded."""

    def test_a_closed_link_does_not_block_the_next_copy(self, db):
        """The bug this guards: one master trade became a hundred orders.

        record_result looked up the link by master position id alone, so a
        *closed* link -- left by a dry run, or by a position closed and taken
        again -- matched forever. The link for the real fill was never written,
        the planner kept seeing an uncopied position, and it opened another
        order on every single poll.
        """
        from types import SimpleNamespace

        from app.models import Account, CopyLink
        from app.services.copier.agent import record_result

        account = Account(login="9", server="X", role="slave")
        db.add(account)
        db.flush()

        db.add(
            CopyLink(
                slave_account_id=account.id,
                master_position_id=777,
                slave_position_id=0,
                symbol="EURUSD",
                slave_symbol="EURUSD",
                direction="long",
                slave_volume=0.01,
                status="closed",
                dry_run=True,
            )
        )
        db.flush()

        record_result(
            db,
            account,
            SimpleNamespace(
                ok=True, action="open", master_position_id=777, ticket=12345,
                symbol="EURUSD", direction="long", volume=0.01, price=1.1,
                stop_loss=0.0, take_profit=0.0, id="cmd", message="filled",
            ),
        )
        db.flush()

        live = db.query(CopyLink).filter(
            CopyLink.master_position_id == 777, CopyLink.status == "open"
        ).all()
        assert len(live) == 1, "the fill should have produced exactly one open link"
        assert live[0].slave_position_id == 12345


class TestRepeatedSkips:
    """A standing reason not to copy is recorded once, not on every poll."""

    def _poll(self, auth_client, slave):
        auth_client.post(
            "/api/agent/poll",
            json=account_payload("5000", "Master-Server", positions=[position()]),
        )
        return auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        )

    def _skips(self, db, slave):
        return db.scalars(
            select(CopyEvent).where(
                CopyEvent.slave_account_id == slave.id, CopyEvent.outcome == "skipped"
            )
        ).all()

    def test_the_same_reason_is_not_written_again(self, auth_client, master, slave, db):
        """The bug: an armed slave polls every two seconds, and a master
        position it will never copy was skipped -- and recorded -- every single
        time. Left alone that is tens of thousands of identical rows a day."""
        slave.copy_settings = {**slave.copy_settings, "blocked_symbols": ["EURUSD"]}
        db.commit()
        arm(auth_client, slave)

        for _ in range(5):
            self._poll(auth_client, slave)

        skips = self._skips(db, slave)
        assert len(skips) == 1
        assert "EURUSD" in skips[0].message

    def test_a_different_reason_is_new_information(self, auth_client, master, slave, db):
        slave.copy_settings = {**slave.copy_settings, "blocked_symbols": ["EURUSD"]}
        db.commit()
        arm(auth_client, slave)
        self._poll(auth_client, slave)

        # Same position, a different reason to leave it alone.
        db.refresh(slave)
        slave.copy_settings = {
            **slave.copy_settings, "blocked_symbols": [], "max_open_positions": -1,
            "allowed_symbols": ["GBPUSD"],
        }
        db.commit()
        self._poll(auth_client, slave)

        skips = self._skips(db, slave)
        assert len(skips) == 2
        assert skips[0].rule != skips[1].rule


class TestMasterIdentityChanges:
    """A different account number gets its own row, not the last one's history."""

    def _credentials(self, auth_client, login, server="Master-Server"):
        return auth_client.put(
            "/api/mt5/credentials",
            json={"login": login, "server": server, "password": "investor-password"},
        )

    def test_a_new_account_number_does_not_inherit_the_old_history(
        self, auth_client, master, db
    ):
        """The bug: one row held two broker accounts.

        Repointing login and server in place left every trade and equity sample
        of the previous account filed under the new one -- so a 250 account and
        a 10,000 account shared a row, and its equity curve jumped between them
        mid-series.
        """
        from app.models import EquityPoint

        db.add(EquityPoint(account_id=master.id, time=datetime(2026, 6, 1, 12),
                           balance=250.0, equity=250.0))
        db.commit()
        old_id = master.id

        assert self._credentials(auth_client, "7777").status_code in (200, 204)
        response = auth_client.post(
            "/api/agent/poll", json=account_payload("7777", "Master-Server")
        )
        assert response.status_code == 200

        db.expire_all()
        fresh = db.scalar(select(Account).where(Account.role == "master"))
        assert fresh.id != old_id, "the new account number needs its own row"
        assert fresh.login == "7777"

        previous = db.get(Account, old_id)
        assert previous.role == "archived"
        assert previous.login == "5000"
        # Its history stays with it, and is still reachable.
        assert db.scalar(
            select(func.count()).select_from(EquityPoint).where(
                EquityPoint.account_id == old_id
            )
        ) == 1
        assert db.scalar(
            select(func.count()).select_from(EquityPoint).where(
                EquityPoint.account_id == fresh.id
            )
        ) >= 0

    def test_the_new_master_becomes_the_default(self, auth_client, master, db):
        from app.models import Trade

        db.add(Trade(account_id=master.id, position_id=1, symbol="EURUSD", direction="long",
                     opened_at=datetime(2026, 6, 1, 9), closed_at=datetime(2026, 6, 1, 10),
                     trade_date=date(2026, 6, 1), volume=1.0, closed_volume=1.0,
                     entry_price=1.1, exit_price=1.11, net_pnl=10.0))
        master.is_default = True
        db.commit()

        self._credentials(auth_client, "7777")
        auth_client.post("/api/agent/poll", json=account_payload("7777", "Master-Server"))

        db.expire_all()
        fresh = db.scalar(select(Account).where(Account.role == "master"))
        assert fresh.is_default is True

    def test_an_empty_row_is_reused_rather_than_left_behind(self, auth_client, master, db):
        """Nothing filed under it yet, so there is nothing to protect."""
        old_id = master.id
        self._credentials(auth_client, "7777")
        auth_client.post("/api/agent/poll", json=account_payload("7777", "Master-Server"))

        db.expire_all()
        fresh = db.scalar(select(Account).where(Account.role == "master"))
        assert fresh.id == old_id
        assert db.scalar(select(func.count()).select_from(Account)) == 1

    def test_a_corrected_server_keeps_the_same_row(self, auth_client, master, db):
        """Same number, different server: a typo being fixed, not a new account."""
        from app.models import EquityPoint

        db.add(EquityPoint(account_id=master.id, time=datetime(2026, 6, 1, 12),
                           balance=250.0, equity=250.0))
        db.commit()
        old_id = master.id

        self._credentials(auth_client, "5000", server="Master-Server-2")
        auth_client.post("/api/agent/poll", json=account_payload("5000", "Master-Server-2"))

        db.expire_all()
        fresh = db.scalar(select(Account).where(Account.role == "master"))
        assert fresh.id == old_id
        assert fresh.server == "Master-Server-2"


class TestRestoringAnArchivedMaster:
    """Pointing the credentials back at an archived account brings it back."""

    def _credentials(self, auth_client, login, server="Master-Server"):
        return auth_client.put(
            "/api/mt5/credentials",
            json={"login": login, "server": server, "password": "investor-password"},
        )

    @pytest.fixture(autouse=True)
    def _with_history(self, master, db):
        """An empty row is reused rather than archived, so give it something."""
        from app.models import EquityPoint

        db.add(EquityPoint(account_id=master.id, time=datetime(2026, 6, 1, 12),
                           balance=250.0, equity=250.0))
        db.commit()

    def test_it_becomes_the_master_again(self, auth_client, master, db):
        # Point somewhere else, which archives the original.
        self._credentials(auth_client, "7777")
        auth_client.post("/api/agent/poll", json=account_payload("7777", "Master-Server"))
        db.expire_all()
        assert db.scalar(select(Account).where(Account.login == "5000")).role == "archived"

        # Point back.
        self._credentials(auth_client, "5000")
        response = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        )
        assert response.json()["role"] == "master"

        db.expire_all()
        assert db.scalar(select(Account).where(Account.login == "5000")).role == "master"
        assert db.scalar(select(Account).where(Account.login == "7777")).role == "archived"
        assert db.scalar(select(func.count()).select_from(Account).where(
            Account.role == "master")) == 1

    def test_an_archived_account_is_not_promoted_without_the_credentials(
        self, auth_client, master, db
    ):
        """A terminal reporting in proves it is running, not that it is the master."""
        self._credentials(auth_client, "7777")
        auth_client.post("/api/agent/poll", json=account_payload("7777", "Master-Server"))

        # 5000 is archived and the credentials still name 7777.
        response = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        )
        assert response.json()["role"] == "archived"
        db.expire_all()
        assert db.scalar(select(Account).where(Account.login == "7777")).role == "master"


class TestTheChartWindowReachesTheTerminal:
    """How much history to send with each trade is a setting, not an EA input.

    Sent on every heartbeat so widening it takes effect at the next trade
    rather than at the next terminal restart -- and in seconds, so the terminal
    divides by whatever timeframe it is set to collect rather than the server
    having to know.
    """

    def test_the_default_is_a_day_either_side(self, auth_client, master):
        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        ).json()
        assert reply["history_before_seconds"] == 86_400
        assert reply["history_after_seconds"] == 86_400

    def test_it_follows_the_setting(self, auth_client, master):
        auth_client.put(
            "/api/settings",
            json={"charts": {"history_days_before": 5, "history_days_after": 0.5}},
        )

        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        ).json()

        assert reply["history_before_seconds"] == 5 * 86_400
        assert reply["history_after_seconds"] == 43_200

    def test_an_absurd_window_is_capped(self, auth_client, master):
        """This is the size of every candle upload, on every closed trade.

        Left uncapped, one mistyped number has a terminal posting years of bars
        after each one.
        """
        auth_client.put("/api/settings", json={"charts": {"history_days_before": 100_000}})

        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        ).json()

        assert reply["history_before_seconds"] == 90 * 86_400

    def test_nothing_asked_for_is_nothing_sent(self, auth_client, master):
        auth_client.put("/api/settings", json={"charts": {"history_days_after": 0}})

        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        ).json()

        assert reply["history_after_seconds"] == 0

    def test_the_collected_timeframe_is_sent_as_a_bar_length(self, auth_client, master):
        """Named by length so neither side has to agree about spelling."""
        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        ).json()
        assert reply["candle_seconds"] == 300

    def test_asking_for_M1_reaches_the_terminal(self, auth_client, master):
        """M1 cannot be derived from anything, so it has to be collected.

        Until it is, the chart cannot offer it however it is configured -- the
        server builds longer timeframes out of shorter ones and never the other
        way round.
        """
        auth_client.put("/api/settings", json={"charts": {"collect_timeframe": "M1"}})

        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        ).json()

        assert reply["candle_seconds"] == 60

    def test_an_unknown_timeframe_falls_back_rather_than_guessing(self, auth_client, master):
        auth_client.put("/api/settings", json={"charts": {"collect_timeframe": "nonsense"}})

        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("5000", "Master-Server")
        ).json()

        assert reply["candle_seconds"] == 300

    def test_a_slave_is_told_as_well(self, auth_client, slave):
        """Slaves upload candles for their own copies, not only the master."""
        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()
        assert reply["history_before_seconds"] == 86_400


class TestReportingWhatATerminalIsDoing:
    """The orchestrator is the only thing that can tell why there is no terminal.

    A MetaTrader still starting, one sitting on a login the broker refused,
    and one abandoned twenty minutes ago are identical from here: no Expert
    Advisor has reported for any of them. The accounts page said "no terminal
    yet" for all three, which is true of all three and useful about none.
    """

    def test_a_state_is_recorded(self, auth_client, db, slave):
        response = auth_client.post(
            "/api/agent/terminals/state",
            json={
                "terminals": [
                    {
                        "account_id": slave.id,
                        "phase": "retrying",
                        "message": "Building its MetaTrader install.",
                        "attempts": 0,
                    }
                ]
            },
        )

        assert response.status_code == 204
        db.expire_all()
        state = db.get(Account, slave.id).terminal_state
        assert state["phase"] == "retrying"
        assert state["message"] == "Building its MetaTrader install."
        assert state["at"]

    def test_it_reaches_the_accounts_page(self, auth_client, slave):
        auth_client.post(
            "/api/agent/terminals/state",
            json={"terminals": [{"account_id": slave.id, "phase": "failed", "attempts": 4}]},
        )

        listed = auth_client.get("/api/accounts").json()

        row = next(a for a in listed if a["id"] == slave.id)
        assert row["terminal_state"]["phase"] == "failed"
        assert row["terminal_state"]["attempts"] == 4

    def test_the_newest_report_replaces_the_last(self, auth_client, db, slave):
        for phase in ("starting", "retrying", "running"):
            auth_client.post(
                "/api/agent/terminals/state",
                json={"terminals": [{"account_id": slave.id, "phase": phase}]},
            )

        db.expire_all()
        assert db.get(Account, slave.id).terminal_state["phase"] == "running"

    def test_an_account_forgotten_mid_cycle_is_not_an_error(self, auth_client):
        """The orchestrator read its plan before the account was removed."""
        response = auth_client.post(
            "/api/agent/terminals/state",
            json={"terminals": [{"account_id": 999_999, "phase": "starting"}]},
        )
        assert response.status_code == 204

    def test_an_account_nothing_has_been_said_about_has_no_state(self, slave, auth_client):
        listed = auth_client.get("/api/accounts").json()
        assert next(a for a in listed if a["id"] == slave.id)["terminal_state"] == {}


class TestATerminalThatIsNotLoggedIn:
    """It reports zero for everything, every few seconds.

    Believed, it erases what the account is worth -- and with it every
    percentage in the journal, since they all divide by a balance: the daily
    and weekly returns, Net ROI, the equity curve. An account genuinely worth
    nothing does not poll, so nothing is lost by disbelieving this one.
    """

    def test_a_zero_report_does_not_erase_the_balance(self, auth_client, db, master):
        master.balance, master.equity = 5_000.0, 5_050.0
        db.commit()

        payload = account_payload("5000", "Master-Server")
        payload["balance"] = payload["equity"] = 0.0
        auth_client.post("/api/agent/poll", json=payload)

        db.expire_all()
        assert db.get(Account, master.id).balance == 5_000.0

    def test_a_real_figure_is_still_recorded(self, auth_client, db, master):
        master.balance = 5_000.0
        db.commit()

        payload = account_payload("5000", "Master-Server")
        payload["balance"] = payload["equity"] = 4_800.0
        auth_client.post("/api/agent/poll", json=payload)

        db.expire_all()
        assert db.get(Account, master.id).balance == 4_800.0

    def test_an_account_that_never_had_a_balance_takes_the_zero(self, auth_client, db, master):
        """Nothing to protect, and it is the honest starting state."""
        master.balance = master.equity = 0.0
        db.commit()

        payload = account_payload("5000", "Master-Server")
        payload["balance"] = payload["equity"] = 0.0
        assert auth_client.post("/api/agent/poll", json=payload).status_code == 200


class TestTheBrokersSymbolList:
    """It arrives on its own cadence, and has to survive the polls between.

    The list is thousands of entries and changes about never, so the terminal
    sends it every few minutes rather than every two seconds. A heartbeat
    without one is not a broker that has stopped offering anything -- and if it
    were read that way, every copy between two of those polls would be refused
    with "this broker has no symbol matching ...".
    """

    def _poll(self, auth_client, symbols):
        payload = account_payload("9001", "Slave-Server")
        payload["symbols"] = symbols
        return auth_client.post("/api/agent/poll", json=payload)

    def test_a_reported_list_is_kept(self, auth_client, db, slave):
        self._poll(auth_client, [{"symbol": "XAUUSD+", "volume_min": 0.01}])

        db.expire_all()
        assert [s["symbol"] for s in db.get(Account, slave.id).symbols] == ["XAUUSD+"]

    def test_a_poll_without_one_does_not_forget_it(self, auth_client, db, slave):
        self._poll(auth_client, [{"symbol": "XAUUSD+", "volume_min": 0.01}])
        self._poll(auth_client, [])

        db.expire_all()
        assert [s["symbol"] for s in db.get(Account, slave.id).symbols] == ["XAUUSD+"]

    def test_a_new_list_replaces_the_old(self, auth_client, db, slave):
        self._poll(auth_client, [{"symbol": "XAUUSD+", "volume_min": 0.01}])
        self._poll(auth_client, [{"symbol": "EURUSD+", "volume_min": 0.01}])

        db.expire_all()
        assert [s["symbol"] for s in db.get(Account, slave.id).symbols] == ["EURUSD+"]

    def test_a_session_that_drops_keeps_its_equity_too(self, auth_client, db, master):
        """The half-report that started this.

        A terminal whose connection has dropped still knows the balance it last
        saw and reports an equity of zero. Only the pair of zeros was refused,
        so this one passed straight through and left the account worth 176.92
        with 0.00 equity -- which the copier reads as everything lost, halting
        it for good on an account that had merely gone offline.
        """
        master.balance, master.equity = 176.92, 176.92
        db.commit()

        payload = account_payload("5000", "Master-Server")
        payload["balance"], payload["equity"] = 176.92, 0.0
        auth_client.post("/api/agent/poll", json=payload)

        db.expire_all()
        assert db.get(Account, master.id).equity == 176.92

    def test_an_equity_that_arrives_without_a_balance_is_kept(self, auth_client, db, master):
        master.balance, master.equity = 5_000.0, 5_000.0
        db.commit()

        payload = account_payload("5000", "Master-Server")
        payload["balance"], payload["equity"] = 0.0, 5_120.0
        auth_client.post("/api/agent/poll", json=payload)

        db.expire_all()
        refreshed = db.get(Account, master.id)
        assert (refreshed.balance, refreshed.equity) == (5_000.0, 5_120.0)


class TestHowOftenATerminalReportsIn:
    """The master's cadence is the copier's latency.

    A slave cannot be told to open a position the server has not heard about,
    and the server hears about it on the master's next heartbeat. Ten seconds
    there was ten seconds on the front of every copy.
    """

    def test_the_master_is_slow_when_nothing_is_armed(self, auth_client, db, master, slave):
        slave.copy_enabled = False
        db.commit()
        payload = account_payload("5000", "Master-Server")
        assert auth_client.post("/api/agent/poll", json=payload).json()["poll_ms"] == 10_000

    def test_the_master_speeds_up_for_an_armed_slave(self, auth_client, db, master, slave):
        slave.copy_enabled = True
        db.commit()
        payload = account_payload("5000", "Master-Server")
        assert auth_client.post("/api/agent/poll", json=payload).json()["poll_ms"] == 500

    def test_an_armed_slave_is_fast(self, auth_client, db, slave):
        slave.copy_enabled = True
        db.commit()
        payload = account_payload(slave.login, slave.server)
        assert auth_client.post("/api/agent/poll", json=payload).json()["poll_ms"] == 500

    def test_a_disarmed_slave_is_slow(self, auth_client, db, slave):
        slave.copy_enabled = False
        db.commit()
        payload = account_payload(slave.login, slave.server)
        assert auth_client.post("/api/agent/poll", json=payload).json()["poll_ms"] == 10_000


class TestNothingCopiesUntilItIsArmed:
    """A new slave placing orders nobody asked for is the worst thing this
    software could do, so every gate on the way is checked rather than assumed.

    Prompted by a report of exactly that: an account added and, without being
    armed, apparently trading.
    """

    def test_a_new_slave_is_off_and_rehearsing(self, auth_client):
        created = auth_client.post(
            "/api/accounts",
            json={"login": "7777", "server": "New-Server", "name": "New", "password": "p"},
        ).json()
        assert created["copy_enabled"] is False
        assert created["copy_dry_run"] is True

    def test_it_cannot_be_armed_by_creating_it(self, auth_client):
        """Even asked outright. The field is not on the create payload, and the
        row is written disabled whatever arrives."""
        created = auth_client.post(
            "/api/accounts",
            json={"login": "7778", "server": "New-Server", "name": "New", "password": "p",
                  "copy_enabled": True, "copy_dry_run": False, "enabled": True},
        ).json()
        assert created["copy_enabled"] is False
        assert created["copy_dry_run"] is True

    def test_it_cannot_be_armed_by_saving_its_settings(self, auth_client, db):
        created = auth_client.post(
            "/api/accounts",
            json={"login": "7779", "server": "New-Server", "name": "New", "password": "p"},
        ).json()
        auth_client.put(
            f"/api/accounts/{created['id']}",
            json={"login": "7779", "server": "New-Server", "name": "New",
                  "copy_enabled": True, "copy_dry_run": False,
                  "settings": {"mode": "balance_ratio"}},
        )
        db.expire_all()
        account = db.get(Account, created["id"])
        assert account.copy_enabled is False
        assert account.copy_dry_run is True

    def test_an_unarmed_slave_is_sent_nothing_while_the_master_trades(
        self, auth_client, master, slave
    ):
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()
        assert reply["commands"] == []
        assert reply["enabled"] is False

    def test_a_rehearsing_slave_is_sent_nothing_either(self, auth_client, master, slave):
        """Dry run is not a quieter kind of trading: no command leaves the
        server at all, so there is nothing for the terminal to act on."""
        arm(auth_client, slave, dry_run=True)
        auth_client.post("/api/agent/poll", json=master_payload(positions=[position()]))
        reply = auth_client.post(
            "/api/agent/poll", json=account_payload("9001", "Slave-Server")
        ).json()
        assert reply["commands"] == []
        assert reply["dry_run"] is True

    def test_going_live_needs_a_password_that_can_trade(self, auth_client, db, slave):
        slave.password_enc = ""
        db.commit()
        refused = auth_client.post(
            f"/api/accounts/{slave.id}/arm", json={"enabled": True, "dry_run": False}
        )
        assert refused.status_code == 400
        db.expire_all()
        assert db.get(Account, slave.id).copy_enabled is False

    def test_an_account_that_reported_itself_in_is_not_armed(self, auth_client, db):
        """A terminal reporting a login nobody configured creates a row. It has
        to be a quiet one: nobody asked for it, so nothing may be copied to it."""
        auth_client.post(
            "/api/mt5/ingest",
            json={"account": {"login": "8888", "server": "Unknown-Server", "name": "Stranger",
                              "currency": "USD", "balance": 500.0, "equity": 500.0},
                  "deals": []},
            headers={"X-API-Key": "test-ingest-token"},
        )
        stranger = db.scalar(select(Account).where(Account.login == "8888"))
        assert stranger is not None
        assert stranger.copy_enabled is False
        assert stranger.copy_dry_run is True


class TestHoldingASlaveOpen:
    """The command channel with no interval in it.

    A slave opens one request the server does not answer yet; the master's own
    report -- itself event-driven -- answers it. What is measured here is that
    the wake happens and that the answer carries the work, not how many
    milliseconds it took: that is a property of the network, not of this code.
    """

    def test_a_held_request_returns_when_nothing_happens(self, auth_client, master, slave):
        """It is a keep-alive, not an interval: it comes back empty-handed."""
        arm(auth_client, slave)
        from app.routers import agent as agent_router

        agent_router.HOLD_SECONDS = 0.2
        reply = auth_client.post(
            "/api/agent/poll?wait=0.2", json=account_payload("9001", "Slave-Server")
        ).json()
        assert reply["commands"] == []

    def test_the_master_wakes_it(self, auth_client, master, slave):
        """The whole point: a fill on the master reaches a waiting slave
        without either of them being on a timer."""
        from app.services.copier.waiting import wait_for_work, waiting_count, wake

        async def hold_then_wake():
            waiter = asyncio.create_task(wait_for_work(slave.id, 5.0))
            for _ in range(200):          # let the waiter register
                await asyncio.sleep(0.005)
                if waiting_count(slave.id):
                    break
            assert waiting_count(slave.id) == 1
            assert wake([slave.id]) == 1
            return await waiter

        assert asyncio.run(hold_then_wake()) is True

    def test_a_waiter_that_is_never_woken_gives_up(self):
        from app.services.copier.waiting import wait_for_work, waiting_count

        assert asyncio.run(wait_for_work(4242, 0.05)) is False
        # And leaves nothing behind, or every timeout would be a slow leak.
        assert waiting_count(4242) == 0

    def test_waking_an_account_nobody_is_waiting_on_is_harmless(self):
        from app.services.copier.waiting import wake

        assert wake([9999]) == 0

    def test_an_unarmed_slave_is_not_held(self, auth_client, master, slave):
        """Nothing will ever be sent to it, so holding the connection would be
        a promise that cannot be kept."""
        reply = auth_client.post(
            "/api/agent/poll?wait=5", json=account_payload("9001", "Slave-Server")
        ).json()
        assert reply["enabled"] is False
        assert reply["commands"] == []

    def test_the_master_is_never_held(self, auth_client, master, slave):
        arm(auth_client, slave)
        reply = auth_client.post(
            "/api/agent/poll?wait=5", json=master_payload(positions=[position()])
        ).json()
        assert reply["role"] == "master"


class TestWhichDayADailyLimitMeasures:
    """Whose clock the trading day comes off.

    Every daily guard -- the drawdown, the profit target, the consistency cap --
    is measured against a day, and every trade is filed on the broker's trading
    day. A day worked out any other way indexes trades that were filed under a
    different one.
    """

    def test_it_comes_off_the_accounts_own_broker(self, db, slave):
        from app.services.copier.agent import day_offset_minutes

        slave.broker_utc_offset_minutes = 180
        db.commit()
        assert day_offset_minutes(db, slave) == 180

    def test_the_master_stands_in_for_a_terminal_that_has_not_reported(
        self, db, master, slave
    ):
        """Every trade and every trading time comes through the master.

        So its day is the one the copying actually happens on, and a slave
        whose terminal has said nothing yet belongs on that rather than on a
        UTC day that belongs to nobody.
        """
        master.broker_utc_offset_minutes = 180
        slave.broker_utc_offset_minutes = None
        db.commit()

        from app.services.copier.agent import day_offset_minutes

        assert day_offset_minutes(db, slave) == 180

    def test_its_own_broker_wins_over_the_master(self, db, master, slave):
        """Two brokers in different zones each keep their own day."""
        master.broker_utc_offset_minutes = 180
        slave.broker_utc_offset_minutes = -300
        db.commit()

        from app.services.copier.agent import day_offset_minutes

        assert day_offset_minutes(db, slave) == -300

    def test_with_nothing_known_anywhere_it_falls_back_to_utc(self, db, master, slave):
        master.broker_utc_offset_minutes = None
        slave.broker_utc_offset_minutes = None
        db.commit()

        from app.services.copier.agent import day_offset_minutes

        assert day_offset_minutes(db, slave) is None

    def test_the_days_opening_equity_is_stamped_on_the_brokers_day(
        self, auth_client, db, slave
    ):
        """Not UTC's. On a broker three hours ahead the two differ all evening,
        and a mismatch re-baselines the guard on the next heartbeat -- throwing
        away the morning's equity the drawdown is supposed to measure from."""
        from app.services.copier.agent import trading_day_for

        auth_client.post(
            "/api/agent/poll",
            json=account_payload(
                "9001", "Slave-Server",
                server_time=int(datetime.now(timezone.utc).timestamp()) + 3 * 3600,
            ),
        )
        db.refresh(slave)
        assert slave.broker_utc_offset_minutes == 180
        assert slave.day_start_date == trading_day_for(db, slave)


class TestAHeldPollReportsOnce:
    def test_its_results_are_recorded_once(self, auth_client, master, slave, db, monkeypatch):
        """Waking a held request plans again; it must not replay the results
        that arrived with it."""
        from app.routers import agent as router

        async def woken(*_args):
            return True

        monkeypatch.setattr(router, "wait_for_work", woken)
        arm(auth_client, slave)
        result = {"id": "abc", "ok": False, "action": "close", "master_position_id": 7,
                  "message": "close rejected"}
        auth_client.post("/api/agent/poll?wait=1",
                         json=account_payload("9001", "Slave-Server", results=[result]))
        assert db.scalar(select(func.count()).select_from(CopyEvent)
                         .where(CopyEvent.rule == "abc")) == 1


def test_removing_a_slave_with_the_masters_number_keeps_the_master(auth_client, db, master):
    from app.services.credentials import credentials_status, save_credentials

    save_credentials(db, "Master-Server", "5000", "secret")
    db.commit()
    twin = auth_client.post("/api/accounts", json={"login": "5000", "server": "Other-Server"})
    assert auth_client.delete(f"/api/accounts/{twin.json()['id']}").status_code == 200
    db.expire_all()
    assert credentials_status(db)["configured"]
