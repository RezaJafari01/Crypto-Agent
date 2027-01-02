"""The two settings that are not in the public config.yaml.

They name what is watched, so the loader is the only thing between a typo and a
wrong position: an id list that shifts by one reads a stranger's position and
reports it as yours.
"""

from __future__ import annotations

import textwrap

import pytest

from monitor.config import ConfigError, load_config

ADDRESS = "0x1111111111111111111111111111111111111111"
IDS = [4392016, 4391533, 4511486, 4607449]
VENUE_PAIRS = ["CAKE/USDT", "CAKE/USDT", "ASTER/USDT", "ETH/USDT"]

# The shape config.yaml has on the public repository: the address empty and no
# token_id on a venue. Everything else is the minimum the loader requires.
CONFIG = textwrap.dedent(
    """
    base_currency: USD

    schedule:
      poll_minutes: 15
      digest_at: "08:00"
      digest_timezone: Europe/London

    wallets:
      - chain: bsc
        address: ""
        label: trust_wallet

    venues:
      - {name: pancake_v3, chain: bsc, kind: lp, pair: "CAKE/USDT",  fee_tier: "0.25%"}
      - {name: pancake_v3, chain: bsc, kind: lp, pair: "CAKE/USDT",  fee_tier: "0.25%"}
      - {name: pancake_v3, chain: bsc, kind: lp, pair: "ASTER/USDT", fee_tier: "0.25%"}
      - {name: pancake_v3, chain: bsc, kind: lp, pair: "ETH/USDT",   fee_tier: "0.05%"}

    tokens:
      - {symbol: BNB, price_id: "coingecko:binancecoin", decimals: 18}

    price_source:
      name: defillama
      url: https://coins.llama.fi/prices/current
      timeout_seconds: 10
      retries: 2

    thresholds:
      peg_warn: 0.005
      peg_critical: 0.02
      portfolio_move_24h: 0.10
      balance_failures_to_alert: 2
      max_alerts_per_hour: 10
      cooldown_minutes: 60
    """
)


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """A config on disk, with no .env and no inherited settings.

    monitor/.env is pointed at a file that does not exist: a developer who runs
    the monitor on this machine has the real values in that file, and those must
    not decide what these tests see.
    """
    monkeypatch.setattr("monitor.config.ENV_PATH", tmp_path / "absent.env")
    monkeypatch.delenv("MONITOR_WALLET_ADDRESS", raising=False)
    monkeypatch.delenv("MONITOR_LP_TOKEN_IDS", raising=False)
    monkeypatch.delenv("MONITOR_WALLET_EVENTS_RPC_URL", raising=False)
    monkeypatch.delenv("MONITOR_LP_STREAM_URLS", raising=False)
    monkeypatch.delenv("BSC_RPC_URL", raising=False)
    monkeypatch.delenv("BSC_RPC_URLS", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    return path


def test_both_settings_fill_the_empty_slots(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))

    cfg = load_config(config_file)

    assert cfg.wallet.address == ADDRESS
    assert cfg.wallet.configured is True
    # One id per venue, in the order the venues are written: pair and id move
    # together, so the fourth venue cannot end up holding the first id.
    assert [(v["pair"], v["token_id"]) for v in cfg.venues] == list(zip(VENUE_PAIRS, IDS))


def test_whitespace_around_the_values_is_ignored(config_file, monkeypatch):
    """A value pasted from a secret can carry a newline or a space; it still loads."""
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", f"  {ADDRESS}\n")
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", " 4392016 , 4391533 , 4511486 , 4607449 ")

    cfg = load_config(config_file)

    assert cfg.wallet.address == ADDRESS
    assert [v["token_id"] for v in cfg.venues] == IDS


def test_no_environment_is_an_error_not_an_empty_watch(config_file):
    with pytest.raises(ConfigError) as exc:
        load_config(config_file)

    message = str(exc.value)
    assert "no token_id" in message
    assert "MONITOR_LP_TOKEN_IDS" in message


