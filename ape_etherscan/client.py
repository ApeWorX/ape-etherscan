import json
import os
import random
import time
from collections.abc import Iterator
from functools import cache
from io import StringIO
from typing import TYPE_CHECKING

import requests
from ape.logging import logger
from ape.utils import USER_AGENT, ManagerAccessMixin
from requests import Session
from yarl import URL

from ape_etherscan.exceptions import (
    ContractNotVerifiedError,
    IncompatibleCompilerSettingsError,
    UnhandledResultError,
    UnsupportedEcosystemError,
)
from ape_etherscan.types import (
    ContractCreationResponse,
    EtherscanInstance,
    EtherscanResponse,
    SourceCodeResponse,
)
from ape_etherscan.utils import (
    ETHERSCAN_API_KEY_NAME,
    ROUTESCAN_API_HOST,
    SNOWTRACE_API_KEY_NAME,
    SNOWTRACE_CHAINS,
)

if TYPE_CHECKING:
    from ape.api import PluginConfig

    from ape_etherscan.config import EtherscanConfig


def get_network_config(
    etherscan_config: "EtherscanConfig", ecosystem_name: str, network_name: str
) -> "PluginConfig | None":
    if ecosystem_name in etherscan_config:
        return etherscan_config[ecosystem_name].get(network_name)
    return None


@cache
def get_supported_chains():
    response = requests.get("https://api.etherscan.io/v2/chainlist")
    response.raise_for_status()
    data = response.json()
    return data.get("result", [])


def _get_chain_data(ecosystem_name: str, chain_id: int | str) -> dict:
    chain_id = f"{chain_id}"
    if chain_id.isdecimal() and (chain := SNOWTRACE_CHAINS.get(int(chain_id))):
        return chain

    for chain in get_supported_chains():
        if chain["chainid"] == chain_id:
            return chain

    raise UnsupportedEcosystemError(ecosystem_name)


def get_etherscan_uri(
    etherscan_config: "EtherscanConfig",
    ecosystem_name: str,
    network_name: str,
    chain_id: str,
) -> str:
    # Look for explicitly configured Etherscan config
    network_conf = get_network_config(etherscan_config, ecosystem_name, network_name)
    if (uri := getattr(network_conf, "uri", None)) is not None:
        return str(uri).rstrip("/")

    return _get_chain_data(ecosystem_name, chain_id)["blockexplorer"].rstrip("/")


def get_etherscan_api_uri(
    etherscan_config: "EtherscanConfig",
    ecosystem_name: str,
    network_name: str,
    chain_id: int,
) -> str:
    # Look for explicitly configured Etherscan config
    network_conf = get_network_config(etherscan_config, ecosystem_name, network_name)
    if (api_uri := getattr(network_conf, "api_uri", None)) is not None:
        return str(api_uri).rstrip("/")

    return _get_chain_data(ecosystem_name, chain_id)["apiurl"].rstrip("/")


