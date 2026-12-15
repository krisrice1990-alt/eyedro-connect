"""Tests for /getdata parsing and the single-GET client."""

import asyncio
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _load import load  # noqa: E402

api = load("api")


class TestParseGetdata(unittest.TestCase):
    def test_documented_two_channel_example(self):
        readings = api.parse_getdata(
            {"data": [[988, 11665, 11800, 1360], [989, 11665, 4854, 560]]}
        )
        self.assertEqual(len(readings), 2)
        self.assertAlmostEqual(readings[0].power_factor, 0.988)
        self.assertAlmostEqual(readings[0].voltage_v, 116.65)
        self.assertAlmostEqual(readings[0].current_a, 11.8)
        self.assertEqual(readings[0].power_w, 1360.0)
        self.assertEqual(readings[1].power_w, 560.0)

    def test_single_channel(self):
        readings = api.parse_getdata({"data": [[1000, 12000, 1000, 120]]})
        self.assertEqual(len(readings), 1)
        self.assertAlmostEqual(readings[0].power_factor, 1.0)

    def test_four_channels(self):
        row = [990, 23000, 5000, 1138]
        readings = api.parse_getdata({"data": [row, row, row, row]})
        self.assertEqual(len(readings), 4)
        self.assertAlmostEqual(readings[3].voltage_v, 230.0)

    def test_legacy_five_field_row_ignores_reserved_field(self):
        readings = api.parse_getdata({"data": [[988, 11665, 11800, 1360, 0]]})
        self.assertEqual(readings[0].power_w, 1360.0)

    def test_negative_watts_mean_export(self):
        readings = api.parse_getdata({"data": [[950, 24000, 10000, -2280]]})
        self.assertEqual(readings[0].power_w, -2280.0)

    def test_zero_watts(self):
        readings = api.parse_getdata({"data": [[0, 11665, 0, 0]]})
        self.assertEqual(readings[0].power_w, 0.0)

    def test_malformed_payloads_rejected(self):
        bad_payloads = [
            None,
            [],
            "data",
            {},
            {"data": None},
            {"data": []},
            {"data": "nope"},
            {"data": [[988, 11665, 11800]]},  # too few fields
            {"data": [[988, 11665, 11800, 1360, 0, 0]]},  # too many
            {"data": [["988", 11665, 11800, 1360]]},  # string field
            {"data": [[True, 11665, 11800, 1360]]},  # bool is not a reading
            {"data": [[float("nan"), 11665, 11800, 1360]]},
            {"data": [[float("inf"), 11665, 11800, 1360]]},
            {"data": [[988.0, 11665, 11800, 1360]]},  # raw fields are integers
            {"data": [[988, 11665, 11800, 1360]] * 5},  # more than 4 channels
        ]
        for payload in bad_payloads:
            with self.subTest(payload=repr(payload)):
                with self.assertRaises(api.EyedroInvalidResponseError):
                    api.parse_getdata(payload)

    def test_implausible_readings_rejected(self):
        bad_rows = [
            [1001, 12000, 1000, 120],  # PF over 100%
            [-1001, 12000, 1000, -120],  # PF under -100%
            [1000, -12000, 1000, 120],  # negative voltage
            [1000, 12000, -1000, 120],  # negative current
            [1000, 100001, 1000, 120],  # voltage over bound
            [1000, 12000, 5000001, 120],  # current over bound
            [1000, 12000, 1000, 2000001],  # power over bound
            [1000, 12000, 1000, 1000],  # watts exceed V*A by far
            [0, 12000, 0, 1000],  # watts with no current
        ]
        for row in bad_rows:
            with self.subTest(row=row):
                with self.assertRaises(api.EyedroInvalidResponseError):
                    api.parse_getdata({"data": [row]})

    def test_negative_power_factor_within_range_accepted(self):
        readings = api.parse_getdata({"data": [[-950, 24000, 10000, -2280]]})
        self.assertAlmostEqual(readings[0].power_factor, -0.95)
        self.assertEqual(readings[0].power_w, -2280.0)

    def test_channel_count_change_rejected(self):
        readings = api.parse_getdata({"data": [[988, 11665, 11800, 1360]]})
        self.assertEqual(api.ensure_channel_count(readings, 1), 1)
        self.assertEqual(api.ensure_channel_count(readings, None), 1)
        with self.assertRaises(api.EyedroInvalidResponseError):
            api.ensure_channel_count(readings, 2)