def test_a_count_that_does_not_match_the_venues_is_refused(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", "4392016,4391533")

    with pytest.raises(ConfigError) as exc:
        load_config(config_file)

    message = str(exc.value)
    assert "2 id(s)" in message and "4 lp venue(s)" in message


def test_more_ids_than_venues_is_refused(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", "1,2,3,4,5")

    with pytest.raises(ConfigError) as exc:
        load_config(config_file)

    assert "5 id(s)" in str(exc.value)


@pytest.mark.parametrize(
    "bad",
    [
        "4392016,4391533,4511486,oops",   # not a number
        "4392016,4391533,4511486,0",      # zero names no position
        "4392016,4391533,4511486,-7",     # negative names no position
        "4392016,4391533,4511486,1.5",    # a fraction names no position
    ],
)
def test_a_bad_id_is_refused(config_file, monkeypatch, bad):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", bad)

    with pytest.raises(ConfigError) as exc:
        load_config(config_file)

    message = str(exc.value)
    assert "MONITOR_LP_TOKEN_IDS" in message
    assert bad.rsplit(",", 1)[-1] in message


@pytest.mark.parametrize(
    "bad",
    [
        "0xnothex",                                        # not hex
        "0x111111111111111111111111111111111111111100",     # 42 characters
        "c412556E132418aE4b50071e4C9752068A7Ef3Ab",         # no 0x prefix
        "0x412556E132418aE4b50071e4C9752068A7Ef3Ab",        # 39 characters
    ],
)
def test_an_invalid_address_is_refused(config_file, monkeypatch, bad):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", bad)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))

    with pytest.raises(ConfigError) as exc:
        load_config(config_file)

    assert "MONITOR_WALLET_ADDRESS" in str(exc.value)


def _with_yields(config_file, body: str):
    """The same config with a `yields:` section appended."""
    config_file.write_text(CONFIG + "\nyields:\n" + body, encoding="utf-8")
    return config_file


def _with_wallet_events(config_file, body: str):
    """The same config with a `wallet_events:` section appended."""
    config_file.write_text(
        CONFIG + "\nwallet_events:\n  enabled: true\n" + body, encoding="utf-8"
    )
    return config_file


def test_the_bill_sources_keep_the_order_given(config_file, monkeypatch):
    """The first name is the one asked first: that is the whole point of the list."""
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    path = _with_yields(config_file, "  tbill_sources: [yieldwatch, fred]\n")

    cfg = load_config(path)

    assert cfg.tbill_sources == ["yieldwatch", "fred"]


def test_the_bill_sources_default_to_fred_first(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))

    cfg = load_config(config_file)

    assert cfg.tbill_sources == ["fred", "yieldwatch"]


@pytest.mark.parametrize("body", ["  tbill_sources: [bloomberg]\n", "  tbill_sources: []\n"])
def test_an_unusable_bill_source_list_is_refused(config_file, monkeypatch, body):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    path = _with_yields(config_file, body)

    with pytest.raises(ConfigError) as exc:
        load_config(path)

    assert "tbill_sources" in str(exc.value)


def test_wallet_stream_defaults_on_with_a_30_minute_silence_rule(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))

    cfg = load_config(config_file)

    assert cfg.wallet_stream.enabled is True
    assert cfg.wallet_stream.silence_fail_minutes == 30.0


