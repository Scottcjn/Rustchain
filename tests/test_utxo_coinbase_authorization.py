# SPDX-License-Identifier: MIT
"""Regression tests for #8767: coinbase authorization in the reference ledger.

Covers the three gaps found while reviewing #8302:
1. The mempool admitted input-less MINING_REWARD transactions, which would
   become a free-mint path once the pool fed a block.
2. apply_transaction accepted duplicate or already-known output box IDs; the
   failure raised mid-loop and the rollback only restored spent inputs, so
   partially created outputs stayed behind and silently minted value.
3. main.py's block processor called Transaction.mining_reward in an unguarded
   loop, so a miner whose reward rounds to 0 would abort block processing.
"""

import importlib
import sys
import types
from pathlib import Path

import pytest

RUSTCHAIN_CORE = Path(__file__).resolve().parents[1] / "rips" / "rustchain-core"
PACKAGE_NAME = "rustchain_core_utxo_testpkg"


def load_ledger_module():
    package = sys.modules.get(PACKAGE_NAME)
    if package is None:
        package = types.ModuleType(PACKAGE_NAME)
        package.__path__ = [str(RUSTCHAIN_CORE)]
        sys.modules[PACKAGE_NAME] = package
    return importlib.import_module(f"{PACKAGE_NAME}.ledger.utxo_ledger")


def load_main_module():
    """Load main.py so its sibling imports resolve.

    main.py mixes "from config..." (absolute) with "from ..config..."
    (package-relative), and poa.py uses package-relative imports. The only
    layout that satisfies both is to load main.py itself with rustchain-core
    on sys.path, under the synthetic package: absolute imports resolve to
    the plain top-level modules (loaded below), relative imports resolve
    against the package __path__.
    """
    package = sys.modules.get(PACKAGE_NAME)
    if package is None:
        package = types.ModuleType(PACKAGE_NAME)
        package.__path__ = [str(RUSTCHAIN_CORE)]
        sys.modules[PACKAGE_NAME] = package

    subpackages = {
        "config": ["chain_params"],
        "consensus": ["poa"],
        "ledger": ["utxo_ledger"],
        "validator": ["score", "entropy"],
        "governance": ["proposals"],
        "networking": ["p2p"],
        "api": ["rpc"],
    }
    # main.py's absolute imports ("from config.chain_params import ...") are
    # resolved through these plain top-level names. Other test modules (e.g.
    # tests/test_setup_validator_release_year.py) park bare ModuleType stubs
    # under the same names, and a stub that is already present must not be
    # reused: it lacks TOTAL_SUPPLY etc. So: snapshot whatever is registered,
    # force the real modules in for the duration of the load, then put the
    # snapshot back so this helper leaks nothing into later tests either.
    names = [n for sub, leaves in subpackages.items()
             for n in (sub, *(f"{sub}.{leaf}" for leaf in leaves))]
    missing = object()
    saved = {name: sys.modules.get(name, missing) for name in names}
    try:
        for sub, leaves in subpackages.items():
            mod = importlib.import_module(f"{PACKAGE_NAME}.{sub}")
            sys.modules[sub] = mod
            setattr(package, sub, mod)
            for leaf in leaves:
                sys.modules[f"{sub}.{leaf}"] = importlib.import_module(
                    f"{PACKAGE_NAME}.{sub}.{leaf}"
                )

        sys.path.insert(0, str(RUSTCHAIN_CORE))
        try:
            spec = importlib.util.spec_from_file_location(
                f"{PACKAGE_NAME}.main", RUSTCHAIN_CORE / "main.py"
            )
            module = importlib.util.module_from_spec(spec)
            sys.modules[f"{PACKAGE_NAME}.main"] = module
            spec.loader.exec_module(module)
            return module
        finally:
            sys.path.pop(0)
    finally:
        for name, mod in saved.items():
            if mod is missing:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def _mint_utxo(ledger, address, value, creation_height=0, tx_seed=b"\x00" * 32):
    """Create a Box with an explicit unique ID and register it in the set."""
    box = ledger.Box(
        box_id=b"",
        value=value,
        proposition_bytes=ledger.Box.wallet_to_proposition(address),
        creation_height=creation_height,
        transaction_id=tx_seed,
        output_index=0,
    )
    # Force deterministic uniqueness for the test.
    object.__setattr__(box, "box_id", tx_seed)
    utxo = ledger.UtxoSet()
    utxo.add_box(box, address)
    return utxo, box