class TestHostValidation(unittest.TestCase):
    def test_valid_hosts_are_canonicalised(self):
        cases = {
            " 192.168.1.50 ": "192.168.1.50",
            "EYEDRO.Local.": "eyedro.local",
            "eyedro-home": "eyedro-home",
            "2001:0db8:0000:0000:0000:ff00:0042:8329": "2001:db8::ff00:42:8329",
            "[2001:db8::1]": "2001:db8::1",
            "::ffff:192.168.1.50": "192.168.1.50",
            "[::ffff:c0a8:0132]": "192.168.1.50",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(api.normalize_host(raw), expected)

    def test_invalid_hosts_rejected(self):
        bad_hosts = [
            "",
            "   ",
            "http://192.168.1.50",
            "https://eyedro.local",
            "192.168.1.50/getdata",
            "192.168.1.50:8080",
            "eyedro.local:80",
            "user@eyedro.local",
            "eyedro local",
            "999.1.1.1",
            "192.168.1",
            "12345",
            "-eyedro.local",
            "eyedro-.local",
            "eyedro..local",
            "[192.168.1.50]",
            "fe80::1%eth0",
            "[fe80::1%eth0]",
            None,
        ]
        for host in bad_hosts:
            with self.subTest(host=host):
                with self.assertRaises(api.EyedroInvalidHostError):
                    api.normalize_host(host)

    def test_ipv6_host_is_bracketed_for_url(self):
        self.assertEqual(api.format_host_for_url("2001:db8::1"), "[2001:db8::1]")
        self.assertEqual(api.format_host_for_url("EYEDRO.local."), "eyedro.local")


class _FakeContent:
    def __init__(self, body):
        self._body = body

    async def iter_chunked(self, size):
        for index in range(0, len(self._body), size):
            yield self._body[index:index + size]


class _FakeResponse:
    def __init__(self, status=200, payload=None, json_error=False, body=None):
        self.status = status
        if body is not None:
            raw = body
        elif json_error:
            raw = b"not json"
        else:
            raw = json.dumps(payload).encode()
        self.content = _FakeContent(raw)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    """Records every GET so tests can prove exactly one request is made."""

    def __init__(self, response=None, error=None):
        self._response = response
        self._error = error
        self.urls = []
        self.kwargs = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        self.kwargs.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


class TestClient(unittest.TestCase):
    def fetch(self, session, host="192.0.2.10", port=80):
        client = api.EyedroClient(session, host, port, timeout=5)
        return asyncio.run(client.async_fetch())

    def test_fetch_success_single_get(self):
        session = _FakeSession(
            _FakeResponse(payload={"data": [[988, 11665, 11800, 1360]]})
        )
        readings = self.fetch(session)
        self.assertEqual(readings[0].power_w, 1360.0)
        self.assertEqual(session.urls, ["http://192.0.2.10:80/getdata"])
        self.assertEqual(session.kwargs, [{"allow_redirects": False}])

    def test_fetch_uses_given_port(self):
        session = _FakeSession(
            _FakeResponse(payload={"data": [[1000, 12000, 1000, 120]]})
        )
        self.fetch(session, port=8080)
        self.assertEqual(session.urls, ["http://192.0.2.10:8080/getdata"])

    def test_fetch_ipv6_url_is_bracketed(self):
        session = _FakeSession(
            _FakeResponse(payload={"data": [[1000, 12000, 1000, 120]]})
        )
        self.fetch(session, host="[2001:db8::1]", port=8080)
        self.assertEqual(session.urls, ["http://[2001:db8::1]:8080/getdata"])

    def test_client_rejects_url_as_host(self):
        with self.assertRaises(api.EyedroInvalidHostError):
            api.EyedroClient(_FakeSession(), "http://192.0.2.10", 80)

    def test_http_error_is_invalid_response(self):
        session = _FakeSession(_FakeResponse(status=500))
        with self.assertRaises(api.EyedroInvalidResponseError):
            self.fetch(session)

    def test_redirect_is_invalid_response(self):
        session = _FakeSession(_FakeResponse(status=302))
        with self.assertRaises(api.EyedroInvalidResponseError):
            self.fetch(session)
        self.assertEqual(session.kwargs, [{"allow_redirects": False}])

    def test_oversized_body_is_invalid_response(self):
        session = _FakeSession(
            _FakeResponse(body=b"x" * (api.MAX_RESPONSE_BYTES + 1))
        )
        with self.assertRaises(api.EyedroInvalidResponseError):
            self.fetch(session)

    def test_timeout_is_connection_error(self):
        session = _FakeSession(error=TimeoutError())
        with self.assertRaises(api.EyedroConnectionError):
            self.fetch(session)

    def test_unreachable_is_connection_error(self):
        session = _FakeSession(error=OSError("no route to host"))
        with self.assertRaises(api.EyedroConnectionError):
            self.fetch(session)

    def test_non_json_is_invalid_response(self):
        session = _FakeSession(_FakeResponse(json_error=True))
        with self.assertRaises(api.EyedroInvalidResponseError):
            self.fetch(session)

    def test_wrong_shape_is_invalid_response(self):
        session = _FakeSession(_FakeResponse(payload={"hello": "world"}))
        with self.assertRaises(api.EyedroInvalidResponseError):
            self.fetch(session)


if __name__ == "__main__":
    unittest.main()