def test_wallet_stream_reads_its_own_silence_rule(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    config_file.write_text(
        CONFIG
        + "\nwallet_stream:\n  enabled: false\n  silence_fail_minutes: 15\n",
        encoding="utf-8",
    )

    cfg = load_config(config_file)

    assert cfg.wallet_stream.enabled is False
    assert cfg.wallet_stream.silence_fail_minutes == 15.0


def test_wallet_stream_silence_must_be_positive(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    config_file.write_text(
        CONFIG + "\nwallet_stream:\n  silence_fail_minutes: 0\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as exc:
        load_config(config_file)

    assert "wallet_stream.silence_fail_minutes" in str(exc.value)


def test_a_keyed_log_endpoint_comes_from_the_environment(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    keyed = "https://bsc-mainnet.nodereal.io/v1/secret-key-123"
    monkeypatch.setenv("MONITOR_WALLET_EVENTS_RPC_URL", f"  {keyed}\n")

    cfg = load_config(config_file)

    assert cfg.wallet_events.rpc_url == keyed


@pytest.mark.parametrize(
    "url",
    [
        "https://bsc-mainnet.nodereal.io/v1/64a9df0874fb4a93b9d0a3849de012d3",
        "https://rpc.example/?key=secret-key-123",
        "https://user:pass@rpc.example/",
    ],
)
def test_a_keyed_log_endpoint_in_the_public_config_is_refused(
    config_file, monkeypatch, url
):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    path = _with_wallet_events(config_file, f"  rpc_url: {url}\n")

    with pytest.raises(ConfigError) as exc:
        load_config(path)

    message = str(exc.value)
    assert "MONITOR_WALLET_EVENTS_RPC_URL" in message
    assert "64a9df" not in message
    assert "secret-key-123" not in message


@pytest.mark.parametrize(
    "url",
    [
        "https://bsc.publicnode.com",
        "https://rpc.nodeflare.app/bnb/public",
        "https://bsc.blockrazor.xyz/maxbackrun",
    ],
)
def test_a_public_log_endpoint_with_a_path_is_allowed(config_file, monkeypatch, url):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    path = _with_wallet_events(config_file, f"  rpc_url: {url}\n")

    cfg = load_config(path)

    assert cfg.wallet_events.rpc_url == url


@pytest.mark.parametrize("bad", ["not-a-url", "ws://bsc.example"])
def test_a_bad_log_endpoint_override_is_refused(config_file, monkeypatch, bad):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    monkeypatch.setenv("MONITOR_WALLET_EVENTS_RPC_URL", bad)

    with pytest.raises(ConfigError) as exc:
        load_config(config_file)

    message = str(exc.value)
    assert "MONITOR_WALLET_EVENTS_RPC_URL" in message
    assert bad not in message


def test_an_address_still_in_the_file_still_works(tmp_path, monkeypatch):
    """Writing the address into config.yaml keeps working; the environment only wins."""
    monkeypatch.setattr("monitor.config.ENV_PATH", tmp_path / "absent.env")
    monkeypatch.delenv("MONITOR_WALLET_ADDRESS", raising=False)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG.replace('address: ""', f'address: "{ADDRESS}"'), encoding="utf-8")

    cfg = load_config(path)

    assert cfg.wallet.address == ADDRESS
    assert cfg.wallet.configured is True


# ------------------------------------------------------- websocket fast lane
def test_a_nodereal_https_url_yields_its_websocket_twin_first(config_file, monkeypatch):
    from monitor.config import derived_stream_url

    key = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"
    events = f"https://bsc-mainnet.nodereal.io/v1/{key}"
    assert derived_stream_url(events) == f"wss://bsc-mainnet.nodereal.io/ws/v1/{key}"
    assert derived_stream_url("https://bsc.publicnode.com") == ""
    assert derived_stream_url(f"https://bsc-mainnet.nodereal.io/v1/{key}?x=1") == ""
    assert derived_stream_url(f"http://bsc-mainnet.nodereal.io/v1/{key}") == ""

    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    monkeypatch.setenv("MONITOR_WALLET_EVENTS_RPC_URL", events)
    cfg = load_config(config_file)

    assert cfg.lp_stream.urls[0] == f"wss://bsc-mainnet.nodereal.io/ws/v1/{key}"
    assert "wss://bsc.drpc.org" in cfg.lp_stream.urls


def test_an_env_override_names_keyed_stream_urls_without_echoing_them(
    config_file, monkeypatch, capsys
):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    first = "wss://bsc-mainnet.nodereal.io/ws/v1/secret-key-value"
    monkeypatch.setenv("MONITOR_LP_STREAM_URLS", f"{first}, wss://second.example/ws/key99")
    cfg = load_config(config_file)
    assert cfg.lp_stream.urls[:2] == [first, "wss://second.example/ws/key99"]

    monkeypatch.setenv("MONITOR_LP_STREAM_URLS", "https://user:pass@example.test/key")
    with pytest.raises(ConfigError) as exc:
        load_config(config_file)
    assert "MONITOR_LP_STREAM_URLS" in str(exc.value)
    assert "key" not in str(exc.value) or "secret-key-value" not in str(exc.value)
    assert "pass" not in str(exc.value)


# ------------------------------------------------------------- rpc failover
def _with_rpc(config_file, body: str):
    """The same config with an `rpc:` section appended."""
    config_file.write_text(CONFIG + "\nrpc:\n" + body, encoding="utf-8")
    return config_file


def test_the_default_rpc_endpoints_are_tried_in_order(config_file, monkeypatch):
    from monitor.config import DEFAULT_RPC_URLS

    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))

    cfg = load_config(config_file)

    assert cfg.rpc_urls == list(DEFAULT_RPC_URLS)
    assert len(cfg.rpc_urls) > 1


def test_a_keyed_rpc_url_goes_first_and_keeps_the_fallbacks(config_file, monkeypatch):
    from monitor.config import DEFAULT_RPC_URLS

    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    keyed = "https://bsc-mainnet.nodereal.io/v1/secret-key-123"
    monkeypatch.setenv("BSC_RPC_URL", keyed)

    cfg = load_config(config_file)

    assert cfg.rpc_urls[0] == keyed
    assert cfg.rpc_urls[1:] == list(DEFAULT_RPC_URLS)


def test_rpc_urls_in_config_are_read_and_env_urls_go_first(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    path = _with_rpc(
        config_file,
        "  urls:\n    - https://one.example\n    - https://two.example\n",
    )
    monkeypatch.setenv("BSC_RPC_URLS", "https://keyed.example, https://one.example")

    cfg = load_config(path)

    assert cfg.rpc_urls == [
        "https://keyed.example",
        "https://one.example",
        "https://two.example",
    ]


def test_a_keyed_rpc_url_in_the_public_config_is_refused(config_file, monkeypatch):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    keyed = "https://bsc-mainnet.nodereal.io/v1/secret-key-1234567890abcdef"
    path = _with_rpc(config_file, f"  urls:\n    - {keyed}\n")

    with pytest.raises(ConfigError) as exc:
        load_config(path)

    message = str(exc.value)
    assert "BSC_RPC_URL" in message
    assert "secret-key-1234567890abcdef" not in message


@pytest.mark.parametrize("bad", ["not-a-url", "ws://bsc.example"])
def test_a_bad_rpc_env_override_is_refused_without_the_value(
    config_file, monkeypatch, bad
):
    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    monkeypatch.setenv("BSC_RPC_URL", bad)

    with pytest.raises(ConfigError) as exc:
        load_config(config_file)

    message = str(exc.value)
    assert "BSC_RPC_URL" in message
    assert bad not in message


def test_wallet_log_urls_default_to_public_fallbacks(config_file, monkeypatch):
    from monitor.config import DEFAULT_WALLET_LOG_URLS

    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))

    cfg = load_config(config_file)

    assert cfg.wallet_events.rpc_urls == list(DEFAULT_WALLET_LOG_URLS)
    assert len(cfg.wallet_events.rpc_urls) > 1


def test_a_keyed_log_url_goes_first_and_keeps_the_fallbacks(config_file, monkeypatch):
    from monitor.config import DEFAULT_WALLET_LOG_URLS

    monkeypatch.setenv("MONITOR_WALLET_ADDRESS", ADDRESS)
    monkeypatch.setenv("MONITOR_LP_TOKEN_IDS", ",".join(str(i) for i in IDS))
    keyed = "https://bsc-mainnet.nodereal.io/v1/secret-key-123"
    monkeypatch.setenv("MONITOR_WALLET_EVENTS_RPC_URL", keyed)

    cfg = load_config(config_file)

    assert cfg.wallet_events.rpc_url == keyed
    assert cfg.wallet_events.rpc_urls[0] == keyed
    assert cfg.wallet_events.rpc_urls[1:] == list(DEFAULT_WALLET_LOG_URLS)
