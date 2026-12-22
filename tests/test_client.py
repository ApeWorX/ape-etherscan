import json

import pytest
from ape.utils import ManagerAccessMixin

from ape_etherscan.client import (
    AccountClient,
    ContractClient,
    get_etherscan_api_uri,
    get_etherscan_uri,
)
from ape_etherscan.config import EtherscanConfig
from ape_etherscan.exceptions import UnsupportedEcosystemError
from ape_etherscan.explorer import Etherscan
from ape_etherscan.types import EtherscanInstance
from ape_etherscan.verify import extract_constructor_arguments_from_creation


class TestAccountClient(ManagerAccessMixin):
    @pytest.fixture
    def instance(self) -> EtherscanInstance:
        return EtherscanInstance(
            ecosystem_name="mye-cosystem",
            network_name="my-network",
            uri="https://explorer.example.com",
            api_uri="https://explorer.example.com/api",
        )

    @pytest.fixture
    def address(self):
        return self.account_manager.test_accounts[0]

    @pytest.fixture
    def mock_session(self, mocker):
        return mocker.MagicMock()

    @pytest.fixture
    def account_client(self, mock_session, instance, address):
        client = AccountClient(instance, address)
        client.session = mock_session
        return client

    def test_get_all_normal_transactions(self, mocker, account_client):
        start_block = 6
        end_block = 8
        end_page = 3

        # Setup session.
        def get_txns(*args, **kwargs):
            # Make it page a bit.
            page = kwargs.get("params").get("page")
            result = [] if page == end_page else [{"page": page}]
            resp = mocker.MagicMock()
            resp.json.return_value = {"result": result}
            return resp

        account_client.session.request.side_effect = get_txns

        fn = account_client.get_all_normal_transactions
        iterator = fn(start_block=start_block, end_block=end_block, offset=1, sort="desc")
        actual = list(iterator)
        expected = [{"page": 1}, {"page": 2}]
        assert actual == expected


class TestContractClient(ManagerAccessMixin):
    @pytest.fixture
    def instance(self) -> EtherscanInstance:
        return EtherscanInstance(
            ecosystem_name="ethereum",
            network_name="my-network",
            uri="https://explorer.example.com",
            api_uri="https://explorer.example.com/api",
        )

    @pytest.fixture
    def contract_client(self, instance):
        return ContractClient(instance, "0x274b028b03A250cA03644E6c578D81f019eE1323")

    def _capture_verify(self, mocker, contract_client, std_json, **kwargs):
        captured: dict = {}
        resp = mocker.MagicMock()
        resp.value = "guid123"

        def fake_post(json_dict=None, headers=None):
            captured.update(json_dict)
            return resp

        contract_client._post = fake_post
        guid = contract_client.verify_source_code(std_json, "0.4.3", **kwargs)
        assert guid == "guid123"
        return captured

    def test_verify_source_code_vyper(self, mocker, contract_client):
        std_json = {
            "language": "Vyper",
            "sources": {"contracts/AZPay.vy": {"content": "# code"}},
            "settings": {"optimize": "gas"},
        }
        captured = self._capture_verify(
            mocker,
            contract_client,
            std_json,
            contract_name="contracts/AZPay.vy:AZPay",
            language="vyper",
        )
        assert captured["codeformat"] == "vyper-json"
        assert captured["compilerversion"] == "vyper:0.4.3"
        assert json.loads(captured["sourceCode"].read()) == std_json

    def test_verify_source_code_vyper_already_prefixed(self, mocker, contract_client):
        # When the version already carries the ``vyper:`` prefix, don't double it.
        std_json = {"language": "Vyper", "sources": {}, "settings": {}}
        contract_client._post = lambda json_dict=None, headers=None: type(
            "R", (), {"value": "guid123"}
        )()
        guid = contract_client.verify_source_code(
            std_json, "vyper:0.4.3", contract_name="c.vy:C", language="vyper"
        )
        assert guid == "guid123"

    def test_verify_source_code_solidity_standard_json(self, mocker, contract_client):
        std_json = {"language": "Solidity", "sources": {}, "settings": {}}
        captured = self._capture_verify(mocker, contract_client, std_json, contract_name="C.sol:C")
        assert captured["codeformat"] == "solidity-standard-json-input"
        assert captured["compilerversion"] == "v0.4.3"


