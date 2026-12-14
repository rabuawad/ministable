from pathlib import Path

import boa

MOCKS_DIR = Path(__file__).parent

MOCK_AGGREGATOR = boa.load_partial(str(MOCKS_DIR / "mock_aggregator.vy"))
MOCK_RECEIVER = boa.load_partial(str(MOCKS_DIR / "mock_receiver.vy"))
CDP_HARNESS = boa.load_partial(str(MOCKS_DIR / "cdp_harness.vy"))
ERC20_HARNESS = boa.load_partial(str(MOCKS_DIR / "erc20_harness.vy"))
MOCK_REENTRANT_CALLER = boa.load_partial(str(MOCKS_DIR / "mock_reentrant_caller.vy"))
