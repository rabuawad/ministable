"""Stateful fuzzing: a reference model shadows the `cdp` module through random
deposits, mints (with upfront native-coin mint fees into the reserve), burns,
withdrawals, transfers, price moves, redemptions, partial and insolvent
liquidations and bad-debt cover.

The model mirrors the contract's formulas, so on its own it would agree with a
bug the two share. Each payout is therefore also checked against economic
bounds stated independently of those formulas (mint fee >= 0.5%, redeemers get
$0.95-$0.995 per mUSD, liquidators par to 110%, write-offs only when
insolvent), and an indexer that sees nothing but the events must rebuild every
balance."""

import os

import boa
from hypothesis import event, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from tests.mocks.deployers import MOCK_AGGREGATOR
from tests.utils.constants import (
    ETH,
    ETH_USD_PRICE,
    LIQUIDATION_PENALTY,
    MAX_REDEMPTION_FEE,
    MAX_UINT256,
    MIN_COLLAT_RATIO,
    MINT_FEE,
    ORACLE_DECIMALS,
    PRECISION,
    REDEMPTION_FEE,
    SWAP_FEE,
)
from tests.utils.helpers import (
    deploy_cdp,
    liquidation,
    max_mintable,
    mint_fee,
    redemption_fee,
)

N_ACTORS = 4
STARTING_ETH = 1_000 * ETH

# A keeper holding a large mUSD buffer, so liquidations can actually succeed
# instead of reverting for lack of mUSD. Its mint fee also stocks the reserve.
KEEPER_ETH = 10_000 * ETH
KEEPER_DEBT = 10_000_000 * ETH  # ~200% at $2000

actor_st = st.integers(min_value=0, max_value=N_ACTORS - 1)
eth_amount_st = st.integers(min_value=1, max_value=50 * ETH)
musd_amount_st = st.integers(min_value=1, max_value=200_000 * ETH)
feed_price_st = st.integers(min_value=100 * 10**8, max_value=10_000 * 10**8)
# A share of some balance, in basis points.
bps_st = st.integers(min_value=1, max_value=10_000)
max_repay_st = st.one_of(st.just(MAX_UINT256), st.integers(min_value=0, max_value=50_000 * ETH))