def test_extract_constructor_arguments_from_creation():
    creation = "0x6080604052"
    args = "00" * 32
    # Clean prefix => returns the trailing args.
    assert extract_constructor_arguments_from_creation(creation + args, creation) == args
    # No trailing bytes => empty string (not None).
    assert extract_constructor_arguments_from_creation(creation, creation) == ""
    # Not a prefix (e.g. unlinked library placeholders) => None to allow fallback.
    assert extract_constructor_arguments_from_creation("0xabcd", "0xffff") is None


AVALANCHE_MAINNET_API_URI = "https://api.routescan.io/v2/network/mainnet/evm/43114/etherscan/api"
AVALANCHE_FUJI_API_URI = "https://api.routescan.io/v2/network/testnet/evm/43113/etherscan/api"


@pytest.fixture
def no_chainlist(mocker):
    # Avalanche must resolve without Etherscan's chainlist, which lacks Fuji
    # and marks the C-Chain as paid-only.
    return mocker.patch(
        "ape_etherscan.client.get_supported_chains",
        side_effect=AssertionError("Etherscan chainlist should not be used."),
    )


@pytest.mark.parametrize(
    ("network_name", "chain_id", "expected_uri", "expected_api_uri"),
    [
        ("mainnet", 43114, "https://snowtrace.io", AVALANCHE_MAINNET_API_URI),
        ("fuji", 43113, "https://testnet.snowtrace.io", AVALANCHE_FUJI_API_URI),
    ],
)
def test_avalanche_default_uris(
    no_chainlist, network_name, chain_id, expected_uri, expected_api_uri
):
    config = EtherscanConfig()
    assert Etherscan.supports_chain(chain_id)
    assert get_etherscan_uri(config, "avalanche", network_name, chain_id) == expected_uri
    assert get_etherscan_api_uri(config, "avalanche", network_name, chain_id) == expected_api_uri


def test_avalanche_config_override(no_chainlist):
    uri = "https://custom.explorer.example.com"
    api_uri = "https://api.etherscan.io/v2/api?chainid=43113"
    config = EtherscanConfig.model_validate(
        {"avalanche": {"fuji": {"uri": uri, "api_uri": api_uri}}}
    )
    assert get_etherscan_uri(config, "avalanche", "fuji", 43113) == uri
    assert get_etherscan_api_uri(config, "avalanche", "fuji", 43113) == api_uri


def test_avalanche_partial_config_override(no_chainlist):
    api_uri = "https://api.etherscan.io/v2/api?chainid=43114"
    config = EtherscanConfig.model_validate({"avalanche": {"mainnet": {"api_uri": api_uri}}})
    assert get_etherscan_uri(config, "avalanche", "mainnet", 43114) == "https://snowtrace.io"
    assert get_etherscan_api_uri(config, "avalanche", "mainnet", 43114) == api_uri


def test_non_numeric_chain_id_is_unsupported(mocker):
    mocker.patch("ape_etherscan.client.get_supported_chains", return_value=[])
    config = EtherscanConfig()
    with pytest.raises(UnsupportedEcosystemError):
        get_etherscan_uri(config, "avalanche", "mainnet", "not-a-number")
    with pytest.raises(UnsupportedEcosystemError):
        get_etherscan_api_uri(config, "avalanche", "mainnet", "not-a-number")


@pytest.mark.parametrize(
    ("api_uri", "env", "expected_key"),
    [
        (
            AVALANCHE_MAINNET_API_URI,
            {"SNOWTRACE_API_KEY": "snowtrace-key", "ETHERSCAN_API_KEY": "etherscan-key"},
            "snowtrace-key",
        ),
        (AVALANCHE_FUJI_API_URI, {"ETHERSCAN_API_KEY": "etherscan-key"}, None),
        (
            "https://api.etherscan.io/v2/api?chainid=43114",
            {"SNOWTRACE_API_KEY": "snowtrace-key", "ETHERSCAN_API_KEY": "etherscan-key"},
            "etherscan-key",
        ),
    ],
)
def test_api_key_selection(mocker, monkeypatch, api_uri, env, expected_key):
    for name in ("SNOWTRACE_API_KEY", "ETHERSCAN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    instance = EtherscanInstance(
        ecosystem_name="avalanche",
        network_name="mainnet",
        uri="https://snowtrace.io",
        api_uri=api_uri,
    )
    client = ContractClient(instance, "0xB31f66AA3C1e785363F0875A1B74E27b85FD66c7")
    client.session = mocker.MagicMock()
    client.session.request.return_value.json.return_value = {"result": []}
    client.get_source_code()

    params = client.session.request.call_args.kwargs["params"]
    assert params.get("apikey") == expected_key