class _APIClient(ManagerAccessMixin):
    DEFAULT_HEADERS = {"User-Agent": USER_AGENT}
    session = Session()

    def __init__(self, instance: EtherscanInstance, module_name: str):
        self._instance = instance
        self._module_name = module_name
        self._last_call = 0.0

    @property
    def base_uri(self) -> str:
        return self._instance.api_uri

    @property
    def base_params(self) -> dict:
        return {"module": self._module_name}

    @property
    def _rate_limit(self) -> int:
        config = self.config_manager.get_config("etherscan")
        return getattr(config, self.network_manager.ecosystem.name.lower()).rate_limit

    @property
    def _retries(self) -> int:
        config = self.config_manager.get_config("etherscan")
        return getattr(config, self.network_manager.ecosystem.name.lower()).retries

    @property
    def _min_time_between_calls(self) -> float:
        return 1 / self._rate_limit  # seconds / calls per second

    @property
    def _clean_uri(self) -> str:
        url = URL(self.base_uri).with_user(None).with_password(None)
        return f"{url.with_path('')}/[hidden]" if url.path else f"{url}"

    def _get(
        self,
        params: dict | None = None,
        headers: dict[str, str] | None = None,
        raise_on_exceptions: bool = True,
    ) -> EtherscanResponse:
        params = self.__authorize(params)

        # Rate limit
        if time.time() - self._last_call < self._min_time_between_calls:
            time_to_sleep = self._min_time_between_calls - (time.time() - self._last_call)
            logger.debug(f"Sleeping {time_to_sleep} seconds to avoid rate limit")
            # NOTE: Sleep time is in seconds (float for subseconds)
            time.sleep(time_to_sleep + 0.01)  # Just a little extra to avoid tripping rate limit

        self._last_call = time.time()

        return self._request(
            "GET",
            params=params,
            headers=headers,
            raise_on_exceptions=raise_on_exceptions,
        )

    def _post(
        self, json_dict: dict | None = None, headers: dict[str, str] | None = None
    ) -> EtherscanResponse:
        data = self.__authorize(json_dict)
        return self._request("POST", data=data, headers=headers)

    def _request(
        self,
        method: str,
        raise_on_exceptions: bool = True,
        headers: dict | None = None,
        params: dict | None = None,
        data: dict | None = None,
    ) -> EtherscanResponse:
        headers = headers or self.DEFAULT_HEADERS
        if not self._retries:
            raise ValueError(f"Retries must be at least 1: {self._retries}")

        response = None
        for i in range(self._retries):
            logger.debug(f"Request sent to {self._clean_uri}.")
            response = self.session.request(
                method.upper(),
                self.base_uri,
                headers=headers,
                params=params,
                data=data,
                timeout=1024,
            )
            if response.status_code == 429:
                time_to_sleep = 2**i
                logger.debug(f"Request was throttled. Retrying in {time_to_sleep} seconds.")
                time.sleep(time_to_sleep)
                continue

            # Received a real response unrelated to rate limiting.
            if raise_on_exceptions:
                response.raise_for_status()
            elif not 200 <= response.status_code < 300:
                logger.error(f"Response was not successful: {response.text}")

            break

        if response:
            return EtherscanResponse(response, self._instance.ecosystem_name, raise_on_exceptions)
        # Not possible (I don't think); just for type-checking.
        raise ValueError("No response.")

    def __authorize(self, params_or_data: dict | None = None) -> dict | None:
        # Never forward the Etherscan key to Routescan: it is a different service.
        is_routescan = URL(self.base_uri).host == ROUTESCAN_API_HOST
        api_key = os.environ.get(SNOWTRACE_API_KEY_NAME if is_routescan else ETHERSCAN_API_KEY_NAME)
        if api_key and (not params_or_data or "apikey" not in params_or_data):
            params_or_data = params_or_data or {}
            api_key = random.choice(api_key.split(","))
            params_or_data["apikey"] = api_key.strip()

        return params_or_data


