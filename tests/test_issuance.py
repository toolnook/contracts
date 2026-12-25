import base64
import json
from decimal import Decimal
from pathlib import Path

import pytest
from fake_stellar import FakeStellar

from ledgerlite.issuance import (
    IssuanceInputError,
    Movement,
    build_report,
    check_issuance,
    gate_movements,
    hash_reference,
    hash_report,
    horizon_movements,
    load_bank_csv,
    parse_gate_event,
    run_check,
)
from ledgerlite.issuance_cli import main
from ledgerlite.soroban_rpc import SorobanRpcClient, SorobanRpcError
from ledgerlite.stellar import HorizonClient, HorizonError

ISSUER = "G" + "A" * 55
HOLDER = "G" + "B" * 55
GATE = "C" + "A" * 55
HEADER = "reference,direction,amount,booked_on\n"
GOLDEN = Path(__file__).parent.parent / "soroban/issuance-gate/testdata/events.json"


def mint(reference, amount, tx="t1", salt=""):
    return Movement("mint", Decimal(amount), hash_reference(reference, salt), tx, "")


def burn(reference, amount, tx="t9"):
    return Movement("burn", Decimal(amount), hash_reference(reference), tx, "")


def codes(findings):
    return sorted(f.code for f in findings)


def payment(token, sender, to, amount, memo="", memo_type="text", tx=None, **extra):
    transaction = {"memo_type": memo_type if memo else "none"}
    if memo:
        transaction["memo"] = memo
    return {
        "id": str(token),
        "paging_token": str(token),
        "type": "payment",
        "transaction_successful": True,
        "source_account": sender,
        "from": sender,
        "to": to,
        "amount": amount,
        "asset_type": "credit_alphanum4",
        "asset_code": "NGNT",
        "asset_issuer": ISSUER,
        "transaction_hash": tx or f"tx{token}",
        "created_at": "2026-12-01T10:00:00Z",
        "transaction": transaction,
        **extra,
    }


class TestMatching:
    def test_clean_books_match(self):
        bank = load_bank_csv(HEADER + "DEP-1,in,100.50,2026-12-01\nPAY-1,out,40,2026-12-02\n")
        matched, findings = check_issuance(bank, [mint("DEP-1", "100.5"), burn("PAY-1", "40")])
        assert findings == []
        assert [m["reference"] for m in matched] == ["DEP-1", "PAY-1"]

    def test_each_kind_of_problem_is_named(self):
        bank = load_bank_csv(
            HEADER
            + "DEP-1,in,100,2026-12-01\nDEP-2,in,5,2026-12-01\n"
            + "DEP-3,in,7,2026-12-01\nPAY-1,out,9,2026-12-01\n"
        )
        matched, findings = check_issuance(
            bank,
            [
                mint("DEP-1", "100", "a"),
                mint("DEP-1", "100", "b"),
                mint("DEP-2", "6", "c"),
                mint("GHOST", "1000", "d"),
                burn("NOPE", "3", "e"),
            ],
        )
        assert matched == []
        assert codes(findings) == [
            "amount_mismatch",
            "burn_without_payout",
            "deposit_not_minted",
            "duplicate_mint",
            "mint_without_deposit",
            "payout_without_burn",
        ]

    def test_two_payments_in_one_transaction_are_one_mint(self):
        bank = load_bank_csv(HEADER + "DEP-1,in,100,2026-12-01\n")
        matched, findings = check_issuance(
            bank, [mint("DEP-1", "60", "same"), mint("DEP-1", "40", "same")]
        )
        assert findings == [] and matched[0]["amount"] == "100"

    def test_an_outgoing_line_never_backs_a_mint(self):
        bank = load_bank_csv(HEADER + "REF,out,100,2026-12-01\n")
        _, findings = check_issuance(bank, [mint("REF", "100")])
        assert codes(findings) == ["mint_without_deposit", "payout_without_burn"]

    def test_salt_must_agree(self):
        bank = load_bank_csv(HEADER + "DEP-1,in,1,2026-12-01\n")
        assert check_issuance(bank, [mint("DEP-1", "1", salt="s")], "s")[1] == []
        assert len(check_issuance(bank, [mint("DEP-1", "1", salt="s")], "x")[1]) == 2


