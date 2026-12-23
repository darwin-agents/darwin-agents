"""v1 end-to-end check against a running platform on Base Sepolia.

Walks the money path a real alpha user and buyer exercise, and prints
PASS/FAIL per step:

  1. spawn a Darwin (owner responds to escalations; consent given) and
     float it from the faucet, as its owner would — it pays for the first
     report's LLM calls before the sale settles
  2. a buyer pays the Darwin for a report over x402 — with the OFFICIAL
     x402 client, so this doubles as a wire-compatibility check
  3. the sale lands in the Darwin's own ledger as revenue
  4. the ledger never drifted (no ``ledger.reconciliation_failed`` event)
  5. the owner sets a payout address and harvests to it
  6. kill sweeps what's left to the payout address

The Darwin and the buyer are funded from the CDP Base Sepolia faucet (needs
CDP_API_KEY_ID / CDP_API_KEY_SECRET / CDP_WALLET_SECRET); --buyer-key uses
any key holding Sepolia USDC instead of a fresh faucet-funded buyer.

Usage:
  uv run --all-extras --with "x402[evm]" python scripts/e2e_testnet.py \\
      --url https://api.staging.example --token "$OWNER_TOKEN" \\
      --payout-address 0xYourSepoliaAddress
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time

import httpx

RESULTS: list[tuple[str, bool, str]] = []


def step(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{' — ' + detail if detail else ''}")
    return ok


def wait(pred, *, timeout: float, every: float = 3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = pred()
        if out:
            return out
        time.sleep(every)
    return None


def _faucet(address: str, token: str) -> None:
    """Base Sepolia CDP faucet drip (needs the CDP_* credentials)."""
    async def fund():
        import os

        from cdp import CdpClient

        async with CdpClient(
            api_key_id=os.environ["CDP_API_KEY_ID"],
            api_key_secret=os.environ["CDP_API_KEY_SECRET"],
            wallet_secret=os.environ.get("CDP_WALLET_SECRET"),
        ) as cdp:
            await cdp.evm.request_faucet(address=address, network="base-sepolia", token=token)

    asyncio.run(fund())


def _onchain_usdc(address: str) -> float:
    """``address``'s Base Sepolia USDC, read from the chain (not the API)."""
    import os

    from darwin_platform.adapters.web3_chain import USDC_BASE_SEPOLIA

    rpc = os.environ.get("DARWIN_RPC_URL") or "https://sepolia.base.org"
    data = "0x70a08231" + address.lower().removeprefix("0x").rjust(64, "0")
    r = httpx.post(rpc, timeout=30, json={
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": USDC_BASE_SEPOLIA, "data": data}, "latest"],
    })
    return int(r.json()["result"], 16) / 1e6


def _buyer_key(args) -> str:
    if args.buyer_key:
        return args.buyer_key
    from eth_account import Account

    acct = Account.create()
    _faucet(acct.address, "usdc")
    print(f"buyer {acct.address} funded from the Base Sepolia USDC faucet")
    return acct.key.hex()


def buy_report(api: httpx.Client, did: str, key: str, topic: str) -> httpx.Response:
    from eth_account import Account
    from x402.client import x402Client
    from x402.mechanisms.evm.exact.register import register_exact_evm_client
    from x402.mechanisms.evm.signers import EthAccountSigner
    from x402.schemas import PaymentRequired

    first = api.post(f"/store/{did}/report", json={"topic": topic})
    if first.status_code != 402:
        raise RuntimeError(f"expected 402, got {first.status_code}: {first.text}")
    required = PaymentRequired.model_validate(
        json.loads(base64.b64decode(first.headers["PAYMENT-REQUIRED"]))
    )
    client = register_exact_evm_client(x402Client(), EthAccountSigner(Account.from_key(key)))
    payload = asyncio.run(client.create_payment_payload(required))
    header = base64.b64encode(
        json.dumps(payload.model_dump(by_alias=True, exclude_none=True)).encode()
    ).decode()
    return api.post(f"/store/{did}/report", json={"topic": topic},
                    headers={"PAYMENT-SIGNATURE": header}, timeout=600)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True)
    ap.add_argument("--token", required=True, help="owner bearer token")
    ap.add_argument("--payout-address", required=True, help="checksummed Sepolia address")
    ap.add_argument("--buyer-key", default=None, help="hex key holding Sepolia USDC")
    ap.add_argument("--opening-usdc", type=float, default=1.0)
    ap.add_argument("--fund-gas", action="store_true",
                    help="drip faucet ETH to the Darwin's account, for a platform "
                         "with no gas tank (e.g. a local in-process serve)")
    args = ap.parse_args()

    api = httpx.Client(base_url=args.url.rstrip("/"), timeout=60,
                       headers={"Authorization": f"Bearer {args.token}"})

    # A pod spawn can take minutes on a cold node (image pull).
    r = api.post("/darwins", json={
        "opening_usdc": args.opening_usdc, "escalation_auto": None,
        "terms_accepted": True, "consent_18_plus": True,
    }, timeout=300)
    if not step("spawn", r.status_code == 201, r.text[:200]):
        return 1
    did = r.json()["darwin_id"]

    def balance() -> float:
        return float(api.get(f"/darwins/{did}").json()["balance_usdc"] or 0.0)

    address = api.get(f"/darwins/{did}").json()["address"]
    for token in ("usdc", "eth") if args.fund_gas else ("usdc",):
        try:
            _faucet(address, token)
        except Exception as exc:  # e.g. the project's daily faucet limit
            print(f"faucet refused {token} for {address}: {str(exc)[:160]}")
    step("fund the Darwin from the faucet", bool(wait(lambda: balance() > 0, timeout=180)),
         address)

    offer = api.get(f"/store/{did}")
    step("storefront offer", offer.status_code == 200, offer.text[:200])

    r = buy_report(api, did, _buyer_key(args), "the economics of rooftop solar in 2026")
    step("buy a report over x402", r.status_code == 200 and bool(r.json().get("report")),
         f"HTTP {r.status_code}")

    def sale():
        rows = api.get(f"/darwins/{did}/ledger").json()
        rows = rows.get("movements", rows) if isinstance(rows, dict) else rows
        return [m for m in rows if "credit" in m and m["credit"]["from"].startswith("x402:")]
    step("sale booked as revenue", bool(wait(sale, timeout=120)))

    events = api.get(f"/darwins/{did}/events", params={"limit": 1000}).json()
    events = events.get("events", events) if isinstance(events, dict) else events
    drift = [e for e in events if "reconciliation_failed" in str(e.get("kind"))]
    step("no ledger drift", not drift, f"{len(drift)} drift events")

    r = api.put(f"/darwins/{did}/payout-address", json={"address": args.payout_address})
    step("set payout address", r.status_code == 200, r.text[:200])
    r = api.post(f"/darwins/{did}/harvest",
                 json={"amount_usdc": 0.01, "destination": args.payout_address})
    step("harvest to payout address", r.status_code == 200, r.text[:200])

    r = api.post(f"/darwins/{did}/kill", json={"reason": "e2e done"})
    killed = wait(lambda: api.get(f"/darwins/{did}").json().get("killed"), timeout=60)
    step("kill", r.status_code in (200, 202) and bool(killed))
    # Close-out settles what's owed, then sweeps the rest to the payout
    # address: the Darwin's own account ends (near) empty on-chain.
    swept = wait(lambda: _onchain_usdc(address) < 0.001, timeout=300, every=5)
    step("kill sweeps what's left to the payout address", bool(swept),
         f"{address} holds {_onchain_usdc(address):.6f} USDC")

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