class ContractClient(_APIClient):
    def __init__(self, instance: EtherscanInstance, address: str):
        self._address = address
        super().__init__(instance, "contract")

    def get_source_code(self) -> SourceCodeResponse:
        params = {
            **self.base_params,
            "action": "getsourcecode",
            "address": self._address,
        }
        result = self._get(params=params)

        if not (result_list := result.value):
            return SourceCodeResponse()

        if len(result_list) > 1:
            raise UnhandledResultError(result, result_list)

        data = result_list[0]
        if not isinstance(data, dict):
            raise UnhandledResultError(result, data)

        if data.get("ABI") == "Contract source code not verified":
            raise ContractNotVerifiedError(result, self._address)

        return SourceCodeResponse.model_validate(data)

    def verify_source_code(
        self,
        standard_json_output: dict,
        compiler_version: str,
        contract_name: str | None = None,
        optimization_used: bool = False,
        optimization_runs: int | None = 200,
        constructor_arguments: str | None = None,
        evm_version: str | None = None,
        license_type: int | None = None,
        libraries: dict[str, str] | None = None,
        via_ir: bool = False,
        language: str = "solidity",
    ) -> str:
        libraries = libraries or {}
        if len(libraries) > 10:
            raise ValueError(f"Can only have up to 10 libraries (received {len(libraries)}).")

        language = language.lower()

        if language == "vyper":
            # Etherscan expects e.g. "vyper:0.4.0" (no leading "v" on the number).
            if not compiler_version.startswith("vyper:"):
                number = compiler_version.lstrip("v")
                compiler_version = f"vyper:{number}"

        elif not compiler_version.startswith("v"):
            compiler_version = f"v{compiler_version}"

        if language == "vyper":
            # Etherscan only supports the standard-JSON format for Vyper.
            source_code = StringIO(json.dumps(standard_json_output))
            code_format = "vyper-json"
        elif "sourceCode" in standard_json_output:
            source_code = standard_json_output["sourceCode"]
            code_format = "solidity-single-file"
        else:
            source_code = StringIO(json.dumps(standard_json_output))
            code_format = "solidity-standard-json-input"

        json_dict = {
            **self.base_params,
            "action": "verifysourcecode",
            "codeformat": code_format,
            "compilerversion": compiler_version,
            "constructorArguements": constructor_arguments,
            "contractaddress": self._address,
            "contractname": contract_name,
            "evmversion": evm_version,
            "licenseType": license_type,
            "optimizationUsed": int(optimization_used),
            "runs": optimization_runs,
            "sourceCode": source_code,
        }
        iterator = 1
        for lib_address, lib_name in libraries.items():
            json_dict[f"libraryname{iterator}"] = lib_name
            json_dict[f"libraryaddress{iterator}"] = lib_address
            iterator += 1

        if code_format == "solidity-single-file" and via_ir:
            raise IncompatibleCompilerSettingsError("Solidity", "via_ir", via_ir)

        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        return str(self._post(json_dict=json_dict, headers=headers).value)

    def check_verify_status(self, guid: str) -> str:
        json_dict = {**self.base_params, "action": "checkverifystatus", "guid": guid}
        response = self._get(params=json_dict, raise_on_exceptions=False)
        return str(response.value)

    def get_creation_data(self) -> list[ContractCreationResponse]:
        params = {
            **self.base_params,
            "action": "getcontractcreation",
            "contractaddresses": [self._address],
        }
        result = self._get(params=params)
        items = result.value or []
        if not isinstance(items, list):
            raise ValueError("Expecting list.")

        return [ContractCreationResponse.model_validate(item) for item in items]


class AccountClient(_APIClient):
    def __init__(self, instance: EtherscanInstance, address: str):
        self._address = address
        super().__init__(instance, "account")

    def get_all_normal_transactions(
        self,
        start_block: int | None = None,
        end_block: int | None = None,
        offset: int = 100,
        sort: str = "asc",
    ) -> Iterator[dict]:
        page_num = 1
        last_page_results = offset  # Start at offset to trigger iteration
        while last_page_results == offset:
            page = self._get_page_of_normal_transactions(
                page_num, start_block, end_block, offset=offset, sort=sort
            )
            new_items = len(page)
            if new_items:
                yield from page

            last_page_results = new_items
            page_num += 1
            if new_items <= 0:
                # No more items. Break now to avoid 500 errors.
                break

    def _get_page_of_normal_transactions(
        self,
        page: int,
        start_block: int | None = None,
        end_block: int | None = None,
        offset: int = 100,
        sort: str = "asc",
    ) -> list[dict]:
        params = {
            **self.base_params,
            "action": "txlist",
            "address": self._address,
            "startblock": start_block,
            "endblock": end_block,
            "page": page,
            "offset": offset,
            "sort": sort,
        }
        result = self._get(params=params)

        value = result.value or []
        if not isinstance(value, list):
            raise UnhandledResultError(result, value)

        return value


class ClientFactory:
    def __init__(self, instance: EtherscanInstance):
        self._instance = instance

    def get_contract_client(self, contract_address: str) -> ContractClient:
        return ContractClient(self._instance, contract_address)

    def get_account_client(self, account_address: str) -> AccountClient:
        return AccountClient(self._instance, account_address)
