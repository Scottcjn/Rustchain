# SPDX-License-Identifier: MIT
import importlib.util
import sys
import types
from pathlib import Path


def _load_ledger_module():
    root = Path(__file__).resolve().parents[1] / "rips" / "rustchain-core"
    package = "rustchain_core_utxo_test"

    for name, path in (
        (package, root),
        (f"{package}.config", root / "config"),
        (f"{package}.ledger", root / "ledger"),
    ):
        module = types.ModuleType(name)
        module.__path__ = [str(path)]
        sys.modules[name] = module

    chain_name = f"{package}.config.chain_params"
    chain_spec = importlib.util.spec_from_file_location(
        chain_name, root / "config" / "chain_params.py"
    )
    chain_module = importlib.util.module_from_spec(chain_spec)
    sys.modules[chain_name] = chain_module
    chain_spec.loader.exec_module(chain_module)

    ledger_name = f"{package}.ledger.utxo_ledger"
    ledger_spec = importlib.util.spec_from_file_location(
        ledger_name, root / "ledger" / "utxo_ledger.py"
    )
    ledger_module = importlib.util.module_from_spec(ledger_spec)
    sys.modules[ledger_name] = ledger_module
    ledger_spec.loader.exec_module(ledger_module)
    return ledger_module


utxo_ledger = _load_ledger_module()
Box = utxo_ledger.Box
Transaction = utxo_ledger.Transaction
TransactionInput = utxo_ledger.TransactionInput
TransactionPool = utxo_ledger.TransactionPool
UtxoSet = utxo_ledger.UtxoSet


def _box(box_id, value, owner="alice"):
    return Box(
        box_id=box_id,
        value=value,
        proposition_bytes=Box.wallet_to_proposition(owner),
        creation_height=1,
        transaction_id=b"\x00" * 32,
        output_index=0,
    )


def _funded_ledger():
    ledger = UtxoSet()
    source = _box(b"\x01" * 32, 100)
    ledger.add_box(source, "alice")
    return ledger, source


def _transfer(source, outputs):
    return Transaction(
        inputs=[TransactionInput(box_id=source.box_id, spending_proof=b"\x00")],
        outputs=outputs,
    )


def _state(ledger):
    return (
        set(ledger._boxes),
        set(ledger._spent),
        {owner: set(ids) for owner, ids in ledger._by_address.items()},
    )


def test_apply_rejects_duplicate_output_ids_without_state_change():
    ledger, source = _funded_ledger()
    tx = _transfer(source, [_box(b"\x02" * 32, 40), _box(b"\x02" * 32, 40)])
    before = _state(ledger)

    assert ledger.apply_transaction(tx, 2) is False
    assert _state(ledger) == before


def test_apply_rejects_existing_output_id_without_state_change():
    ledger, source = _funded_ledger()
    existing = _box(b"\x03" * 32, 10, owner="bob")
    ledger.add_box(existing, "bob")
    before = _state(ledger)
    tx = _transfer(source, [_box(b"\x02" * 32, 40), existing])

    assert ledger.apply_transaction(tx, 2) is False
    assert _state(ledger) == before


def test_apply_rolls_back_outputs_created_before_later_failure():
    ledger, source = _funded_ledger()
    before = _state(ledger)
    tx = _transfer(source, [_box(b"\x02" * 32, 40), _box(b"\x03" * 32, 40)])
    original_add_box = ledger.add_box
    calls = 0

    def fail_second_output(box, owner):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected output failure")
        return original_add_box(box, owner)

    ledger.add_box = fail_second_output

    assert ledger.apply_transaction(tx, 2) is False
    assert _state(ledger) == before


def test_pool_rejects_duplicate_output_ids():
    ledger, source = _funded_ledger()
    pool = TransactionPool(ledger)
    tx = _transfer(source, [_box(b"\x02" * 32, 40), _box(b"\x02" * 32, 40)])

    assert pool.add_transaction(tx) is False
    assert pool._pending == {}
    assert pool._by_input == {}
