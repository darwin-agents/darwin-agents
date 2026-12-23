"""``python -m darwin_platform`` — CLI entry point.

Subcommands:

  ``serve``        Run the FastAPI supervisor (uvicorn).
  ``signing-key``  Print the supervisor's signing public key (PEM).

The ``serve`` subcommand wires the optional ``--db`` flag through to the
supervisor's persistence_path so a single command brings up a
restart-survivable platform without a separate config file. Auth is OFF
by default (the surface trusts every caller) — opt in by providing an
``--auth-tokens`` JSON file describing tokens + scopes + owned darwins.

Real-adapter flags (all optional; fakes are used when omitted):

  --rpc-url / DARWIN_RPC_URL         EVM HTTP RPC (Base Sepolia or mainnet)
  --wallet-key / DARWIN_WALLET_KEY   Hex private key for on-chain signing
  --usdc-contract                    USDC ERC-20 address (defaults: Base constants)
  --vault-url / DARWIN_VAULT_URL     HashiCorp Vault address
  --vault-token / DARWIN_VAULT_TOKEN Vault token
  --vault-mount                      KV mount point (default: secret)
  --browserbase-url                  Browserbase WS endpoint (env BROWSERBASE_URL)
  --browserbase-api-key              Browserbase API key (env BROWSERBASE_API_KEY)
  --e2b-api-key / E2B_API_KEY        E2B API key for the sandbox adapter
  --sanctions-denylist               JSON file with {denylist: [...], denied_prefixes: [...]}

Examples::

    python -m darwin_platform serve
    python -m darwin_platform serve --host 0.0.0.0 --port 8000 --db var/state.db
    python -m darwin_platform serve --auth-tokens var/tokens.json

    # Run against Base Sepolia testnet with a real Vault:
    python -m darwin_platform serve --db postgres://... \\
        --rpc-url https://sepolia.base.org \\
        --wallet-key 0xdeadbeef... \\
        --vault-url https://vault.example.com:8200 --vault-token s.abc

The tokens.json shape is a list of objects, one per token::

    [
      {"token": "alice-tok", "scopes": ["owner"], "subject": "alice@x.com",
       "owned_darwins": []},
      {"token": "ops-tok",   "scopes": ["platform_operator"], "subject": "ops"}
    ]
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def _is_mainnet(args: argparse.Namespace) -> bool:
    """Single authoritative answer to 'are we on mainnet?'.

    ``--network mainnet`` is the explicit switch; ``--cdp-mainnet`` is kept as
    a back-compat alias. Everything that needs the network (CDP wallet, USDC
    contract, omnibus, the money-safety gate) keys off THIS — never off an
    ad-hoc RPC-substring guess, so the network can't silently diverge between
    subsystems."""
    return (
        getattr(args, "network", "testnet") == "mainnet"
        or bool(getattr(args, "cdp_mainnet", False))
    )


def _is_production(args: argparse.Namespace) -> bool:
    """True when the platform is running for real — an explicit
    ``--env production`` / ``DARWIN_ENV``, or mainnet (real money implies
    production). Used to refuse in-memory dev fakes that would silently
    no-op a safety-critical backend, e.g. the FakeSandbox that reports
    success without executing code (doc 14 §sandbox)."""
    env = str(getattr(args, "env", "") or "").lower()
    return env in ("production", "prod") or _is_mainnet(args)


def _build_real_factories(args: argparse.Namespace) -> dict:
    """Build the optional real-provider factory kwargs for the Supervisor.

    Each factory is only constructed when its required CLI flag (or env
    fallback) is present; otherwise we return None so the Supervisor keeps
    its default FakeLLM / FakeWallet / etc.  All imports are deferred so a
    missing optional extra raises a clear error only when that path is
    actually used.
    """
    factories: dict = {}

    # -- wallet provider: watch, cdp, local-vault, or web3 -----------------
    # watch / CDP are complete wallets — when selected they provide
    # wallet_factory and the multi-chain web3 block below is skipped. The
    # argparse layer defaults to unset; the "web3" fallback here is for internal callers
    # (orchestrator pod, tests) that build a Namespace by hand and keep the
    # legacy shared-key behaviour. Don't change this fallback without also
    # giving the orchestrator a --wallet-provider flag to forward.
    wallet_provider = getattr(args, "wallet_provider", "web3")
    if wallet_provider == "watch":
        address = getattr(args, "wallet_address", None) or os.environ.get(
            "DARWIN_WALLET_ADDRESS"
        )
        if not address:
            print(
                "--wallet-provider watch requires --wallet-address "
                "(or DARWIN_WALLET_ADDRESS)",
                file=sys.stderr,
            )
            sys.exit(2)
        watch_network = "base-mainnet" if _is_mainnet(args) else "base-sepolia"

        def _watch_wallet_factory(darwin_id, clock, vault, *, _addr=address):
            from .adapters.wallet import RealWallet, WatchOnlyChain

            extras = _base_wallet_extras(args, darwin_id, _addr)
            return RealWallet(
                chain=WatchOnlyChain(extras["reader"]), clock=clock,
                network=watch_network, **extras,
            )

        factories["wallet_factory"] = _watch_wallet_factory
    if wallet_provider == "cdp":
        make_chain = _cdp_chain_factory(args)
        cdp_network = "base-mainnet" if _is_mainnet(args) else "base-sepolia"

        def _cdp_wallet_factory(darwin_id, clock, vault, *, _net=cdp_network):
            # vault is unused — CDP holds the key in its TEE; nothing to seal.
            from .adapters.wallet import RealWallet

            chain = make_chain(darwin_id, clock)
            return RealWallet(
                chain=chain, clock=clock, network=_net,
                # Gate the ledger credit on an on-chain confirmation when
                # moving real funds (doc 30). Testnet stays fire-and-forget.
                wait_for_confirmation=(_net == "base-mainnet"),
                **_base_wallet_extras(args, darwin_id, chain.address()),
            )

        factories["wallet_factory"] = _cdp_wallet_factory

    # -- wallet (doc 17: Web3ChainClient → RealWallet) ----------------------
    # Multi-chain mode: --chain-networks lists the chains to enable.
    # When more than one is configured, the wallet uses MultiChainRouter
    # so an outbound transfer routes to the chain that matches the
    # recipient (or falls through the preferred order on failure).
    chain_networks = (args.chain_networks or "base").split(",")
    chain_networks = [n.strip().lower() for n in chain_networks if n.strip()]
    rpc_url = args.rpc_url or os.environ.get("DARWIN_RPC_URL")
    wallet_key = args.wallet_key or os.environ.get("DARWIN_WALLET_KEY")
    solana_rpc = args.solana_rpc_url or os.environ.get("DARWIN_SOLANA_RPC_URL")
    solana_key = args.solana_wallet_key or os.environ.get(
        "DARWIN_SOLANA_WALLET_KEY"
    )
    stellar_horizon = args.stellar_horizon_url or os.environ.get(
        "DARWIN_STELLAR_HORIZON_URL"
    )
    stellar_secret = args.stellar_secret or os.environ.get(
        "DARWIN_STELLAR_SECRET"
    )
    have_base = bool(rpc_url and wallet_key) and "base" in chain_networks
    have_solana = bool(solana_rpc and solana_key) and "solana" in chain_networks
    have_stellar = bool(stellar_horizon and stellar_secret) and "stellar" in chain_networks
    enabled_count = sum([have_base, have_solana, have_stellar])
    # Single authoritative network switch (doc 30 §1): the network is decided
    # by --network / --cdp-mainnet via _is_mainnet(), never guessed from an RPC
    # URL substring (which silently missed mainnet endpoints like 1rpc.io/base
    # or base.llamarpc.com). The testnet-config-pointed-at-mainnet-RPC mismatch
    # is caught separately by _assert_production_ready() at boot.
    is_mainnet = _is_mainnet(args)
    base_network = "base-mainnet" if is_mainnet else "base-sepolia"
    if wallet_provider not in ("cdp", "local-vault", "watch") and enabled_count > 0:
        # Mainnet refusal: a single fleet-shared key is a testnet-only
        # shortcut. On mainnet the operator must opt into cdp (TEE-held key)
        # or local-vault (per-Darwin minted key sealed in the per-Darwin vault).
        if is_mainnet:
            print(
                "--wallet-provider web3 refuses --network mainnet: a single "
                "fleet-shared key signing real funds is unsafe. Use "
                "--wallet-provider cdp or local-vault for mainnet.",
                file=sys.stderr,
            )
            sys.exit(2)
        # Shared-key path: a single private key from the platform env signs
        # for every Darwin. ``darwin_id`` and ``vault`` are unused here.
        # The local-vault provider below replaces this with per-Darwin
        # keypairs minted on spawn and sealed in the per-Darwin vault.
        def _wallet_factory(
            darwin_id, clock, vault, *,
            _have_base=have_base, _rpc=rpc_url, _key=wallet_key,
            _usdc=args.usdc_contract,
            _have_solana=have_solana, _solana_rpc=solana_rpc,
            _solana_key=solana_key,
            _have_stellar=have_stellar, _horizon=stellar_horizon,
            _stellar_secret=stellar_secret,
            _preferred=tuple(chain_networks),
            _is_mainnet=is_mainnet, _base_network=base_network,
        ):
            from .adapters.wallet import RealWallet
            clients: dict = {}
            if _have_base:
                from .adapters.multichain import ChainNetwork
                from .adapters.web3_chain import (
                    USDC_BASE_MAINNET,
                    USDC_BASE_SEPOLIA,
                    Web3ChainClient,
                )
                try:
                    from eth_account import Account
                    from web3 import Web3
                except ImportError as exc:
                    raise ImportError(
                        "Base chain requires the [web3] extra: "
                        "pip install 'darwin-dna[web3]'"
                    ) from exc
                _usdc_addr = _usdc or (
                    USDC_BASE_MAINNET if _is_mainnet else USDC_BASE_SEPOLIA
                )
                clients[ChainNetwork.BASE] = Web3ChainClient(
                    web3_factory=lambda url=_rpc: Web3(Web3.HTTPProvider(url)),
                    wallet_address=Account.from_key(_key).address,
                    private_key=_key,
                    usdc_contract=_usdc_addr,
                    chain_id=8453 if _is_mainnet else 84532,
                )
            if _have_solana:
                from .adapters.multichain import ChainNetwork
                from .adapters.solana_sdk import build_solana_chain_client
                cluster = "mainnet" if "mainnet" in (
                    _solana_rpc or ""
                ).lower() else "devnet"
                clients[ChainNetwork.SOLANA] = build_solana_chain_client(
                    rpc_url=_solana_rpc,
                    private_key_hex=_solana_key,
                    cluster=cluster,
                )
            if _have_stellar:
                from .adapters.multichain import ChainNetwork
                from .adapters.stellar_sdk import build_stellar_chain_client
                network = "public" if (
                    "horizon.stellar.org" in (_horizon or "").lower()
                ) else "testnet"
                clients[ChainNetwork.STELLAR] = build_stellar_chain_client(
                    horizon_url=_horizon,
                    secret=_stellar_secret,
                    network=network,
                )
            if len(clients) > 1:
                from .adapters.multichain import (
                    ChainNetwork,
                    MultiChainRouter,
                )
                preferred = [
                    ChainNetwork(n) for n in _preferred
                    if n in ("base", "solana", "stellar")
                    and ChainNetwork(n) in clients
                ]
                chain = MultiChainRouter(
                    clients=clients, preferred=preferred,
                )
            else:
                chain = next(iter(clients.values()))
            # The chain-derived feed tracks Base USDC; multi-chain wallets
            # keep the legacy local feed (Solana/Stellar are not v1 rails).
            extras = (
                _base_wallet_extras(args, darwin_id, chain.address())
                if len(clients) == 1 and _have_base else {}
            )
            return RealWallet(
                chain=chain, clock=clock,
                network=_base_network,
                wait_for_confirmation=_is_mainnet,
                **extras,
            )
        factories["wallet_factory"] = _wallet_factory

    # -- wallet (local-vault: per-Darwin minted keypair sealed in vault) ----
    # The factory mints once and reads after — no platform-level secret is
    # required, only the chain's RPC URL. Each Darwin gets an isolated
    # address; reproduction transfers settle to the child's address.
    if wallet_provider == "local-vault":
        local_chains = [
            n for n in chain_networks if n in ("base", "solana", "stellar")
        ]
        if not local_chains:
            print(
                "--wallet-provider local-vault requires --chain-networks "
                "with at least one of base/solana/stellar",
                file=sys.stderr,
            )
            sys.exit(2)
        rpc_map = {"base": rpc_url, "solana": solana_rpc, "stellar": stellar_horizon}
        missing = [c for c in local_chains if not rpc_map.get(c)]
        if missing:
            print(
                f"--wallet-provider local-vault: missing RPC URL for "
                f"{', '.join(missing)}. Set the matching --rpc-url / "
                f"--solana-rpc-url / --stellar-horizon-url (or env var).",
                file=sys.stderr,
            )
            sys.exit(2)

        def _local_vault_wallet_factory(
            darwin_id, clock, vault, *,
            _chains=tuple(local_chains),
            _base_rpc=rpc_url, _usdc=args.usdc_contract,
            _solana_rpc=solana_rpc,
            _stellar_horizon=stellar_horizon,
            _is_mainnet=is_mainnet, _base_network=base_network,
        ):
            from .adapters.wallet import RealWallet
            from .adapters.wallet_keypair import (
                EvmKeypairMinter,
                SolanaKeypairMinter,
                StellarKeypairMinter,
                ensure_keypair,
            )

            minters = {
                "base": EvmKeypairMinter(),
                "solana": SolanaKeypairMinter(),
                "stellar": StellarKeypairMinter(),
            }

            clients: dict = {}
            for chain_name in _chains:
                kp = ensure_keypair(
                    vault, chain=chain_name, minter=minters[chain_name],
                )
                if chain_name == "base":
                    from eth_account import Account
                    from web3 import Web3

                    from .adapters.multichain import ChainNetwork
                    from .adapters.web3_chain import (
                        USDC_BASE_MAINNET,
                        USDC_BASE_SEPOLIA,
                        Web3ChainClient,
                    )
                    _usdc_addr = _usdc or (
                        USDC_BASE_MAINNET if _is_mainnet else USDC_BASE_SEPOLIA
                    )
                    clients[ChainNetwork.BASE] = Web3ChainClient(
                        web3_factory=lambda url=_base_rpc: Web3(
                            Web3.HTTPProvider(url)
                        ),
                        wallet_address=Account.from_key(kp.secret).address,
                        private_key=kp.secret,
                        usdc_contract=_usdc_addr,
                        chain_id=8453 if _is_mainnet else 84532,
                    )
                elif chain_name == "solana":
                    from .adapters.multichain import ChainNetwork
                    from .adapters.solana_sdk import build_solana_chain_client
                    cluster = "mainnet" if "mainnet" in (
                        _solana_rpc or ""
                    ).lower() else "devnet"
                    clients[ChainNetwork.SOLANA] = build_solana_chain_client(
                        rpc_url=_solana_rpc,
                        private_key_hex=kp.secret,
                        cluster=cluster,
                    )
                elif chain_name == "stellar":
                    from .adapters.multichain import ChainNetwork
                    from .adapters.stellar_sdk import build_stellar_chain_client
                    network = "public" if (
                        "horizon.stellar.org" in (_stellar_horizon or "").lower()
                    ) else "testnet"
                    clients[ChainNetwork.STELLAR] = build_stellar_chain_client(
                        horizon_url=_stellar_horizon,
                        secret=kp.secret,
                        network=network,
                    )

            if len(clients) > 1:
                from .adapters.multichain import ChainNetwork, MultiChainRouter
                preferred = [
                    ChainNetwork(n) for n in _chains
                    if ChainNetwork(n) in clients
                ]
                chain_client = MultiChainRouter(
                    clients=clients, preferred=preferred,
                )
            else:
                chain_client = next(iter(clients.values()))
            extras = (
                _base_wallet_extras(args, darwin_id, chain_client.address())
                if _chains == ("base",) else {}
            )
            return RealWallet(
                chain=chain_client, clock=clock,
                network=_base_network,
                wait_for_confirmation=_is_mainnet,
                **extras,
            )

        factories["wallet_factory"] = _local_vault_wallet_factory

    # -- vault (doc 16: HvacVaultClient → RealVaultBackend) -----------------
    vault_url = args.vault_url or os.environ.get("DARWIN_VAULT_URL")
    vault_token = args.vault_token or os.environ.get("DARWIN_VAULT_TOKEN")
    vault_auth = getattr(args, "vault_auth", None) or "token"
    vault_role_id = getattr(args, "vault_role_id", None) or os.environ.get(
        "DARWIN_VAULT_ROLE_ID"
    )
    vault_secret_id = getattr(args, "vault_secret_id", None) or os.environ.get(
        "DARWIN_VAULT_SECRET_ID"
    )
    vault_k8s_role = getattr(args, "vault_k8s_role", None) or os.environ.get(
        "DARWIN_VAULT_K8S_ROLE"
    )
    vault_k8s_jwt_path = (
        getattr(args, "vault_k8s_jwt_path", None)
        or "/var/run/secrets/kubernetes.io/serviceaccount/token"
    )
    # Ergonomics: if the operator only supplied AppRole / k8s creds (no
    # explicit --vault-auth), pick the matching method automatically.
    if vault_auth == "token":
        if vault_role_id and vault_secret_id:
            vault_auth = "approle"
        elif vault_k8s_role:
            vault_auth = "kubernetes"
    vault_has_auth = (
        (vault_auth == "token" and bool(vault_token))
        or (vault_auth == "approle" and bool(vault_role_id and vault_secret_id))
        or (vault_auth == "kubernetes" and bool(vault_k8s_role))
    )
    if vault_url and vault_has_auth:
        mount = args.vault_mount or "secret"

        def _vault_factory(
            *, _url=vault_url, _tok=vault_token, _mnt=mount, _auth=vault_auth,
            _rid=vault_role_id, _sid=vault_secret_id, _krole=vault_k8s_role,
            _kjwt=vault_k8s_jwt_path,
        ):
            from .adapters.hvac_vault import HvacVaultClient
            from .adapters.vault_backend import RealVaultBackend
            try:
                import hvac  # noqa: F401
            except ImportError as exc:
                raise ImportError(
                    "Real vault requires the [hvac] extra: "
                    "pip install 'darwin-dna[hvac]'"
                ) from exc
            client = HvacVaultClient(
                url=_url, token=_tok, mount_point=_mnt, auth_method=_auth,
                role_id=_rid, secret_id=_sid, k8s_role=_krole,
                k8s_jwt_path=_kjwt,
            )
            return RealVaultBackend(client=client)
        factories["vault_factory"] = _vault_factory

    # -- browser (docs 15, 31) ---------------------------------------------
    # Two providers: browserbase (OSS browser_use lib + Browserbase runtime)
    # or browser-use-cloud (V3 Agent API). Picked via --browser-provider.
    browser_provider = getattr(args, "browser_provider", "browserbase")
    if browser_provider == "browser-use-cloud":
        bu_key = (
            getattr(args, "browser_use_api_key", None)
            or os.environ.get("BROWSER_USE_API_KEY")
        )
        if not bu_key:
            print(
                "--browser-provider browser-use-cloud requires "
                "--browser-use-api-key or BROWSER_USE_API_KEY",
                file=sys.stderr,
            )
            sys.exit(2)
        bu_model = getattr(args, "browser_use_model", None)
        bu_max_cost = float(getattr(args, "browser_use_max_cost_usdc", 0.10))

        def _browser_factory(
            wallet, *, _key=bu_key, _model=bu_model, _cap=bu_max_cost,
        ):
            from .adapters.browser_use_cloud import BrowserUseCloudClient
            try:
                import browser_use_sdk  # noqa: F401
            except ImportError as exc:
                raise ImportError(
                    "--browser-provider browser-use-cloud requires the "
                    "[browser-use-cloud] extra: "
                    "pip install 'darwin-dna[browser-use-cloud]'"
                ) from exc
            return BrowserUseCloudClient(
                wallet=wallet,
                api_key=_key,
                model=_model,
                max_cost_usdc=_cap,
            )
        factories["browser_factory"] = _browser_factory
    else:
        bb_url = args.browserbase_url or os.environ.get("BROWSERBASE_URL")
        bb_key = args.browserbase_api_key or os.environ.get("BROWSERBASE_API_KEY")
        bb_live = getattr(args, "browserbase_live_view_url", None) or (
            os.environ.get("BROWSERBASE_LIVE_VIEW_URL")
        )
        bb_model = getattr(args, "browser_use_model", None) or "gpt-4o-mini"
        # browser-use reasons with its own LLM. Reuse the platform LiteLLM proxy
        # when configured (so browser reasoning is metered + tiered like every
        # other call); otherwise fall back to the OpenAI default env.
        _llm_base = getattr(args, "litellm_url", None) or os.environ.get(
            "DARWIN_LITELLM_URL"
        )
        _llm_key = (
            getattr(args, "litellm_master_key", None)
            or os.environ.get("DARWIN_LITELLM_MASTER_KEY")
            or os.environ.get("OPENAI_API_KEY")
        )
        if bb_url or bb_key:
            def _browser_factory(
                wallet, *, _url=bb_url, _key=bb_key, _live=bb_live,
                _model=bb_model, _llm_base=_llm_base, _llm_key=_llm_key,
            ):
                from .adapters.browser import (
                    BrowserUseClient,
                    BrowserbaseAgentRunner,
                    browserbase_connect_url,
                )
                try:
                    # Real SDK shapes: Agent(task, llm, browser_session=...),
                    # async run(); connection is a BrowserSession(cdp_url=...).
                    from browser_use import Agent, BrowserSession, ChatOpenAI
                except ImportError as exc:
                    raise ImportError(
                        "Real browser requires the [browser] extra: "
                        "pip install 'darwin-dna[browser]'"
                    ) from exc
                connect = browserbase_connect_url(api_key=_key, url=_url)
                llm = ChatOpenAI(
                    model=_model,
                    **({"base_url": _llm_base.rstrip("/")} if _llm_base else {}),
                    **({"api_key": _llm_key} if _llm_key else {}),
                )

                def _runner(use_vision=False):
                    return BrowserbaseAgentRunner(
                        connect_url=connect, llm=llm, agent_cls=Agent,
                        browser_session_cls=BrowserSession,
                        use_vision=use_vision, live_view_url=_live,
                    )

                return BrowserUseClient(
                    wallet=wallet,
                    browser_factory=lambda: _runner(use_vision=False),
                    # Vision-mode fallback on the SAME backend (doc 15) — the
                    # cached substrate uses this on a DOM navigation_failed.
                    vision_factory=lambda: _runner(use_vision=True),
                )
            factories["browser_factory"] = _browser_factory

    # -- sandbox (doc 14: E2BSandbox) ---------------------------------------
    e2b_key = args.e2b_api_key or os.environ.get("E2B_API_KEY")
    if e2b_key:
        def _sandbox_factory(wallet, *, _key=e2b_key):
            from .adapters.sandbox import E2BSandbox
            try:
                # Code execution lives in e2b-code-interpreter; the base `e2b`
                # package's Sandbox has no run_code (BUG: silent ok=False).
                import e2b_code_interpreter  # noqa: F401
            except ImportError as exc:
                raise ImportError(
                    "Real sandbox requires the [e2b] extra: "
                    "pip install 'darwin-dna[e2b]'"
                ) from exc
            def _session_factory(*, key=_key):
                from e2b_code_interpreter import Sandbox
                return Sandbox(api_key=key)
            return E2BSandbox(wallet=wallet, sandbox_factory=_session_factory)
        factories["sandbox_factory"] = _sandbox_factory
    elif _is_production(args):
        # doc 14 §sandbox: the in-memory FakeSandbox returns ok=True/stdout=''
        # for ANY code without executing it — that silently defeats
        # mutation-eval integrity and neuron isolation. Refuse to boot the dev
        # backend in production rather than fail open.
        print(
            "refusing to boot in production without --e2b-api-key: the "
            "in-memory FakeSandbox reports success without executing code, "
            "silently defeating mutation-eval integrity and neuron isolation "
            "(doc 14). Set --e2b-api-key / E2B_API_KEY, or run --env dev.",
            file=sys.stderr,
        )
        sys.exit(2)

    # -- x402 (doc 17: X402PaymentClient wrapping httpx) --------------------
    # Wire an x402 client whenever we have a real wallet — the client just
    # needs an HTTP client (httpx) and the wallet for payment settlement.
    # httpx is already on the [platform] extra allowlist.
    if "wallet_factory" in factories:
        def _x402_factory(wallet):
            from .adapters.x402 import X402PaymentClient, build_treasury_gate
            try:
                import httpx
            except ImportError as exc:
                raise ImportError(
                    "x402 client requires httpx: "
                    "pip install 'darwin-dna[platform]'"
                ) from exc
            # One money door (doc 05): gate x402 settlement through the full
            # treasury policy, not just the client-side cap.
            return X402PaymentClient(
                http=httpx.Client(), wallet=wallet,
                treasury_gate=build_treasury_gate(wallet),
            )
        factories["x402_factory"] = _x402_factory

    # -- LLM gateway (doc 13: LiteLLMTransport → real proxy) ---------------
    # Point the genome's LLM transport at a running LiteLLM proxy. The
    # bundled infra/docker/litellm.config.yaml exposes tier-* model names on an
    # OpenAI-compatible surface, so `openai/tier-*` + api_base routes
    # every call through the proxy. Without --litellm-url the supervisor
    # keeps the deterministic FakeLLM.
    litellm_url = getattr(args, "litellm_url", None) or os.environ.get(
        "DARWIN_LITELLM_URL"
    )
    if litellm_url:
        master_key = (
            getattr(args, "litellm_master_key", None)
            or os.environ.get("DARWIN_LITELLM_MASTER_KEY")
            or "dev_only_master_key"
        )

        def _llm_factory(
            wallet, clock, *, darwin_id=None, virtual_key=None,
            _url=litellm_url, _key=master_key,
        ):
            import functools

            from .adapters.litellm_transport import LiteLLMTransport, TierMapping
            try:
                import litellm  # noqa: F401
            except ImportError as exc:
                raise ImportError(
                    "LiteLLM transport requires the [llm] extra: "
                    "pip install 'darwin-dna[llm]'"
                ) from exc
            # Authenticate as the Darwin's own virtual key when the supervisor
            # minted one (doc 13); otherwise fall back to the shared master
            # key (dev / sim). The proxy attributes spend to whichever key
            # signs the call, so a per-Darwin key is what gives per-Darwin
            # budgets + a spend table to reconcile against.
            api_key = virtual_key or _key
            # Bind the proxy onto the NATIVE-ASYNC client. The transport
            # drives this on an isolated worker-loop and never the
            # supervisor's running loop — the synchronous litellm.completion
            # re-enters the running loop (nest_asyncio) and on uvloop freezes
            # the drive loop after one heartbeat (BUG-drive-loop-tick1-freeze).
            acompletion = functools.partial(
                litellm.acompletion, api_base=_url.rstrip("/"), api_key=api_key,
            )
            # image_gen maps onto the fast tier — the bundled proxy config
            # has no image model; the genome's image path is rare and
            # degrades gracefully on a tier mismatch.
            tier_mappings = {
                "fast": TierMapping(models=("openai/tier-fast",)),
                "reasoning": TierMapping(models=("openai/tier-reasoning",)),
                "coding": TierMapping(models=("openai/tier-coding",)),
                "embedding": TierMapping(models=("openai/tier-embedding",)),
                "image_gen": TierMapping(models=("openai/tier-fast",)),
            }
            return LiteLLMTransport(
                wallet=wallet,
                tier_mappings=tier_mappings,
                litellm_acompletion=acompletion,
                litellm_completion_cost=litellm.completion_cost,
                darwin_id=darwin_id,
            )

        factories["llm_transport_factory"] = _llm_factory

    # LanceDB-backed episodic memory (doc 03, 11). Per-Darwin vector
    # substrate; the genome keeps its deterministic default unless this
    # factory is installed. Each Darwin gets its own LanceDB table at
    # <base>/<darwin_id> so lifetimes stay isolated on disk; embeddings
    # are produced via litellm.embedding (routed through the proxy when
    # --litellm-url is set, direct otherwise), with the per-Darwin virtual
    # key for proxy attribution and a wallet debit under `llm:embedding` so
    # embedding spend is metered + reconciled like completions (not silently
    # incurred at the proxy). The wallet is a real gate: a budget-less Darwin's
    # embedding fails closed and the memory write degrades.
    episodic_choice = getattr(args, "episodic_memory", "deterministic")
    lancedb_path = getattr(args, "lancedb_path", None) or os.environ.get(
        "DARWIN_LANCEDB_PATH"
    )
    if episodic_choice == "lancedb" and lancedb_path:
        litellm_base = getattr(args, "litellm_url", None) or os.environ.get(
            "DARWIN_LITELLM_URL"
        )
        # The proxy only serves its tier aliases (litellm.config.yaml).
        embed_model = getattr(args, "lancedb_embedding_model", None) or (
            "openai/tier-embedding" if litellm_base else "openai/text-embedding-3-small"
        )
        litellm_key = (
            getattr(args, "litellm_master_key", None)
            or os.environ.get("DARWIN_LITELLM_MASTER_KEY")
        )
        try:
            import litellm  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "LanceDB episodic memory needs litellm for embeddings: "
                "pip install 'darwin-dna[llm,lancedb]'"
            ) from exc

        embed_markup = float(
            getattr(args, "litellm_markup_rate", None)
            if getattr(args, "litellm_markup_rate", None) is not None
            else 0.10
        )

        def _make_embed(
            wallet=None,
            virtual_key=None,
            *,
            _model=embed_model,
            _url=litellm_base,
            _key=litellm_key,
            _markup=embed_markup,
        ):
            # Per-Darwin embedder. Routes through the proxy with the Darwin's
            # virtual key (so the proxy attributes + budget-enforces the spend)
            # and meters the cost onto the Darwin's wallet under the
            # `llm:embedding` memo — closing the gap where embedding spend was
            # incurred but never billed or reconciled.
            #
            # The wallet is a real GATE, not advisory: a refused debit (out of
            # funds / day cap) RAISES, failing the embedding so a budget-less
            # Darwin cannot keep buying embeddings. In production the proxy
            # enforces the same budget on the virtual key — a broke key gets a
            # 429 before any cost is incurred, which also raises here. Either
            # way the caller (the LanceDB episodic memory) catches the failure
            # and degrades the memory write gracefully, so enforcing the budget
            # never crashes the heartbeat; the solvency gate then reaps the
            # bankrupt Darwin on its normal cadence.
            api_key = virtual_key or _key

            def _embed(text: str) -> list[float]:
                import litellm as _litellm
                kwargs: dict[str, Any] = {"model": _model, "input": text}
                if _url:
                    kwargs["api_base"] = _url.rstrip("/")
                if api_key:
                    kwargs["api_key"] = api_key
                resp = _litellm.embedding(**kwargs)
                if wallet is not None:
                    from .adapters.litellm_transport import _extract_cost

                    cost = _extract_cost(resp, _litellm.completion_cost)
                    if cost > 0.0:
                        # No try/except: a refused debit must propagate so the
                        # embedding fails closed (budget enforcement).
                        wallet.debit(cost * (1.0 + _markup), "llm:embedding")
                return list(resp["data"][0]["embedding"])

            return _embed

        def _lancedb_factory(
            darwin_id: str, *, wallet=None, virtual_key=None,
            _base=lancedb_path,
        ):
            from .adapters.lancedb_memory import LanceDbEpisodicMemory
            db_path = os.path.join(_base, darwin_id)
            os.makedirs(db_path, exist_ok=True)
            return LanceDbEpisodicMemory(
                embed=_make_embed(wallet, virtual_key), db_path=db_path,
            )

        factories["episodic_memory_factory"] = _lancedb_factory

    return factories


def _build_platform_services(args: argparse.Namespace) -> dict[str, Any]:
    """Construct the Phase 1/2 supervisor-level services from CLI flags.

    Returns a dict of :class:`Supervisor` kwargs. Everything is optional:
    an unset flag leaves the corresponding kwarg out so the supervisor
    keeps its default (in-process Ed25519 signer, no drift detector,
    etc.). All heavy imports are deferred."""
    kwargs: dict[str, Any] = {}

    # -- maintenance cadence (doc 22) ------------------------------------
    kwargs["maintenance_interval_seconds"] = float(args.maintenance_interval)

    # -- egress kill-switch (docs 08/09/24) ------------------------------
    # Wire the supervisor to the platform egress proxy so kill + quarantine
    # cut a Darwin's outbound traffic at the choke-point in parallel with the
    # in-process kill flag.
    egress_url = getattr(args, "egress_proxy_url", None) or os.environ.get(
        "DARWIN_EGRESS_PROXY_URL"
    )
    if egress_url:
        from .infra.egress_proxy import HttpEgressRevoker

        kwargs["egress_revoker"] = HttpEgressRevoker(base_url=egress_url)

    # -- HSM-backed DNA signing (doc 21) --------------------------------
    transit_key = getattr(args, "signing_vault_transit_key", None)
    if transit_key:
        vault_url = args.vault_url or os.environ.get("DARWIN_VAULT_URL")
        vault_token = args.vault_token or os.environ.get("DARWIN_VAULT_TOKEN")
        k8s_role = getattr(args, "vault_k8s_role", None) or os.environ.get(
            "DARWIN_VAULT_K8S_ROLE"
        )
        if not (vault_url and (vault_token or k8s_role)):
            print(
                "--signing-vault-transit-key requires --vault-url + "
                "--vault-token or --vault-k8s-role",
                file=sys.stderr,
            )
            sys.exit(2)
        from .adapters.hvac_vault import HvacVaultClient
        from .security.signing_service import build_signer

        # The supervisor's ServiceAccount logs in (production); a static
        # token is the dev path. Leased tokens re-login on expiry.
        vault = HvacVaultClient(
            url=vault_url, token=vault_token,
            auth_method="token" if vault_token else "kubernetes",
            k8s_role=k8s_role,
            k8s_jwt_path=getattr(args, "vault_k8s_jwt_path", None)
            or "/var/run/secrets/kubernetes.io/serviceaccount/token",
        )
        kwargs["signer"] = build_signer(
            hvac_client=vault._client, transit_key_name=transit_key,
            reauth=None if vault_token else vault._authenticate,
        )

    # -- drift detection (doc 22) ----------------------------------------
    if getattr(args, "enable_drift_detection", False):
        from .observability.drift_detector import DriftDetector

        kwargs["drift_detector"] = DriftDetector()

    # -- resource-consumption anomaly detection (doc 22) -----------------
    if getattr(args, "enable_resource_anomaly_detection", False):
        from .observability.resource_anomaly import ResourceAnomalyDetector

        kwargs["resource_anomaly_detector"] = ResourceAnomalyDetector()

    # -- Merkle anchoring (doc 22) ---------------------------------------
    if getattr(args, "enable_merkle_anchor", False):
        from .observability.merkle_anchor import (
            MerkleAnchorPublisher,
            StubAnchorBackend,
        )

        # Dev/local uses the in-memory anchor backend; a production
        # deployment swaps in ChainAnchorBackend against a funded
        # platform anchor wallet.
        kwargs["merkle_anchor_publisher"] = MerkleAnchorPublisher(
            backend=StubAnchorBackend(),
        )

    # -- omnibus wallet (doc 22) -----------------------------------------
    if getattr(args, "enable_omnibus", False):
        rpc_url = args.rpc_url or os.environ.get("DARWIN_RPC_URL")
        wallet_key = args.wallet_key or os.environ.get("DARWIN_WALLET_KEY")
        if not (rpc_url and wallet_key):
            print(
                "--enable-omnibus requires a real chain "
                "(--rpc-url + --wallet-key)",
                file=sys.stderr,
            )
            sys.exit(2)
        from eth_account import Account
        from web3 import Web3

        from .adapters.web3_chain import Web3ChainClient
        from .payments.omnibus_wallet import OmnibusWallet

        # Match the USDC contract + chain id to the network (--network /
        # --cdp-mainnet). The omnibus address is derived from its signing key.
        is_mainnet = _is_mainnet(args)
        usdc_contract = args.usdc_contract or (
            "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913" if is_mainnet
            else "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
        )
        chain_id = 8453 if is_mainnet else 84532
        omnibus_address = Account.from_key(wallet_key).address
        kwargs["omnibus_wallet"] = OmnibusWallet(
            Web3ChainClient(
                web3_factory=lambda url=rpc_url: Web3(Web3.HTTPProvider(url)),
                wallet_address=omnibus_address,
                private_key=wallet_key,
                usdc_contract=usdc_contract,
                chain_id=chain_id,
            ),
        )

    # -- KYC (doc 22) ----------------------------------------------------
    kyc_provider = getattr(args, "kyc_provider", "none")
    if kyc_provider == "stub":
        from .security.kyc import KYCService, StubKYCProvider

        kwargs["kyc_service"] = KYCService(provider=StubKYCProvider())
    elif kyc_provider == "persona":
        api_key = getattr(args, "kyc_persona_api_key", None) or os.environ.get(
            "DARWIN_KYC_PERSONA_API_KEY"
        )
        template_id = getattr(
            args, "kyc_persona_template_id", None
        ) or os.environ.get("DARWIN_KYC_PERSONA_TEMPLATE_ID")
        if not (api_key and template_id):
            print(
                "--kyc-provider persona requires --kyc-persona-api-key + "
                "--kyc-persona-template-id",
                file=sys.stderr,
            )
            sys.exit(2)
        from .security.kyc import KYCService, PersonaKYCProvider

        kwargs["kyc_service"] = KYCService(
            provider=PersonaKYCProvider(
                api_key=api_key, template_id=template_id,
                webhook_secret=(
                    getattr(args, "kyc_persona_webhook_secret", None)
                    or os.environ.get("DARWIN_KYC_PERSONA_WEBHOOK_SECRET")
                    or ""
                ),
            ),
        )
    elif kyc_provider == "onfido":
        api_token = getattr(
            args, "kyc_onfido_api_token", None
        ) or os.environ.get("ONFIDO_API_TOKEN")
        workflow_id = getattr(
            args, "kyc_onfido_workflow_id", None
        ) or os.environ.get("ONFIDO_WORKFLOW_ID")
        if not (api_token and workflow_id):
            print(
                "--kyc-provider onfido requires --kyc-onfido-api-token + "
                "--kyc-onfido-workflow-id (or the ONFIDO_API_TOKEN / "
                "ONFIDO_WORKFLOW_ID env vars)",
                file=sys.stderr,
            )
            sys.exit(2)
        from .security.kyc import KYCService, OnfidoKYCProvider

        kwargs["kyc_service"] = KYCService(
            provider=OnfidoKYCProvider(
                api_token=api_token,
                workflow_id=workflow_id,
                region=getattr(args, "kyc_onfido_region", None) or "eu",
                webhook_token=(
                    getattr(args, "kyc_onfido_webhook_token", None)
                    or os.environ.get("ONFIDO_WEBHOOK_TOKEN")
                    or ""
                ),
            ),
        )

    # -- fiat ramp (doc 17) ----------------------------------------------
    fiat_provider = getattr(args, "fiat_provider", "none")
    if fiat_provider == "stub":
        from .adapters.fiat import StubFiatRamp

        kwargs["fiat_ramp"] = StubFiatRamp()
    elif fiat_provider == "stripe":
        api_key = getattr(args, "stripe_api_key", None) or os.environ.get(
            "STRIPE_API_KEY"
        )
        if not api_key:
            print(
                "--fiat-provider stripe requires --stripe-api-key "
                "(or the STRIPE_API_KEY env var)",
                file=sys.stderr,
            )
            sys.exit(2)
        try:
            import stripe
        except ImportError as exc:
            raise ImportError(
                "Stripe fiat ramp requires the [stripe] extra: "
                "pip install 'darwin-dna[stripe]'"
            ) from exc
        stripe.api_key = api_key
        from .adapters.fiat import StripeFiatRamp

        kwargs["fiat_ramp"] = StripeFiatRamp(stripe_client=stripe)
    elif fiat_provider == "moonpay":
        api_key = getattr(args, "moonpay_api_key", None) or os.environ.get(
            "MOONPAY_API_KEY"
        )
        if not api_key:
            print(
                "--fiat-provider moonpay requires --moonpay-api-key "
                "(or the MOONPAY_API_KEY env var)",
                file=sys.stderr,
            )
            sys.exit(2)
        try:
            import httpx
        except ImportError as exc:
            raise ImportError(
                "MoonPay fiat ramp requires httpx: "
                "pip install 'darwin-dna[platform]'"
            ) from exc
        from .adapters.fiat import MoonPayFiatRamp

        secret_key = getattr(args, "moonpay_secret_key", None) or os.environ.get(
            "MOONPAY_SECRET_KEY"
        )
        webhook_key = getattr(
            args, "moonpay_webhook_key", None
        ) or os.environ.get("MOONPAY_WEBHOOK_KEY")
        omnibus_addr = getattr(
            args, "moonpay_omnibus_address", None
        ) or os.environ.get("MOONPAY_OMNIBUS_ADDRESS")
        kwargs["fiat_ramp"] = MoonPayFiatRamp(
            http_client=httpx.Client(timeout=10.0),
            api_key=api_key,
            secret_key=secret_key,
            webhook_key=webhook_key,
            omnibus_wallet_address=omnibus_addr,
        )

    # -- SMS 2FA inbox (doc 15) ------------------------------------------
    twilio_sid = getattr(args, "twilio_account_sid", None) or os.environ.get(
        "TWILIO_ACCOUNT_SID"
    )
    twilio_token = getattr(args, "twilio_auth_token", None) or os.environ.get(
        "TWILIO_AUTH_TOKEN"
    )
    if twilio_sid and twilio_token:
        from .adapters.twilio_sms import TwilioSmsClient

        kwargs["sms_client"] = TwilioSmsClient(
            account_sid=twilio_sid,
            auth_token=twilio_token,
            phone_number=(
                getattr(args, "twilio_phone_number", None)
                or os.environ.get("TWILIO_PHONE_NUMBER")
            ),
        )

    # -- LiteLLM per-Darwin virtual keys (doc 13) ------------------------
    # When enabled, mint one virtual key per Darwin via the proxy's admin API
    # instead of sharing the master key (docs-vs-impl audit's CRITICAL
    # shared-master-key finding). The master key becomes the admin credential
    # only; each Darwin authenticates as its own key, which the proxy meters
    # into a per-key spend table the reconciler cross-checks against the
    # ledger.
    _vk_enabled = getattr(args, "litellm_virtual_keys", False) or (
        os.environ.get("DARWIN_LITELLM_VIRTUAL_KEYS", "").lower()
        in ("1", "true", "yes")
    )
    if _vk_enabled:
        vk_url = (
            getattr(args, "litellm_url", None)
            or os.environ.get("DARWIN_LITELLM_URL")
        )
        vk_master = (
            getattr(args, "litellm_master_key", None)
            or os.environ.get("DARWIN_LITELLM_MASTER_KEY")
        )
        if not vk_url:
            print(
                "--litellm-virtual-keys requires --litellm-url (the proxy "
                "whose /key/generate admin API mints per-Darwin keys).",
                file=sys.stderr,
            )
            sys.exit(2)
        if not vk_master:
            print(
                "--litellm-virtual-keys requires a master key "
                "(--litellm-master-key / DARWIN_LITELLM_MASTER_KEY) to "
                "authenticate against the proxy's admin API.",
                file=sys.stderr,
            )
            sys.exit(2)
        from .adapters.litellm_admin import (
            LiteLLMAdminClient,
            LiteLLMSpendReconciler,
        )

        minter = LiteLLMAdminClient(base_url=vk_url, master_key=vk_master)
        kwargs["llm_key_minter"] = minter
        # Markup must match LiteLLMTransport's (default 0.10) so the
        # reconciler grosses proxy cost up correctly before differencing.
        kwargs["llm_spend_reconciler"] = LiteLLMSpendReconciler(
            admin_client=minter,
            markup_rate=0.10,
            tolerance_usdc=float(
                getattr(args, "litellm_spend_tolerance_usdc", 0.05)
            ),
        )
        budget = getattr(args, "litellm_virtual_key_budget_usdc", None)
        if budget is not None:
            kwargs["llm_virtual_key_options"] = {"max_budget": float(budget)}

    # -- live price feed (doc 05 §Treasury) ------------------------------
    # Marks non-USDC holdings to live prices each heartbeat; without it the
    # genome falls back to cost basis (safe, not live).
    price_feed_url = getattr(args, "price_feed_url", None) or os.environ.get(
        "DARWIN_PRICE_FEED_URL"
    )
    if price_feed_url:
        from .adapters.price_oracle import build_price_oracle

        kwargs["price_oracle"] = build_price_oracle(
            url=price_feed_url,
            ttl_seconds=float(getattr(args, "price_feed_ttl_seconds", 60.0) or 60.0),
        )

    return kwargs


def _build_sanctions(args: argparse.Namespace):
    """Construct the SanctionsScreener from CLI flags.

    Priority order: --sanctions-provider {chainalysis,trm} requires
    --sanctions-api-key; otherwise --sanctions-denylist falls back to
    LocalDenylistScreener; otherwise None (no screening)."""
    provider = getattr(args, "sanctions_provider", None) or "local"
    api_key = getattr(args, "sanctions_api_key", None) or os.environ.get(
        "DARWIN_SANCTIONS_API_KEY"
    )
    if provider == "chainalysis":
        if not api_key:
            print(
                "--sanctions-provider chainalysis requires --sanctions-api-key",
                file=sys.stderr,
            )
            sys.exit(2)
        from .payments.sanctions import CachedScreener, ChainalysisScreener
        return CachedScreener(ChainalysisScreener(api_key=api_key))
    if provider == "trm":
        if not api_key:
            print(
                "--sanctions-provider trm requires --sanctions-api-key",
                file=sys.stderr,
            )
            sys.exit(2)
        from .payments.sanctions import CachedScreener, TRMScreener
        return CachedScreener(TRMScreener(api_key=api_key))
    # provider == "local" (default)
    denylist_path = getattr(args, "sanctions_denylist", None)
    # Auto-ingest raw sanctions-list dumps (OFAC SDN / EU / UK) on startup so
    # the offline screener screens against real addresses, not an empty set.
    list_files = list(getattr(args, "sanctions_list_file", None) or [])
    extra: set[str] = set()
    prefixes: tuple[str, ...] = ()
    if denylist_path:
        try:
            data = json.loads(Path(denylist_path).expanduser().read_text())
        except Exception as exc:  # pragma: no cover
            print(
                f"failed to read sanctions denylist {denylist_path}: {exc}",
                file=sys.stderr,
            )
            sys.exit(2)
        extra = set(data.get("denylist", []))
        prefixes = tuple(data.get("denied_prefixes", []))
    if not denylist_path and not list_files:
        return None
    from .payments.sanctions import build_local_screener

    texts: list[str] = []
    for path in list_files:
        try:
            texts.append(Path(path).expanduser().read_text())
        except Exception as exc:  # pragma: no cover
            print(
                f"failed to read sanctions list {path}: {exc}", file=sys.stderr,
            )
            sys.exit(2)
    return build_local_screener(texts, denied_prefixes=prefixes, extra=extra)


def _build_notification_sink(args: argparse.Namespace):
    """Build a notification sink from CLI flags. Multiple flags fan
    out — Slack + webhook + email are all sent if all three are set."""
    slack_url = getattr(args, "slack_webhook_url", None) or os.environ.get(
        "DARWIN_SLACK_WEBHOOK_URL"
    )
    webhook_url = getattr(args, "escalation_webhook_url", None) or os.environ.get(
        "DARWIN_ESCALATION_WEBHOOK_URL"
    )
    sinks: list = []
    if slack_url:
        from .observability.sinks import SlackWebhookNotificationSink
        sinks.append(SlackWebhookNotificationSink(webhook_url=slack_url))
    if webhook_url:
        from .observability.sinks import GenericWebhookNotificationSink
        sinks.append(GenericWebhookNotificationSink(url=webhook_url))
    webpush_sink = _build_webpush_sink(args)
    if webpush_sink is not None:
        sinks.append(webpush_sink)
    if not sinks:
        return None
    if len(sinks) == 1:
        return sinks[0]
    from .observability.sinks import FanOutNotificationSink
    return FanOutNotificationSink(sinks)


def _build_webpush_sink(args: argparse.Namespace):
    """Construct a :class:`WebPushNotificationSink` when the operator has
    opted in via ``--push-provider webpush`` and supplied a VAPID keypair.
    Returns ``None`` otherwise. Refuses to start with half-configured
    VAPID material — a silent no-op would be worse than crashing."""
    if getattr(args, "push_provider", "none") != "webpush":
        return None
    private = getattr(args, "vapid_private_key", None) or os.environ.get(
        "DARWIN_VAPID_PRIVATE_KEY"
    )
    subject = getattr(args, "vapid_subject", None) or os.environ.get(
        "DARWIN_VAPID_SUBJECT"
    )
    if not private or not subject:
        print(
            "--push-provider webpush requires --vapid-private-key and "
            "--vapid-subject (or DARWIN_VAPID_PRIVATE_KEY + "
            "DARWIN_VAPID_SUBJECT). Refusing to start.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # Allow `--vapid-private-key /path/to/key.pem` as a shorthand for
    # reading the PEM from disk so secrets don't have to ride the command
    # line. The discriminator is "starts with -" (PEM header) or not.
    if not private.startswith("-----"):
        try:
            private = Path(private).expanduser().read_text()
        except Exception as exc:
            print(f"failed to read VAPID private key: {exc}", file=sys.stderr)
            raise SystemExit(2)
    from .escalations.notification_webpush import (
        PyWebPushTransport,
        WebPushNotificationSink,
    )
    return WebPushNotificationSink(
        vapid_private_key=private,
        vapid_subject=subject,
        transport=PyWebPushTransport(),
    )


def _resolve_vapid_public_key(args: argparse.Namespace) -> str | None:
    """The public half of the VAPID keypair, surfaced to the PWA via
    GET /me/push-vapid-public-key. Returned even when no sink is built,
    since the dashboard may want to display "push not configured" with
    a hint.

    When no explicit public key is supplied, it is derived from the
    private key (the browser needs the base64url-encoded uncompressed
    P-256 point, which deployment tooling rarely has at hand even when
    it can mint the PEM)."""
    if getattr(args, "push_provider", "none") != "webpush":
        return None
    explicit = (
        getattr(args, "vapid_public_key", None)
        or os.environ.get("DARWIN_VAPID_PUBLIC_KEY")
    )
    if explicit:
        return explicit
    private = getattr(args, "vapid_private_key", None) or os.environ.get(
        "DARWIN_VAPID_PRIVATE_KEY"
    )
    if not private:
        return None
    if not private.startswith("-----"):
        try:
            private = Path(private).expanduser().read_text()
        except Exception:
            return None
    try:
        import base64

        from cryptography.hazmat.primitives import serialization

        key = serialization.load_pem_private_key(
            private.encode("utf-8"), password=None,
        )
        point = key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        return base64.urlsafe_b64encode(point).rstrip(b"=").decode("ascii")
    except Exception:
        return None


def _build_alert_sink(args: argparse.Namespace):
    """Build an alert sink. Same fan-out semantics as notifications."""
    webhook_url = getattr(args, "alert_webhook_url", None) or os.environ.get(
        "DARWIN_ALERT_WEBHOOK_URL"
    )
    pd_routing = getattr(args, "pagerduty_routing_key", None) or os.environ.get(
        "DARWIN_PAGERDUTY_ROUTING_KEY"
    )
    sinks: list = []
    if webhook_url:
        from .observability.sinks import GenericWebhookAlertSink
        sinks.append(GenericWebhookAlertSink(url=webhook_url))
    if pd_routing:
        from .observability.sinks import PagerDutyAlertSink
        sinks.append(PagerDutyAlertSink(routing_key=pd_routing))
    if not sinks:
        return None
    if len(sinks) == 1:
        return sinks[0]
    from .observability.sinks import FanOutAlertSink
    return FanOutAlertSink(sinks)


def _build_namespace_provisioner(args: argparse.Namespace, k8s_driver):
    """Construct the per-Darwin :class:`NamespaceProvisioner` (doc 22) when
    ``--tenant-namespaces`` is set; otherwise ``None``.

    Wires the three real backends:

    * **Vault** — :func:`build_vault_namespace_backend` from the ``--vault-*``
      flags (one path-scoped policy + AppRole per Darwin).
    * **Organism DB** — :func:`build_organism_db_backend` from
      ``--organism-db-admin-url`` (a private Postgres database + owner role +
      read-only dashboard role per Darwin).
    * **K8s** — :class:`DriverK8sNamespaceBackend` wrapping the driver's API in
      k8s mode (the driver owns namespace *creation*; the provisioner only
      derives the name + owns the tolerant teardown sweep). In in-process mode
      there is no real K8s namespace, so the in-memory stub records a symbolic
      name to keep the :class:`TenantNamespace` bundle complete.

    Exits with status 2 (matching the other real-backend flags) when a required
    credential is missing, so a misconfigured production boot fails loudly
    rather than silently skipping tenant isolation."""
    if not getattr(args, "tenant_namespaces", False):
        return None
    vault_url = args.vault_url or os.environ.get("DARWIN_VAULT_URL")
    vault_token = args.vault_token or os.environ.get("DARWIN_VAULT_TOKEN")
    if not (vault_url and vault_token):
        print(
            "--tenant-namespaces requires --vault-url + --vault-token "
            "(the per-Darwin Vault policy/AppRole is provisioned there).",
            file=sys.stderr,
        )
        sys.exit(2)
    admin_dsn = getattr(args, "organism_db_admin_url", None) or os.environ.get(
        "DARWIN_ORGANISM_DB_ADMIN_URL"
    )
    if not admin_dsn:
        print(
            "--tenant-namespaces requires --organism-db-admin-url "
            "(or DARWIN_ORGANISM_DB_ADMIN_URL): the admin DSN for the shared "
            "organism Postgres cluster.",
            file=sys.stderr,
        )
        sys.exit(2)
    from .adapters.organism_db import build_organism_db_backend
    from .adapters.vault_namespace import build_vault_namespace_backend
    from .tenancy.namespace_provisioner import (
        NamespaceProvisioner,
        StubK8sBackend,
    )

    vault_backend = build_vault_namespace_backend(
        url=vault_url, token=vault_token,
        mount_point=getattr(args, "vault_mount", None) or "secret",
    )
    organism_backend = build_organism_db_backend(
        admin_dsn=admin_dsn,
        child_host=getattr(args, "organism_db_child_host", None),
        child_port=getattr(args, "organism_db_child_port", None),
        child_sslmode=getattr(args, "organism_db_sslmode", None),
        create_readonly_role=not getattr(args, "organism_db_no_readonly", False),
    )
    if k8s_driver is not None:
        from .k8s.namespace_backend import DriverK8sNamespaceBackend

        k8s_backend: Any = DriverK8sNamespaceBackend(
            api=k8s_driver.api,
            namespace_prefix=k8s_driver.namespace_prefix,
        )
    else:
        k8s_backend = StubK8sBackend(
            prefix=getattr(args, "k8s_namespace_prefix", None) or "darwin-"
        )
    return NamespaceProvisioner(
        k8s=k8s_backend, vault=vault_backend, organism_db=organism_backend,
    )


def _platform_money_rails(args: argparse.Namespace) -> dict[str, Any]:
    """Resolve the platform-mediated money rails (fiat / sanctions / KYC /
    omnibus) from CLI flags so the K8s driver can forward them onto each
    Darwin pod (``DARWIN_PLATFORM_MONEY_RAILS``). The pod runs these rails in
    the supervisor, not in-pod, so its own vantage reports ``none`` — this lets
    the pod's planner see the FULL picture the operator endpoint shows.

    Derived from ``args`` ALONE (not the constructed service objects): this runs
    inside :func:`_build_k8s_driver`, which executes BEFORE
    :func:`_build_platform_services` builds the fiat/KYC handles. The predicates
    here therefore mirror those builders' ``provider`` + required-key checks
    exactly, and the returned dicts match the shapes
    :mod:`darwin_platform.payments.money_capabilities` ``detect_*`` produce."""
    # -- fiat (mirrors _build_platform_services' fiat block) -------------
    fiat_provider = getattr(args, "fiat_provider", "none") or "none"
    if fiat_provider == "stripe":
        fiat_live = bool(
            getattr(args, "stripe_api_key", None)
            or os.environ.get("STRIPE_API_KEY")
        )
    elif fiat_provider == "moonpay":
        fiat_live = bool(
            getattr(args, "moonpay_api_key", None)
            or os.environ.get("MOONPAY_API_KEY")
        )
    else:
        fiat_live = False
    fiat = {"provider": fiat_provider, "live": fiat_live}

    # -- sanctions (mirrors _build_sanctions) ---------------------------
    s_provider = getattr(args, "sanctions_provider", None) or "local"
    s_api_key = getattr(args, "sanctions_api_key", None) or os.environ.get(
        "DARWIN_SANCTIONS_API_KEY"
    )
    if s_provider == "chainalysis" and s_api_key:
        sanctions = {"provider": "chainalysis", "live": True}
    elif s_provider == "trm" and s_api_key:
        sanctions = {"provider": "trm", "live": True}
    elif getattr(args, "sanctions_denylist", None) or getattr(
        args, "sanctions_list_file", None
    ):
        sanctions = {"provider": "local", "live": False}
    else:
        sanctions = {"provider": "none", "live": False}

    # -- KYC (mirrors _build_platform_services' KYC block) --------------
    kyc_provider = getattr(args, "kyc_provider", "none") or "none"
    if kyc_provider == "persona":
        kyc_live = bool(
            (
                getattr(args, "kyc_persona_api_key", None)
                or os.environ.get("DARWIN_KYC_PERSONA_API_KEY")
            )
            and (
                getattr(args, "kyc_persona_template_id", None)
                or os.environ.get("DARWIN_KYC_PERSONA_TEMPLATE_ID")
            )
        )
        kyc = {"provider": "persona", "live": kyc_live}
    elif kyc_provider == "onfido":
        kyc_live = bool(
            (
                getattr(args, "kyc_onfido_api_token", None)
                or os.environ.get("ONFIDO_API_TOKEN")
            )
            and (
                getattr(args, "kyc_onfido_workflow_id", None)
                or os.environ.get("ONFIDO_WORKFLOW_ID")
            )
        )
        kyc = {"provider": "onfido", "live": kyc_live}
    elif kyc_provider == "stub":
        kyc = {"provider": "stub", "live": False}
    else:
        kyc = {"provider": "none", "live": False}

    return {
        "fiat": fiat,
        "sanctions": sanctions,
        "kyc": kyc,
        "omnibus": {"enabled": bool(getattr(args, "enable_omnibus", False))},
    }


def _build_k8s_driver(args: argparse.Namespace):
    """Build a :class:`darwin_platform.k8s.K8sDarwinDriver` when
    ``--driver=k8s`` is set; otherwise ``None`` (the supervisor uses
    its in-process drive loop)."""
    if getattr(args, "driver", "in-process") != "k8s":
        return None
    from .k8s.driver import make_default_k8s_driver
    from .k8s.manifests import DarwinPodConfig

    orchestrator_image = getattr(args, "k8s_orchestrator_image", None) or (
        "ghcr.io/quantium-rock/darwin-agent/darwin-platform:latest"
    )
    postgres_ns = getattr(args, "k8s_postgres_namespace", None) or ""
    postgres_label = getattr(args, "k8s_postgres_pod_label", None) or "="
    pg_key, _, pg_val = postgres_label.partition("=")
    # Where the supervisor pod itself runs. The NetworkPolicy on every
    # per-Darwin namespace uses this to allow inbound from "the supervisor
    # pod" only. Defaults to "default" for backwards compat; production
    # exports POD_NAMESPACE via the downward API.
    supervisor_namespace = (
        getattr(args, "k8s_supervisor_namespace", None)
        or os.environ.get("POD_NAMESPACE")
        or "default"
    )
    # LiteLLM's in-cluster namespace + port, from its service URL
    # (http://<svc>.<ns>.svc.cluster.local:<port>), for the egress pinhole.
    llm = urlparse(_pod_substrate(args).get("litellm_url") or "")
    llm_host = (llm.hostname or "").split(".")
    llm_namespace = llm_host[1] if len(llm_host) > 2 and llm_host[2] == "svc" else ""
    egress_proxy = getattr(args, "egress_proxy_url", None) or os.environ.get(
        "DARWIN_EGRESS_PROXY_URL"
    )
    pod_config = DarwinPodConfig(
        orchestrator_image=orchestrator_image,
        supervisor_namespace=supervisor_namespace,
        heartbeat_seconds=float(getattr(args, "heartbeat_seconds", None) or 5.0),
        llm_namespace=llm_namespace,
        llm_port=llm.port or 4000,
        # Forward the platform-mediated rails (fiat / sanctions / KYC /
        # omnibus) so each pod's planner reasons over the FULL money picture
        # the operator endpoint shows — not just the pod-local wallet + x402
        # rails. The orchestrator reads this from DARWIN_PLATFORM_MONEY_RAILS.
        platform_money_rails=json.dumps(_platform_money_rails(args)),
        runtime_class_name=getattr(args, "k8s_runtime_class", None) or "kata",
        data_storage_size=getattr(args, "k8s_data_storage_size", None) or "1Gi",
        data_storage_class=getattr(args, "k8s_data_storage_class", None) or None,
        # Soma PVC sizing (docs 03/21/05). Empty string → ephemeral emptyDir
        # (no provisioner). Use getattr(default=...) not `or` so an explicit
        # "" reaches the manifest builder unchanged.
        soma_storage_size=getattr(args, "k8s_soma_storage_size", "1Gi"),
        soma_storage_class=getattr(args, "k8s_soma_storage_class", None) or None,
        orchestrator_memory_limit=(
            getattr(args, "k8s_orchestrator_memory", None) or "2Gi"
        ),
        # Route pod egress through the proxy only when one is configured;
        # otherwise pods get direct public HTTPS (see build_network_policy).
        platform_data_namespace=(
            (getattr(args, "k8s_egress_proxy_namespace", None) or "platform-data")
            if egress_proxy else ""
        ),
        postgres_namespace=postgres_ns,
        postgres_pod_label_key=pg_key,
        postgres_pod_label_value=pg_val,
        postgres_port=int(getattr(args, "k8s_postgres_port", 5432) or 5432),
    )
    database_url_secret = getattr(args, "k8s_database_url_secret", None) or ""
    secret_ref: tuple[str, str] | None = None
    if database_url_secret:
        sname, _, skey = database_url_secret.partition(":")
        secret_ref = (sname, skey or "DATABASE_URL")
    return make_default_k8s_driver(
        pod_config=pod_config,
        namespace_prefix=getattr(args, "k8s_namespace_prefix", None) or "darwin-",
        database_url_secret_ref=secret_ref,
    )


def _cdp_chain_factory(args: argparse.Namespace):
    """``(darwin_id, clock) -> CdpChainClient``: each Darwin's own CDP account
    (TEE-held key), get-or-created by name so a resume re-binds to the same
    on-chain account. Exits 2 without CDP API credentials."""
    cdp_id = getattr(args, "cdp_api_key_id", None) or os.environ.get("CDP_API_KEY_ID")
    cdp_secret = getattr(args, "cdp_api_key_secret", None) or os.environ.get(
        "CDP_API_KEY_SECRET"
    )
    cdp_wallet_secret = getattr(args, "cdp_wallet_secret", None) or os.environ.get(
        "CDP_WALLET_SECRET"
    )
    if not (cdp_id and cdp_secret):
        print(
            "--wallet-provider cdp requires --cdp-api-key-id + "
            "--cdp-api-key-secret (or the CDP_API_KEY_ID / "
            "CDP_API_KEY_SECRET env vars)",
            file=sys.stderr,
        )
        sys.exit(2)
    network = "base-mainnet" if _is_mainnet(args) else "base-sepolia"
    per_tx = getattr(args, "cdp_per_tx_usdc", None)
    per_day = getattr(args, "cdp_per_day_usdc", None)

    def make(darwin_id: str, clock):
        from .adapters.coinbase_cdp import CdpSpendPolicy, build_cdp_chain_client

        # Independent wallet-level spend cap (doc 24) — defense-in-depth
        # below the in-process treasury policy so a platform bug can't
        # drain the real CDP account.
        policy = None
        if per_tx is not None or per_day is not None:
            policy = CdpSpendPolicy(
                per_tx_usdc=per_tx, per_day_usdc=per_day, clock=clock,
            )
        return build_cdp_chain_client(
            api_key_id=cdp_id, api_key_secret=cdp_secret,
            wallet_secret=cdp_wallet_secret, network=network,
            spend_policy=policy, account_name=f"darwin-{darwin_id}",
        )

    return make


# Supervisor settings each pod's own ``serve`` parse needs to build its
# substrate: (dest, env fallback). Deliberately
# absent: CDP / signing keys (pods never sign; the supervisor executes every
# transfer) and the shared Vault token (a pod only reaches Vault as its own
# AppRole, see _pod_substrate).
_POD_SUBSTRATE = (
    ("network", None),
    ("env", "DARWIN_ENV"),
    ("rpc_url", "DARWIN_RPC_URL"),
    ("usdc_contract", None),
    ("platform_fee_address", "DARWIN_PLATFORM_FEE_ADDRESS"),
    ("litellm_url", "DARWIN_LITELLM_URL"),
    ("litellm_markup_rate", None),
    ("browser_provider", None),
    ("browserbase_url", "BROWSERBASE_URL"),
    ("browserbase_api_key", "BROWSERBASE_API_KEY"),
    ("browserbase_live_view_url", "BROWSERBASE_LIVE_VIEW_URL"),
    ("browser_use_api_key", "BROWSER_USE_API_KEY"),
    ("browser_use_model", None),
    ("browser_use_max_cost_usdc", None),
    ("e2b_api_key", "E2B_API_KEY"),
    ("store_price_usdc", "DARWIN_STORE_PRICE_USDC"),
    ("pod_reproduction", None),
)


def _pod_substrate(args: argparse.Namespace) -> dict[str, Any]:
    """The settings forwarded to every pod (sealed in its control Secret)."""
    sub: dict[str, Any] = {}
    for dest, env in _POD_SUBSTRATE:
        val = getattr(args, dest, None)
        if val is None and env:
            val = os.environ.get(env)
        if val is not None:
            sub[dest] = val
    # Without per-Darwin virtual keys the pod needs the shared LiteLLM key
    # (dev only; with them, the pod's own key arrives via its Secret).
    virtual_keys = getattr(args, "litellm_virtual_keys", False) or (
        os.environ.get("DARWIN_LITELLM_VIRTUAL_KEYS", "").lower() in ("1", "true", "yes")
    )
    if not virtual_keys:
        key = (
            getattr(args, "litellm_master_key", None)
            or os.environ.get("DARWIN_LITELLM_MASTER_KEY")
        )
        if key:
            sub["litellm_master_key"] = key
    # Vault only as the pod's own AppRole (tenant namespaces seal it into the
    # Secret); never the shared fleet token.
    if getattr(args, "tenant_namespaces", False):
        url = (
            getattr(args, "vault_url", None) or os.environ.get("DARWIN_VAULT_URL")
        )
        if url:
            sub["vault_url"] = url
    return sub


def _build_store(args: argparse.Namespace) -> dict[str, Any]:
    """The x402 storefront: a price (every Darwin sells a report for it) and
    a facilitator — x402.org on testnet, Coinbase's (CDP-key auth) on
    mainnet. ``{}`` when no price is set."""
    price = getattr(args, "store_price_usdc", None) or os.environ.get(
        "DARWIN_STORE_PRICE_USDC"
    )
    if not price:
        return {}
    from .adapters.x402_facilitator import Facilitator

    url = getattr(args, "x402_facilitator_url", None) or os.environ.get(
        "DARWIN_X402_FACILITATOR_URL"
    )
    auth = None
    if _is_mainnet(args) and not url:
        from cdp.x402 import create_cdp_auth_headers

        key_id = getattr(args, "cdp_api_key_id", None) or os.environ.get("CDP_API_KEY_ID")
        secret = getattr(args, "cdp_api_key_secret", None) or os.environ.get(
            "CDP_API_KEY_SECRET"
        )
        if not (key_id and secret):
            print("the mainnet x402 facilitator needs CDP API keys", file=sys.stderr)
            sys.exit(2)
        url = "https://api.cdp.coinbase.com/platform/v2/x402"
        auth = create_cdp_auth_headers(key_id, secret)
    return {
        "store_price_usdc": float(price),
        "x402_facilitator": Facilitator(url or "https://x402.org/facilitator", auth_headers=auth),
    }


def _base_wallet_extras(
    args: argparse.Namespace, darwin_id: str, address: str,
) -> dict[str, Any]:
    """RealWallet kwargs for a Base-USDC wallet: a same-block reader (so
    inbound revenue / deposits are booked instead of reading as drift), the
    platform fee address metering settles to, and the per-Darwin durable
    feed + accrual log."""
    from web3 import Web3

    from .adapters.web3_chain import USDC_BASE_MAINNET, USDC_BASE_SEPOLIA, UsdcReader

    mainnet = _is_mainnet(args)
    # ponytail: public Base RPCs are rate-limited; set --rpc-url for real load.
    rpc = (
        getattr(args, "rpc_url", None) or os.environ.get("DARWIN_RPC_URL")
        or ("https://mainnet.base.org" if mainnet else "https://sepolia.base.org")
    )
    usdc = getattr(args, "usdc_contract", None) or (
        USDC_BASE_MAINNET if mainnet else USDC_BASE_SEPOLIA
    )
    state_dir = getattr(args, "wallet_state_dir", None) or os.environ.get(
        "DARWIN_WALLET_STATE_DIR"
    )
    if state_dir:
        Path(state_dir).mkdir(parents=True, exist_ok=True)
    return {
        "reader": UsdcReader(
            Web3(Web3.HTTPProvider(rpc)),
            usdc_contract=Web3.to_checksum_address(usdc),
            address=Web3.to_checksum_address(address),
        ),
        "fee_address": getattr(args, "platform_fee_address", None)
        or os.environ.get("DARWIN_PLATFORM_FEE_ADDRESS"),
        "state_path": (
            Path(state_dir) / f"{darwin_id}.wallet.jsonl" if state_dir else None
        ),
    }


def _production_problems(args: argparse.Namespace) -> list[str]:
    """Everything a production (or mainnet) boot still lacks; ``[]`` means
    ready. One list, so an operator fixes the whole config in one pass."""
    def val(dest: str, env: str | None = None):
        return getattr(args, dest, None) or (os.environ.get(env) if env else None)

    def on(dest: str, env: str) -> bool:
        return bool(getattr(args, dest, False)) or (
            os.environ.get(env, "").lower() in ("1", "true", "yes")
        )

    problems: list[str] = []
    if _is_mainnet(args) and getattr(args, "env", "dev") not in ("production", "prod"):
        problems.append("--network mainnet requires --env production")
    if not (val("clerk_issuer", "CLERK_ISSUER") or val("clerk_jwks_url", "CLERK_JWKS_URL")):
        problems.append(
            "auth: set --clerk-issuer / --clerk-jwks-url (with no auth every "
            "caller is a platform operator)"
        )
    if getattr(args, "auth_tokens", None):
        problems.append("auth: --auth-tokens (static bearer tokens) is dev-only; use Clerk")
    origins = list(getattr(args, "cors_origins", None) or [])
    if not origins or "*" in origins:
        problems.append("--cors-origin must name the dashboard origin(s), never '*'")
    if getattr(args, "kyc_provider", "none") not in ("persona", "onfido"):
        problems.append("--kyc-provider persona|onfido required")
    if getattr(args, "sanctions_provider", "local") not in ("chainalysis", "trm") or not val(
        "sanctions_api_key", "DARWIN_SANCTIONS_API_KEY"
    ):
        problems.append(
            "live sanctions screening required: --sanctions-provider "
            "chainalysis|trm + --sanctions-api-key (an offline list can't catch "
            "a freshly-listed address)"
        )
    if not val("litellm_url", "DARWIN_LITELLM_URL"):
        problems.append("--litellm-url required")
    if not on("litellm_virtual_keys", "DARWIN_LITELLM_VIRTUAL_KEYS"):
        problems.append("--litellm-virtual-keys required (per-Darwin spend isolation)")
    if not val("signing_vault_transit_key"):
        problems.append(
            "--signing-vault-transit-key required (a per-process key cannot "
            "verify a Darwin's DNA after a restart)"
        )
    if not str(getattr(args, "db", None) or "").startswith(("postgres://", "postgresql://")):
        problems.append("--db must be a postgres:// DSN")
    if not getattr(args, "leader_election", False):
        problems.append("--leader-election required")
    if getattr(args, "driver", "in-process") != "k8s":
        problems.append("--driver k8s required (per-Darwin isolation)")
    if getattr(args, "wallet_provider", None) != "cdp":
        problems.append("--wallet-provider cdp required")
    fee = val("platform_fee_address", "DARWIN_PLATFORM_FEE_ADDRESS")
    if not fee or not _is_checksum_address(fee):
        problems.append("--platform-fee-address must be a checksummed 0x address")
    if not val("gas_tank_key", "DARWIN_GAS_TANK_KEY"):
        problems.append("--gas-tank-key required (each Darwin's account pays gas)")
    if not val("e2b_api_key", "E2B_API_KEY"):
        problems.append("--e2b-api-key required (no in-process sandbox in production)")
    if getattr(args, "fiat_provider", "none") not in ("none", "moonpay"):
        problems.append("--fiat-provider must be none or moonpay (the platform never holds fiat)")
    if getattr(args, "allow_manual_credit", False):
        problems.append("--allow-manual-credit mints unbacked user credit")
    if getattr(args, "enable_omnibus", False):
        problems.append("--enable-omnibus is not a v1 money rail")
    if getattr(args, "push_provider", "none") != "webpush":
        problems.append("--push-provider webpush required (owners must hear about escalations)")
    if _is_mainnet(args) and _payout_cooldown_hours(args) < 24:
        problems.append(
            "--payout-cooldown-hours below 24 lets a hijacked session redirect "
            "funds the same day (testnet staging only)"
        )
    return problems


def _payout_cooldown_hours(args: argparse.Namespace) -> float:
    val = getattr(args, "payout_cooldown_hours", None)
    if val is None:
        val = os.environ.get("DARWIN_PAYOUT_COOLDOWN_HOURS") or 24.0
    return float(val)


def _is_checksum_address(addr: str) -> bool:
    try:
        from eth_utils import is_checksum_address
    except ImportError:  # pragma: no cover - [web3] extra absent
        return False
    return is_checksum_address(addr)


def _assert_production_ready(args: argparse.Namespace) -> None:
    """Refuse a production (or mainnet) boot that is missing anything real
    money and real users need — auth, KYC, sanctions, isolation, durable
    state — printing every gap at once. Also refuses a testnet boot pointed
    at a mainnet RPC (almost certainly a mistake)."""
    rpc = (
        getattr(args, "rpc_url", None)
        or os.environ.get("DARWIN_RPC_URL")
        or ""
    )
    if not _is_mainnet(args) and "mainnet" in rpc.lower():
        print(
            f"refusing to boot: --network testnet but DARWIN_RPC_URL={rpc} "
            "looks like mainnet. Pass --network mainnet (with live compliance "
            "config) or point at a testnet RPC.",
            file=sys.stderr,
        )
        sys.exit(2)
    if not _is_production(args):
        return
    problems = _production_problems(args)
    if problems:
        print("refusing to boot in production:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        sys.exit(2)


def _load_auth_tokens(store: Any, rows: list[dict]) -> None:
    """``--auth-tokens`` is the whole token list. A token dropped from the
    file stops working (its persisted copy kept it alive), and a kept token
    keeps the Darwins it spawned (re-issuing it wiped those grants)."""
    keep = {row["token"] for row in rows}
    for token in getattr(store, "tokens", list)():
        if token not in keep:
            store.revoke(token)
    for row in rows:
        prev = store.lookup(row["token"])
        store.issue(
            row["token"],
            scopes=set(row.get("scopes", [])),
            owned_darwins=set(row.get("owned_darwins", []) or [])
            | (prev.owned_darwins if prev else set()),
            subject=row.get("subject"),
        )


def _restart_on_promotion() -> None:
    """A follower that wins the lock mid-life (failover, rolling deploy) holds
    stores it loaded at boot, stale since the old leader kept writing. Exit
    gracefully (releasing the lock) so the orchestrator restarts us; the
    fresh process boots as leader and takes the fleet over."""
    print("promoted to leader: restarting to take over with fresh state",
          file=sys.stderr)
    os.kill(os.getpid(), signal.SIGTERM)


def _serve(args: argparse.Namespace) -> int:
    """Run the FastAPI app via uvicorn. Optional persistence + auth wiring."""
    try:
        import uvicorn  # type: ignore[import-not-found]
    except ImportError:
        print(
            "uvicorn is required to serve. Install with:\n"
            "  pip install 'darwin-dna[platform]' uvicorn",
            file=sys.stderr,
        )
        return 2

    from .api import build_app
    from .runtime.leadership import PostgresAdvisoryLockElection
    from .runtime.supervisor import Supervisor
    from .security.auth import InMemoryTokenStore

    # Production / mainnet readiness gate (refuses demo-grade config).
    _assert_production_ready(args)

    # -- OpenTelemetry trace export (doc 08) -----------------------------
    # Wire a real OTLP exporter so the spans the supervisor emits leave
    # the process. Best-effort: a missing exporter package warns rather
    # than aborting serve (tracing falls back to NoOp).
    otlp_endpoint = args.otlp_endpoint or os.environ.get(
        "OTEL_EXPORTER_OTLP_ENDPOINT"
    )
    if otlp_endpoint:
        from .observability.tracing import configure_otlp_tracing

        try:
            if configure_otlp_tracing(otlp_endpoint):
                print(f"tracing: exporting spans to {otlp_endpoint}")
        except ImportError as exc:
            print(f"tracing: OTLP export unavailable ({exc})", file=sys.stderr)

    leader_election = None
    if args.leader_election:
        if not (args.db and args.db.startswith(("postgres://", "postgresql://"))):
            print(
                "--leader-election requires --db to be a postgres:// DSN",
                file=sys.stderr,
            )
            return 2
        kwargs = {"dsn": args.db}
        if args.leader_lock_key:
            kwargs["lock_key"] = int(args.leader_lock_key)
        leader_election = PostgresAdvisoryLockElection(**kwargs)

    sanctions = _build_sanctions(args)
    notification_sink = _build_notification_sink(args)
    alert_sink = _build_alert_sink(args)

    k8s_driver = _build_k8s_driver(args)
    supervisor_kwargs: dict[str, Any] = {}
    if k8s_driver is None:
        real_factories = _build_real_factories(args)
    else:
        # Pods build their own substrate from the forwarded settings; the
        # supervisor builds none in-process. It keeps only a per-Darwin
        # signer: pods get a watch-only wallet and never hold signing keys.
        real_factories = {}
        supervisor_kwargs["pod_substrate"] = _pod_substrate(args)
        if getattr(args, "wallet_provider", None) == "cdp":
            supervisor_kwargs["pod_signer_factory"] = _cdp_chain_factory(args)
            gas_key = getattr(args, "gas_tank_key", None) or os.environ.get(
                "DARWIN_GAS_TANK_KEY"
            )
            if gas_key:
                from web3 import Web3

                from .adapters.web3_chain import GasTank

                mainnet = _is_mainnet(args)
                rpc = (
                    getattr(args, "rpc_url", None) or os.environ.get("DARWIN_RPC_URL")
                    or ("https://mainnet.base.org" if mainnet else "https://sepolia.base.org")
                )
                supervisor_kwargs["gas_tank"] = GasTank(
                    Web3(Web3.HTTPProvider(rpc)), private_key=gas_key,
                    chain_id=8453 if mainnet else 84532,
                )

    if args.heartbeat_seconds is not None:
        supervisor_kwargs["heartbeat_seconds"] = float(args.heartbeat_seconds)
    # Provider/network descriptors for the money-capabilities manifest. The
    # wallet-factory closures bake these in but don't expose them, so carry
    # the resolved choice strings explicitly (see Supervisor.money_capabilities).
    supervisor_kwargs["wallet_provider"] = (
        getattr(args, "wallet_provider", None) or "none"
    )
    supervisor_kwargs["network"] = (
        "base-mainnet" if _is_mainnet(args) else "base-sepolia"
    )
    supervisor_kwargs["chain_networks"] = tuple(
        c.strip() for c in (getattr(args, "chain_networks", None) or "base").split(",")
        if c.strip()
    )
    # Opt-in real soma self-modification + death-time forensics (docs 03/21/05).
    # Default unset → apply_mutation stays simulated and no soma snapshots are
    # captured (today's behavior); operators turn it on per deployment.
    if getattr(args, "soma_root", None):
        supervisor_kwargs["soma_root"] = args.soma_root
    # Phase 1/2 supervisor-level services (signer, drift, merkle, omnibus,
    # KYC, maintenance cadence). Supervisor-side — applied in both
    # in-process and k8s mode; only the per-Darwin substrate factories
    # are k8s-excluded.
    supervisor_kwargs.update(_build_platform_services(args))
    # Per-Darwin tenant namespaces (Vault + organism DB), gated on
    # --tenant-namespaces. Built here because its K8s backend needs the
    # already-constructed driver. Supervisor-side: provisioned on spawn in both
    # in-process and k8s mode (doc 22).
    namespace_provisioner = _build_namespace_provisioner(args, k8s_driver)
    if namespace_provisioner is not None:
        supervisor_kwargs["namespace_provisioner"] = namespace_provisioner
    supervisor_kwargs.update(_build_store(args))
    sup = Supervisor(
        persistence_path=args.db if args.db else None,
        leader_election=leader_election,
        require_payout_address=_is_production(args),
        payout_cooldown_seconds=_payout_cooldown_hours(args) * 3600.0,
        on_promotion=_restart_on_promotion if leader_election is not None else None,
        sanctions_screener=sanctions,
        notification_sink=notification_sink,
        alert_sink=alert_sink,
        push_vapid_public_key=_resolve_vapid_public_key(args),
        k8s_driver=k8s_driver,
        **supervisor_kwargs,
        **(real_factories if k8s_driver is None else {}),
    )

    token_store = None
    if args.auth_tokens:
        path = Path(args.auth_tokens).expanduser()
        try:
            tokens = json.loads(path.read_text())
        except Exception as exc:  # pragma: no cover - input validation
            print(f"failed to read {path}: {exc}", file=sys.stderr)
            return 2
        store = sup.persistent_token_store or InMemoryTokenStore()
        _load_auth_tokens(store, tokens)
        token_store = store

    # Clerk auth — an alternative to --auth-tokens. When a Clerk issuer or
    # JWKS URL is configured, bearer tokens are verified as Clerk JWTs.
    if token_store is None:
        clerk_issuer = getattr(args, "clerk_issuer", None) or os.environ.get(
            "CLERK_ISSUER"
        )
        clerk_jwks_url = getattr(
            args, "clerk_jwks_url", None
        ) or os.environ.get("CLERK_JWKS_URL")
        if clerk_issuer or clerk_jwks_url:
            from .security.clerk import ClerkTokenStore, ClerkVerifier

            verifier = ClerkVerifier(
                jwks_url=clerk_jwks_url,
                issuer=clerk_issuer,
                audience=(
                    getattr(args, "clerk_audience", None)
                    or os.environ.get("CLERK_AUDIENCE")
                ),
            )
            # Ownership comes from the supervisor's record (persisted rows +
            # live handles), so a restart doesn't 403 owners and a pod's
            # child is its parent's owner's.
            # ponytail: owners() per request; index by subject if it shows up.
            token_store = ClerkTokenStore(
                verifier=verifier,
                owned_by=lambda subject: sup.owners().get(subject, set()),
            )

    app = build_app(
        sup,
        token_store=token_store,
        cors_origins=list(getattr(args, "cors_origins", None) or []),
        stripe_webhook_secret=(
            getattr(args, "stripe_webhook_secret", None)
            or os.environ.get("STRIPE_WEBHOOK_SECRET")
        ),
        allow_manual_credit=bool(getattr(args, "allow_manual_credit", False)),
        # doc 01/05: in production, spawns must carry owner consent (kill-switch
        # terms + 18+). Captured always; enforced in production.
        require_spawn_consent=_is_production(args),
        require_auth=_is_production(args),
        # None → build_app falls back to the DARWIN_ENABLE_DOCS env var.
        enable_docs=getattr(args, "enable_docs", None),
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def _signing_key(args: argparse.Namespace) -> int:
    """Print the platform's signing public key. Useful for ops verification
    that a manifest was signed by the right HSM-equivalent identity."""
    from .runtime.supervisor import Supervisor

    sup = Supervisor(persistence_path=args.db if args.db else None)
    print(sup.signing_public_key_pem().decode("ascii"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="darwin-platform",
        description=(
            "Darwin platform control plane CLI (docs/engineering/08). "
            "Runs the supervisor + FastAPI surface; optional SQLite "
            "persistence so audit log, billing, lineage, tickets, and "
            "alerts survive restarts."
        ),
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="Run the FastAPI supervisor")
    serve.add_argument(
        "--host", default="127.0.0.1",
        help="Bind address (default: 127.0.0.1; set 0.0.0.0 for k8s)",
    )
    serve.add_argument(
        "--port", default=8000, type=int, help="Bind port (default: 8000)",
    )
    serve.add_argument(
        "--heartbeat-seconds", default=5.0, type=float,
        help=(
            "Gap between per-Darwin heartbeats (default: 5.0). The supervisor "
            "library default is 0.001 (tuned for fast tests); ``serve`` overrides "
            "to a production-shaped pace so the audit chain doesn't bloat by "
            "millions of records per hour and the spread-spend monitor's "
            "production thresholds make sense in a sim. Drop to 0.001 for a "
            "soak; raise to 60+ to match a slower real-world cadence."
        ),
    )
    serve.add_argument(
        "--db", default=None,
        help="SQLite file for restart-survivable state. Omitted = in-memory.",
    )
    serve.add_argument(
        "--soma-root", default=None,
        help=(
            "Directory root for per-Darwin soma trees (docs 03/21/05). When "
            "set, apply_mutation writes promoted patches to the live soma on "
            "disk (real self-modification, not the Phase-0 simulation) AND a "
            "death-time forensic snapshot is captured per Darwin under "
            "<soma-root>/_forensics/<id>. Omitted = self-modification stays "
            "simulated and no soma forensics are captured."
        ),
    )
    serve.add_argument(
        "--auth-tokens", default=None,
        help=(
            "JSON file of bearer tokens to seed the token store. "
            "Without this, the API trusts every caller — DO NOT expose "
            "publicly."
        ),
    )
    serve.add_argument(
        "--log-level", default="info",
        choices=["critical", "error", "warning", "info", "debug", "trace"],
    )
    serve.add_argument(
        "--cors-origin", dest="cors_origins", action="append", default=[],
        metavar="ORIGIN",
        help=(
            "Allow this origin to make CORS requests. Repeat for multiple "
            "(e.g. --cors-origin http://localhost:3000 --cors-origin https://app.example.com). "
            "Required when the Next.js dashboard runs on a separate port; "
            "without it the browser preflight OPTIONS gets a 405. "
            "Defaults to empty — same-origin only."
        ),
    )
    serve.add_argument(
        "--enable-docs", dest="enable_docs", action="store_true", default=None,
        help=(
            "Expose interactive API docs (Swagger UI at /docs, ReDoc at "
            "/redoc, OpenAPI JSON at /openapi.json). Off by default — this "
            "surface is meant to sit behind the platform edge/auth. When the "
            "flag is omitted, the DARWIN_ENABLE_DOCS env var is honored "
            "(1/true/yes/on). Use for local dev only."
        ),
    )
    serve.add_argument(
        "--leader-election", action="store_true",
        help=(
            "Enable HA leader election via Postgres advisory locks. "
            "Requires --db to be a postgres:// DSN. Exactly one pod "
            "holds the lock and drives Darwins; others stay warm + "
            "report /readyz=503 until they win."
        ),
    )
    serve.add_argument(
        "--leader-lock-key", default=None,
        help="Override the default lock key (BIGINT). Used to isolate "
        "platform releases sharing one Postgres instance.",
    )

    clerk_group = serve.add_argument_group(
        "Clerk auth (doc 08)",
        "Verify control-plane bearer tokens as Clerk-issued RS256 JWTs "
        "against Clerk's JWKS. An alternative to --auth-tokens; both are "
        "optional (no auth configured = trust every caller — dev only).",
    )
    clerk_group.add_argument(
        "--clerk-issuer", default=None, metavar="URL",
        help="Clerk issuer URL — the JWKS is derived as "
             "<issuer>/.well-known/jwks.json. Env: CLERK_ISSUER",
    )
    clerk_group.add_argument(
        "--clerk-jwks-url", default=None, metavar="URL",
        help="Clerk JWKS URL (overrides the issuer-derived default). "
             "Env: CLERK_JWKS_URL",
    )
    clerk_group.add_argument(
        "--clerk-audience", default=None, metavar="AUD",
        help="Expected JWT 'aud' claim (optional). Env: CLERK_AUDIENCE",
    )

    # -- real provider flags (docs 14-17) ------------------------------------
    # All optional; fakes are used when omitted. Env-var fallbacks documented
    # in each help string so operators can pass secrets via the chart's
    # envFrom/secretKeyRef without repeating them on the command line.
    wallet_group = serve.add_argument_group(
        "real wallet (doc 17)",
        "Connect to a real EVM chain. Requires the [web3] extra. "
        "When omitted the in-memory FakeWallet is used.",
    )
    wallet_group.add_argument(
        "--rpc-url", default=None, metavar="URL",
        help="EVM HTTP RPC endpoint (e.g. https://sepolia.base.org). "
             "Env: DARWIN_RPC_URL",
    )
    wallet_group.add_argument(
        "--wallet-key", default=None, metavar="HEX",
        help="Hex private key for on-chain USDC signing. "
             "Env: DARWIN_WALLET_KEY. Never log this value.",
    )
    wallet_group.add_argument(
        "--store-price-usdc", default=None, type=float, metavar="USDC",
        help="Open the x402 storefront: every Darwin sells a research report "
             "for this price, paid to its own wallet. Env: "
             "DARWIN_STORE_PRICE_USDC",
    )
    wallet_group.add_argument(
        "--x402-facilitator-url", default=None, metavar="URL",
        help="x402 facilitator (verify/settle). Default: x402.org on testnet, "
             "Coinbase's CDP facilitator on mainnet. Env: "
             "DARWIN_X402_FACILITATOR_URL",
    )
    wallet_group.add_argument(
        "--gas-tank-key", default=None, metavar="HEX",
        help="Private key of a small ETH float that tops up each Darwin's "
             "CDP account with gas before the platform signs for it "
             "(--driver k8s). Env: DARWIN_GAS_TANK_KEY",
    )
    wallet_group.add_argument(
        "--wallet-address", default=None, metavar="ADDR",
        help="Address a --wallet-provider watch wallet reads (no key; the "
             "platform signs). Env: DARWIN_WALLET_ADDRESS",
    )
    wallet_group.add_argument(
        "--platform-fee-address", default=None, metavar="ADDR",
        help="Platform USDC address that accrued metering + harvest fees "
             "settle to (one transfer per maintenance pass). Env: "
             "DARWIN_PLATFORM_FEE_ADDRESS",
    )
    wallet_group.add_argument(
        "--payout-cooldown-hours", default=None, type=float, metavar="H",
        help="How long a newly set payout address must stand before a "
             "harvest or the closing sweep may pay it (production only; "
             "default 24, mainnet refuses less). Env: "
             "DARWIN_PAYOUT_COOLDOWN_HOURS",
    )
    wallet_group.add_argument(
        "--wallet-state-dir", default=None, metavar="DIR",
        help="Directory for each real wallet's durable feed + accrual log "
             "(<darwin_id>.wallet.jsonl). Unset = in memory (lost on "
             "restart). Env: DARWIN_WALLET_STATE_DIR",
    )
    wallet_group.add_argument(
        "--usdc-contract", default=None, metavar="ADDR",
        help="USDC ERC-20 contract address. Defaults to Base Sepolia or "
             "mainnet constant based on the RPC URL.",
    )
    wallet_group.add_argument(
        "--chain-networks", default="base", metavar="LIST",
        help=(
            "Comma-separated list of chains to enable, in preferred "
            "order: base, solana, stellar. Default: base only. With "
            "multiple chains, transfers route via MultiChainRouter."
        ),
    )
    wallet_group.add_argument(
        "--solana-rpc-url", default=None, metavar="URL",
        help="Solana HTTP RPC endpoint. Env: DARWIN_SOLANA_RPC_URL",
    )
    wallet_group.add_argument(
        "--solana-wallet-key", default=None, metavar="HEX",
        help="Solana wallet private key. Env: DARWIN_SOLANA_WALLET_KEY",
    )
    wallet_group.add_argument(
        "--stellar-horizon-url", default=None, metavar="URL",
        help="Stellar Horizon RPC endpoint. Env: DARWIN_STELLAR_HORIZON_URL",
    )
    wallet_group.add_argument(
        "--stellar-secret", default=None, metavar="SECRET",
        help="Stellar account secret. Env: DARWIN_STELLAR_SECRET",
    )
    wallet_group.add_argument(
        "--wallet-provider", default=None,
        choices=["web3", "cdp", "local-vault", "watch"],
        help="Wallet backend (default: none = in-memory FakeWallet, dev "
             "only; production must pick one). 'cdp' (Coinbase CDP, "
             "non-custodial, per-Darwin TEE-held key — production default); "
             "'local-vault' (per-Darwin keypair minted on spawn and sealed "
             "in the per-Darwin vault — self-custodial for chains CDP "
             "doesn't cover); 'web3' (single shared private key from env — "
             "testnet dev shortcut; refuses mainnet RPC URLs).",
    )
    wallet_group.add_argument(
        "--cdp-api-key-id", default=None, metavar="ID",
        help="Coinbase CDP API key id (when --wallet-provider cdp). "
             "Env: CDP_API_KEY_ID",
    )
    wallet_group.add_argument(
        "--cdp-api-key-secret", default=None, metavar="SECRET",
        help="Coinbase CDP API key secret (when --wallet-provider cdp). "
             "Env: CDP_API_KEY_SECRET. Never log this value.",
    )
    wallet_group.add_argument(
        "--cdp-wallet-secret", default=None, metavar="SECRET",
        help="Coinbase CDP wallet secret for transaction signing. "
             "Env: CDP_WALLET_SECRET",
    )
    wallet_group.add_argument(
        "--network", default="testnet", choices=["testnet", "mainnet"],
        help="Authoritative chain network for the whole platform (CDP wallet, "
             "USDC contract, omnibus, money-safety gate). Default: testnet. "
             "--network mainnet is the single explicit switch to real money.",
    )
    wallet_group.add_argument(
        "--cdp-mainnet", action="store_true",
        help="DEPRECATED alias for --network mainnet (kept for back-compat).",
    )
    wallet_group.add_argument(
        "--cdp-per-tx-usdc", type=float, default=None, metavar="USD",
        help="Independent per-transaction USDC cap enforced at the CDP wallet "
             "adapter (doc 24 defense-in-depth, below the treasury policy).",
    )
    wallet_group.add_argument(
        "--cdp-per-day-usdc", type=float, default=None, metavar="USD",
        help="Independent per-day USDC cap enforced at the CDP wallet adapter.",
    )
    serve.add_argument(
        "--env", default=os.environ.get("DARWIN_ENV", "dev"),
        choices=["dev", "staging", "production"],
        help="Deployment environment. Env: DARWIN_ENV (default: dev). In "
             "'production' (or with --network mainnet) the in-memory dev fakes "
             "for safety-critical backends are refused — a real E2B sandbox is "
             "required (doc 14).",
    )

    vault_group = serve.add_argument_group(
        "real vault (doc 16)",
        "Connect to HashiCorp Vault. Requires the [hvac] extra. "
        "When omitted the in-memory FakeVault is used.",
    )
    vault_group.add_argument(
        "--vault-url", default=None, metavar="URL",
        help="HashiCorp Vault address (e.g. https://vault.example.com:8200). "
             "Env: DARWIN_VAULT_URL",
    )
    vault_group.add_argument(
        "--vault-token", default=None, metavar="TOKEN",
        help="Vault token with read+write on the KV mount. "
             "Env: DARWIN_VAULT_TOKEN",
    )
    vault_group.add_argument(
        "--vault-mount", default="secret", metavar="MOUNT",
        help="KV v2 mount point (default: secret).",
    )
    vault_group.add_argument(
        "--vault-auth", default="token",
        choices=["token", "approle", "kubernetes"],
        help="Vault auth method. 'token' is the dev path (--vault-token); "
             "'approle' and 'kubernetes' are the production methods (leased "
             "tokens, auto-renewed on expiry). Auto-selected when only "
             "AppRole / k8s creds are supplied.",
    )
    vault_group.add_argument(
        "--vault-role-id", default=None, metavar="ID",
        help="AppRole role id (auth_method=approle). Env: DARWIN_VAULT_ROLE_ID",
    )
    vault_group.add_argument(
        "--vault-secret-id", default=None, metavar="SECRET",
        help="AppRole secret id (auth_method=approle). "
             "Env: DARWIN_VAULT_SECRET_ID. Never log this value.",
    )
    vault_group.add_argument(
        "--vault-k8s-role", default=None, metavar="ROLE",
        help="Vault Kubernetes-auth role (auth_method=kubernetes). "
             "Env: DARWIN_VAULT_K8S_ROLE",
    )
    vault_group.add_argument(
        "--vault-k8s-jwt-path", default=None, metavar="PATH",
        help="Service-account JWT path for k8s auth (default: the in-pod "
             "/var/run/secrets/kubernetes.io/serviceaccount/token).",
    )

    tenant_group = serve.add_argument_group(
        "tenant namespaces (doc 22)",
        "Per-Darwin infrastructure isolation: a Vault policy/AppRole + a "
        "private organism Postgres database, provisioned at spawn and torn "
        "down (after a 90-day retention) on death. Requires --vault-url + "
        "--vault-token and --organism-db-admin-url.",
    )
    tenant_group.add_argument(
        "--tenant-namespaces", action="store_true",
        help="Construct the NamespaceProvisioner and provision a per-Darwin "
             "Vault namespace + organism DB on every spawn. Off by default "
             "(the in-process FakeVault path-prefix model stays the default).",
    )
    tenant_group.add_argument(
        "--organism-db-admin-url", default=None, metavar="DSN",
        help="Admin Postgres DSN for the shared organism cluster (needs "
             "CREATEDB + CREATEROLE). Env: DARWIN_ORGANISM_DB_ADMIN_URL. "
             "URL-style DSNs only (postgresql://user:pw@host:port/db).",
    )
    tenant_group.add_argument(
        "--organism-db-child-host", default=None, metavar="HOST",
        help="Host to embed in each Darwin's organism DSN (default: parsed "
             "from --organism-db-admin-url). Set when pods reach Postgres at a "
             "different address than the admin connection does.",
    )
    tenant_group.add_argument(
        "--organism-db-child-port", default=None, type=int, metavar="PORT",
        help="Port to embed in each Darwin's organism DSN (default: parsed "
             "from --organism-db-admin-url).",
    )
    tenant_group.add_argument(
        "--organism-db-sslmode", default=None, metavar="MODE",
        help="Optional sslmode appended to each Darwin's organism DSN "
             "(e.g. require).",
    )
    tenant_group.add_argument(
        "--organism-db-no-readonly", action="store_true",
        help="Skip the read-only dashboard role (by default each organism DB "
             "gets a second SELECT-only LOGIN role for the dashboard's data "
             "browser).",
    )

    treasury_group = serve.add_argument_group(
        "treasury price feed (doc 05)",
        "Mark a trading Darwin's non-USDC holdings to live USDC prices so the "
        "bankruptcy check sees net worth, not just cash. Omitted → holdings are "
        "valued at cost basis (safe, not live).",
    )
    treasury_group.add_argument(
        "--price-feed-url", default=None, metavar="URL",
        help="HTTP price-feed endpoint (CoinGecko simple/price-shaped). "
             "Env: DARWIN_PRICE_FEED_URL.",
    )
    treasury_group.add_argument(
        "--price-feed-ttl-seconds", default=60.0, type=float, metavar="S",
        help="How long a quote is cached before re-fetching (default 60s; "
             "perceive marks holdings every heartbeat).",
    )

    browser_group = serve.add_argument_group(
        "real browser (doc 15)",
        "Connect to Browserbase. Requires the [browser] extra. "
        "When omitted the in-memory FakeBrowser is used.",
    )
    browser_group.add_argument(
        "--browser-provider", default="browserbase",
        choices=["browserbase", "browser-use-cloud"],
        help="Real browser substrate (doc 31). 'browserbase' wires the "
             "OSS browser-use library against Browserbase (default). "
             "'browser-use-cloud' wires the V3 Agent API against Browser "
             "Use Cloud's Stealth Browsers (requires [browser-use-cloud] "
             "extra).",
    )
    browser_group.add_argument(
        "--browserbase-url", default=None, metavar="URL",
        help="Browserbase WS endpoint. Env: BROWSERBASE_URL",
    )
    browser_group.add_argument(
        "--browserbase-api-key", default=None, metavar="KEY",
        help="Browserbase API key. Env: BROWSERBASE_API_KEY",
    )
    browser_group.add_argument(
        "--browserbase-live-view-url", default=None, metavar="URL",
        help="Browserbase session live-view (debug) URL, surfaced to the owner "
             "on a captcha/human-verification wall so they can take over the "
             "live session (doc 15 §human takeover). "
             "Env: BROWSERBASE_LIVE_VIEW_URL",
    )
    browser_group.add_argument(
        "--browser-use-api-key", default=None, metavar="KEY",
        help="Browser Use Cloud API key (when "
             "--browser-provider browser-use-cloud). Env: BROWSER_USE_API_KEY",
    )
    browser_group.add_argument(
        "--browser-use-model", default=None, metavar="MODEL",
        help="Optional model name passed to Browser Use Cloud — e.g. a "
             "BU custom model (doc 31). Default: cloud picks.",
    )
    browser_group.add_argument(
        "--browser-use-max-cost-usdc", type=float, default=0.10,
        metavar="USD",
        help="Per-session spend cap for the Browser Use Cloud V3 Agent. "
             "Pre-debited from the wallet and passed to the SDK as "
             "max_cost_usd so cloud billing matches the ledger debit. "
             "Default: 0.10",
    )

    sandbox_group = serve.add_argument_group(
        "real sandbox (doc 14)",
        "Connect to E2B for code-running neurons. Requires the [e2b] extra. "
        "When omitted the in-memory FakeSandbox is used.",
    )
    sandbox_group.add_argument(
        "--e2b-api-key", default=None, metavar="KEY",
        help="E2B API key. Env: E2B_API_KEY",
    )
    serve.add_argument(
        "--egress-proxy-url", default=None, metavar="URL",
        help="Base URL of the platform egress proxy. When set, kill + "
             "quarantine POST /revoke so a Darwin's outbound traffic is cut "
             "at the choke-point in parallel with the kill flag (docs 08/09/24). "
             "Env: DARWIN_EGRESS_PROXY_URL",
    )

    compliance_group = serve.add_argument_group(
        "compliance (doc 17)",
        "Sanctions screening run before every wallet outbound transfer. "
        "Default = no screener (development); production wires the OFAC "
        "denylist or a real provider (Chainalysis, TRM Labs) via the "
        "SanctionsScreener Protocol.",
    )
    compliance_group.add_argument(
        "--sanctions-denylist", default=None, metavar="PATH",
        help=(
            "Path to a JSON file: "
            '{"denylist": ["0xdead..."], "denied_prefixes": ["0xff"]}. '
            "Loaded into a LocalDenylistScreener at startup."
        ),
    )
    compliance_group.add_argument(
        "--sanctions-list-file", action="append", default=None, metavar="PATH",
        help=(
            "Path to a raw sanctions-list dump (OFAC SDN / EU Consolidated / "
            "UK HMT) of crypto addresses. Repeatable. Ingested + merged into "
            "the LocalDenylistScreener at startup so the offline screener "
            "screens against real addresses, not an empty set."
        ),
    )
    compliance_group.add_argument(
        "--sanctions-provider", default="local",
        choices=["local", "chainalysis", "trm"],
        help=(
            "Sanctions screening provider. 'local' uses --sanctions-denylist; "
            "'chainalysis' / 'trm' use the real provider's HTTP API "
            "(requires --sanctions-api-key)."
        ),
    )
    compliance_group.add_argument(
        "--sanctions-api-key", default=None, metavar="KEY",
        help="API key for the chosen sanctions provider. "
             "Env: DARWIN_SANCTIONS_API_KEY",
    )

    notify_group = serve.add_argument_group(
        "notification sinks (doc 08)",
        "Where escalation tickets + monitor alerts are sent. Multiple "
        "flags fan out — Slack + webhook + email are all delivered.",
    )
    notify_group.add_argument(
        "--slack-webhook-url", default=None, metavar="URL",
        help="Slack incoming-webhook URL for escalation notifications. "
             "Env: DARWIN_SLACK_WEBHOOK_URL",
    )
    notify_group.add_argument(
        "--escalation-webhook-url", default=None, metavar="URL",
        help="Generic JSON-POST webhook for escalation tickets. "
             "Env: DARWIN_ESCALATION_WEBHOOK_URL",
    )
    notify_group.add_argument(
        "--alert-webhook-url", default=None, metavar="URL",
        help="Generic JSON-POST webhook for monitor alerts. "
             "Env: DARWIN_ALERT_WEBHOOK_URL",
    )
    notify_group.add_argument(
        "--pagerduty-routing-key", default=None, metavar="KEY",
        help="PagerDuty Events v2 routing key for critical monitor "
             "alerts. Env: DARWIN_PAGERDUTY_ROUTING_KEY",
    )

    # -- observability (doc 08 §Observability) ---------------------------
    obs_group = serve.add_argument_group(
        "observability (doc 08)",
        "OpenTelemetry trace export. Without this, spans stay NoOp.",
    )
    obs_group.add_argument(
        "--otlp-endpoint", default=None, metavar="URL",
        help="OTLP/HTTP collector base URL (e.g. http://jaeger:4318). "
             "Spans the supervisor emits are exported here. "
             "Env: OTEL_EXPORTER_OTLP_ENDPOINT",
    )

    # -- real LLM gateway (doc 13) ---------------------------------------
    llm_group = serve.add_argument_group(
        "LLM gateway (doc 13)",
        "Point the genome's LLM transport at a real LiteLLM proxy. "
        "Without this, the deterministic FakeLLM is used.",
    )
    llm_group.add_argument(
        "--litellm-url", default=None, metavar="URL",
        help="LiteLLM proxy base URL (e.g. http://litellm:4000). "
             "Env: DARWIN_LITELLM_URL",
    )
    llm_group.add_argument(
        "--litellm-master-key", default=None, metavar="KEY",
        help="LiteLLM proxy master key (default: dev_only_master_key, "
             "matching infra/docker/litellm.config.yaml). "
             "Env: DARWIN_LITELLM_MASTER_KEY",
    )
    llm_group.add_argument(
        "--litellm-virtual-keys", action="store_true",
        help="Mint a per-Darwin LiteLLM virtual key at spawn (via the "
             "proxy's /key/generate admin API) instead of every Darwin "
             "sharing the master key (doc 13). Requires --litellm-url; the "
             "master key is used only as the admin credential. Each key is "
             "scoped to the darwin_id, sealed in the Darwin's vault, and "
             "revoked on death; the proxy's per-key spend table is "
             "reconciled against each Darwin's ledger every maintenance "
             "cycle. Env: DARWIN_LITELLM_VIRTUAL_KEYS=1",
    )
    llm_group.add_argument(
        "--litellm-virtual-key-budget-usdc", default=None, type=float,
        metavar="USDC",
        help="Optional hard per-key spend ceiling (max_budget) applied to "
             "each minted virtual key. The proxy returns 429 once a key "
             "exceeds it. Omit for no proxy-side ceiling (the wallet's own "
             "caps still apply).",
    )
    llm_group.add_argument(
        "--litellm-spend-tolerance-usdc", default=0.05, type=float,
        metavar="USDC",
        help="Drift tolerance for the LiteLLM spend reconciler (default "
             "0.05). Proxy-vs-ledger drift beyond this pages on-call.",
    )

    # -- Phase 1: evolution wiring (doc 21) ------------------------------
    evolution_group = serve.add_argument_group(
        "Phase 1 evolution (doc 21)",
        "HSM-backed DNA signing + sandboxed patch staging.",
    )
    evolution_group.add_argument(
        "--signing-vault-transit-key", default=None, metavar="NAME",
        help="Vault Transit key name for HSM-backed DNA signing "
             "(reuses --vault-url / --vault-token). Without this, an "
             "in-process Ed25519 signer is used.",
    )

    # -- Phase 2: multi-tenant services (doc 22) -------------------------
    phase2_group = serve.add_argument_group(
        "Phase 2 services (doc 22)",
        "Optional platform services: drift detection, Merkle anchoring, "
        "omnibus wallet, KYC, FCM push. Each is off unless its flag is "
        "set. The maintenance interval drives their periodic hooks.",
    )
    phase2_group.add_argument(
        "--enable-drift-detection", action="store_true",
        help="Run the behavioural drift detector (rolling 7-window "
             "profile, 2σ alerts).",
    )
    phase2_group.add_argument(
        "--enable-resource-anomaly-detection", action="store_true",
        help="Run the resource-consumption anomaly detector (per-Darwin "
             "LLM-spend / sandbox / browser / egress vs its own baseline; "
             "WARN at 2σ, CRITICAL at 3σ or sustained, routed to auto-throttle).",
    )
    phase2_group.add_argument(
        "--enable-merkle-anchor", action="store_true",
        help="Publish a daily fleet Merkle root for audit tamper-"
             "evidence. Uses an in-memory anchor backend in dev.",
    )
    phase2_group.add_argument(
        "--enable-omnibus", action="store_true",
        help="Run the platform omnibus wallet (requires a real chain "
             "via --rpc-url + --wallet-key).",
    )
    phase2_group.add_argument(
        "--allow-manual-credit", action="store_true",
        help="Enable POST /platform/omnibus/credit, which mints user credit "
             "not tied to a verified deposit. Off by default — a faucet / "
             "testnet affordance. Leave disabled for real-money production.",
    )
    phase2_group.add_argument(
        "--kyc-provider", default="none",
        choices=["none", "stub", "persona", "onfido"],
        help="KYC provider for fund/withdraw gating (default: none).",
    )
    phase2_group.add_argument(
        "--kyc-persona-api-key", default=None, metavar="KEY",
        help="Persona API key (when --kyc-provider persona). "
             "Env: DARWIN_KYC_PERSONA_API_KEY",
    )
    phase2_group.add_argument(
        "--kyc-persona-template-id", default=None, metavar="ID",
        help="Persona inquiry template id (when --kyc-provider persona). "
             "Env: DARWIN_KYC_PERSONA_TEMPLATE_ID",
    )
    phase2_group.add_argument(
        "--kyc-persona-webhook-secret", default=None, metavar="SECRET",
        help="Persona webhook signing secret — verifies POST /webhooks/kyc "
             "callbacks (Persona-Signature). Env: "
             "DARWIN_KYC_PERSONA_WEBHOOK_SECRET",
    )
    phase2_group.add_argument(
        "--kyc-onfido-api-token", default=None, metavar="TOKEN",
        help="Onfido API token (when --kyc-provider onfido). "
             "Env: ONFIDO_API_TOKEN",
    )
    phase2_group.add_argument(
        "--kyc-onfido-workflow-id", default=None, metavar="ID",
        help="Onfido Studio workflow id (when --kyc-provider onfido). "
             "Env: ONFIDO_WORKFLOW_ID",
    )
    phase2_group.add_argument(
        "--kyc-onfido-webhook-token", default=None, metavar="TOKEN",
        help="Onfido webhook token — verifies POST /webhooks/kyc callbacks "
             "(X-SHA2-Signature). Env: ONFIDO_WEBHOOK_TOKEN",
    )
    phase2_group.add_argument(
        "--kyc-onfido-region", default="eu", choices=["eu", "us", "ca"],
        help="Onfido data region (default: eu).",
    )
    phase2_group.add_argument(
        "--twilio-account-sid", default=None, metavar="SID",
        help="Twilio account SID — enables the SMS 2FA inbox (doc 15). "
             "Env: TWILIO_ACCOUNT_SID",
    )
    phase2_group.add_argument(
        "--twilio-auth-token", default=None, metavar="TOKEN",
        help="Twilio auth token (paired with --twilio-account-sid). "
             "Env: TWILIO_AUTH_TOKEN. Never log this value.",
    )
    phase2_group.add_argument(
        "--twilio-phone-number", default=None, metavar="NUMBER",
        help="Default platform Twilio number that 2FA texts land on. "
             "Env: TWILIO_PHONE_NUMBER",
    )
    phase2_group.add_argument(
        "--fcm-project-id", default=None, metavar="ID",
        help="Firebase project id — enables FCM push for escalation "
             "tickets. Env: DARWIN_FCM_PROJECT_ID",
    )
    phase2_group.add_argument(
        "--push-provider", default="none",
        choices=["none", "webpush"],
        help="Mobile escalation companion push delivery (doc 22). The "
             "PWA path uses W3C Web Push + VAPID; this flag opts in. "
             "Default: none (escalations notify via the in-memory log "
             "sink only).",
    )
    phase2_group.add_argument(
        "--vapid-public-key", default=None, metavar="B64",
        help="Base64url-encoded VAPID public key (P-256). The PWA reads "
             "this from /me/push-vapid-public-key. Env: DARWIN_VAPID_PUBLIC_KEY",
    )
    phase2_group.add_argument(
        "--vapid-private-key", default=None, metavar="PEM_OR_PATH",
        help="VAPID private key — either a PEM-encoded EC private key "
             "string or a file path. Env: DARWIN_VAPID_PRIVATE_KEY",
    )
    phase2_group.add_argument(
        "--vapid-subject", default=None, metavar="URI",
        help="VAPID subject (mailto: URL or https:// site URL) per RFC "
             "8292. Required when --push-provider webpush is set. "
             "Env: DARWIN_VAPID_SUBJECT",
    )
    phase2_group.add_argument(
        "--fiat-provider", default="none",
        choices=["none", "stub", "stripe", "moonpay"],
        help="Fiat on/off-ramp for deposits + withdrawals (doc 17). "
             "Default: none.",
    )
    phase2_group.add_argument(
        "--stripe-api-key", default=None, metavar="KEY",
        help="Stripe secret key (when --fiat-provider stripe). "
             "Env: STRIPE_API_KEY",
    )
    phase2_group.add_argument(
        "--stripe-webhook-secret", default=None, metavar="SECRET",
        help="Stripe webhook signing secret; enables POST /webhooks/stripe "
             "to verify + auto-confirm deposits. Env: STRIPE_WEBHOOK_SECRET",
    )
    phase2_group.add_argument(
        "--moonpay-api-key", default=None, metavar="KEY",
        help="MoonPay publishable API key (pk_) for the buy/sell widget + "
             "quote endpoint (when --fiat-provider moonpay). "
             "Env: MOONPAY_API_KEY",
    )
    phase2_group.add_argument(
        "--moonpay-secret-key", default=None, metavar="KEY",
        help="MoonPay secret key (sk_) used to sign widget URLs + "
             "authenticate transaction lookups. Env: MOONPAY_SECRET_KEY",
    )
    phase2_group.add_argument(
        "--moonpay-webhook-key", default=None, metavar="KEY",
        help="MoonPay webhook key used to verify the Moonpay-Signature-V2 "
             "header on POST /webhooks/moonpay. Env: MOONPAY_WEBHOOK_KEY",
    )
    phase2_group.add_argument(
        "--moonpay-omnibus-address", default=None, metavar="ADDR",
        help="On-chain address where MoonPay-bought USDC lands (the "
             "platform omnibus deposit address). Env: MOONPAY_OMNIBUS_ADDRESS",
    )
    phase2_group.add_argument(
        "--episodic-memory", default="deterministic",
        choices=["deterministic", "lancedb"],
        help="Per-Darwin episodic memory substrate (doc 03). "
             "'deterministic' keeps the in-process EpisodicMemory the "
             "genome ships with (sim + cross-engine parity). 'lancedb' "
             "installs a LanceDbEpisodicMemory per Darwin under "
             "--lancedb-path with embeddings via the LiteLLM "
             "tier-embedding model. Default: deterministic.",
    )
    phase2_group.add_argument(
        "--lancedb-path", default=None, metavar="DIR",
        help="Base directory for per-Darwin LanceDB tables (one subdir "
             "per darwin_id) when --episodic-memory lancedb. "
             "Env: DARWIN_LANCEDB_PATH",
    )
    phase2_group.add_argument(
        "--lancedb-embedding-model", default=None, metavar="MODEL",
        help="LiteLLM model for episodic-memory embeddings (when "
             "--episodic-memory lancedb). "
             "Default: openai/tier-embedding through --litellm-url, "
             "else openai/text-embedding-3-small.",
    )
    phase2_group.add_argument(
        "--maintenance-interval", default=86400.0, type=float,
        metavar="SECONDS",
        help="Wall-clock gap between drive-loop maintenance runs "
             "(drift profile, Merkle anchor, omnibus reconciliation). "
             "Default 86400 (daily); set low for a soak.",
    )

    k8s_group = serve.add_argument_group(
        "K8s driver (doc 08 production posture)",
        "Per-Darwin namespace + orchestrator microVM. Requires the "
        "[k8s] extra. With --driver=in-process (default) every Darwin "
        "is an asyncio.Task in this supervisor pod; with --driver=k8s "
        "the supervisor provisions per-Darwin namespaces and drives "
        "lifecycle over HTTP RPC to the orchestrator pods.",
    )
    k8s_group.add_argument(
        "--driver", default="in-process", choices=["in-process", "k8s"],
        help="Per-Darwin runtime location. Default: in-process.",
    )
    k8s_group.add_argument(
        "--k8s-namespace-prefix", default="darwin-",
        help="Per-Darwin namespace prefix (default: 'darwin-').",
    )
    k8s_group.add_argument(
        "--pod-reproduction", action="store_true",
        help="Let pod Darwins reproduce: the supervisor verifies the parent's "
             "DNA, signs the child, funds it on-chain from the parent's account "
             "(at most one child per parent per day) and spawns it for the same "
             "owner. Off by default.",
    )
    k8s_group.add_argument(
        "--k8s-runtime-class", default="kata",
        help="RuntimeClass for the orchestrator pod (default: 'kata').",
    )
    k8s_group.add_argument(
        "--k8s-orchestrator-image", default=None,
        help="Image:tag for the orchestrator pod. Default reuses the "
        "supervisor image (the entrypoint differs).",
    )
    k8s_group.add_argument(
        "--k8s-orchestrator-memory", default="2Gi",
        help="Memory limit for the orchestrator pod (default: 2Gi). The "
        "orchestrator OOM-kills below ~2Gi while loading the genome + "
        "adapter SDKs at boot.",
    )
    k8s_group.add_argument(
        "--k8s-egress-proxy-namespace", default="platform-data",
        help="Namespace hosting the egress proxy "
             "(NetworkPolicy peer for per-Darwin orchestrator pods).",
    )
    k8s_group.add_argument(
        "--k8s-data-storage-size", default="1Gi",
        help="PVC size for each pod's durable /data (audit log, checkpoint, "
             "wallet feed). Default: 1Gi.",
    )
    k8s_group.add_argument(
        "--k8s-data-storage-class", default=None,
        help="StorageClass for the /data PVC. Empty → cluster default.",
    )
    k8s_group.add_argument(
        "--k8s-soma-storage-size", default="1Gi",
        help=(
            "PVC size for the per-Darwin soma tree, persisting promoted "
            "self-mods across pod restarts (default: 1Gi). Empty string → "
            "ephemeral emptyDir (for stacks without a storage provisioner)."
        ),
    )
    k8s_group.add_argument(
        "--k8s-soma-storage-class", default=None,
        help="StorageClass for the soma PVC. Empty → cluster default.",
    )
    k8s_group.add_argument(
        "--k8s-postgres-namespace", default=None,
        help="Postgres namespace, for NetworkPolicy egress from "
             "orchestrator pods. Empty omits the rule (SQLite mode).",
    )
    k8s_group.add_argument(
        "--k8s-postgres-pod-label", default=None, metavar="KEY=VAL",
        help="Postgres pod-label selector (e.g. "
             "'app.kubernetes.io/name=postgres').",
    )
    k8s_group.add_argument(
        "--k8s-postgres-port", default=5432, type=int,
        help="Postgres port (default: 5432).",
    )
    k8s_group.add_argument(
        "--k8s-database-url-secret", default=None, metavar="NAME[:KEY]",
        help="Secret reference for the orchestrator's DATABASE_URL env. "
             "Format: 'secret-name' or 'secret-name:key' "
             "(default key: DATABASE_URL).",
    )

    serve.set_defaults(func=_serve)

    keycmd = sub.add_parser(
        "signing-key", help="Print the platform's signing public key (PEM)",
    )
    keycmd.add_argument(
        "--db", default=None,
        help="Optional SQLite file (only used so the supervisor opens "
        "consistently; the signing key is per-process)",
    )
    keycmd.set_defaults(func=_signing_key)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