class TestMempoolRejectsCoinbase:
    def test_mempool_rejects_inputless_mining_reward(self):
        ledger = load_ledger_module()
        utxo, _ = _mint_utxo(ledger, "RTC1Miner", 100)
        pool = ledger.TransactionPool(utxo)

        coinbase = ledger.Transaction.mining_reward(
            miner_wallet="RTC1Miner",
            reward_amount=150_000_000,
            block_height=1,
            antiquity_score=75.5,
            hardware_model="486DX2-66",
        )

        assert pool.add_transaction(coinbase) is False
        assert coinbase.tx_id not in pool._pending

    def test_mempool_still_admits_input_bearing_transactions(self):
        ledger = load_ledger_module()
        utxo, box = _mint_utxo(ledger, "RTC1Sender", 100)
        pool = ledger.TransactionPool(utxo)

        transfer = ledger.Transaction(
            tx_type=ledger.TransactionType.TRANSFER,
            inputs=[
                ledger.TransactionInput(box_id=box.box_id, spending_proof=b"\x00")
            ],
            outputs=[
                ledger.Box(
                    box_id=b"",
                    value=90,
                    proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Receiver"),
                    creation_height=0,
                    transaction_id=b"",
                    output_index=0,
                )
            ],
            fee=5,
        )

        assert pool.add_transaction(transfer) is True

    def test_mempool_admits_mining_reward_with_inputs(self):
        # A coinbase-shaped tx with inputs is not the free-mint path; the
        # mempool guard is specifically about input-less rewards.
        ledger = load_ledger_module()
        utxo, box = _mint_utxo(ledger, "RTC1Miner", 100)
        pool = ledger.TransactionPool(utxo)

        reward_with_inputs = ledger.Transaction(
            tx_type=ledger.TransactionType.MINING_REWARD,
            inputs=[
                ledger.TransactionInput(box_id=box.box_id, spending_proof=b"\x00")
            ],
            outputs=[
                ledger.Box(
                    box_id=b"",
                    value=100,
                    proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Miner"),
                    creation_height=0,
                    transaction_id=b"",
                    output_index=0,
                )
            ],
            fee=0,
        )

        assert pool.add_transaction(reward_with_inputs) is True