@pytest.mark.parametrize(
    "content",
    [
        "",
        "reference,amount\nA,1\n",
        HEADER,
        HEADER + ",in,1,2026-12-01\n",
        HEADER + "A,sideways,1,2026-12-01\n",
        HEADER + "A,in,0,2026-12-01\n",
        HEADER + "A,in,NaN,2026-12-01\n",
        HEADER + "A,in,abc,2026-12-01\n",
        HEADER + "A,in,1,01/12/2026\n",
        HEADER + "A,in,1,2026-12-01\nA,in,2,2026-12-02\n",
        HEADER + "A,in\n",
    ],
)
def test_bad_statements_are_refused(content):
    with pytest.raises(IssuanceInputError):
        load_bank_csv(content)


class TestHorizon:
    def test_mints_and_burns_are_read_across_pages(self):
        filler = [
            payment(i, HOLDER, ISSUER, "1.0000000", asset_code="OTHER") for i in range(1, 201)
        ]
        raw_hash = hash_reference("DEP-2")
        records = filler + [
            payment(201, ISSUER, HOLDER, "922337203685.4775807", "DEP-1"),
            payment(202, HOLDER, ISSUER, "3.0000000", "PAY-1"),
            payment(203, ISSUER, HOLDER, "5.0000000",
                    base64.b64encode(bytes.fromhex(raw_hash)).decode(), "hash"),
            payment(204, ISSUER, HOLDER, "8.0000000", transaction_successful=False),
        ]
        with FakeStellar(records) as fake:
            found = horizon_movements(HorizonClient(base_url=fake.url), "NGNT", ISSUER)
        assert [(m.kind, m.amount) for m in found] == [
            ("mint", Decimal("922337203685.4775807")),
            ("burn", Decimal("3")),
            ("mint", Decimal("5")),
        ]
        assert found[2].reference_hash == raw_hash
        assert "cursor=200" in fake.requests[1]

    def test_a_path_payment_into_the_issuer_burns_only_what_arrived(self):
        record = payment(1, HOLDER, ISSUER, "4.0000000", type="path_payment_strict_send",
                         source_amount="9.0000000", source_asset_type="native")
        with FakeStellar([record]) as fake:
            found = horizon_movements(HorizonClient(base_url=fake.url), "NGNT", ISSUER)
        assert [(m.kind, m.amount) for m in found] == [("burn", Decimal("4"))]

    def test_supply_adds_every_place_units_can_be(self):
        asset = {
            "asset_code": "NGNT",
            "asset_issuer": ISSUER,
            "balances": {
                "authorized": "100.0000001",
                "authorized_to_maintain_liabilities": "1.0000000",
                "unauthorized": "2.0000000",
            },
            "claimable_balances_amount": "3.0000000",
            "liquidity_pools_amount": "4.0000000",
            "contracts_amount": "5.0000000",
        }
        with FakeStellar(assets=[asset]) as fake:
            client = HorizonClient(base_url=fake.url)
            assert client.get_asset_supply("NGNT", ISSUER) == Decimal("115.0000001")
            assert client.get_asset_supply("USD", ISSUER) is None

    def test_rate_limits_are_retried_then_reported(self):
        waits = []
        with FakeStellar(failures=[429, 503]) as fake:
            client = HorizonClient(base_url=fake.url, sleep=waits.append)
            assert client.get_asset_supply("NGNT", ISSUER) is None
        assert waits == [1.0, 2.0]
        with FakeStellar(failures=[500] * 9) as fake:
            client = HorizonClient(base_url=fake.url, max_retries=1, sleep=waits.append)
            with pytest.raises(HorizonError):
                client.get_asset_supply("NGNT", ISSUER)