class SolvencyMachine(RuleBasedStateMachine):
    @initialize()
    def setup(self):
        self.oracle = MOCK_AGGREGATOR.deploy(ETH_USD_PRICE, ORACLE_DECIMALS)
        self.cdp = deploy_cdp(self.oracle.address)
        self.feed_price = ETH_USD_PRICE
        self.actors = [boa.env.generate_address(f"actor{i}") for i in range(N_ACTORS)]
        for actor in self.actors:
            boa.env.set_balance(actor, STARTING_ETH)
        self.collateral = {a: 0 for a in self.actors}
        self.debt = {a: 0 for a in self.actors}
        self.balance = {a: 0 for a in self.actors}
        self.reserve = 0
        self.bad_debt = 0
        # State rebuilt from the cdp's events alone, as an off-chain indexer would.
        self.indexed = {"collateral": {}, "debt": {}, "reserve": 0, "bad_debt": 0}

        self.keeper = boa.env.generate_address("keeper")
        boa.env.set_balance(self.keeper, KEEPER_ETH)
        self.cdp.deposit(value=KEEPER_ETH, sender=self.keeper)
        self._index()
        self.cdp.mint(KEEPER_DEBT, sender=self.keeper)
        self._index()
        fee = mint_fee(KEEPER_DEBT, ETH_USD_PRICE)
        self.collateral[self.keeper] = KEEPER_ETH - fee
        self.debt[self.keeper] = KEEPER_DEBT
        self.balance[self.keeper] = KEEPER_DEBT
        self.reserve += fee
        self.liquidations = 0

    # ================= Model helpers =================

    @property
    def _p(self) -> int:
        """1e18-scaled price, as `_price` returns it."""
        return self.feed_price * 10**10

    def _index(self):
        """Apply the last call's cdp events to the indexer's view."""
        idx = self.indexed
        collateral, debt = idx["collateral"], idx["debt"]

        def add(book, user, delta):
            book[str(user)] = book.get(str(user), 0) + delta

        for log in self.cdp.get_logs():
            name = type(log).__name__
            if name == "Deposit":
                add(collateral, log.user, log.amount)
            elif name == "Withdraw":
                add(collateral, log.user, -log.amount)
            elif name == "Mint":
                add(debt, log.user, log.amount)
                add(collateral, log.user, -log.fee)
                idx["reserve"] += log.fee
            elif name == "Burn":
                add(debt, log.user, -log.amount)
            elif name == "Liquidate":
                # Partial or closed out, the debt drops by what was repaid
                # plus what was written off.
                add(debt, log.user, -log.repaid - log.written_off)
                add(collateral, log.user, -log.seized)
                idx["bad_debt"] += log.written_off
            elif name == "Redeem":
                add(debt, log.user, -log.amount)
                add(collateral, log.user, -log.paid)
            elif name == "CoverBadDebt":
                idx["bad_debt"] -= log.amount
                idx["reserve"] -= log.paid

    def _ratio(self, collateral: int, debt: int) -> int:
        if debt == 0:
            return 2**256 - 1
        value = collateral * self.feed_price * 10**10 // PRECISION
        return value * PRECISION // debt

    def _underwater(self) -> list:
        return [
            a
            for a in self.actors
            if self._ratio(self.collateral[a], self.debt[a]) < MIN_COLLAT_RATIO
        ]

    def _try_mint(self, actor, amount) -> bool:
        """Mint if the model says the result stays healthy; check a revert otherwise."""
        if amount == 0:
            with boa.reverts(dev="[cdp] amount must be greater than zero (0)."):
                self.cdp.mint(amount, sender=actor)
            return False
        fee = mint_fee(amount, self.feed_price)
        healthy = fee <= self.collateral[actor] and (
            self._ratio(self.collateral[actor] - fee, self.debt[actor] + amount)
            >= MIN_COLLAT_RATIO
        )
        if healthy:
            reserve = self.cdp.reserve()
            self.cdp.mint(amount, sender=actor)
            self._index()
            # The fee is at least 0.5% of the minted value, and at most 1 wei over.
            charged = self.cdp.reserve() - reserve
            assert charged * self._p >= amount * MINT_FEE
            assert (charged - 1) * self._p < amount * MINT_FEE
            self.collateral[actor] -= fee
            self.reserve += fee
            self.debt[actor] += amount
            self.balance[actor] += amount
        else:
            with boa.reverts(dev="[cdp] undercollateralized"):
                self.cdp.mint(amount, sender=actor)
        return healthy

    # ================= Rules =================

    @rule(i=actor_st, amount=eth_amount_st)
    def deposit(self, i, amount):
        actor = self.actors[i]
        amount = min(amount, boa.env.get_balance(actor))
        if amount == 0:
            return
        self.cdp.deposit(value=amount, sender=actor)
        self._index()
        self.collateral[actor] += amount

    @rule(i=actor_st, amount=musd_amount_st)
    def mint(self, i, amount):
        self._try_mint(self.actors[i], amount)

    @rule(i=actor_st, amount=eth_amount_st)
    def open_max_position(self, i, amount):
        """Deposit and mint to the limit in one step: any price drop makes it liquidatable."""
        self.deposit(i, amount)
        self.mint_max(i)

    @rule(i=actor_st)
    def mint_max(self, i):
        actor = self.actors[i]
        amount = max_mintable(
            self.collateral[actor], self.feed_price, existing_debt=self.debt[actor]
        )
        if amount > 0:
            assert self._try_mint(actor, amount)

    @rule(i=actor_st, amount=musd_amount_st)
    def burn(self, i, amount):
        actor = self.actors[i]
        if amount > self.debt[actor]:
            with boa.reverts():
                self.cdp.burn(amount, sender=actor)
        elif amount > self.balance[actor]:
            with boa.reverts(dev="[erc20] burn amount exceeds balance"):
                self.cdp.burn(amount, sender=actor)
        else:
            self.cdp.burn(amount, sender=actor)
            self._index()
            self.debt[actor] -= amount
            self.balance[actor] -= amount

    @rule(i=actor_st)
    def repay_all(self, i):
        """Close out the whole debt when the actor holds enough mUSD."""
        actor = self.actors[i]
        debt = self.debt[actor]
        if 0 < debt <= self.balance[actor]:
            self.cdp.burn(debt, sender=actor)
            self._index()
            self.debt[actor] = 0
            self.balance[actor] -= debt

    @rule(i=actor_st, amount=eth_amount_st)
    def withdraw(self, i, amount):
        actor = self.actors[i]
        if amount > self.collateral[actor]:
            with boa.reverts():
                self.cdp.withdraw(amount, sender=actor)
        elif (
            self._ratio(self.collateral[actor] - amount, self.debt[actor])
            < MIN_COLLAT_RATIO
        ):
            with boa.reverts(dev="[cdp] undercollateralized"):
                self.cdp.withdraw(amount, sender=actor)
        else:
            self.cdp.withdraw(amount, sender=actor)
            self._index()
            self.collateral[actor] -= amount

    @rule(i=actor_st, j=actor_st, amount=musd_amount_st)
    def redeem(self, i, j, amount):
        redeemer = self.actors[i]
        self._try_redeem(redeemer, self.actors[j], min(amount, self.balance[redeemer]))

    @precondition(lambda self: any(self.debt[a] for a in self.actors))
    @rule(data=st.data(), bps=bps_st)
    def keeper_redeem(self, data, bps):
        """The keeper's large balance makes redemptions land: actors rarely
        hold enough mUSD to redeem each other."""
        user = data.draw(st.sampled_from([a for a in self.actors if self.debt[a]]))
        self._try_redeem(self.keeper, user, max(self.debt[user] * bps // 10_000, 1))

    def _try_redeem(self, redeemer, user, amount):
        debt, collateral = self.debt[user], self.collateral[user]
        if amount == 0:
            with boa.reverts(dev="[cdp] amount must be greater than zero (0)."):
                self.cdp.redeem(user, amount, 1, sender=redeemer)
        elif amount > debt:
            with boa.reverts(dev="[cdp] repay exceeds debt"):
                self.cdp.redeem(user, amount, 1, sender=redeemer)
        elif self._ratio(collateral, debt) < MIN_COLLAT_RATIO:
            with boa.reverts(dev="[cdp] position unhealthy"):
                self.cdp.redeem(user, amount, 1, sender=redeemer)
        else:
            ratio = self._ratio(collateral, debt)
            eth = amount * (PRECISION - redemption_fee(ratio)) // (self.feed_price * 10**10)
            if eth == 0:
                with boa.reverts(dev="[cdp] slippage"):
                    self.cdp.redeem(user, amount, 1, sender=redeemer)
                return
            redeemer_eth = boa.env.get_balance(redeemer)
            assert self.cdp.redeem(user, amount, 1, sender=redeemer) == eth
            self._index()
            assert boa.env.get_balance(redeemer) == redeemer_eth + eth
            # The redeemer gets at most $0.995 per mUSD, so the borrower's
            # equity never falls, and at least $0.95 (the peg floor), less
            # 1 wei of rounding.
            assert eth * self._p <= amount * (PRECISION - REDEMPTION_FEE)
            assert (eth + 1) * self._p > amount * (PRECISION - MAX_REDEMPTION_FEE)
            event("redeem: paid")
            self.debt[user] -= amount
            self.collateral[user] -= eth
            self.balance[redeemer] -= amount
            # Redeeming a healthy position never lowers its ratio.
            assert self._ratio(self.collateral[user], self.debt[user]) >= ratio

    @rule(i=actor_st, j=actor_st, amount=musd_amount_st)
    def transfer(self, i, j, amount):
        sender, to = self.actors[i], self.actors[j]
        amount = min(amount, self.balance[sender])
        self.cdp.transfer(to, amount, sender=sender)
        self.balance[sender] -= amount
        self.balance[to] += amount

    @rule(feed_price=feed_price_st)
    def set_price(self, feed_price):
        self._set_price(feed_price)

    @rule(drop_bps=st.integers(min_value=1, max_value=5_000))
    def crash_price(self, drop_bps):
        """Drop the price by up to 50%, pushing maxed-out positions underwater."""
        self._set_price(max(self.feed_price * (10_000 - drop_bps) // 10_000, 1))

    @precondition(lambda self: any(self.debt[a] for a in self.actors))
    @rule(
        data=st.data(),
        ratio_bps=st.one_of(
            st.integers(min_value=5_000, max_value=9_999),
            st.integers(min_value=10_000, max_value=10_999),
            st.integers(min_value=11_000, max_value=14_999),
        ),
    )
    def gap_down(self, data, ratio_bps):
        """Set the price so one position sits at 50%-150%, picking evenly
        between the write-off (<100%), close-out (100%-110%) and partial
        (110%-150%) liquidation branches, which random price moves rarely
        reach. Half the time a keeper liquidates it in the same block;
        otherwise the next rules may move the price on first."""
        user = data.draw(st.sampled_from([a for a in self.actors if self.debt[a]]))
        ratio = ratio_bps * PRECISION // 10_000
        feed_price = ratio * self.debt[user] // (self.collateral[user] * 10**10)
        self._set_price(max(feed_price, 1))
        if data.draw(st.booleans()):
            self._try_liquidate(self.keeper, user, MAX_UINT256)

    def _set_price(self, feed_price):
        self.oracle.set_answer(feed_price)
        self.feed_price = feed_price

    @rule(i=actor_st, j=actor_st, max_repay=max_repay_st)
    def liquidate(self, i, j, max_repay):
        self._try_liquidate(self.actors[i], self.actors[j], max_repay)

    @precondition(lambda self: self._underwater())
    @rule(data=st.data(), max_repay=max_repay_st)
    def keeper_liquidate(self, data, max_repay):
        user = data.draw(st.sampled_from(self._underwater()))
        self._try_liquidate(self.keeper, user, max_repay)

    @rule(j=actor_st)
    def keeper_liquidate_healthy(self, j):
        user = self.actors[j]
        if self._ratio(self.collateral[user], self.debt[user]) >= MIN_COLLAT_RATIO:
            with boa.reverts(dev="[cdp] position healthy"):
                self.cdp.liquidate(user, MAX_UINT256, sender=self.keeper)

    def _try_liquidate(self, liquidator, user, max_repay):
        debt, collateral = self.debt[user], self.collateral[user]
        if max_repay == 0:
            with boa.reverts(dev="[cdp] max repay amount must be greater than zero (0)."):
                self.cdp.liquidate(user, max_repay, sender=liquidator)
            return
        if self._ratio(collateral, debt) >= MIN_COLLAT_RATIO:
            with boa.reverts(dev="[cdp] position healthy"):
                self.cdp.liquidate(user, max_repay, sender=liquidator)
            return
        repaid, seized, written_off = liquidation(
            collateral, debt, self.feed_price, max_repay
        )
        if self._closes_position(collateral, debt) and max_repay < repaid:
            with boa.reverts(dev="[cdp] repay too small"):
                self.cdp.liquidate(user, max_repay, sender=liquidator)
        elif self.balance[liquidator] < repaid:
            with boa.reverts(dev="[erc20] burn amount exceeds balance"):
                self.cdp.liquidate(user, max_repay, sender=liquidator)
        else:
            self._liquidate(liquidator, user, max_repay, repaid, seized, written_off)

    def _closes_position(self, collateral: int, debt: int) -> bool:
        """True when the collateral covers less than 110% of the debt, so the
        liquidation must repay a fixed amount and take all of it."""
        value = collateral * self.feed_price * 10**10 // PRECISION * PRECISION
        return value < LIQUIDATION_PENALTY * debt

    def _liquidate(self, liquidator, user, max_repay, repaid, seized, written_off):
        debt, collateral = self.debt[user], self.collateral[user]
        liquidator_eth = boa.env.get_balance(liquidator)
        assert self.cdp.liquidate(user, max_repay, sender=liquidator) == repaid
        self._index()
        assert boa.env.get_balance(liquidator) == liquidator_eth + seized

        # The liquidator gets at least par and at most the 110% bonus on what
        # it repaid, each within 1 wei of rounding.
        assert (seized + 1) * self._p > repaid * PRECISION
        assert seized * self._p < repaid * LIQUIDATION_PENALTY + PRECISION
        # Debt is written off only when the collateral is worth less than it,
        # and then only the shortfall: the collateral's value is repaid.
        if collateral * self._p >= debt * PRECISION:
            assert written_off == 0
        else:
            assert seized == collateral
            assert repaid + written_off == debt
            assert repaid * PRECISION <= collateral * self._p
        event(
            "liquidate: write-off" if written_off
            else "liquidate: closed" if repaid == debt
            else "liquidate: partial"
        )
        if written_off > 0:
            self.debt[user] = 0
            self.bad_debt += written_off
        else:
            self.debt[user] -= repaid
        self.collateral[user] -= seized
        self.balance[liquidator] -= repaid
        self.liquidations += 1
        if written_off == 0 and repaid < max_repay:
            # Not capped by the liquidator: the position is healthy again.
            assert self.cdp.collat_ratio(user) >= MIN_COLLAT_RATIO

    @rule(
        i=actor_st,
        amount=musd_amount_st,
        bump_min_paid=st.booleans(),
    )
    def cover_bad_debt(self, i, amount, bump_min_paid):
        actor = self.actors[i]
        self._try_cover(actor, min(amount, self.bad_debt, self.balance[actor]), bump_min_paid)

    @precondition(lambda self: self.bad_debt > 0)
    @rule(bps=bps_st)
    def keeper_cover_bad_debt(self, bps):
        self._try_cover(self.keeper, max(self.bad_debt * bps // 10_000, 1), False)

    def _try_cover(self, actor, amount, bump_min_paid):
        eth = amount * (PRECISION - SWAP_FEE) // (self.feed_price * 10**10)
        if amount == 0:
            with boa.reverts(dev="[cdp] amount must be greater than zero (0)."):
                self.cdp.cover_bad_debt(amount, 1, sender=actor)
            return
        min_paid = eth + 1 if bump_min_paid else max(eth, 1)
        if eth < min_paid:
            with boa.reverts(dev="[cdp] slippage"):
                self.cdp.cover_bad_debt(amount, min_paid, sender=actor)
            return
        if eth > self.reserve:
            with boa.reverts(dev="[cdp] not enough reserve"):
                self.cdp.cover_bad_debt(amount, min_paid, sender=actor)
            return
        if amount > self.balance[actor]:
            with boa.reverts(dev="[erc20] burn amount exceeds balance"):
                self.cdp.cover_bad_debt(amount, min_paid, sender=actor)
            return
        actor_eth = boa.env.get_balance(actor)
        assert self.cdp.cover_bad_debt(amount, min_paid, sender=actor) == eth
        self._index()
        assert boa.env.get_balance(actor) == actor_eth + eth
        # The swap fee always stays in the reserve.
        assert eth * self._p <= amount * (PRECISION - SWAP_FEE)
        event("cover_bad_debt: paid")
        self.bad_debt -= amount
        self.reserve -= eth
        self.balance[actor] -= amount

    # ================= Invariants =================

    @invariant()
    def model_matches_contract(self):
        assert self.cdp.reserve() == self.reserve
        assert self.cdp.bad_debt() == self.bad_debt
        for actor in self.collateral:
            assert self.cdp.collateral(actor) == self.collateral[actor]
            assert self.cdp.debt(actor) == self.debt[actor]
            assert self.cdp.balanceOf(actor) == self.balance[actor]

    @invariant()
    def events_rebuild_state(self):
        """An indexer replaying the cdp's events agrees with its storage."""
        idx = self.indexed
        assert idx["reserve"] == self.cdp.reserve()
        assert idx["bad_debt"] == self.cdp.bad_debt()
        for actor in self.collateral:
            assert idx["collateral"].get(str(actor), 0) == self.cdp.collateral(actor)
            assert idx["debt"].get(str(actor), 0) == self.cdp.debt(actor)

    @invariant()
    def no_debt_without_collateral(self):
        """A position that still owes mUSD has collateral behind it, so
        unbacked mUSD only ever shows up as `bad_debt`."""
        for actor in self.collateral:
            if self.cdp.debt(actor) > 0:
                assert self.cdp.collateral(actor) > 0

    @invariant()
    def supply_equals_debt_plus_bad_debt(self):
        """Exact wei-for-wei conservation: every mUSD is owed by a position or
        recorded as bad debt."""
        total_debt = sum(self.cdp.debt(a) for a in self.collateral)
        assert self.cdp.totalSupply() == total_debt + self.bad_debt

    @invariant()
    def eth_held_equals_collateral_plus_reserve(self):
        assert boa.env.get_balance(self.cdp.address) == (
            sum(self.collateral.values()) + self.reserve
        )

    @invariant()
    def no_eth_created_or_destroyed(self):
        held = sum(boa.env.get_balance(a) for a in self.collateral)
        assert (
            held + boa.env.get_balance(self.cdp.address)
            == N_ACTORS * STARTING_ETH + KEEPER_ETH
        )


TestSolvency = SolvencyMachine.TestCase
# FUZZ_EXAMPLES=1000 mox test tests/fuzz for a deeper run (~10 min).
TestSolvency.settings = settings(
    max_examples=int(os.environ.get("FUZZ_EXAMPLES", 100)),
    stateful_step_count=40,
    deadline=None,
)