class TestApplyTransactionOutputUniqueness:
    def test_duplicate_output_ids_within_transaction_rejected(self):
        ledger = load_ledger_module()
        utxo, box = _mint_utxo(ledger, "RTC1Sender", 100)

        dup_output = ledger.Box(
            box_id=b"",
            value=40,
            proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Receiver"),
            creation_height=0,
            transaction_id=b"",
            output_index=0,
        )
        object.__setattr__(dup_output, "box_id", b"\xAA" * 32)
        twin = ledger.Box(
            box_id=b"",
            value=50,
            proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Receiver2"),
            creation_height=0,
            transaction_id=b"",
            output_index=1,
        )
        object.__setattr__(twin, "box_id", b"\xAA" * 32)

        tx = ledger.Transaction(
            tx_type=ledger.TransactionType.TRANSFER,
            inputs=[ledger.TransactionInput(box_id=box.box_id, spending_proof=b"\x00")],
            outputs=[dup_output, twin],
            fee=5,
        )

        assert utxo.apply_transaction(tx, block_height=1) is False
        # Atomicity: nothing was spent, nothing was created.
        assert utxo.get_box(box.box_id) is not None
        assert utxo.get_box(b"\xAA" * 32) is None
        assert utxo.get_balance("RTC1Sender") == 100

    def test_output_colliding_with_existing_utxo_rejected(self):
        ledger = load_ledger_module()
        utxo, box = _mint_utxo(ledger, "RTC1Sender", 100, tx_seed=b"\xCC" * 32)

        colliding = ledger.Box(
            box_id=b"",
            value=150,
            proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Receiver"),
            creation_height=0,
            transaction_id=b"",
            output_index=0,
        )
        object.__setattr__(colliding, "box_id", b"\xCC" * 32)

        tx = ledger.Transaction(
            tx_type=ledger.TransactionType.TRANSFER,
            inputs=[ledger.TransactionInput(box_id=box.box_id, spending_proof=b"\x00")],
            outputs=[colliding],
            fee=0,
        )

        assert utxo.apply_transaction(tx, block_height=1) is False
        assert utxo.get_balance("RTC1Sender") == 100

    def test_output_colliding_with_spent_utxo_rejected(self):
        ledger = load_ledger_module()
        utxo, box = _mint_utxo(ledger, "RTC1Sender", 100, tx_seed=b"\xDD" * 32)
        # Spend the box so its ID lives in _spent.
        spent_tx = ledger.Transaction(
            tx_type=ledger.TransactionType.TRANSFER,
            inputs=[ledger.TransactionInput(box_id=box.box_id, spending_proof=b"\x00")],
            outputs=[
                ledger.Box(
                    box_id=b"",
                    value=100,
                    proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Receiver"),
                    creation_height=0,
                    transaction_id=b"",
                    output_index=0,
                )
            ],
            fee=0,
        )
        assert utxo.apply_transaction(spent_tx, block_height=1) is True

        # A later transaction whose output ID equals the spent box's ID must
        # be rejected: the spent ID must not resurrect as live supply.
        utxo2, box2 = _mint_utxo(ledger, "RTC1Other", 100, tx_seed=b"\xEE" * 32)
        # Move utxo2's box into utxo's spent set with the same ID as a spent box.
        reuse_output = ledger.Box(
            box_id=b"",
            value=100,
            proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Receiver"),
            creation_height=0,
            transaction_id=b"",
            output_index=0,
        )
        object.__setattr__(reuse_output, "box_id", spent_tx.outputs[0].box_id)
        tx = ledger.Transaction(
            tx_type=ledger.TransactionType.TRANSFER,
            inputs=[ledger.TransactionInput(box_id=box2.box_id, spending_proof=b"\x00")],
            outputs=[reuse_output],
            fee=0,
        )
        utxo2.apply_transaction(tx, block_height=1)  # warms nothing; separate set
        assert utxo.apply_transaction(tx, block_height=1) is False

    def test_no_value_minted_on_rejection_supply_unchanged(self):
        # The original probe: a 100-unit input grew supply from 100 to 150.
        ledger = load_ledger_module()
        utxo, box = _mint_utxo(ledger, "RTC1Sender", 100)

        def supply():
            return sum(b.value for b in utxo._boxes.values())

        first_output = ledger.Box(
            box_id=b"",
            value=40,
            proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Receiver"),
            creation_height=0,
            transaction_id=b"",
            output_index=0,
        )
        object.__setattr__(first_output, "box_id", b"\xAA" * 32)
        second_output = ledger.Box(
            box_id=b"",
            value=50,
            proposition_bytes=ledger.Box.wallet_to_proposition("RTC1Receiver"),
            creation_height=0,
            transaction_id=b"",
            output_index=0,
        )
        object.__setattr__(second_output, "box_id", b"\xAA" * 32)

        tx = ledger.Transaction(
            tx_type=ledger.TransactionType.TRANSFER,
            inputs=[ledger.TransactionInput(box_id=box.box_id, spending_proof=b"\x00")],
            outputs=[first_output, second_output],
            fee=0,
        )

        before = supply()
        assert utxo.apply_transaction(tx, block_height=1) is False
        assert supply() == before == 100
        assert utxo.get_balance("RTC1Sender") == 100


class TestMainProcessBlockGuards:
    def test_zero_reward_miner_is_skipped_positive_is_paid(self):
        ledger = load_ledger_module()
        module = load_main_module()

        class Miner:
            def __init__(self, wallet, reward):
                self.wallet = wallet
                self.reward = reward
                self.antiquity_score = 50.0
                self.hardware_model = "486DX2-66"

        node = module.RustChainNode.__new__(module.RustChainNode)
        node.utxo_set = ledger.UtxoSet()

        applied_zero = node._apply_miner_reward(Miner("RTC1Zero", 0), block_height=1)
        applied_positive = node._apply_miner_reward(
            Miner("RTC1Positive", 150_000_000), block_height=1
        )

        assert applied_zero is False
        assert applied_positive is True
        assert node.utxo_set.get_balance("RTC1Zero") == 0
        assert node.utxo_set.get_balance("RTC1Positive") == 150_000_000