class TestGateEvents:
    def test_reads_what_the_contract_really_emits(self):
        events = json.loads(GOLDEN.read_text())
        found = [m for m in map(parse_gate_event, events) if m]
        assert [(m.kind, m.amount, m.reference_hash) for m in found] == [
            ("mint", Decimal("0.00005"), "01" * 32),
            ("burn", Decimal("0.00002"), "32" * 32),
        ]

    def test_an_unreadable_event_is_an_error_not_a_gap(self):
        with pytest.raises(IssuanceInputError):
            parse_gate_event({"topicJson": [{"symbol": "minted"}], "valueJson": {"map": []}})

    def test_empty_pages_are_followed_until_the_latest_ledger(self):
        events = json.loads(GOLDEN.read_text())
        cursor = "{:019d}-0000000000".format
        pages = [
            {"events": [], "cursor": cursor(200 << 32), "latestLedger": 300},
            {"events": events, "cursor": cursor(250 << 32), "latestLedger": 300},
            {"events": [], "cursor": cursor(300 << 32), "latestLedger": 300},
        ]
        with FakeStellar(event_pages=pages) as fake:
            found = gate_movements(SorobanRpcClient(url=fake.url), GATE)
        assert len(found) == 2 and fake.event_pages == []
        first, second = fake.requests[1]["params"], fake.requests[2]["params"]
        assert first["startLedger"] == 100
        assert "startLedger" not in second and second["pagination"]["cursor"] == cursor(200 << 32)

    def test_a_mint_around_the_gate_is_caught(self):
        event = json.loads(GOLDEN.read_text())[1]
        event["topicJson"][1]["bytes"] = hash_reference("DEP-1")
        cursor = f"{300 << 32:019d}-0000000000"
        pages = [
            {"events": [event], "cursor": cursor, "latestLedger": 300},
            {"events": [], "cursor": cursor, "latestLedger": 300},
        ]
        with FakeStellar([payment(1, ISSUER, HOLDER, "7.0000000")], event_pages=pages) as fake:
            report = run_check(
                asset_code="NGNT",
                asset_issuer=ISSUER,
                network="testnet",
                bank_csv=HEADER + "DEP-1,in,0.00005,2026-12-01\n",
                contract_id=GATE,
                horizon=HorizonClient(base_url=fake.url),
                rpc=SorobanRpcClient(url=fake.url),
            )
        assert [m["reference"] for m in report["matched"]] == ["DEP-1"]
        assert [(f["code"], f["amount"]) for f in report["findings"]] == [
            ("mint_without_deposit", "7")
        ]

    def test_public_network_needs_an_rpc_address(self, monkeypatch):
        monkeypatch.delenv("TOOLNOOK_RPC_PUBLIC_URL", raising=False)
        with pytest.raises(SorobanRpcError):
            SorobanRpcClient(network="public")


class TestReport:
    def report(self, amount="100"):
        return build_report(
            asset_code="NGNT",
            asset_issuer=ISSUER,
            network="testnet",
            source="horizon",
            bank_csv=HEADER + "DEP-1,in,100,2026-12-01\n",
            movements=[mint("DEP-1", amount)],
        )

    def test_hash_is_stable_and_covers_the_content(self):
        report = self.report()
        assert report == self.report()
        assert report["report_sha256"] == hash_report(report)
        assert report["report_sha256"] != self.report("99")["report_sha256"]
        # Changing how reports are hashed breaks anyone checking an old one.
        assert report["report_sha256"] == (
            "b30ab31a9463786337823b43b0628e8d4fda561095548263e1bbba48df1932fc"
        )

    def test_status(self):
        assert self.report()["status"] == "matched"
        assert self.report("99")["status"] == "needs_review"

    def test_bad_identifiers_never_reach_the_network(self):
        good = dict(asset_code="NGNT", asset_issuer=ISSUER, network="testnet",
                    bank_csv=HEADER + "A,in,1,2026-12-01\n")
        for bad in (
            {"network": "main"},
            {"asset_code": "BAD CODE"},
            {"asset_issuer": "G123"},
            {"contract_id": "../x"},
        ):
            with pytest.raises(IssuanceInputError):
                run_check(**{**good, **bad})


def test_command_line(tmp_path, monkeypatch, capsys):
    bank = tmp_path / "bank.csv"
    bank.write_text(HEADER + "DEP-1,in,100,2026-12-01\n")
    args = ["check", "--asset-code", "NGNT", "--asset-issuer", ISSUER, "--bank", str(bank)]
    with FakeStellar([payment(1, ISSUER, HOLDER, "100.0000000", "DEP-1")]) as fake:
        monkeypatch.setenv("TOOLNOOK_HORIZON_TESTNET_URL", fake.url)
        assert main(args) == 0
        assert json.loads(capsys.readouterr().out)["matched"][0]["reference"] == "DEP-1"
        bank.write_text(HEADER + "DEP-9,in,100,2026-12-01\n")
        assert main(args) == 1
        bank.write_text("nonsense")
        assert main(args) == 2
    assert main(["hash", "DEP-1"]) == 0
