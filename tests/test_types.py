import pytest

from ape_etherscan.types import EtherscanResponse


class TestEtherscanResponse:
    @pytest.fixture
    def response(self, mocker):
        return mocker.MagicMock()

    @pytest.mark.parametrize("value", [[], [{"foo": "bar"}], None])
    def test_value(self, response, value):
        response.json.return_value = {"result": value}
        resp = EtherscanResponse(response, "my-ecosystem", raise_on_exceptions=False)
        assert resp.value == value


    @pytest.mark.parametrize(
        "payload",
        [
            {"isError": "1", "message": "Error", "result": "fail"},
            {"isError": 1, "message": "Error", "result": "fail"},
            {"isError": True, "message": "Error", "result": "fail"},
            {"isError": "0", "message": "NOTOK", "result": "Invalid API Key"},
        ],
    )
    def test_value_raises_on_is_error_and_notok(self, response, payload, mocker):
        response.json.return_value = payload
        mock_err = ValueError("etherscan error")
        mocker.patch("ape_etherscan.types.get_request_error", return_value=mock_err)
        resp = EtherscanResponse(response, "my-ecosystem", raise_on_exceptions=True)
        with pytest.raises(ValueError, match="etherscan error"):
            _ = resp.value

    @pytest.mark.parametrize(
        "payload",
        [
            {"isError": "0", "message": "OK", "result": "ok"},
            {"isError": 0, "message": "OK", "result": "ok"},
            {"isError": False, "message": "OK", "result": "ok"},
        ],
    )
    def test_value_ok_when_is_error_falsy(self, response, payload):
        response.json.return_value = payload
        resp = EtherscanResponse(response, "my-ecosystem", raise_on_exceptions=True)
        assert resp.value == "ok"
